# Cadence — CLI cheatsheet

Practical command reference for operating Cadence on a Debian server. It is written for the
author's own deployment (checkout at `~/Cadence`, tools in `~/.local/bin`), so adjust paths to
yours. Design lives in [Cadence.md](Cadence.md); running build log in [PASSDOWN.md](PASSDOWN.md).

**Golden rule:** almost everything needs `~/.local/bin` on PATH (uv, ffmpeg, ffprobe, gh, yt-dlp
all live there). In a bare shell, prefix commands with `PATH="$HOME/.local/bin:$PATH"`. systemd
units set this themselves.

Paths on this box: project `~/Cadence` · DB `~/Cadence/var/cadence.db` · library
`~/Cadence/var/library` · yt-dlp archive `~/Cadence/var/archive.txt` · config `~/Cadence/config.toml`.
Helper listens on `0.0.0.0:8765`. The `curl` examples below assume
`export CADENCE=http://<server-lan-ip>:8765`.

---

## Services (systemd)

```bash
# Helper (FastAPI + worker thread)
sudo systemctl restart cadence          # ALWAYS restart after a code change/merge
sudo systemctl status cadence --no-pager
journalctl -u cadence -f                 # live logs (worker activity, enrich, errors)
journalctl -u cadence --since "10 min ago" --no-pager

# Device sync oneshot (mount RUNPLAYER → export → unmount)
sudo systemctl start cadence-sync        # manual sync (same as plugging the device in)
journalctl -u cadence-sync --no-pager -n 30
```

After editing code on a branch, get the service onto it:
```bash
cd ~/Cadence && git checkout main && git pull && ~/.local/bin/uv sync && sudo systemctl restart cadence
```

> Never run the helper by hand (`uv run cadence`) for "real" use — a hand-launched process keeps
> stale code in memory and won't restart on reboot. Use systemd.

---

## Tests

```bash
cd ~/Cadence
PATH="$HOME/.local/bin:$PATH" uv run pytest -q              # default gate (a): deterministic, no network
PATH="$HOME/.local/bin:$PATH" uv run pytest -m smoke -q     # opt-in gate (b): real download/Ollama/network
PATH="$HOME/.local/bin:$PATH" uv run pytest tests/test_sync.py -q   # one file
PATH="$HOME/.local/bin:$PATH" uv run pytest -q -k channel   # by keyword
```
Smoke needs the LAN Ollama reachable + internet (real yt-dlp). Default suite mocks the network.

---

## Enqueue a track

```bash
# From the box (or any LAN host). The Windows ViolentMonkey button does this for you.
curl -s -X POST $CADENCE/enqueue \
  -H 'Content-Type: application/json' -d '{"url":"https://www.youtube.com/watch?v=VIDEOID"}'

# Whole playlist (metadata-only expand → enqueues each video through the one path)
curl -s -X POST $CADENCE/enqueue_playlist \
  -H 'Content-Type: application/json' -d '{"url":"https://www.youtube.com/playlist?list=PLAYLISTID"}'

curl -s $CADENCE/health
```
> From Windows PowerShell, `curl` is an alias for `Invoke-WebRequest` (different syntax) — use
> `curl.exe`, and target the server's LAN address, not `localhost`.

Set manual trim points (overrides auto-detect; honored at device export):
```bash
curl -s -X POST $CADENCE/tracks/3/trim \
  -H 'Content-Type: application/json' -d '{"trim_start_sec":2.5,"trim_end_sec":210.0}'
```

---

## Inspect the database

`sqlite3` may not be installed; this python one-liner always works:
```bash
cd ~/Cadence && PATH="$HOME/.local/bin:$PATH" uv run python -c "
from cadence.config import load_config; from cadence.db import Database
db=Database(load_config().paths.db_path)
for r in db.conn().execute('SELECT id,status,tags_cleaned,artist,title,channel,bpm,loudness_lufs,trim_start_sec,trim_end_sec FROM tracks ORDER BY id'):
    print(dict(r))
"
```
What would sync to the device right now (ready tracks + their FAT32 names):
```bash
cd ~/Cadence && PATH="$HOME/.local/bin:$PATH" uv run python -c "
from cadence.config import load_config; from cadence.db import Database; from cadence import sync
cfg=load_config(); db=Database(cfg.paths.db_path)
keep,dropped=sync.select_tracks(db,cfg)
print('keep:',len(keep),'dropped_over_cap:',len(dropped))
[print('  ',sync.fat32_safe_name(t)) for t in keep]
"
```

---

## Device (RUNPLAYER)

```bash
# Confirm the device + label (it's the running player; partition labelled RUNPLAYER)
lsblk -o NAME,LABEL,FSTYPE,SIZE
udevadm info -q property -n /dev/sdc1 | grep -E 'ID_FS_LABEL|ID_FS_TYPE'

# Peek at what's on the player (the sync oneshot mounts/unmounts itself, so do it manually)
sudo mount -t vfat /dev/disk/by-label/RUNPLAYER /mnt/runplayer
ls -la /mnt/runplayer
sudo umount /mnt/runplayer

# Re-label a fresh player's FAT32 partition to RUNPLAYER (must be unmounted)
sudo fatlabel /dev/sdX1 RUNPLAYER

# Force a re-bake of an already-synced track WITH new trim/tags: delete it off the device first
#   (sync is idempotent by filename — same name ⇒ skipped), then re-run cadence-sync.
```

Install / reload the udev rule + sync unit (one-time, from the repo):
```bash
OUT=$(mktemp -d) && ~/Cadence/deploy/render.sh "$OUT"   # fill in the <user> placeholders
sudo cp "$OUT"/99-cadence-runplayer.rules /etc/udev/rules.d/ && sudo udevadm control --reload
sudo cp "$OUT"/cadence-sync.service /etc/systemd/system/ && sudo systemctl daemon-reload
sudo udevadm trigger --action=add /dev/sdc1     # fire the rule without replugging
```

---

## Phone (Jelly Star, over WLAN via Syncthing)

`cadence-phone-sync.timer` bakes the same mp3 device copy into `~/Cadence/var/phone` every 10 min
(`[phone]` in config.toml). Syncthing shares that dir as folder `cadence-music` — **send-only** here,
**receive-only** on the phone at `Music/Cadence` — so the phone catches up whenever it's on the WLAN.
Auxio 4.x doesn't use MediaStore: `Music/Cadence` must be added under Auxio → Settings → Music folders.
```bash
sudo systemctl start cadence-phone-sync          # bake now instead of waiting for the timer
journalctl -u cadence-phone-sync --no-pager -n 30
systemctl list-timers cadence-phone-sync.timer
# Syncthing state for the folder (API key lives in the server's Syncthing config)
K=$(grep -oP '(?<=<apikey>)[^<]+' ~/.local/state/syncthing/config.xml)
curl -s -H "X-API-Key: $K" 'http://127.0.0.1:8384/rest/db/completion?folder=cadence-music'
# Phone side over USB (debugging on): is Syncthing-Fork running? what landed?
adb shell pidof libsyncthingnative.so; adb shell ls /sdcard/Music/Cadence | wc -l
```
Install (one-time, after `deploy/render.sh "$OUT"`): `sudo cp "$OUT"/cadence-phone-sync.{service,timer}
/etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now cadence-phone-sync.timer`

---

## Force a clean re-download of one track

yt-dlp's `--download-archive` skips anything it's seen — even if the file was deleted. To truly
re-fetch, remove all three:
```bash
cd ~/Cadence
# 1) the DB row
PATH="$HOME/.local/bin:$PATH" uv run python -c "
from cadence.config import load_config; from cadence.db import Database
db=Database(load_config().paths.db_path)
db.conn().execute(\"DELETE FROM tracks WHERE youtube_id='VIDEOID'\"); db.conn().commit()"
# 2) the library file
rm -f var/library/VIDEOID.*
# 3) the archive line
sed -i '/VIDEOID/d' var/archive.txt
```

---

## Git / PRs (workflow used this project)

```bash
cd ~/Cadence
git checkout main && git pull
git checkout -b feature-branch
# ...edit, then:
git add -A && git commit -m "..."        # see commit-message footer convention in commits
git push -u origin feature-branch
~/.local/bin/gh pr create --title "..." --body "..."
~/.local/bin/gh pr merge <N> --merge     # then on the box: checkout main, pull, restart cadence
```

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `binary not found: ffmpeg` (or `uv: command not found`) | PATH missing `~/.local/bin`. Prefix `PATH="$HOME/.local/bin:$PATH"`; systemd units already set it. |
| GPU pegged / Ollama hammered nonstop | An un-taggable track looping (fixed in PR #7 — should give up now). Check `journalctl -u cadence` for repeated `chat/completions`; inspect the offending row's `tags_cleaned`. |
| A code change "didn't take" | Stale process. `sudo systemctl restart cadence` (a hand-launched `uv run cadence` holds old code in memory). |
| `Address already in use` on :8765 | A stale hand-launched helper. `ss -ltnp \| grep 8765` to find it; `sudo fuser -k 8765/tcp` or restart via systemd. |
| `trim_start_sec` NULL on a ready track | Worker hadn't run the (Phase 3) silence pass, or stale code. Restart; it self-heals on the next idle drain. A clean track still gets `[0.0, duration]`, never NULL. |
| Device sync did nothing (`copied=0 skipped=N`) | Idempotent — those tracks are already on the player by name. Delete them off the device to force a re-bake. |
| yt-dlp warns "no JS runtime" | Hardening deferred — install deno (`curl -fsSL https://deno.land/install.sh \| sh`), then retry. See PASSDOWN deferred list. |
