#!/bin/sh
# Main process of the server container. Keeps the container alive while the
# Minecraft server is stopped, so files can be uploaded and updated.
#   /data/.mc/desired   running or stopped, written by mc
#   /run/mc/status      what is happening now, only written here
#   /run/mc/console.in  FIFO, lines written here go to the server console
DATA=${MC_DATA:-/data}
RUN=${MC_RUN:-/run/mc}
STATE=$DATA/.mc
mkdir -p "$STATE"
cd "$DATA" || exit 1

status() { echo "$1" > "$RUN/status.sup" && mv "$RUN/status.sup" "$RUN/status"; echo "[supervisor] $1"; }
desired() { cat "$STATE/desired" 2>/dev/null; }

# Installs Forge or NeoForge when the version in loader.env is not there yet.
prepare() {
  ARGS=
  [ -f "$STATE/loader.env" ] || return 0
  . "$STATE/loader.env"
  case "$LOADER" in
    forge)
      LIB=net/minecraftforge/forge/$MC-$LOADER_VERSION
      URL=https://maven.minecraftforge.net/$LIB/forge-$MC-$LOADER_VERSION-installer.jar ;;
    neoforge)
      if [ "$MC" = 1.20.1 ]; then
        LIB=net/neoforged/forge/$MC-$LOADER_VERSION
        URL=https://maven.neoforged.net/releases/$LIB/forge-$MC-$LOADER_VERSION-installer.jar
      else
        LIB=net/neoforged/neoforge/$LOADER_VERSION
        URL=https://maven.neoforged.net/releases/$LIB/neoforge-$LOADER_VERSION-installer.jar
      fi ;;
    *) echo "[supervisor] unknown loader $LOADER"; return 1 ;;
  esac
  ARGS=libraries/$LIB/unix_args.txt
  [ -f "$ARGS" ] && [ "$(cat "$STATE/loader.ok" 2>/dev/null)" = "$LIB" ] && return 0
  status installing
  {
    echo "Downloading $URL"
    wget -O "$STATE/installer.jar" "$URL" &&
      java -jar "$STATE/installer.jar" --installServer "$DATA"
  } > "$STATE/install.log" 2>&1 || return 1
  [ -f "$ARGS" ] || return 1
  rm -f "$STATE/installer.jar"
  echo "$LIB" > "$STATE/loader.ok"
}

stopping=0
pid=
fails=0
# Pod shutdown: save the world and wait. Bounded by terminationGracePeriodSeconds.
trap 'stopping=1; [ -n "$pid" ] && echo stop >&3' TERM INT

java -version 2>&1 | sed -n 's/.*version "\([0-9]*\).*/\1/p' > "$RUN/java"
rm -f "$RUN/console.in" "$RUN/started"
[ "$(desired)" = running ] || status stopped

while [ $stopping = 0 ]; do
  if [ "$(desired)" != running ]; then
    fails=0
    sleep 1 & wait $!
    continue
  fi

  status starting
  if ! prepare; then
    echo "[supervisor] mod loader install failed, see .mc/install.log"
    echo stopped > "$STATE/desired"; status failed; continue
  fi
  if [ -z "$ARGS" ] && [ ! -f start.sh ]; then
    echo "[supervisor] nothing to start"
    echo stopped > "$STATE/desired"; status failed; continue
  fi
  [ $stopping = 1 ] && break

  # New FIFO each start, so old input is dropped. Opened read-write: the server
  # never sees EOF on its console.
  exec 3>&-
  rm -f "$RUN/console.in"; mkfifo "$RUN/console.in"; exec 3<>"$RUN/console.in"
  # Stopped while this was getting ready? The command went to the old FIFO.
  if [ "$(desired)" != running ]; then status stopped; continue; fi
  touch "$RUN/started" "$RUN/began"
  [ "$(cat "$RUN/status")" = starting ] || status starting
  if [ -n "$ARGS" ]; then
    [ -f user_jvm_args.txt ] || touch user_jvm_args.txt
    [ -f "$STATE/jvm_args.txt" ] || touch "$STATE/jvm_args.txt"
    # -Xmx last, so MEMORY wins over the pack's value.
    java "@$STATE/jvm_args.txt" @user_jvm_args.txt "-Xmx${MEMORY:-4G}" "@$ARGS" nogui <&3 3>&- 2>"$RUN/stderr" &
  else
    sh ./start.sh <&3 3>&- 2>"$RUN/stderr" &
  fi
  pid=$!
  # A trapped signal interrupts wait, so wait until the process is really gone.
  while kill -0 $pid 2>/dev/null; do wait $pid; done
  pid=
  cat "$RUN/stderr" >&2

  # Reached "Done" in this run? started is older than this run's log.
  if [ logs/latest.log -nt "$RUN/started" ] && grep -q 'Done (' logs/latest.log; then fails=0; else fails=$((fails + 1)); fi
  rm -f "$RUN/started"
  if [ $stopping = 1 ] || [ "$(desired)" != running ]; then status stopped; continue; fi
  # It went down by itself: "stop" in the console, or a crash.
  if [ $fails -ge 3 ]; then
    echo stopped > "$STATE/desired"; status crashed
  else
    status starting
    sleep 5 & wait $!
  fi
done
status stopped
