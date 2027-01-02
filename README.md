# Pi Slicer

Slice 3D models from your phone on a Raspberry Pi, with your own OrcaSlicer or
Anycubic Slicer Next profiles. Upload an STL, pick how many copies and which
profile, tap **Slice**, and download the G-code (or send it to the printer).
No PC needed.

> **Status: 0.4.** In daily use on an Anycubic Kobra S1 (Rinkhals firmware).
> Other printers are new: see [Other printers](#other-printers) for what has
> and hasn't been tested, and [Known gaps](#known-gaps).

## Features

- **Phone-first page** with big buttons; installable as an app.
- **Copies on one plate**: ask for 4 and OrcaSlicer arranges them. If fewer fit,
  the result says "4 asked, 3 fit".
- **Several parts on one plate**, each with its own count, as is and mirrored,
  when [MonsterMate](https://github.com/allykatz1990/monstermate) hands over a
  plate (see [Plates from other programs](#plates-from-other-programs)).
- **Plates laid out by another program**: MonsterMate's batches decide where every
  part goes and which walls, infill and supports it gets, and Pi Slicer slices
  exactly that.
- **Into a MonsterMate project**: every finished slice has a link that puts its
  G-code in a project there, as a new plate or in the place of an old one.
- **Profile library**: upload print, filament and printer presets exported from
  OrcaSlicer or Anycubic Slicer Next (`.json`, `.zip`, `.orca_printer`,
  `.orca_filament`, `.anycubic_printer`, `.anycubic_filament`) ("ASA high quality", "PLA fast", "ASA with
  supports"...). Each one gets a test slice on upload. Rename, add notes, set
  defaults, delete (to a recoverable trash folder).
- **Per-job options**: auto-orient, rotate, scale, layer height, infill, walls,
  supports, brim, plus an Advanced drawer (mesh repair, keep on bed, strict mode,
  mixed temperatures, any other Orca setting). Options are remembered per profile.
- **Results**: print time, grams, cost, copies that fit, slicer warnings.
- **Download straight to the phone** as a proper `.gcode` file (and a *Save to…*
  button that hands the file to Android's share sheet).
- **Optional add-ons** (all off until you set them, never an error without them):
  - **Spoolman**: pick a spool; its colour, density and price go into the slice,
    and you see the cost and whether the spool has enough left.
  - **SpoolTag / ACE**: spools loaded in an Anycubic ACE are listed first with
    their slot.
  - **Printer (Moonraker)**: Send to printer, or Send and print, on any printer
    with Moonraker (Klipper printers, or Rinkhals on an Anycubic).
  - **Anycubic Kobra S1 extras** (one switch in Settings): ACE slot picker and
    dryer, leveling and flow calibration before a print.
  - **Password** for the page.
- Works over **Tailscale** too.

## Requirements

- Raspberry Pi 4 or 5 (or any 64-bit Linux computer), 64-bit OS.
  4 GB RAM or more recommended; 2 GB works for small models.
- About 3 GB of free disk.
- Internet during install (it downloads OrcaSlicer from its official releases).
- Docker (the setup script installs it if missing).

## Install

```sh
git clone https://github.com/allykatz1990/pislicer.git
cd pislicer
less install.sh          # have a look at what it does first
sudo ./install.sh
```

The script checks the machine, installs Docker if needed, asks a few optional
questions (port, Spoolman address, printer address, password), builds the image
(the first build downloads OrcaSlicer and takes roughly 10 minutes on a Pi),
starts it, checks that OrcaSlicer runs, and prints the address to open.

It is safe to run again:

| Command | What it does |
|---|---|
| `sudo ./install.sh` | Update: keeps your settings, profiles and jobs, rebuilds, restarts |
| `sudo ./install.sh --reconfigure` | Ask the setup questions again |
| `sudo ./install.sh --yes` | No questions (keeps current answers or defaults) |
| `sudo ./install.sh --uninstall` | Remove it; asks before deleting your profiles and jobs. Docker and other containers are left alone |

To update to a newer version: `git pull && sudo ./install.sh`.

## First steps

1. Open the address the script printed (e.g. `http://192.168.1.40:8090`).
2. **Profiles** tab: upload your presets (see [docs/profiles.md](docs/profiles.md)),
   or pick your printer from OrcaSlicer's built-in list.
3. **Slice** tab: choose a file, set copies, pick a profile, tap **Slice**.
4. On Android, Chrome's menu → **Add to Home screen** installs it as an app.

## Android app

The app is a thin wrapper around the same page, so it rarely needs updating.
Download `pislicer.apk` from the [latest release](../../releases/latest) on your
phone and install it (Android asks you to allow installs from your browser or
file manager the first time).

On first launch it asks for:

- **Pi Slicer address**, e.g. `192.168.1.40:8090` or your Tailscale name
  (`http://` and port 8090 are added if you leave them out).
- **Printer address** (optional), e.g. `192.168.1.20` (port 7125 is added).
- **Spoolman address** (optional), as the Pi reaches it, e.g. `localhost` if
  Spoolman runs on the same Pi (port 7912 is added).

Tap **Go**: it checks the Pi answers, sends the printer and Spoolman addresses to
the Pi's settings, and opens the page. What the app adds over a browser tab:

- **Share to Pi Slicer** from any app (Files, Chrome, Gmail, chat apps, including
  STLs that arrive as `.txt`). It uploads to the Pi and opens with the file loaded.
  No HTTPS needed.
- **Download G-code** opens Android's **Save** picker, where a plugged-in USB-C
  drive shows up, so the file goes straight onto the drive.
- **App setup** on the page's Settings tab changes the Pi's address later.

Build it yourself with Docker only: `android/build.sh`. Releases built by GitHub
Actions are signed with your own key if you add the signing secrets listed in
`.github/workflows/android.yml`; otherwise with a debug key, which means a new
version may need the old app uninstalled first.

## Mirrored copies

Tick **Mirrored copies** under Copies, and pick the axis: left/right (X),
front/back (Y) or upside down (Z). Copies then count on top of the original:
1 copy gives the part and its mirror image, 15 copies give 16 parts, 8 as is
and 8 mirrored. With an odd total the extra part is as is; the page shows the
split before you slice. The page's rotation and scale are applied first, so
the mirror is of the part as you set it up. OrcaSlicer's command line has no
mirror option, so the Pi writes the two versions as STL files (app/mirror.py);
3MF, OBJ and STEP models are turned into STL by OrcaSlicer first, and a model
with several objects becomes one part. Auto-orient, if on, turns each part
separately.

## Plates from other programs

`POST /api/plate` takes up to 40 STL files at once (form field `files`) with a
`plan`, a JSON text in the same order:
`{"name": "Plate 11", "parts": [{"as_is": 1, "mirrored": 0}, ...]}`. The answer
has an `upload_id`, and the page opens with those parts at `/?upload=<upload_id>`.
There you can change how many of each, and pick the profiles as always. **Copies**
then means the whole set. OrcaSlicer places the parts itself, so they won't lie
where they were on the plate you printed before.

A program that lays the plate out itself sends places instead of counts:
`{"at": [{"x": 10, "y": 20, "spin": 90}], "settings": {"walls": 6, "infill_pct": 50, "supports": false}}`,
one place for each piece. `x` and `y` are in mm, from the front left corner of the
bed to the front left corner of the part's outline after it was turned by `spin`
degrees. `"mirror": true` takes the mirror image of the part, left to right, and then
turns it. Nothing is moved after that, and the settings are this part's own.
`POST /api/slice` then also takes `"material": "ASA"`, which refuses a filament
profile made of something else, and `"remember": false`, which leaves your last
options for the print profile alone. `GET /api/profiles` says how big each
printer's bed is, its shape and its no-go areas.

## Presets

"Save current settings" at the top of the Slice page saves the printer, print
profile, filament (or Spoolman spool), copies and every option under a name:
bed plate, changed temperatures, fuzzy skin, first layer height and the custom
settings with their on/off state. Tap a preset to load it, or its cross to
delete it. Presets are kept on the Pi (`presets.json` in the data folder), so
they show in every browser and in the Android app.

## Running on a Pi that does other things

The container is limited to some CPU cores and memory (`SLICER_CPUS`,
`SLICER_MEM` in `.env`, chosen by the script from your RAM), and the slicer runs
at low priority, so a kiosk screen, Plex or Spoolman on the same Pi stay
responsive. Only one slice runs at a time; others wait in a queue.

## Tailscale and HTTPS

If Tailscale is installed on the Pi, the page works over your tailnet at
`http://<pi-name>.<tailnet>.ts.net:8090`. For HTTPS (Chrome needs it for the
installed app's Share-menu entry), run once:

```sh
sudo tailscale serve --bg --https=8443 http://localhost:8090
```

Port 8443 leaves 443 free for anything else you already serve (like SpoolTag).
Use `serve`, not `funnel`: funnel would put the page on the public internet.

## Spoolman and SpoolTag

Set the Spoolman address in **Settings** (or during install). To link a spool to
one of your tuned filament profiles, add a custom text field to Spoolman
filaments called `orca_profile` and set it to the profile's name. Without it, the
app uses your filament profile for that material (ASA, PLA...).

The slicer never writes filament use to Spoolman. If you use SpoolTag with
Rinkhals, the printer already does that while printing.

## Settings file

`.env` (written by `install.sh`; see `.env.example`):

| Setting | Meaning |
|---|---|
| `PORT` | Web page port (default 8090) |
| `SPOOLMAN_URL` | Spoolman, e.g. `http://localhost:7912` (optional) |
| `MOONRAKER_URL` | Printer's Moonraker, e.g. `http://192.168.1.20:7125` (optional) |
| `MOONRAKER_API_KEY` | Moonraker API key, if your printer asks for one (optional) |
| `KOBRA_S1` | `1` turns on the Anycubic Kobra S1 extras, `0` turns them off |
| `APP_PASSWORD` | Page password (optional) |
| `SLICER_CPUS`, `SLICER_MEM` | Limits for the slicer container |
| `ORCA_VERSION` | OrcaSlicer release to build with (`latest` works too) |
| `JOB_KEEP_DAYS` | How long finished jobs are kept |

The Spoolman, printer and password settings can also be changed on the
Settings page.

## Other printers

Pi Slicer slices with OrcaSlicer, so it can slice for any printer OrcaSlicer
has a profile for, or one you export from OrcaSlicer yourself. Downloading the
G-code works with no printer connected at all.

**What it needs**

- A printer profile: pick it on the Profiles tab under *Add a printer from
  OrcaSlicer's list* (brand, then printer). That adds OrcaSlicer's own print
  profiles for it and generic filaments. The bed size, start G-code and
  everything else come from that profile. The first time, the Pi downloads the
  profiles from OrcaSlicer on GitHub, for the same OrcaSlicer release the Pi
  runs, so it needs internet then. Or upload your own presets exported from
  OrcaSlicer (*File > Export > Export preset bundle*); presets that build on
  OrcaSlicer's built-in ones find their parents the same way.
- For *Send to printer* and *Send and print*: Moonraker, which most Klipper
  printers run (Qidi, Sovol's Klipper models, Voron, InfiMech TX). Enter its address in Settings, usually `http://<printer>:7125`,
  plus an API key only if your Moonraker asks for one. Send uploads the file to
  the printer's gcodes folder; Send and print also starts it.

**Settings**

Leave **Anycubic Kobra S1 compatibility** off. It's off on a new install.
Everything else on the Slice page (presets, plate, temperatures, fuzzy skin,
custom settings) works on any printer. The bed plate list is OrcaSlicer's; on a
printer with one bed type, the filament's temperature for that plate is used.

**What has been tested**

| | Status |
|---|---|
| Anycubic Kobra S1 (Rinkhals) | Used daily, printing from the phone |
| Voron 2.4 350, Qidi X-Plus 3, Sovol SV08, InfiMech TX | OrcaSlicer 2.5.4's own profiles added from the list and sliced with the real OrcaSlicer in testing. **Not yet printed**, and Send to printer not yet tried on them |
| InfiMech MX / MX Pro | Not in OrcaSlicer 2.5.4's list. They're tool changers; Pi Slicer slices with one filament, so a print would use one tool |

**Reporting a problem**

Open an issue on GitHub with your printer, the Pi Slicer and OrcaSlicer
versions (bottom of the Settings page), what you did, and the slice log (the
*Log* link on a failed job). Leave out passwords and addresses.

## Anycubic Kobra S1 extras

The next four parts need **Anycubic Kobra S1 compatibility** turned on in
Settings. With it off, none of them shows and nothing of theirs is sent.

## Level the bed first (Rinkhals printers)

The job card's **Level the bed first** box makes *Send and print* level the bed
before the print starts. A print file can't do this: the Anycubic firmware
skips leveling commands in print files. Instead, just before starting the
print, Pi Slicer signs in to the printer over SSH (built into Rinkhals) and
sets Rinkhals' own *Auto leveling when starting prints* setting, which Rinkhals
reads for every print it starts. It uses Rinkhals' standard login unless you
enter another SSH password in Settings. If the setting can't be changed,
nothing is sent. The setting stays as last set, which also applies to prints
started from Mainsail or Fluidd.

## Choosing the ACE slot (Anycubic LAN Mode)

On a printer in LAN Mode, the job card lists the ACE's loaded slots and picks
the one holding the print's material (or the slot SpoolTag says your spool is
in). *Send and print* then starts the print through LAN Mode: the printer
downloads the G-code from the Pi over a one-time link and feeds it from that
slot, leveling first if the box is ticked. Without LAN Mode, *Send and print*
falls back to Moonraker and prints with whatever is loaded.

## Flow calibration before a print

The job card's **Flow calibration first** box asks the printer to run its own
flow calibration before printing, the option the Kobra S1's screen offers. Over
LAN Mode it is `flow_calibration` in the print start's `task_settings`; on the
Moonraker path it is Rinkhals' `mqtt_print_flow_calibration` setting, both as
Rinkhals itself sends it. Not yet confirmed on a printer over LAN Mode; if the
printer refuses it, the print doesn't start and the page says so.

## ACE dryer (Anycubic LAN Mode)

The Jobs tab has an **ACE dryer** card: each ACE unit's temperature, and Start
or Stop drying with a temperature and a time (material presets fill them in).
It talks to the printer's own **LAN Mode** broker, following the protocol
notes in [anycubic-lan](https://github.com/Nino6689/anycubic-lan) (MIT). No
SSH and no printer changes. The ACE Pro is capped at 55 °C, other units at
65 °C (the ACE Pro 2's limit). If LAN Mode is off, the card says so.

## Known gaps

- OrcaSlicer 2.5 ships its built-in profiles in a packed format Pi Slicer
  can't read, so they come from OrcaSlicer's published JSON on GitHub instead
  (app/orca_library.py). Adding a printer from the list needs internet once.
- OrcaSlicer's command line never writes the plate thumbnail, so Pi Slicer draws
  it itself from the toolpaths (app/thumbnail.py) at the sizes the printer
  profile's "thumbnails" setting asks for. It's a drawing of the toolpaths, not
  OrcaSlicer's rendered model view, so it looks a little different.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt httpx pytest
.venv/bin/python -m pytest -q tests     # uses tests/fake_orca.py, no Orca needed
```

## License

Pi Slicer's own code is MIT licensed (see [LICENSE](LICENSE)).

The Docker image downloads the official, unmodified **OrcaSlicer** AppImage
from <https://github.com/OrcaSlicer/OrcaSlicer/releases> at build time.
OrcaSlicer is licensed under the **GNU AGPL-3.0**; its source code is available
at that repository, and the exact release used is recorded in
`/opt/orca/PISLICER_ORCA_VERSION` inside the image. Pi Slicer runs OrcaSlicer
as a separate program and is not affiliated with the OrcaSlicer project or
Anycubic.
