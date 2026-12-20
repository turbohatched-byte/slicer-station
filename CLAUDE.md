# Context for Claude Code

This folder was built in a claude.ai chat and handed off here. The user has
never written code before: explain steps simply, and ask before anything risky.

## Goal
Run Elegoo Slicer and OrcaSlicer in the browser on the user's home server, with
a simple home page, so they can slice from any device and send prints to their
**Elegoo Centauri Carbon 2 Combo** (CANVAS 4-color unit).

## Where it runs
- This PC is NOT the server. Deploy to the **Ubuntu home server at 10.0.0.125**
  over SSH (ask the user for their SSH username; key login may need setting up
  with `ssh-keygen -t ed25519` + `ssh-copy-id USER@10.0.0.125`).
- Server: headless Ubuntu Dell mini (i7-7500T, no GPU). Already runs an arr
  stack, Jellyfin, Mealie and CasaOS — check ports before starting.
- **The server runs CasaOS** on top of Ubuntu. CasaOS uses port 80 for its
  dashboard and keeps app data in `/DATA/AppData`. Put this folder at
  `/DATA/AppData/slicer-station` (needs sudo; chown it to the SSH user) so it
  sits with the other CasaOS apps.
- CasaOS's app store can't build images (the Elegoo Slicer one must be built),
  so deploy with `docker compose` over SSH. The containers will then show in
  the CasaOS dashboard; tell the user to manage them with docker compose from
  this folder, not by editing them in CasaOS.
- Copy this folder to the server (`scp -r`), then run Docker commands there
  over SSH.

## What's here
- `docker-compose.yml`: services (plus uploader, launcher and app below)
  - `homepage` (nginx) → http://10.0.0.125:8090
  - `orcaslicer` (lscr.io/linuxserver/orcaslicer) → https://10.0.0.125:3001
  - `elegooslicer` (built locally) → https://10.0.0.125:3011
- `.env`: login user/password (user must set `SLICER_PASSWORD`), PUID/PGID, TZ
- `elegooslicer/Dockerfile`: based on `ghcr.io/linuxserver/baseimage-selkies:debiantrixie`,
  extracts `ElegooSlicer_Linux_V1.5.3.5.AppImage` to `/opt/elegooslicer`.
  `root/defaults/autostart` and `autostart_wayland` launch `/opt/elegooslicer/AppRun`.
- `homepage/index.html`: landing page with links + printer connection help
- `homepage/upload.html` + `uploader/server.py`: upload page (iPad-friendly) at
  http://10.0.0.125:8090/upload.html. nginx (`homepage/nginx.conf`) proxies
  `/api/` to the `uploader` service (python:3.13-alpine, stdlib only), which
  saves into `prints/`. Same login as the slicers, checked by the uploader.
- `homepage/start.html` + `launcher/server.py`: start-on-click. Home page cards
  link to `start.html?app=elegoo|orca`, which POSTs `/api/slicer/start` (nginx →
  `launcher` service, python:3.13-alpine, Docker socket mounted), polls
  `/api/slicer/status` until the slicer's HTTPS answers, then redirects to the
  slicer port. Launcher only touches the containers in its `APPS` list.
  Idle stop: a thread in the launcher stops a slicer after `IDLE_MINUTES`
  (compose env, default 10) with no ESTABLISHED connection on port 3001 inside
  the container (read via Docker exec of `cat /proc/net/tcp*`). Planned next:
  stop Elegoo Slicer right after a print is sent.
- Slicers have `cpus: "2.0"` and `cpu_shares: 256` so Jellyfin/arr win under load.
- CasaOS tile: `homepage/icon.png` (+ `icon.svg`) served at :8090/icon.png;
  compose has top-level `x-casaos` and `icon`/`web` labels on `homepage`.
  Untested whether CasaOS reads these for compose projects it didn't install.
- `prints/`: shared folder, mounted at `/config/prints` in both slicers.
  `FILE_MANAGER_PATH=/config/prints` makes the Selkies sidebar **Files**
  upload/download use it, from any device. `NO_GAMEPAD=true` disables the
  gamepad interposer (likely the LD_PRELOAD that crashed Elegoo Slicer).

- **Phone slicer app** (like Pocket Knife), branch `app-v1`:
  - `app/server.py` (stdlib Python, port 8002) runs in the `app` service, which
    uses the orcaslicer image with entrypoint `/lsiopy/bin/python3 /app/server.py`
    and slices headless with `/opt/orcaslicer/AppRun` (CLI). nginx proxies
    `/api/app/` to it. Data in `data/app/` (orca datadir, projects, cache).
  - `app/opc.py` reads OrcaSlicer's `.opc` profile packs (cereal binary) to
    know which process/filament presets suit which printer.
  - CLI quirks: user presets must be in `<datadir>/user/default/...` with
    `version`, `from:"User"`, `inherits`; .opc packs copied to
    `<datadir>/system/`; the CLI ignores filament colours and writes no
    thumbnail, so `finish_gcode` adds both (thumbnail rendered by the phone).
  - Front end: `homepage/app/` (three.js 0.187 vendored, no build step).
    Preview data is a binary "SSPV" file built from the G-code by the server.
  - Tested here with Docker + Playwright (Pixel 7): CC2, Bambu X1C, Prusa
    CORE One, Creality K1C slices; CC2 cube 11m25s vs real 11m33s.
  - Deployed and working on the server (2026-12-20, from the user's iPad).
    iOS greys out .stl with an `accept` filter, so the file inputs have none.
  - Send to printer: `app/elegoo.py`, copied from Elegoo's open-source
    elegoo-link (src/lan/adapters/elegoo_fdm_cc2): GET /system/info (sn),
    PUT /upload in 1 MB chunks (Content-Range, X-File-Name, X-File-MD5,
    X-Token), MQTT :1883 user `elegoo` / access code (default 123456),
    register on elegoo/<sn>/api_register, methods 1002 status, 2005 CANVAS,
    1020 start print (slot_map t/canvas_id/tray_id, print_layout A=textured
    PEI, B=smooth PC). Printer IP/code saved in data/app/printer.json (0600).
    The CC2 allows only a few registered clients and drops ones that stop
    sending {"type":"PING"} (every 10 s); the app keeps ONE shared session
    with a fixed client_id (printer.json), pings it, closes it after 3 idle
    minutes. (A new session per status poll gave "too many clients".)
    Pause 1021 / resume 1023 / stop 1022 (params {}) via POST
    /api/app/printer/control; home page has a printer card that opens the
    printer sheet without a sliced plate. (Resume 1023 is commented out in
    elegoo-link's table, so it is the least certain.)
    Camera: `app/camera.py` holds ONE MJPEG connection to PRINTER:8080
    (`/?action=stream`, fallback `/mjpeg`; from lantern-eight/elegoo-printer-proxy,
    CC0) and fans frames out to viewers (/api/app/printer/camera multipart,
    camera.jpg snapshot); closes 20 s after the last viewer. The CC2 camera
    allows few viewers and is reported to hang when overloaded. Logs mask ?auth=.
    User's CC2 is at 10.0.0.225. Tested against a fake printer here, then
    CONFIRMED WORKING on the real CC2 (2026-12-20): sent from the iPad and printing.
  - Paint supports / seams: "Paint" mode in the editor paints triangles with a
    sphere brush (Add / Block / Erase). Saved per object in
    `data/app/projects/<id>/paint/<oid>.json` as OrcaSlicer TriangleSelector
    codes (leaf = state<<2: "4" add, "8" block; split nibble 3, children
    written reversed). A project with painted objects slices from a generated
    `plate.3mf` (`paint_supports` / `paint_seam` triangle attributes, filament
    per object in Metadata/model_settings.config) because the CLI refuses
    `--load-filament-ids` with a 3MF. "Painted" supports = `tree(manual)`
    (only painted areas). Tested here with the CLI and Playwright, not yet on
    the user's iPad.
  - Plates: `project.plates` (count), `project.plate` (open plate), each object
    has `plate` (0-based), slices in `project.slices["N"]` (`project.slice` =
    open plate's, derived in `norm_project`, which also migrates old projects).
    Plate 1 output stays in `output/`, plate N in `output-N/`. Slice / preview /
    gcode / save-to-prints / print take `?plate=N` (slice POST: json `plate`);
    the print body's `plate` is the bed side A/B. A PUT drops only the slices
    of plates whose objects changed (all of them for settings or removing a
    plate). The editor shows one plate at a time (left strip: 1, 2, +, bin;
    on the right in Preview); the Move panel can send a model to another plate.
  - Auto orient (Rotate panel): POST /api/app/projects/<id>/orient/<oid> runs
    `orca --orient 1 --arrange 0 --export-3mf` on the stored mesh and returns
    the rotation from the 3MF's item × component transform (row-vector 3MF
    matrices, transposed) as a quaternion; the app keeps the model's XY centre.
    CONFIRMED WORKING on the user's server (2026-12-20).
  - Arrange = shelf packing; what doesn't fit goes to new plates (asks first).
    "Copies…" adds N copies (offers how many fit) and arranges with spill-over.
    Arranging keeps clear of `bed_exclude_area` (CC2: 10 x 20 mm front-right
    corner) by dropping the cheapest edge strip.
  - 3MF import (`app/threemf.py`, used by `add_3mf` in server.py; falls back to
    OrcaSlicer `--export-stls` if it fails): keeps Bambu/Orca/MakerWorld plates
    (model_settings.config `<plate>` / model_instance), layout (each plate's
    group centred on our bed), parts with their own filament (`extruder`, part
    over object) as `obj.parts` = [{name, slot, triangles}] over the merged mesh,
    painted supports/seams, filament colours/types (project_settings.config;
    new projects only, presets matched by type). Modifier/negative parts and
    colour painting (paint_color) are dropped with a note. Multi-filament
    objects slice via `plate.3mf` with OrcaSlicer parts (the CLI honours part
    extruders: tested, 4 tools). Tested with OrcaSlicer's sample 3MFs (badge,
    OrcaSliced, PA pattern), not a real MakerWorld download.
  - Inbox for the iPad Share menu: POST /api/app/inbox?key=K&site=ORIGIN (no
    login; key in data/app/inbox.json, 0600, reset from the app menu; logs mask
    key=). Body = multipart form with a file (Shortcuts "Form") or the raw file
    (type sniffed). Makes a new project, answers {id, open}. The app menu's
    "Send models from other apps…" shows the address and the Shortcut steps
    (Get Contents of URL POST form file=Shortcut Input → Get Dictionary Value
    open → Open URLs). Bambu Handy itself can't send files to other apps.

## Known status / risks
- Elegoo Slicer black screen: newer selkies uses labwc and reads
  `/config/.config/labwc/autostart`. Launching from there failed (exited in
  ~0.4s) though a manual `docker exec -u abc -e DISPLAY=:0 ... AppRun` worked.
  Log showed: `random_device failed to open /dev/urandom: Bad address` when
  launched by the desktop. Now the slicer runs as an s6 custom service
  (`/custom-services.d/elegooslicer`, as user abc, DISPLAY=:0 — same as the
  working docker exec) via `/usr/local/bin/elegoo-launch` (relaunches on exit,
  logs to `data/elegooslicer/elegooslicer.log`). labwc autostart is set to
  `true` by `/custom-cont-init.d/99-elegoo-autostart`. Compose also sets
  `seccomp:unconfined` on elegooslicer. Crash persisted with WAYLAND_DISPLAY set;
  suspected cause is the session LD_PRELOAD (selkies input interposer), so the
  launcher logs and unsets LD_PRELOAD. **CONFIRMED WORKING** after
  `docker compose up -d --build --force-recreate elegooslicer` (2026-12-12).
- **The Elegoo Slicer image was first built on the user's server, not tested here.** Checked: the AppImage's
  binary only lacks libwebkit2gtk-4.1, libjavascriptcoregtk-4.1, libmspack,
  libGLU and libOpenGL, which the Dockerfile installs (same as the official
  OrcaSlicer image). If the window doesn't appear, check
  `docker compose logs elegooslicer` and the autostart mechanism of the
  selkies base image.
- Stop/start (start-on-click) keeps the container's /tmp, and a stale X lock
  sent Xwayland off :0, so the slicer exited 255 in a loop (black screen,
  GLib "invalid (NULL) pointer instance"). `99-elegoo-autostart` now deletes
  `/tmp/.X*-lock`, `/tmp/.X11-unix/X*` and `/tmp/wayland-*` at container start.
- Printer discovery doesn't work from Docker bridge networking; add the CC2 by
  IP using **Elegoo Link** (CC2 uses Elegoo's MQTT-based Elegoo Link).
- Don't expose these ports to the internet.

## Next steps
1. Get SSH working to 10.0.0.125.
2. Copy the folder over, have the user set the password in `.env`.
3. Check ports 8090/3001/3011 are free on the server.
4. `docker compose up -d --build` on the server; fix any errors.
5. Confirm the home page and both slicers load, then help connect the printer.
