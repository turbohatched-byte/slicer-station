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
| See errors                  | `docker compose logs elegooslicer` (or `orcaslicer`) |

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
