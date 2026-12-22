#!/usr/bin/env python3
"""Minecraft server tool. Runs in the manager container, standard library only.

  mc                 menu
  mc install         first install, from /data/UPDATE or CurseForge
  mc update          check for a new server pack and update
  mc backup          full backup (what an update makes)
  mc backup --auto   scheduled backup: world and settings, without mods
  mc restore         put a backup back
  mc start|stop|restart|status|console|log

Update rules: mods, scripts and quests come from the pack. Existing config files,
server.properties, whitelist and world stay as they are. Config values the pack
author changed are listed, and you choose.
"""
import collections, contextlib, datetime, fcntl, hashlib, html, json, os, re, shutil
import signal, sys, termios, threading, time, tomllib, urllib.error, urllib.parse, urllib.request
import zipfile, zlib
from pathlib import Path

DATA = Path(os.environ.get("MC_DATA", "/data"))
RUN = Path(os.environ.get("MC_RUN", "/run/mc"))
BACKUPS = Path(os.environ.get("MC_BACKUPS", "/backups"))
KEYFILE = Path(os.environ.get("CF_KEY_FILE", "/run/secrets/curseforge/api_key"))
API = os.environ.get("CF_API", "https://api.curseforge.com/v1")
NAME = os.environ.get("SERVER_NAME", "Minecraft")
PROJECT = os.environ.get("CURSEFORGE_PROJECT", "").strip()
_keep = os.environ.get("BACKUP_KEEP", "").strip()
KEEP = max(1, int(_keep)) if _keep.isdecimal() else 5
# Folders inside config/ that are pack content, not settings.
PACK_OWNED = tuple(p.strip("/") + "/" for p in os.environ.get("PACK_OWNED", "config/ftbquests").split(",") if p.strip())
STATE, UPDATE, LOG = DATA / ".mc", DATA / "UPDATE", DATA / "logs/latest.log"
PACK = STATE / "pack.zip"
TMP = STATE / "tmp" / str(os.getpid())   # own folder, another terminal may be in use too
BUSY = STATE / "busy.json"   # exists while an update or restore changes files
TOOL_DIRS = {".mc", ".sftp", "UPDATE", "lost+found"}
# Never touched by an update, only written by the first install.
KEEP_FILES = {"server.properties", "eula.txt", "whitelist.json", "ops.json", "banned-ips.json",
              "banned-players.json", "usercache.json", "user_jvm_args.txt", "start.sh"}


class Stop(Exception):
    """Ends the current action with a message."""


class Nested(Stop):
    """The zip only holds another zip."""


def out(*a):
    # A closed terminal must not break an update that is under way.
    with contextlib.suppress(OSError):
        print(*a, flush=True)


def line(prompt):
    """One answer from the user. Keys pressed before the question do not count."""
    if sys.stdin.isatty():
        with contextlib.suppress(termios.error):
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
    return input(prompt).strip()


def ask(prompt, choices, default=None):
    words = {"yes": "y", "no": "n", "ja": "y", "nei": "n", "keep": "k", "take": "t", "pick": "p", "one": "o",
             "stop": "s", "restart": "r"}
    while True:
        a = line(prompt).lower()
        a = words.get(a, a) or default
        if a in tuple(choices):
            return a
        out(f"  Type {', '.join(choices)}" + (f", or Enter for {default}." if default else "."))


def number(count):
    """Index chosen from a list, or None."""
    while True:
        a = line("Number, or Enter to cancel > ")
        if not a:
            return None
        if a.isdecimal() and 1 <= int(a) <= count:
            return int(a) - 1
        out(f"  Type a number from 1 to {count}, or only Enter to cancel.")


def read_text(p, default=""):
    try:
        with open(p, encoding="utf-8", errors="replace", newline="") as f:   # keep CRLF as it is
            return f.read()
    except OSError:
        return default


def write_text(p, text):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".mctmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, p)


def state():
    try:
        return json.loads(read_text(STATE / "state.json"))
    except ValueError:
        return {}


def crc(path):
    c = 0
    with open(path, "rb") as f:
        while b := f.read(1 << 20):
            c = zlib.crc32(b, c)
    return c


def stamp():
    return datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")


_held = False


@contextlib.contextmanager
def lock():
    """One install, update, backup, restore, start or stop at a time."""
    global _held
    if _held:
        yield
        return
    with open(RUN / "lock", "w") as f:
        for wait in (0.5, 0.5, 1, None):   # a short hold is another menu looking around
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if wait is None:
                    raise Stop("Another update, backup or restore is running, try again when it is done.") from None
                time.sleep(wait)
        _held = True
        try:
            yield
        finally:
            _held = False


@contextlib.contextmanager
def no_interrupt():
    """A closed terminal or Ctrl-C must not stop file changes half way."""
    old = {x: signal.signal(x, signal.SIG_IGN) for x in (signal.SIGINT, signal.SIGHUP)}
    try:
        yield
    finally:
        for x, h in old.items():
            signal.signal(x, h)


# ---------------------------------------------------------------- server control

# RUN/status is only written by the supervisor: stopped, installing, starting (java
# is up), crashed or failed. This tool only writes .mc/desired and console lines.

def status():
    return read_text(RUN / "status", "unknown").strip()


def shown():
    """Status for people: starting becomes running when the server has loaded."""
    return "running" if running() and booted() else status()


def running():
    """The server process is up. False when nothing listens on its console."""
    if status() != "starting":
        return False
    try:
        os.close(os.open(RUN / "console.in", os.O_WRONLY | os.O_NONBLOCK))
        return True
    except OSError:
        return False


def console(cmd):
    try:
        fd = os.open(RUN / "console.in", os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        raise Stop("The server console is not available.") from None
    try:
        os.write(fd, (cmd + "\n").encode())
    finally:
        os.close(fd)


def booted():
    """True when the running server has finished loading."""
    try:
        if LOG.stat().st_mtime < (RUN / "started").stat().st_mtime:
            return False
    except OSError:
        return False
    return bool(re.search(r"\bDone \(", read_text(LOG)))


def wait_log(pattern, offset, timeout):
    end = time.time() + timeout
    while time.time() < end:
        with contextlib.suppress(OSError), open(LOG, "rb") as f:
            f.seek(offset)
            if re.search(pattern, f.read().decode("utf-8", "replace")):
                return True
        time.sleep(0.3)
    return False


def stop(quiet=False):
    with lock():
        was = running()
        write_text(STATE / "desired", "stopped\n")
        if not was:
            if not quiet:
                out("The server is not running.")
            return
        out("Stopping the server...")
        t0 = said = time.time()
        with contextlib.suppress(Stop):
            console("stop")
        while running():
            time.sleep(0.5)
            if time.time() - said > 10:   # again: a server that was just starting may have missed it
                said = time.time()
                with contextlib.suppress(Stop):
                    console("stop")
                out(f"  still stopping, {int(said - t0)} s")
            if time.time() - t0 > 600:
                raise Stop("The server has not stopped after 10 minutes, check the log.")


def start(wait=True):
    """Starts the server. Returns True when it finished loading."""
    if BUSY.exists() and not _held:
        raise Stop("An update or restore was interrupted. Open the menu with 'mc' to repair it first.")
    if not (STATE / "loader.env").exists():
        script = read_text(DATA / "start.sh")
        if not script:
            raise Stop("No server installed yet. " + ("There are files in /data, set them up with 4 in the menu."
                       if has_mods() else "Install one with 4 in the menu."))
        if "bash" in script.splitlines()[0]:
            raise Stop("The start.sh in /data is the pack's own and needs bash, which is not here. Set the server up with 4 in the menu.")
    if running():
        out("Already running.")
        return True
    check_java()
    if not re.search(r"^\s*eula\s*=\s*true", read_text(DATA / "eula.txt"), re.M | re.I):
        out("Running a server requires accepting the Minecraft EULA: https://aka.ms/MinecraftEULA")
        if ask("Accept it? y/n > ", ("y", "n")) == "n":
            raise Stop("Not started.")
        write_text(DATA / "eula.txt", "eula=true\n")
    props = read_text(DATA / "server.properties")
    for key, want in (("server-port", "25565"), ("server-ip", "")):
        m = re.search(rf"^\s*{key}\s*=[ \t]*([^\r\n]*?)\s*$", props, re.M)
        if m and m[1] != want:
            out(f"Note: {key} is '{m[1]}' in server.properties. Players can only connect when it is {want or 'empty'}.")
    with lock():
        (RUN / "started").unlink(missing_ok=True)   # so booted() can't read the old log
        write_text(STATE / "desired", "running\n")
        # Wait until the supervisor has seen it, so a stop right after this is not lost.
        end = time.time() + 15
        while status() in ("stopped", "crashed", "failed", "unknown") and time.time() < end:
            if read_text(STATE / "desired").strip() != "running":
                break   # seen and failed at once
            time.sleep(0.1)
        else:
            if time.time() >= end:
                write_text(STATE / "desired", "stopped\n")
                raise Stop("The Java container does not answer. Look at the pod in k9s.")
    return wait_boot() if wait else True


def wait_boot():
    out("Starting. A big pack needs several minutes. Ctrl-C stops waiting, not the server.")
    t0, said, tick = time.time(), None, time.time()
    try:
        while time.time() - t0 < 1800:
            s = status()
            if s != said and s == "installing":
                out("Installing the mod loader...")
            said = s
            if s in ("crashed", "failed", "stopped"):
                out(f"The server did not start ({s}). Last lines:")
                why = read_text(STATE / "install.log") if s == "failed" else read_text(RUN / "stderr")
                with contextlib.suppress(OSError):
                    if s != "failed" and LOG.stat().st_mtime >= (RUN / "began").stat().st_mtime:
                        why = read_text(LOG) + why
                out("\n".join("  " + x for x in why.splitlines()[-25:]))
                return False
            if s == "starting" and booted():
                out(f"Server is up ({int(time.time() - t0)} s).")
                return True
            if time.time() - tick > 20:
                tick = time.time()
                last = [x for x in read_text(LOG).splitlines() if x.strip()][-1:]
                out(f"  {int(tick - t0)} s  {short(last[0], 90) if last and s == 'starting' else ''}")
            time.sleep(1)
    except KeyboardInterrupt:
        raise Stop("\nIt keeps starting in the background, see the log with 2.") from None
    out("Still loading after 30 minutes, check the log.")
    return False


def needed_java(mc):
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", mc or "")
    if not m:
        return None
    a, b, c = int(m[1]), int(m[2]), int(m[3] or 0)
    if a > 1:
        return 25
    return 21 if (b, c) >= (20, 5) else 17 if b >= 18 else 16 if b == 17 else 8


def check_java():
    mc = dict(l.split("=", 1) for l in read_text(STATE / "loader.env").splitlines() if "=" in l).get("MC")
    need, have = needed_java(mc), read_text(RUN / "java").strip()   # java: written by the supervisor
    if need and have.isdigit() and int(have) != need:
        msg = f"Minecraft {mc} needs Java {need}, this pod runs Java {have}. Change newTag in kustomization.yaml."
        if int(have) < need:
            raise Stop(msg)
        out("Note: " + msg)


# ---------------------------------------------------------------- server pack zip

BAD_ZIP = (OSError, EOFError, zipfile.BadZipFile, zlib.error, NotImplementedError)


def is_junk(name):
    base = name.rsplit("/", 1)[-1]
    return "__MACOSX" in name.split("/") or base.startswith("._") or base in (".DS_Store", "Thumbs.db", "desktop.ini")


def pack_root(names):
    """Folder prefix the server files are in ('' or 'a/b/'), or None. People and
    pack authors nest them in all kinds of ways: the best mods/ folder decides."""
    siblings, found = {}, {}
    for n in names:
        parts = n.split("/")
        for i in range(len(parts)):
            siblings.setdefault("/".join(parts[:i]), set()).add(parts[i])
        if n.lower().endswith(".jar"):
            for i, x in enumerate(parts[:-1]):
                if x == "mods":
                    found["/".join(parts[:i])] = i
    if not found:
        return None
    known = {"config", "kubejs", "defaultconfigs", "variables.txt", "server.properties", "manifest.json", "libraries"}
    best = min(found, key=lambda f: (not siblings[f] & known, found[f], f))
    return best + "/" if best else ""


class Pack:
    """A server pack zip, whatever folder inside it the files are in."""
    def __init__(self, path, dropped=None, inner=True):
        self.path = Path(path)
        self.dropped = dropped or self.path   # what the user put there, removed when installed
        self.label = self.dropped.name
        if not self.path.exists():
            raise Stop(f"{self.path.name} is not there any more.")
        try:
            self.zip = zipfile.ZipFile(self.path)
            self.stamp = self.now()
        except BAD_ZIP:
            raise Stop("not a complete zip. Is the upload finished?") from None
        infos = [i for i in self.zip.infolist() if not i.is_dir() and not is_junk(i.filename.replace("\\", "/"))]
        names = [i.filename.replace("\\", "/") for i in infos]
        if any(i.flag_bits & 1 for i in infos):
            raise Stop("the zip has a password.")
        for n in names:
            if n.startswith("/") or ".." in n.split("/") or ":" in n.split("/")[0]:
                raise Stop(f"unsafe path in the zip: {n}")
        root = pack_root(names)
        if root is None:
            zips = [i for i, n in zip(infos, names, strict=True) if n.lower().endswith(".zip")]
            if len(zips) == 1:
                if not inner:
                    raise Nested("a zip in a zip in a zip, unpack it once.")
                self.unwrap(zips[0])
                return
            raise Stop("no mods in the zip. This looks like the client pack, take the server pack."
                       if "manifest.json" in " ".join(names) else "no mods folder with jars in it.")
        if root.split("/")[-2:-1] == ["overrides"]:
            raise Stop("this is the client pack, take the server pack.")
        self.files = {}
        for i, n in zip(infos, names, strict=True):
            n = n[len(root):] if n.startswith(root) else ""
            if n and n.split("/")[0] not in TOOL_DIRS:
                self.files[n] = i

    def unwrap(self, info):
        """The zip only holds another zip."""
        name = info.filename.replace("\\", "/").rsplit("/", 1)[-1]
        tmp = TMP / name
        tmp.parent.mkdir(parents=True, exist_ok=True)
        with self.zip.open(info) as a, open(tmp, "wb") as b:
            shutil.copyfileobj(a, b, 1 << 20)
        self.zip.close()
        dropped, outer = self.dropped, self.label
        self.__init__(tmp, dropped, inner=False)
        self.label = name if re.search(r"\d\.\d", name) else outer

    def now(self):
        st = self.path.stat()
        return st.st_size, st.st_mtime_ns, st.st_ino

    def changed(self):
        """The file was replaced or removed after it was opened."""
        return not self.path.exists() or self.now() != self.stamp

    def check(self):
        try:
            bad = self.zip.testzip()
        except BAD_ZIP:
            bad = "can't be read to the end"
        if bad or self.changed():
            raise Stop(f"The zip is damaged or still changing: {bad or self.path.name}")

    def text(self, name):
        return self.read(name).decode("utf-8", "replace") if name in self.files else ""

    def read(self, name):
        return self.zip.read(self.files[name])

    def jars(self):
        return [n for n in self.files if is_mod(n)]

    def extract(self, name):
        dst = DATA / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".mctmp")
        with self.zip.open(self.files[name]) as a, open(tmp, "wb") as b:
            shutil.copyfileobj(a, b, 1 << 20)
        if name.endswith(".sh"):
            tmp.chmod(0o755)
        os.replace(tmp, dst)

    def same(self, name):
        """The live file is identical to the one in this zip."""
        p, i = DATA / name, self.files.get(name)
        return bool(i) and p.is_file() and p.stat().st_size == i.file_size and crc(p) == i.CRC


def is_mod(name):
    return name.startswith("mods/") and name.endswith(".jar") and name.count("/") == 1


def has_mods():
    return any((DATA / "mods").glob("*.jar"))


def version_of(name):
    name = re.sub(r"(\.zip)+$", "", str(name), flags=re.I)
    v = re.findall(r"\d+(?:\.\d+)+(?:-[A-Za-z][A-Za-z0-9]*)?", name)
    return v[-1] if v else re.sub(r"[^\w.-]+", "-", name)[:40] or "unknown"


def version_key(v):
    return [int(x) for x in re.findall(r"\d+", re.match(r"[\d.]*", v)[0])]


# What people put in UPDATE (or by mistake straight in /data): zips and unpacked folders.

def dropped():
    """Paths that may be a server pack, newest first."""
    found = []
    not_packs = TOOL_DIRS | {"mods", "config", "kubejs", "defaultconfigs", "libraries", "logs", "crash-reports",
                             "world", level_name()}

    def visit(d, depth):
        with contextlib.suppress(OSError):
            items = sorted(d.iterdir())
            if any(x.name == "mods" and x.is_dir() and any(x.glob("*.jar")) for x in items):
                found.append(d)
                found.extend(x for x in items if d == UPDATE and x.is_file() and x.suffix.lower() == ".zip")
                return
            for x in items:
                if is_junk(x.name) or x.is_symlink():
                    continue
                if x.is_file() and x.suffix.lower() in (".zip", ".rar", ".7z", ".gz", ".tar"):
                    found.append(x)
                elif x.is_dir() and depth < 6:
                    visit(x, depth + 1)
    visit(UPDATE, 0)
    for x in sorted(DATA.iterdir()):
        if x.name in not_packs or x.is_symlink():
            continue
        if x.is_dir():
            visit(x, 1)
        elif x.suffix.lower() == ".zip":
            found.append(x)
    return sorted(set(found), key=lambda x: x.stat().st_mtime, reverse=True)


def uploading(p):
    """The file or folder still grows."""
    size = lambda: sum(f.stat().st_size for f in ([p] if p.is_file() else p.rglob("*")) if f.is_file())
    a = size()
    time.sleep(1.5)
    return size() != a


def open_dropped(p):
    """Pack for a zip or an unpacked folder."""
    if not p.exists():
        raise Stop(f"{p.name} is not there any more.")
    if uploading(p):
        raise Stop(f"{p.name} is still being uploaded, try again when it is done.")
    if p.is_file():
        if p.suffix.lower() != ".zip":
            raise Stop(f"{p.name}: only .zip works.")
        return Pack(p)
    out(f"Reading the folder {p.name}...")
    tmp = TMP / "folder.zip"
    zip_files(tmp, p, [f for f in p.rglob("*") if f.is_file() and not f.is_symlink() and not is_junk(str(f.relative_to(p)))
                       and not (p == UPDATE and f.suffix.lower() in (".zip", ".part") and f.parent == p)])
    return Pack(tmp, p)


def zip_files(dst, base, files):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if sum(f.stat().st_size for f in files) > shutil.disk_usage(dst.parent).free * 0.95:
        raise Stop("Not enough free space on /data.")
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_STORED, allowZip64=True, strict_timestamps=False) as z:
        for f in files:
            z.write(f, f.relative_to(base))


def find_loader(read, names):
    """(loader, minecraft version, loader version) from what the pack ships."""
    v = dict(re.findall(r'^\s*(\w+)\s*=\s*"?([^"\n\r]*)"?', read("variables.txt"), re.M))
    found = (v.get("MODLOADER"), v.get("MINECRAFT_VERSION"), v.get("MODLOADER_VERSION"))
    if not all(found):
        with contextlib.suppress(ValueError, AttributeError, KeyError, IndexError, TypeError):
            m = json.loads(read("manifest.json"))
            if "modloaderVersion" in m:
                found = (m["modloader"], m["minecraftVersion"], m["modloaderVersion"])
            else:
                l, lv = m["minecraft"]["modLoaders"][0]["id"].split("-", 1)
                found = (l, m["minecraft"]["version"], lv)
    if not all(found):
        for n in names:
            if m := re.search(r"net/minecraftforge/forge/([\d.]+)-([\w.]+)/|(?:^|/)forge-([\d.]+)-([\w.]+)-installer\.jar$", n):
                found = ("forge", m[1] or m[3], m[2] or m[4])
            elif m := re.search(r"neoforge[/-](\d+)\.(\d+)\.([\w.-]+?)(?:/|-installer\.jar)", n):
                found = ("neoforge", f"1.{m[1]}" + (f".{m[2]}" if m[2] != "0" else ""), f"{m[1]}.{m[2]}.{m[3]}")
    if not all(found):
        return None
    loader = re.sub(r"[^a-z]", "", found[0].lower())
    if loader not in ("forge", "neoforge") or not all(re.fullmatch(r"[\w.+-]+", x) for x in found[1:]):
        return None
    return loader, found[1], found[2]


def write_loader(read, names):
    """Tells the supervisor what to install and start."""
    l = find_loader(read, names)
    java = needed_java(l[1]) if l else None
    if not l or java < 16:
        with contextlib.suppress(OSError):
            (STATE / "loader.env").unlink()
        out("No Forge or NeoForge for Minecraft 1.17+ found in the pack. The server will be started with /data/start.sh.")
        return
    if (DATA / "start.sh").exists() and PACK.exists() and not (STATE / "loader.env").exists():
        out("From now on the server is started directly with the pack's mod loader. Your start.sh is no longer used.")
    write_text(STATE / "loader.env", "LOADER=%s\nMC=%s\nLOADER_VERSION=%s\n" % l)
    v = dict(re.findall(r'^\s*(\w+)\s*=\s*"(.*)"\s*$', read("variables.txt"), re.M))
    flags = [f for f in v.get("JAVA_ARGS", "").split() if f.startswith("-") and not f.startswith(("-Xmx", "-Xms"))]
    write_text(STATE / "jvm_args.txt", "\n".join(flags) + "\n")
    out(f"{l[0].capitalize()} {l[2]}, Minecraft {l[1]}, Java {java}")


# ---------------------------------------------------------------- CurseForge

class SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Sends the API key only to CurseForge hosts."""
    def redirect_request(self, req, *a):
        new = super().redirect_request(req, *a)
        host = urllib.parse.urlsplit(new.full_url).hostname or "" if new else ""
        if new and not host.endswith((".curseforge.com", ".forgecdn.net")):
            new.headers = {k: v for k, v in new.headers.items() if k.lower() != "x-api-key"}
        return new


def fetch(url):
    key = read_text(KEYFILE).strip().strip("\"'")
    if not key:
        raise Stop("No CurseForge API key yet. Upload the server zip to UPDATE over SFTP instead.")
    req = urllib.request.Request(url, headers={"x-api-key": key, "Accept": "*/*", "User-Agent": "mc-tool"})
    try:
        return urllib.request.build_opener(SafeRedirect).open(req, timeout=60)
    except urllib.error.HTTPError as e:
        why = {401: "the API key was refused", 403: "access denied: wrong key, or the author blocks third-party downloads",
               404: "not found"}.get(e.code, e.reason)
        raise Stop(f"CurseForge: {why} (HTTP {e.code}).") from None
    except OSError as e:
        raise Stop(f"CurseForge is not reachable: {e}") from None


def api(path):
    try:
        with fetch(API + path) as r:
            return json.load(r)["data"]
    except (ValueError, KeyError, OSError):
        raise Stop("CurseForge gave an answer I can't read, try again later.") from None


def latest():
    """Newest release that has a server pack: (client file, server file)."""
    files = {f["id"]: f for f in api(f"/mods/{PROJECT}").get("latestFiles") or []}
    files |= {f["id"]: f for f in api(f"/mods/{PROJECT}/files?pageSize=50")}
    c = [f for f in files.values() if f.get("releaseType") == 1 and f.get("serverPackFileId") and not f.get("isServerPack")]
    if not c:
        raise Stop("No release with a server pack found on CurseForge.")
    f = max(c, key=lambda f: f["fileDate"])
    return f, api(f"/mods/{PROJECT}/files/{f['serverPackFileId']}")


def download(f):
    if not f.get("downloadUrl"):
        raise Stop("The author does not allow downloads through the API. Upload the zip to UPDATE over SFTP instead.")
    UPDATE.mkdir(exist_ok=True)
    dst = UPDATE / Path(f["fileName"].replace("\\", "/")).name
    size = f.get("fileLength") or 0
    if size > shutil.disk_usage(DATA).free * 0.8:
        raise Stop("Not enough free space on /data for the download.")
    tmp, sha, done, shown = dst.with_name(dst.name + ".part"), hashlib.sha1(), 0, -1
    try:
        with fetch(urllib.parse.quote(f["downloadUrl"], safe=":/?&=%")) as r, open(tmp, "wb") as d:
            while b := r.read(1 << 20):
                d.write(b)
                sha.update(b)
                done += len(b)
                if size and (pct := done * 100 // size) // 10 != shown:
                    shown = pct // 10
                    out(f"  {pct:3}%  {done >> 20} of {size >> 20} MB")
        if size and done != size:
            raise Stop("The download stopped half way, try again.")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    want = next((h["value"] for h in f.get("hashes") or [] if h.get("algo") == 1), None)
    if want and want.lower() != sha.hexdigest():
        tmp.unlink()
        raise Stop("The download is damaged (checksum mismatch), try again.")
    os.replace(tmp, dst)
    return dst


# ---------------------------------------------------------------- config files
# A Doc knows where every value stands in the text, so one value can be changed
# without rewriting the file. Unknown formats are handled as whole files.

Val = collections.namedtuple("Val", "start end norm")


def norm(v):
    return (isinstance(v, bool), v if not isinstance(v, float) or v == v else "nan")


class Doc:
    def __init__(self, text):
        self.text, self.vals, self.member, self.box = text, {}, {}, {}

    def raw(self, k):
        return self.text[self.vals[k].start:self.vals[k].end]

    def add(self, k, start, end, value, line):
        if k in self.vals:
            raise ValueError("setting appears twice")
        self.vals[k], self.member[k] = Val(start, end, norm(value)), (line, end)


class JsonDoc(Doc):
    """JSON, JSON5 and JSON with comments."""
    def __init__(self, text):
        super().__init__(text)
        self.i = 0
        self.ws()
        if self.text[self.i:self.i + 1] != "{":
            raise ValueError("not an object")
        self.value(())
        self.ws()
        if self.i != len(text) or not self.vals:
            raise ValueError("trailing data or empty")

    def ws(self):
        t = self.text
        while self.i < len(t):
            if t[self.i] in " \t\r\n\ufeff":
                self.i += 1
            elif t.startswith("//", self.i):
                e = t.find("\n", self.i)
                self.i = len(t) if e < 0 else e
            elif t.startswith("/*", self.i):
                self.i = t.index("*/", self.i) + 2
            else:
                return

    def string(self):
        q, s = self.text[self.i], self.i
        self.i += 1
        while self.text[self.i] != q:
            self.i += 2 if self.text[self.i] == "\\" else 1
        self.i += 1
        body = self.text[s:self.i]
        with contextlib.suppress(ValueError):
            return json.loads(body)
        return body[1:-1]

    def word(self):
        m = re.compile(r"[^\s,:\]}/\"'\[{]+").match(self.text, self.i)
        if not m:
            raise ValueError("unexpected character")
        self.i = m.end()
        w = m[0]
        if w in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[w]
        for kind in (int, float):
            with contextlib.suppress(ValueError):
                return kind(w)
        return w

    def value(self, path):
        """path is None inside arrays: an array counts as one value."""
        t = self.text
        c = t[self.i:self.i + 1]
        if c in ("{", "["):
            self.i += 1
            items, last = ({} if c == "{" else []), None
            while True:
                self.ws()
                if t[self.i:self.i + 1] == {"{": "}", "[": "]"}[c]:
                    self.i += 1
                    break
                if c == "[":
                    items.append(self.value(None))
                else:
                    ks = self.i
                    k = self.string() if t[self.i] in "\"'" else str(self.word())
                    self.ws()
                    if t[self.i] != ":":
                        raise ValueError("expected ':'")
                    self.i += 1
                    self.ws()
                    sub = None if path is None else path + (k,)
                    vs = self.i
                    items[k] = v = self.value(sub)
                    if sub is not None:
                        if t[vs] == "{" and v:
                            self.member[sub] = (ks, self.i)
                        else:
                            self.add(sub, vs, self.i, v, ks)
                last = self.i
                self.ws()
                if t[self.i:self.i + 1] == ",":
                    self.i += 1
                elif t[self.i:self.i + 1] not in ("}", "]"):
                    raise ValueError("expected ','")
            if c == "{" and path is not None and last:
                self.box[path] = last
            return items
        return self.string() if c in ('"', "'") else self.word()

    def insert(self, new, k):
        """Edit that adds setting k from another Doc: (position, text)."""
        p = k[:-1]
        while p not in self.box:
            if not p:
                raise ValueError("no place for the setting")
            p = p[:-1]
        top = k[:len(p) + 1]
        s, e = new.member[top]
        at = self.box[p]
        line = self.text.rfind("\n", 0, at) + 1
        indent = re.match(r"[ \t]*", self.text[line:])[0]
        return top, at, ",\n" + indent + new.text[s:e]


class LineDoc(Doc):
    """TOML, and the key=value formats: .properties, .ini and Forge .cfg."""
    def __init__(self, text, toml):
        super().__init__(text)
        self.toml, self.head, aot = toml, {}, {}
        self.box[()] = 0
        pos, table, n = 0, (), len(text)
        while pos < n:
            eol = text.find("\n", pos)
            eol = n if eol < 0 else eol
            s = text[pos:eol].strip().lstrip("\ufeff")
            line, nxt = pos, eol + 1
            at = pos + len(text[pos:eol]) - len(text[pos:eol].lstrip())
            if not s or s[0] == "#" or (not toml and (s[0] == ";" or s.startswith("//"))):
                pass
            elif toml and s[0] == "[":
                many = s.startswith("[[")
                keys = self.keys(text[at + 1 + many:eol])[0]
                table = ()
                for x in keys[:-1]:
                    table += (x,)
                    if table in aot:
                        table += (f"#{aot[table]}",)
                table += (keys[-1],)
                if many:
                    aot[table] = aot.get(table, -1) + 1
                    table += (f"#{aot[table]}",)
                self.box[table], self.head[table] = min(nxt, n), text[line:eol]
            elif not toml and s[0] == "[" and s[-1] == "]":
                table = (s[1:-1],)
                self.box[table] = min(nxt, n)
            elif not toml and s[-1] == "{":
                table += (s[:-1].strip().strip('"'),)
                self.box[table] = min(nxt, n)
            elif not toml and s == "}":
                table = table[:-1]
            elif not toml and s[-1] == "<" and "=" not in s:
                e = re.compile(r"^\s*>", re.M).search(text, eol).end()
                vs = text.rindex("<", pos, eol)
                self.add(table + (s[:-1].strip(),), vs, e, text[vs:e].split(), line)
                nxt = text.find("\n", e) + 1 or n
            elif toml:
                keys, used = self.keys(text[at:eol])
                vs = at + used + 1
                while text[vs] in " \t":
                    vs += 1
                e = self.scan(vs)
                raw = text[vs:e]
                try:
                    v = tomllib.loads("x = " + raw)["x"]
                except tomllib.TOMLDecodeError:
                    v = " ".join(raw.split())
                self.add(table + tuple(keys), vs, e, v, line)
                nxt = text.find("\n", e) + 1 or n
            else:
                k, eq, v = text[at:eol].partition("=")
                if not eq:
                    raise ValueError("not key=value")
                vs = at + len(k) + 1
                vs += len(text[vs:eol]) - len(text[vs:eol].lstrip()) if v.strip() else 0
                self.add(table + (k.strip(),), vs, vs + len(v.strip()), v.strip(), line)
            pos = nxt
        if not self.vals:
            raise ValueError("no settings")

    @staticmethod
    def keys(s):
        """Dotted key at the start of s: (parts, length up to '=' or ']')."""
        parts, i = [], 0
        rx = re.compile(r"""\s*(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([\w-]+))\s*""")
        while m := rx.match(s, i):
            parts.append(m[1] if m[1] is not None else m[2] if m[2] is not None else m[3])
            i = m.end()
            if s[i:i + 1] != ".":
                break
            i += 1
        if not parts or s[i:i + 1] not in ("=", "]"):
            raise ValueError("bad key")
        return parts, i

    def scan(self, i):
        """End of the TOML value that starts at i."""
        t, depth, start = self.text, 0, i
        while i < len(t):
            c = t[i]
            if c in "\"'":
                if t.startswith(c * 3, i):
                    e = t.index(c * 3, i + 3) + 3
                    while t.startswith(c, e):
                        e += 1
                    i = e
                else:
                    i += 1
                    while t[i] != c:
                        i += 2 if c == '"' and t[i] == "\\" else 1
                    i += 1
                if not depth:
                    return i
                continue
            if c in "[{":
                depth += 1
            elif c in "]}":
                depth -= 1
                if not depth:
                    return i + 1
            elif c == "#" and depth:
                i = t.index("\n", i)
            elif c in "\n#" and not depth:
                break
            i += 1
        return start + len(t[start:i].rstrip())

    def insert(self, new, k):
        t = max((b for b in new.box if k[:len(b)] == b), key=len)
        s, e = new.member[k]
        if t in self.box:
            at = self.box[t]
            pre = "\n" if at and self.text[at - 1] != "\n" else ""
            return k, at, pre + new.text[s:e] + "\n"
        if not self.toml or any(x.startswith("#") for x in t):
            raise ValueError("no place for the setting")
        # Missing table: add it at the end, with all chosen settings under it.
        return k, ("table", t), new.text[s:e] + "\n"


def parse(name, text):
    ext = name.rsplit(".", 1)[-1].lower()
    try:
        if ext == "toml":
            return LineDoc(text, True)
        if ext in ("json", "json5", "jsonc"):
            return JsonDoc(text)
        if ext in ("cfg", "ini", "properties"):
            return LineDoc(text, False)
    except (ValueError, IndexError, AttributeError, RecursionError):
        pass
    return None


def set_values(name, live, new, keys):
    """Text of live with these settings taken from new. Raises ValueError if the
    result does not read back exactly as intended."""
    edits, tables, tops = [], {}, set()
    for k in keys:
        if k in live.vals:
            edits.append((live.vals[k].start, live.vals[k].end, new.raw(k)))
            continue
        top, at, text = live.insert(new, k)
        if top in tops:
            continue
        tops.add(top)
        if isinstance(at, tuple):
            tables.setdefault(at[1], []).append(text)
        else:
            edits.append((at, at, text))
    text = live.text
    for s, e, r in sorted(edits, key=lambda x: x[:2], reverse=True):
        text = text[:s] + r + text[e:]
    for t, lines in tables.items():
        text = text.rstrip("\n") + "\n\n" + new.head[t] + "\n" + "".join(lines)
    got = parse(name, text)
    if not got:
        raise ValueError("result is not readable")
    want = {k: v.norm for k, v in live.vals.items()} | {k: new.vals[k].norm for k in keys}
    have = {k: v.norm for k, v in got.vals.items()}
    extra = {k for k in have.keys() - want.keys() if not any(k[:len(t)] == t for t in tops)}
    if extra or any(have.get(k) != v for k, v in want.items()):
        raise ValueError("result differs from what was asked")
    return text


# ---------------------------------------------------------------- update plan

Change = collections.namedtuple("Change", "key old live new yours")   # key None: whole file


def level_name():
    m = re.search(r"^\s*level-name\s*=\s*(.+?)\s*$", read_text(DATA / "server.properties"), re.M)
    return m[1] if m else "world"


def kind(name):
    """pack: replaced by updates. config: left alone. keep: never touched."""
    top = name.split("/")[0]
    if name in KEEP_FILES or top in TOOL_DIRS or top in ("world", level_name(), "logs", "crash-reports"):
        return "keep"
    return "config" if top == "config" and not name.startswith(PACK_OWNED) else "pack"


def mod_id(data):
    """First mod id in a jar, or None for libraries and anything unreadable."""
    import io
    with contextlib.suppress(Exception):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for n in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml"):
                if n in z.namelist():
                    if m := re.search(r'^\s*modId\s*=\s*["\']([\w-]+)["\']', z.read(n).decode("utf-8", "replace"), re.M):
                        return m[1]
    return None


class Plan:
    def __init__(self, old, new):
        self.old, self.new = old, new
        self.put, self.delete, self.save, self.add = [], [], [], []
        self.changes, self.notes, self.docs, self.props = {}, [], {}, 0
        for n in new.files:
            k, live = kind(n), DATA / n
            if k == "pack":
                if new.same(n):
                    continue
                if n in old.files and not live.exists():
                    self.notes.append(f"left out, you deleted it: {n}")
                    continue
                if live.is_file() and not old.same(n):
                    self.save.append(n)
                self.put.append(n)
            elif k == "config" and n not in old.files and not live.exists():
                self.add.append(n)
        for n in old.files.keys() - new.files.keys():
            if kind(n) == "pack" and (DATA / n).is_file():
                if not old.same(n):
                    self.save.append(n)
                self.delete.append(n)
        self.mods()
        for n in old.files.keys() & new.files.keys():
            if old.files[n].CRC == new.files[n].CRC and old.files[n].file_size == new.files[n].file_size:
                continue
            if kind(n) == "config":
                self.compare(n, n)
            elif n.startswith("defaultconfigs/"):
                # Seeds new worlds only. This world has its own copy.
                self.compare(n, f"{level_name()}/serverconfig/{n.split('/', 1)[1]}")
            elif n == "server.properties":
                a, b = parse(n, old.text(n)), parse(n, new.text(n))
                self.props = sum(a.vals.get(k) is None or a.vals[k].norm != v.norm for k, v in b.vals.items()) if a and b else 0

    def mods(self):
        added = {n: mod_id(self.new.read(n)) or n for n in self.new.jars() if n not in self.old.files}
        gone = {n: mod_id(self.old.read(n)) or n for n in self.old.jars() if n not in self.new.files}
        by_id = {i: n for n, i in added.items()}
        # A mod you deleted stays out, also when the new version has another file name.
        for n, i in gone.items():
            if not (DATA / n).exists() and i in by_id and by_id[i] in self.put:
                self.put.remove(by_id[i])
                self.notes.append(f"left out, you deleted or replaced this mod: {by_id[i]}")
        # A mod you added that the pack now ships too would load twice.
        for p in sorted((DATA / "mods").glob("*.jar")):
            n = f"mods/{p.name}"
            if n in self.old.files or n in self.new.files:
                continue
            i = mod_id(p.read_bytes())
            if i in by_id and by_id[i] in self.put:
                self.save.append(n)
                self.delete.append(n)
                self.notes.append(f"your {p.name} is replaced, the pack now has {by_id[i]}")
        a, g = set(added.values()), set(gone.values())
        self.updated = len(a & g) + sum(is_mod(n) for n in self.put if n in self.old.files)
        self.new_mods, self.gone_mods = sorted(a - g), sorted(g - a)

    def compare(self, src, dst):
        """Lists settings the pack changed in src that differ in the live file dst."""
        if not (DATA / dst).is_file():
            return
        o, n = parse(src, self.old.text(src)), parse(src, self.new.text(src))
        live = parse(dst, read_text(DATA / dst))
        if not (o and n and live):
            if not self.new.files[src].CRC == crc(DATA / dst):
                mine = crc(DATA / dst) != self.old.files[src].CRC
                self.changes[dst] = [Change(None, None, None, None, mine)]
                self.docs[dst] = (src, None, None)
            return
        c = []
        for k, v in n.vals.items():
            was, now = o.vals.get(k), live.vals.get(k)
            if (was and was.norm == v.norm) or (now and now.norm == v.norm) or k[-1].endswith("_comment"):
                continue
            c.append(Change(k, o.raw(k) if was else None, live.raw(k) if now else None, n.raw(k),
                            bool(now) and (not was or was.norm != now.norm)))
        if c:
            self.changes[dst] = c
            self.docs[dst] = (src, live, n)


def short(s, n=28):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n - 3] + "..."


def show_change(c, pad="    "):
    if c.key is None:
        out(f"{pad}(whole file)" + ("   you changed this" if c.yours else ""))
    else:
        yours = short(c.live) if c.live is not None else "(not set)"
        was = f"   you changed this, was {short(c.old)}" if c.yours and c.old is not None else ""
        out(f"{pad}{'.'.join(c.key)}: {yours} -> {short(c.new)}{was}")


def choose(plan):
    """Which config changes to take: {file: [keys] or None for the whole file}."""
    take = {}
    if not plan.changes:
        return take
    total = sum(len(c) for c in plan.changes.values())
    out(f"\nThe pack changed {total} config value(s) in {len(plan.changes)} file(s) you already have (yours -> pack):")
    for f, cs in sorted(plan.changes.items()):
        out(f"  {f}")
        for c in cs[:6]:
            show_change(c)
        if len(cs) > 6:
            out(f"    ... and {len(cs) - 6} more")
    out("\n  k  keep all of mine")
    out("  t  take the pack's, except where you changed the value")
    out("  p  pick")
    a = ask("[k]/t/p > ", ("k", "t", "p"), "k")
    for f, cs in sorted(plan.changes.items()):
        if a == "k":
            break
        sel = [c for c in cs if not c.yours]
        if a == "p":
            out(f"\n{f}  ({len(cs)} change(s))")
            b = ask("  [k]eep mine, [t]ake pack's except yours, [o]ne by one > ", ("k", "t", "o"), "k")
            if b == "k":
                continue
            if b == "o":
                sel = []
                for c in cs:
                    show_change(c)
                    if ask("      take the pack's? y/[n] > ", ("y", "n"), "n") == "y":
                        sel.append(c)
        if sel:
            take[f] = None if sel[0].key is None else [c.key for c in sel]
    return take


def not_writable(names):
    """Folders this tool can't change, for example after a copy as root."""
    bad = set()
    for n in names:
        d = (DATA / n).parent
        while not d.is_dir():
            d = d.parent
        if not os.access(d, os.W_OK | os.X_OK):
            bad.add(str(d))
    return sorted(bad)


def apply(plan, take, keepdir):
    def keep(n):
        dst = keepdir / n
        dst.parent.mkdir(parents=True, exist_ok=True)
        if (DATA / n).is_dir():
            os.rename(DATA / n, dst)
        else:
            shutil.copy2(DATA / n, dst)

    for n in plan.save:
        keep(n)
    for n in plan.delete:
        (DATA / n).unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            for d in (DATA / n).parents:
                if d == DATA:
                    break
                d.rmdir()
    for n in plan.put + plan.add:
        # A folder where the pack has a file, or a file where it has a folder.
        if (DATA / n).is_dir():
            keep(n)
        for d in reversed(Path(n).parents):
            if (DATA / d).exists() and not (DATA / d).is_dir():
                keep(d)
                (DATA / d).unlink()
        plan.new.extract(n)
    for f, keys in take.items():
        if f not in plan.changes:
            continue
        src, live, new = plan.docs[f]
        keep(f)
        if keys is None or not live:
            if keys is None:
                tmp = DATA / (f + ".mctmp")
                tmp.write_bytes(plan.new.read(src))
                os.replace(tmp, DATA / f)
            continue
        keys = [k for k in keys if k in new.vals]
        try:
            write_text(DATA / f, set_values(f, live, new, keys))
        except (ValueError, KeyError, IndexError) as e:
            out(f"  {f}: left as it was, could not change it safely ({e}). Change by hand:")
            for k in keys:
                out(f"    {'.'.join(k)} = {short(new.raw(k))}")


# ---------------------------------------------------------------- backup, restore

STORED = (".mca", ".mcc", ".jar", ".zip", ".gz", ".png", ".ogg", ".dat")


def backup(kind_):
    """full: everything. auto: without mods, libraries and the pack zip."""
    with lock(), no_interrupt():
        return _backup(kind_)


def _backup(kind_):
    skip = {".sftp", "UPDATE", "logs", "crash-reports", "lost+found"}
    if kind_ == "auto":
        skip |= {".mc", "mods", "libraries", "versions"}
        if not (DATA / level_name()).exists():
            raise Stop("No world to back up yet.")
    BACKUPS.mkdir(exist_ok=True)
    for p in BACKUPS.glob("*.zip.part"):
        p.unlink()   # left by a backup that was cut off
    dst = BACKUPS / f"{kind_}_{state().get('version', 'unknown')}_{stamp()}.zip"
    tmp = dst.with_name(dst.name + ".part")
    live = running()
    if live and not booted():
        raise Stop("The server is still loading, try again when it is up.")
    t0, ok = time.time(), False
    if live:
        console("say BACKUP started")
        at = LOG.stat().st_size
        (RUN / "save-off").touch()   # init turns saving on again if this gets killed
        console("save-off")
        console("save-all flush")
    try:
        if live and not wait_log(r"Saved the (game|world)", at, 180):
            raise Stop("The server did not confirm the save within 3 minutes.")
        count = 0
        with zipfile.ZipFile(tmp, "w", allowZip64=True, strict_timestamps=False) as z:
            for base, dirs, files in os.walk(DATA):
                rel = Path(base).relative_to(DATA)
                if rel == Path("."):
                    dirs[:] = [d for d in dirs if d not in skip]
                    files = [f for f in files if not f.lower().endswith(".zip")]
                if rel == Path(".mc"):
                    dirs[:] = []
                    files = [f for f in files if f not in ("busy.json", "installer.jar")]
                for d in dirs:
                    if (Path(base) / d).is_symlink():
                        out(f"Not in the backup, it is a link: {rel / d}")
                for f in files:
                    if f == "session.lock" or f.endswith((".mctmp", ".part")):
                        continue
                    p, arc = Path(base) / f, str(rel / f)
                    try:
                        with open(p, "rb") as a:
                            zi = zipfile.ZipInfo.from_file(p, arc, strict_timestamps=False)
                            zi.compress_type = zipfile.ZIP_STORED if f.endswith(STORED) else zipfile.ZIP_DEFLATED
                            with z.open(zi, "w", force_zip64=zi.file_size > 1 << 30) as b:
                                shutil.copyfileobj(a, b, 1 << 20)
                        count += 1
                    except FileNotFoundError:
                        continue   # removed by the server meanwhile
            z.writestr("backup.json", json.dumps({"kind": kind_, **state()}))
        with zipfile.ZipFile(tmp) as z:
            if len(z.infolist()) < count:
                raise Stop("The backup zip is incomplete.")
        os.replace(tmp, dst)
        ok = True
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        if live and running():
            with contextlib.suppress(Stop):
                console("save-on")
                console(f"say BACKUP {'completed' if ok else 'FAILED'}")
        (RUN / "save-off").unlink(missing_ok=True)
    out(f"Backup {dst.name}  {dst.stat().st_size >> 20} MB, {int(time.time() - t0)} s")
    for p in backups(kind_)[KEEP:]:
        p.unlink()
        out(f"Removed old backup {p.name}")
    return dst


def backups(kind_="*"):
    """Backups made by this tool, newest first. Other files in the folder are left alone."""
    ours = re.compile(r"(full|auto)_.+_\d{4}-\d\d-\d\d_\d{6}\.zip")
    return sorted((p for p in BACKUPS.glob(f"{kind_}_*.zip") if ours.fullmatch(p.name)),
                  key=lambda p: (p.stat().st_mtime, p.name), reverse=True)


def check_backup(path):
    """Raises Stop when a backup can't be used. Returns what it says about itself."""
    try:
        with zipfile.ZipFile(path) as z:
            names = [i.filename for i in z.infolist()]
            if any(n.startswith("/") or ".." in n.split("/") for n in names):
                raise Stop("Unsafe path in the backup.")
            if bad := z.testzip():
                raise Stop(f"The backup is damaged: {bad}")
            return json.loads(z.read("backup.json"))
    except (OSError, zipfile.BadZipFile, KeyError, ValueError):
        raise Stop(f"{path.name} is damaged or gone.") from None


def put_back(path, aside=True):
    """Replaces what the backup covers. aside: keep the current files in .mc/before-restore.
    Safe to run again when it was interrupted."""
    info = check_backup(path)
    write_text(BUSY, json.dumps({"backup": path.name}))
    write_text(STATE / "desired", "stopped\n")
    with zipfile.ZipFile(path) as z:
        names = [i for i in z.infolist() if i.filename != "backup.json" and not i.is_dir()]
        tops = {i.filename.split("/")[0] for i in names} - {".mc"}
        if info["kind"] == "full":
            tops |= {p.name for p in DATA.iterdir() if p.suffix.lower() != ".zip"} - TOOL_DIRS - {"logs", "crash-reports"}
        tops |= {i.filename for i in names if i.filename.startswith(".mc/")}
        if info["kind"] == "full":
            tops |= {f".mc/{x}" for x in ("loader.env", "loader.ok", "jvm_args.txt", "state.json", "pack.zip")}
        old = STATE / "before-restore"
        if aside and sum(i.file_size for i in names) > shutil.disk_usage(DATA).free * 0.95:
            out("Not enough space to keep a copy of the current files, they are replaced.")
            aside = False
        shutil.rmtree(old, ignore_errors=True)
        for t in tops:
            p = DATA / t
            if aside and p.exists():
                (old / t).parent.mkdir(parents=True, exist_ok=True)
                os.rename(p, old / t)
            elif p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink(missing_ok=True)
        for i in names:
            z.extract(i, DATA)
            if i.filename.endswith(".sh"):
                (DATA / i.filename).chmod(0o755)
    write_text(STATE / "desired", "stopped\n")
    BUSY.unlink()


def restore():
    files = backups()
    if not files:
        raise Stop("No backups yet.")
    out("full = whole server, auto = world and settings without mods\n")
    for n, p in enumerate(files, 1):
        out(f"  {n:2}) {p.name}  {p.stat().st_size >> 20} MB")
    out()
    n = number(len(files))
    if n is None:
        return
    p = files[n]
    out("Checking the backup...")
    info = check_backup(p)
    now = state().get("version")
    if info["kind"] == "auto" and info.get("version") != now:
        out(f"This backup is from pack version {info.get('version')}, installed now is {now}.")
        out("The world may lose blocks from mods that differ. A full backup is safer.")
    if ask("Everything since this backup is replaced. Restore? y/[n] > ", ("y", "n"), "n") == "n":
        return
    with lock(), no_interrupt():
        stop(quiet=True)
        put_back(p)
        out("Restored. The files from before are in .mc/before-restore until the next restore.")
        start(wait=False)
    wait_boot()


def repair():
    """An update or restore was cut off, for example by a pod restart."""
    try:
        what = json.loads(read_text(BUSY))
        if "install" in what:
            with lock(), no_interrupt():
                stop(quiet=True)
                undo_install(what["install"])
            out("The first install was interrupted. The half unpacked files are moved to .mc/before-restore.")
            out("Choose 4 to install again.")
            return
        p = BACKUPS / what["backup"]
        check_backup(p)
    except (Stop, ValueError, KeyError, TypeError):
        out("An update or restore was interrupted, and its backup is not usable any more.")
        out("The files in /data can be a mix of two versions.")
        if ask("Go on with the files as they are? y/[n] > ", ("y", "n"), "n") == "y":
            BUSY.unlink(missing_ok=True)
        return
    out("An update or restore was interrupted. The files in /data can be a mix of two versions.")
    out(f"The backup from just before is {p.name}.")
    if ask("Put it back? [y]/n > ", ("y", "n"), "y") == "n":
        return
    with lock(), no_interrupt():
        stop(quiet=True)
        put_back(p, aside=False)
        out("Done, the server is as it was before.")
    if ask("Start the server? [y]/n > ", ("y", "n"), "y") == "y":
        start()


# ---------------------------------------------------------------- install, update

def describe(p):
    """One line about something in UPDATE."""
    where = "" if p.is_relative_to(UPDATE) else "   (in /data, not in UPDATE)"
    if p.is_dir():
        name = "the files in UPDATE" if p == UPDATE else f"{p.name}/"
        return f"{name}   unpacked folder, {len(list((p / 'mods').glob('*.jar')))} mods{where}"
    if p.suffix.lower() != ".zip":
        return f"{p.name}   can't be used: only .zip works"
    try:
        k = Pack(p, inner=False)
        ld = find_loader(k.text, k.files)
        return f"{p.name}   {len(k.jars())} mods{f', {ld[0]} {ld[2]}, Minecraft {ld[1]}' if ld else ''}{where}"
    except Nested:
        return f"{p.name}   has another zip inside{where}"
    except Stop as e:
        return f"{p.name}   can't be used: {e}"
    except BAD_ZIP:
        return f"{p.name}   can't be used: it is changing or damaged"


def pick():
    """(Pack, CurseForge file id or None) to install, or None."""
    here = dropped()
    options = [(describe(p), p, None) for p in here]
    if PROJECT and not PROJECT.isdecimal():
        out(f"CURSEFORGE_PROJECT must be the project ID, a number. It is '{PROJECT}'.")
    elif PROJECT and read_text(KEYFILE).strip():
        try:
            f, x = latest()
            if x["id"] == state().get("file_id"):
                out(f"CurseForge: {state().get('version')} is the newest release.")
            elif not any(p.name == x["fileName"] for p in here):
                options.insert(0, (f"{x['fileName']}   download from CurseForge, {f['fileDate'][:10]}", x, f))
        except Stop as e:
            out(e)
    if not options:
        out("Nothing to install. Upload a server pack zip to the UPDATE folder over SFTP, then choose 4 again.")
        return None
    for n, o in enumerate(options, 1):
        out(f"  {n}) {o[0]}")
    n = number(len(options))
    if n is None:
        return None
    _, src, client = options[n]
    if client is None:
        new = open_dropped(src)
        if not re.search(r"\d\.\d", new.label):
            new.label = line("There is no version in the name. Which version is it? Enter to skip > ") or new.label
        return new, None
    if ask("Show the changelog first? y/[n] > ", ("y", "n"), "n") == "y":
        t = re.sub(r"<(br|/p|/li|/h\d|/div)[^>]*>", "\n", str(api(f"/mods/{PROJECT}/files/{client['id']}/changelog")))
        lines = [x.strip() for x in html.unescape(re.sub(r"<[^>]+>", "", t)).splitlines() if x.strip()]
        out("\n".join("  " + x for x in lines[:80]) + "\n")
    return Pack(download(src)), src["id"]


def finish(new, file_id):
    """Records the installed pack. The zip is the reference for the next update."""
    new.zip.close()
    os.replace(new.path, PACK)
    write_text(STATE / "state.json", json.dumps(
        {"version": version_of(new.label), "file": new.label, "file_id": file_id, "installed": stamp()}, indent=2))
    # Remove what was dropped: it is in pack.zip now.
    d = new.dropped
    with contextlib.suppress(OSError):
        if d == UPDATE:
            for n in {n.split("/")[0] for n in new.files}:
                shutil.rmtree(d / n, ignore_errors=True) if (d / n).is_dir() else (d / n).unlink(missing_ok=True)
        elif d.is_dir():
            shutil.rmtree(d)
        elif d != PACK:
            d.unlink(missing_ok=True)
        if d.parent != UPDATE and d.is_relative_to(UPDATE) and d != UPDATE:
            d.parent.rmdir()   # only when empty


def adopt():
    """Server files are in /data already, but not installed by this tool."""
    out("There are server files in /data already. To update them later I need to know which pack files they came from.\n")
    here = dropped()
    out("  z) compare with the server pack zip of the version they are now" + ("" if here else " (put it in UPDATE first)"))
    out("  f) use the files as they are. Only for a fresh, unchanged pack: mods you added")
    out("     yourself then count as pack mods, and an update removes them")
    a = ask("z/f, or Enter to cancel > ", ("z", "f", "c"), "c")
    if a == "c":
        return False
    if a == "z":
        got = pick()
        if not got:
            return False
        new, file_id = got
        new.check()
        jars = new.jars()
        same = sum((DATA / n).exists() for n in jars)
        out(f"{same} of {len(jars)} mods in the zip match what is installed.")
        if same < len(jars) * 0.8:
            out("That is few. This is probably another version, updates would then mix up your changes.")
        if ask("Use this zip as the installed version? y/[n] > ", ("y", "n"), "n") == "n":
            return False
    else:
        out("Collecting the files...")
        files = [f for f in DATA.rglob("*") if f.is_file() and not f.is_symlink()
                 and f.relative_to(DATA).parts[0] not in TOOL_DIRS | {"libraries"}
                 and (f.relative_to(DATA).parts[0] in ("mods", "config", "kubejs", "defaultconfigs") or f.parent == DATA)
                 and f.suffix.lower() != ".zip"]
        tmp = TMP / "files.zip"
        zip_files(tmp, DATA, files)
        new, file_id = Pack(tmp), None
        new.label = line("Which version is it? For example 0.0.53.3 > ") or "unknown"
    with lock(), no_interrupt():
        script = read_text(DATA / "start.sh")
        if not script or "bash" in script.splitlines()[0]:
            write_loader(new.text, new.files)
        finish(new, file_id)
    out(f"Done, {state()['version']} is the installed version. Nothing in the server files was changed.")
    return True


def undo_install(label):
    """Clears a half unpacked server, so it can be installed again."""
    if PACK.exists():
        UPDATE.mkdir(exist_ok=True)
        os.replace(PACK, UPDATE / (label if label.lower().endswith(".zip") else label + ".zip"))
    old = STATE / "before-restore"
    shutil.rmtree(old, ignore_errors=True)
    old.mkdir(parents=True)
    for p in DATA.iterdir():
        if p.name not in TOOL_DIRS and p.suffix.lower() != ".zip" and p not in dropped():
            os.rename(p, old / p.name)
    for n in ("state.json", "loader.env", "loader.ok", "jvm_args.txt"):
        (STATE / n).unlink(missing_ok=True)
    BUSY.unlink(missing_ok=True)


def install():
    if PACK.exists():
        raise Stop("Already installed, use update.")
    if has_mods():
        if adopt() and not running() and ask("Start the server? [y]/n > ", ("y", "n"), "y") == "y":
            start()
        return
    got = pick()
    if not got:
        return
    new, file_id = got
    new.check()
    if bad := not_writable(["x"]):
        raise Stop(f"No write access to {', '.join(bad)}.")
    size = sum(i.file_size for i in new.files.values())
    if size > shutil.disk_usage(DATA).free * 0.9:
        raise Stop("Not enough free space on /data.")
    with lock(), no_interrupt():
        if PACK.exists() or has_mods():
            raise Stop("Someone else installed a server meanwhile.")
        out(f"Unpacking {len(new.files)} files, {size >> 20} MB...")
        write_text(BUSY, json.dumps({"install": new.label}))
        try:
            for n in new.files:
                if n != "eula.txt":
                    new.extract(n)
            write_loader(new.text, new.files)
            finish(new, file_id)
            BUSY.unlink()
        except BaseException as e:
            undo_install(new.label)
            raise Stop(f"The install failed: {type(e).__name__}: {e}\nThe folder is empty again, the zip is still in UPDATE.") from None
    out(f"\n{NAME} {state()['version']} is installed. Change server.properties now if you want, over SFTP.")
    if ask("Start the server? [y]/n > ", ("y", "n"), "y") == "y":
        start()


def warn(old, new):
    """Things that are allowed but probably a mistake. False when the user backs out."""
    a, b = state().get("version", "unknown"), version_of(new.label)
    notes = []
    stem = lambda n: re.sub(r"[-_ +.]*(v|mc|forge|neoforge)?\d.*$", "", n[5:-4].lower())
    x, y = {stem(n) for n in old.jars()}, {stem(n) for n in new.jars()}
    if len(x) >= 4 and len(x & y) < 0.3 * min(len(x), len(y)):
        notes.append(f"This looks like a different modpack: only {len(x & y)} of {len(x)} installed mods are in it.")
    if {n: i.CRC for n, i in old.files.items()} == {n: i.CRC for n, i in new.files.items()}:
        notes.append("This is exactly the version that is installed.")
    elif version_key(a) and version_key(b) and version_key(b) < version_key(a):
        notes.append(f"This is older than what is installed ({a}). Worlds usually can't go back a version.")
    was, now = find_loader(old.text, old.files), find_loader(new.text, new.files)
    if was and now and was[:2] != now[:2]:
        notes.append(f"It goes from {was[0]} for Minecraft {was[1]} to {now[0]} for Minecraft {now[1]}. The world can't go back after that.")
    for n in notes:
        out("  ! " + n)
    return not notes or ask("Continue anyway? y/[n] > ", ("y", "n"), "n") == "y"


def update():
    if not PACK.exists():
        return install()
    out(f"Installed: {state().get('version')}")
    got = pick()
    if not got:
        return
    new, file_id = got
    version = version_of(new.label)
    out("Checking the zip and comparing...")
    new.check()
    try:
        old = Pack(PACK)
    except Stop:
        raise Stop("The reference zip /data/.mc/pack.zip is damaged. Delete it and choose 4 to set it again.") from None
    if not warn(old, new):
        return
    plan = Plan(old, new)
    show_plan(plan, version)
    take = choose(plan)
    out("\nThe server stops, a full backup is made, then the update is installed.")
    if ask("Update now? y/[n] > ", ("y", "n"), "n") == "n":
        return
    if bad := not_writable(plan.put + plan.add + plan.delete + list(take)):
        raise Stop("No write access to:\n  " + "\n  ".join(bad[:5]) +
                   "\nThe files must belong to user 1000. Were they copied in as root?")
    size = lambda z, names: sum(z.files[n].file_size for n in names if n in z.files)
    if size(new, plan.put + plan.add) > shutil.disk_usage(DATA).free * 0.95 + size(old, plan.delete):
        raise Stop("Not enough free space on /data for this update.")
    before = PACK.stat().st_mtime_ns
    with lock(), no_interrupt():
        if not PACK.exists() or PACK.stat().st_mtime_ns != before or new.changed():
            raise Stop("The zip or the server changed meanwhile, start again.")
        was = running()
        if was and booted():
            console("say Server stops in 15 seconds for an update")
            time.sleep(float(os.environ.get("MC_WARN", 15)))
        try:
            stop(quiet=True)
            saved = backup("full")
        except BaseException:
            if was and not running():
                start(wait=False)
            raise
        try:
            write_text(BUSY, json.dumps({"backup": saved.name}))
            # Compare again: the server or you may have changed files since the question.
            apply(Plan(old, new), take, keepdir := STATE / "replaced" / f"{version}_{stamp()}")
            old.zip.close()
            write_loader(new.text, new.files)
            finish(new, file_id)
            BUSY.unlink()
        except BaseException as e:
            out(f"The update failed: {type(e).__name__}: {e}\nPutting the backup back...")
            put_back(saved, aside=False)
            if was:
                start(wait=False)
            raise Stop("Nothing was updated, the server is as it was before.") from None
        if keepdir.exists():
            out(f"Your replaced files: .mc/replaced/{keepdir.name}")
        start(wait=False)
    if wait_boot():
        out(f"Updated to {version}. Players need the same pack version.")
    elif ask("Go back to the version before the update? [y]/n > ", ("y", "n"), "y") == "y":
        with lock(), no_interrupt():
            stop(quiet=True)
            put_back(saved)
            start(wait=False)
        wait_boot()


def show_plan(plan, version):
    out(f"\n{state().get('version')} -> {version}")
    out(f"  mods: {len(plan.new_mods)} new, {len(plan.gone_mods)} removed, {plan.updated} updated")
    if plan.new_mods:
        out("    new:     " + ", ".join(plan.new_mods))
    if plan.gone_mods:
        out("    removed: " + ", ".join(plan.gone_mods))
        out("    Blocks and items from removed mods disappear from the world.")
    jars = sum(n.startswith("mods/") for n in plan.put + plan.delete)
    out(f"  scripts, quests and other pack files: {len(plan.put) + len(plan.delete) - jars}")
    out(f"  new config files: {len(plan.add)}")
    if plan.props:
        out(f"  the pack changed {plan.props} line(s) in server.properties, yours is not touched")
    for n in plan.notes:
        out(f"  {n}")
    mine = [n for n in plan.save if not n.startswith("mods/")]
    if mine:
        out(f"  {len(mine)} pack file(s) you edited are replaced, your copies are kept:")
        for n in mine[:10]:
            out(f"    {n}")


# ---------------------------------------------------------------- terminal

def follow(done):
    """Prints the server log until done is set, across log rotation."""
    pos, ino = None, None
    while not done.is_set():
        with contextlib.suppress(OSError), open(LOG, "rb") as f:
            st = os.fstat(f.fileno())
            if pos is None:
                out("\n".join(read_text(LOG).splitlines()[-30:]))
                pos = st.st_size
            elif st.st_ino != ino or st.st_size < pos:
                pos = 0
            ino = st.st_ino
            f.seek(pos)
            if b := f.read():
                pos += len(b)
                with contextlib.suppress(OSError):
                    sys.stdout.write(b.decode("utf-8", "replace"))
                    sys.stdout.flush()
        done.wait(0.3)


def log_view(typing):
    out("--- Ctrl-C leaves, the server keeps running." + (" Type server commands, for example: list" if typing else ""))
    done = threading.Event()
    t = threading.Thread(target=follow, args=(done,), daemon=True)
    t.start()
    try:
        while True:
            if not typing:
                time.sleep(1)
                continue
            cmd = input().strip()
            if cmd == "exit":
                break
            if cmd.lstrip("/") == "stop":
                out("--- 'stop' here restarts the server. Use start/stop in the menu to keep it stopped.")
            if cmd:
                try:
                    console(cmd)
                except Stop as e:
                    out(e)
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        done.set()
        t.join(2)
        out()


def power():
    if running():
        a = ask("s) stop   r) restart   Enter) cancel > ", ("s", "r", "c"), "c")
        if a == "c":
            return
        stop()
        if a == "r":
            start()
    else:
        start()


def menu():
    actions = {"1": lambda: log_view(True), "2": lambda: log_view(False), "3": power, "4": update,
               "5": lambda: backup("full"), "6": restore}
    while True:
        s = shown()
        installed = PACK.exists() or has_mods()
        broken = BUSY.exists() and not locked()
        out("\033[H\033[2J" + f"{NAME}  [{s if installed else 'no server files yet'}]  {state().get('version', '')}\n")
        if broken:
            out("  ! An update or restore was interrupted. Choose r to repair it.\n")
        elif not installed:
            here = dropped()
            out(f"  In UPDATE: {here[0].name}. Choose 4 to install it.\n" if here else
                "  Upload the server pack zip to the UPDATE folder over SFTP, then choose 4.\n")
        elif not PACK.exists():
            out("  The files in /data are not set up yet, choose 4.\n")
        elif here := dropped():
            out(f"  In UPDATE: {here[0].name}. Choose 4 to use it.\n")
        out("  1) console          live log + server commands\n  2) log\n"
            f"  3) {'stop / restart' if running() else 'start'}\n"
            f"  4) {'update' if PACK.exists() else 'install server files'}\n"
            "  5) backup now\n  6) restore a backup\n  7) shell            'mc' brings this menu back\n  q) quit\n")
        try:
            c = line("> ").lower()
        except (EOFError, KeyboardInterrupt, OSError):
            return 1
        if c == "q":
            return 1
        if c == "7":
            return 0
        action = repair if c == "r" and broken else actions.get(c)
        if not action:
            continue
        run(action)
        if c not in ("1", "2"):
            with contextlib.suppress(EOFError, KeyboardInterrupt, OSError):
                line("\nEnter to go back ")


def locked():
    if _held:
        return False
    with open(RUN / "lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError:
            return True


def run(action):
    """Runs one action. Nothing it does may end the menu."""
    try:
        action()
        return 0
    except Stop as e:
        out(e)
    except (KeyboardInterrupt, EOFError):
        out("\nCancelled.")
    except (zipfile.BadZipFile, zlib.error):
        out("A zip changed or is damaged, it can't be read. Try again when the upload is done.")
    except Exception as e:
        out(f"Error: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    return 1


def init():
    """Runs when the manager container starts."""
    if (RUN / "save-off").exists():   # a backup was killed
        if running():
            console("save-on")
        (RUN / "save-off").unlink()
    if not locked():
        shutil.rmtree(STATE / "tmp", ignore_errors=True)
        for p in [*UPDATE.glob("*.part"), *BACKUPS.glob("*.zip.part"), *STATE.glob("*.mctmp"), *DATA.glob("*.mctmp")]:
            p.unlink()


def main(argv):
    for f in (sys.stdin, sys.stdout):
        f.reconfigure(errors="replace")   # odd characters in names or input
    signal.signal(signal.SIGTSTP, signal.SIG_IGN)   # Ctrl-Z would freeze it with the lock held
    STATE.mkdir(parents=True, exist_ok=True)
    if UPDATE.is_file():   # uploaded as "UPDATE" while the folder was missing
        os.rename(UPDATE, STATE / "upload.zip")
        UPDATE.mkdir()
        os.rename(STATE / "upload.zip", UPDATE / "upload.zip")
    UPDATE.mkdir(exist_ok=True)
    cmd = argv[0] if argv else "menu"
    todo = {"install": install, "update": update, "restore": restore, "start": start, "stop": stop,
            "restart": lambda: (stop(), start()), "console": lambda: log_view(True), "log": lambda: log_view(False),
            "status": lambda: out(shown(), state().get("version", "")), "repair": repair,
            "backup": lambda: backup("auto" if "--auto" in argv else "full"), "init": init}
    if cmd == "menu":
        return menu()
    if cmd not in todo:
        out(__doc__)
        return 2
    return run(todo[cmd])


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(1)
