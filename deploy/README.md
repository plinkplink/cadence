# Deploying Cadence with systemd

Everything here is a template: account names and home paths are written as `<user>`.
Render them for your machine, then install the ones you want.

```bash
OUT=$(mktemp -d)
deploy/render.sh "$OUT"          # fills in your user, home directory and checkout path
```

| File | What it does | Install to |
|---|---|---|
| `cadence.service` | The helper: FastAPI app plus the in-process worker thread. | `/etc/systemd/system/` |
| `cadence-ytdlp-update.{service,timer}` | Weekly bump of the pinned yt-dlp, then a service restart. | `/etc/systemd/system/` |
| `cadence-sync.service` | Root oneshot that mounts the player, exports the library and unmounts. | `/etc/systemd/system/` |
| `99-cadence-runplayer.rules` | udev rule that starts the sync when the player is plugged in. | `/etc/udev/rules.d/` |
| `cadence-sudoers` | Lets the unprivileged helper start exactly that one sync unit. | `/etc/sudoers.d/cadence` (mode 0440) |
| `cadence-phone-sync.{service,timer}` | Bakes the same export into a Syncthing folder every 10 minutes. | `/etc/systemd/system/` |

Minimum install, the helper and the yt-dlp updater:

```bash
sudo cp "$OUT"/cadence.service "$OUT"/cadence-ytdlp-update.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cadence cadence-ytdlp-update.timer
```

Each file's header comment has its own install and test steps. Always run `sudo visudo -c`
after installing the sudoers drop-in: a broken sudoers file can lock you out.

The units assume `uv`, `ffmpeg` and `ffprobe` are in `~/.local/bin`. Adjust the `PATH=` and
`ExecStart=` lines if yours live elsewhere.
