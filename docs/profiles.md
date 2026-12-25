# Getting your profiles into Pi Slicer

Pi Slicer needs three kinds of presets:

| Kind | What it holds | Example |
|---|---|---|
| **Printer** (machine) | Bed size, nozzle, start/end G-code | Anycubic Kobra S1 0.4 nozzle |
| **Print profile** (process) | Layers, walls, infill, speeds, supports | ASA high quality, PLA fast |
| **Filament** | Temperatures, flow, cooling, pressure advance | iSANMATE ASA Black |

## From OrcaSlicer

1. **File → Export → Export Preset Bundle** (or *Export Configs*), tick the
   presets you want, and save the zip.
2. Or copy the files directly from your user folder:
   - Windows: `%APPDATA%\OrcaSlicer\user\default\machine\`, `\process\`, `\filament\`
   - Linux: `~/.config/OrcaSlicer/user/default/...`
   - macOS: `~/Library/Application Support/OrcaSlicer/user/default/...`
3. In Pi Slicer: **Profiles → Upload presets**, pick the zip or a `.json`.

## From Anycubic Slicer Next

Slicer Next is built on OrcaSlicer, so its presets work too, with one extra step:
your presets inherit from Slicer Next's own built-in presets, which mainline
OrcaSlicer may name differently. Upload those built-in presets as well, so the
parents can be found.

1. Export your presets as above (Slicer Next has the same Export menu). Slicer
   Next saves them as `.anycubic_printer` and `.anycubic_filament` files: upload
   those as they are, no renaming or converting needed (they're zip bundles,
   and Pi Slicer reads them by their contents). You can also copy the `.json`
   files from its user folder under `%APPDATA%`.
2. Zip Slicer Next's built-in Anycubic presets: in its install folder (usually
   under `C:\Program Files\`), find `resources\profiles\Anycubic` and zip that
   whole folder.
3. In **Profiles → Upload presets**, tick *These are a slicer's built-in
   profiles* and upload that zip. They're kept as parents only and don't
   clutter your lists. Then upload your own presets (box unticked). The order
   doesn't matter: a preset waiting on a missing parent finishes as soon as the
   parent arrives.

If a preset can't be used, the upload report names the missing parent preset.

## What happens on upload

- Each preset is **flattened**: its parent chain is merged into one complete
  file, so the slicer doesn't need to look anything up later.
- Printer restrictions inside print and filament presets are cleared, so any of
  your print profiles can be used with any of your printers.
- Each new profile gets a **test slice** of a 20 mm cube. A failed test shows the
  slicer's reason right under the profile.
- Uploading a preset with the same name asks you to tick **Replace**; the old copy
  goes to the trash folder on the Pi (`data/profiles/trash`).

## Checking a converted profile matches your slicer

Slice the same small model in your desktop slicer and in Pi Slicer, then compare
the settings block at the end of both G-code files:

```sh
# Shows settings that differ between the two files.
extract() { sed -n '/CONFIG_BLOCK_START/,/CONFIG_BLOCK_END/p' "$1" | sort; }
diff <(extract desktop.gcode) <(extract pislicer.gcode)
```

A few lines always differ (version, file names). Anything else is worth a look.
