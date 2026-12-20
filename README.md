# Slicer Station — setup guide

Runs **Elegoo Slicer** and **OrcaSlicer** on your home server so you can slice
from any browser and send prints to your Centauri Carbon 2.

## What's in this folder

| File / folder           | What it does                                          |
|-------------------------|-------------------------------------------------------|
| `docker-compose.yml`    | Starts all three pieces                               |
| `.env`                  | Your login + settings (**edit this first**)           |
| `elegooslicer/`         | Recipe that builds the Elegoo Slicer container        |
| `homepage/index.html`   | The home page with buttons for each slicer            |
| `prints/`               | Drop STL/3MF files here; both slicers can see them    |
| `uploader/`             | Upload page backend (send files from iPad/phone)      |
| `app/` + `homepage/app/`| The phone slicer app (server part + phone page)       |
| `data/` (created later) | Slicer settings and profiles, kept between restarts   |

## 1. Copy the folder to your server

Unzip `slicer-station.zip` and copy the `slicer-station` folder to your Ubuntu
server (for example to your home folder). From another computer you can use:

```
scp -r slicer-station  YOUR-USER@SERVER-IP:~/
```

## 2. Set your password

On the server:

```
cd ~/slicer-station
nano .env
```

Change `SLICER_PASSWORD` (and the user name if you like). Press
`Ctrl+O`, `Enter`, then `Ctrl+X` to save and exit.

Run `id` — if your `uid` and `gid` aren't 1000, put your numbers in `PUID`/`PGID`.

## 3. Start it

```
docker compose up -d --build
```

The first run takes several minutes: it downloads OrcaSlicer (~1.5 GB) and
builds Elegoo Slicer. Later starts are fast.

Check that everything is running:

```
docker compose ps
```

## 4. Open it

Go to **http://SERVER-IP:8090** in any browser.

- Elegoo Slicer → `https://SERVER-IP:3011`
- OrcaSlicer → `https://SERVER-IP:3001`

The first time, the browser warns the page "isn't private". That's the
self-signed certificate; click **Advanced → Continue/Proceed**. Then log in
with the user and password from `.env`.

## Upload from iPad or phone

Open **http://SERVER-IP:8090/upload.html** (or tap *Upload models* on the home
page), log in with your `.env` user and password, and pick files. They land in
`prints/`, which both slicers see as `/config/prints`.

## Slicer app (phone)

Open **http://SERVER-IP:8090/app/** (or tap *Slicer app* on the home page) and
log in with your `.env` user and password. It works like a phone slicer:

1. **Open a model** (STL, 3MF, OBJ, STEP or ZIP). Each file becomes a project.
2. **Plate**: tap a model to move, rotate, scale, lay it on a face, duplicate
   or delete it. Drag it with one finger. *Arrange* packs everything on the plate.
3. **Settings** (sliders icon, top right): printer, process, up to 4 filaments
   with colours, and quick settings (layer height, infill, walls, supports, brim).
   It has every printer profile that ships with OrcaSlicer, plus presets you
   saved in the OrcaSlicer page.
4. **Slice**: the server slices with OrcaSlicer. Then **Preview** shows the
   layers, print time and grams. **Download**, **Save to Prints** (puts the
   G-code in `prints/`), or **Share**.

5. **Send to printer** (Centauri Carbon 2): the first time, enter the printer's
   IP address (and its access code, only if it shows one). Pick which CANVAS
   slot feeds each filament, whether to level the bed and which plate side
   (Textured A / Smooth B), then **Start print** or **Upload only**. The status
   line shows what the printer is doing. Plates sliced for another printer are
   refused. The printer card (also on the home page) has **Pause/Resume**,
   **Stop** and a live **camera** view.
6. **Paint**: tap a model, choose *Paint*, then *Supports* or *Seam* and
   *Add*, *Block* or *Erase*, and draw on the model with one finger (two
   fingers still turn the view). Painting "add supports" switches supports to
   *Painted*, so only the painted areas get supports. *Clear* removes the
   paint of the selected model.
7. **Plates**: the numbers on the left are the plates of the project. Tap the
   plate-with-plus button for a new plate, the bin to remove the open one. A
   model's *Move* panel has *Plate* buttons to send it to another plate. Each
   plate is sliced, previewed, saved and sent on its own (files end in
   `_plate2` and so on).
   *Arrange* puts whatever doesn't fit on new plates (it asks first).
   *Copies…* (on a selected model) adds as many copies as you like; it tells
   you how many fit, and the rest go on new plates.
8. **Auto orient** (Rotate panel): OrcaSlicer picks the best way up for the
   model, the same as in the desktop slicer.
9. **MakerWorld / Bambu Studio 3MF files** keep their plates, layout, colours
   (parts printed in different filaments) and filament colours. Change a part's
   filament in the model's *Filament* panel.
10. **Share menu**: app menu → *Send models from other apps…* shows how to make a
   *Send to Slicer Station* shortcut, so any app that shares a model file (Files,
   Safari downloads, Mail) can send it straight to the app.

Share and "Add to home screen"
as an app need HTTPS; over plain http use Download or Save to Prints.

## 5. Connect the printer (once per slicer)

1. On the CC2's screen, look up its IP address in the network settings.
2. In the slicer, click the connect / Wi-Fi icon next to the printer.
3. Choose **Elegoo Link**, enter the IP, and the PIN/access code if asked.
4. Slice and press **Print**.

Docker can't auto-discover printers on your network, so always add the printer by
IP. Reserve that IP for the printer in your router so it never changes.

## Everyday commands

| Want to…                    | Run (inside `~/slicer-station`)                  |
|-----------------------------|--------------------------------------------------|
| Stop everything             | `docker compose down`                            |
| Start again                 | `docker compose up -d`                           |
| Update OrcaSlicer           | `docker compose pull && docker compose up -d`    |
| Update Elegoo Slicer        | Change `ELEGOO_VERSION` in `elegooslicer/Dockerfile`, then `docker compose up -d --build` |
| See errors                  | `docker compose logs elegooslicer` (or `orcaslicer`, `app`) |

## Notes

- **Keep it on your home network.** Don't forward these ports on your router.
  Use Tailscale or a VPN if you want to slice away from home.
- **Speed:** the server has no graphics card, so the 3D view is drawn by the
  CPU. Slicing works fine; spinning the model around feels a bit laggy.
- **Ports in use?** If 8090, 3001 or 3011 are already taken, change the
  number on the **left** side of the `:` in `docker-compose.yml`
  (and the matching number in `homepage/index.html`).
- **CasaOS:** the Elegoo container has to be *built*, which the CasaOS app store
  can't do. Use the terminal commands above; the containers will still show up
  in CasaOS afterwards.
