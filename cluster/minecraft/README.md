# Minecraft servers

`base/` is shared by all servers and `servers/<name>/` holds the values for one. The older
Data Center in the Sky manifests in this folder are separate and unchanged.

## New server

1. Copy `cluster/template/minecraft-server/` to `servers/<name>/` and change the lines marked `CHANGE`.
2. Add `servers/<name>` to `kustomization.yaml` here.
3. Check with `kubectl kustomize cluster/minecraft`, commit and push.
4. The pod starts empty with Java ready. Open a shell in the `manager` container, the menu opens.
5. Choose 4. It installs from CurseForge, or from a server pack zip you dropped in the `UPDATE`
   folder (SFTP to the server's IP, user `mj`, folder `/data/UPDATE`).
6. Forward the game port in UniFi to port 25565 on the server's IP. A second public server needs
   another external port. Do not forward port 22.

Pick the server pack on CurseForge, not the client pack. Forge and NeoForge for Minecraft 1.17+ are
installed automatically. Anything else needs its own `start.sh` in `/data`.

## Update

Drop the new server pack zip in `/data/UPDATE`, or let it download from CurseForge. Then menu, 4.
Nothing changes before you confirm. An unpacked folder works too, and nesting does not matter.

| Files | Rule |
|---|---|
| `mods/`, `kubejs/`, quests, `defaultconfigs/`, mod loader | From the pack. Jars you added stay, jars you deleted stay out |
| `config/`, `world/serverconfig/` | Yours stay. New files are added. Values the author changed are listed, you choose |
| `server.properties`, whitelist, ops, world | Never touched |

A full backup is made first. If the new version does not start, the menu offers to go back.
Pack files you had edited are copied to `/data/.mc/replaced/`. If the pod dies during an update,
the menu offers to repair it from the backup.

## Backup

| Type | When | Contents |
|---|---|---|
| `full_*.zip` | Before every update, and menu 5 | Everything except logs |
| `auto_*.zip` | CronJob, 05:00 | World, config and settings, no mods |

They are stored on Odin in `/backups`, newest `BACKUP_KEEP` of each type. Restore with menu 6.
To run the scheduled one now: `kubectl create job -n minecraft --from=cronjob/<name>-backup backup-now`

## CurseForge key

Create a Custom item in Proton Pass: folder `minecraft`, item `curseforge`, field `api_key`.
Then uncomment `curseforge-externalsecret.yaml` in `kustomization.yaml`. No restart is needed.
