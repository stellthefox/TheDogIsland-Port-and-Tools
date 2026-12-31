# The Dog Island - asset extractor

Extracts the game's assets from **your own** copy of The Dog Island (USA, SLUS-21551) disc image.
Nothing from the game is included here.

**Some 3D models and animations might be broken. Not all of the extraction issues have been completely resolved yet**

## Setup

1. Install Python 3.10 or newer.
2. In this folder: `python -m pip install -r requirements.txt`
3. Optional: a recent **FFmpeg (8.0 or newer)** in the PATH, or `ffmpeg.exe` next to `extract_assets.py`.
   Without it everything still works except 13 cutscene sound clips (CRI AHX audio).

All extraction code is contained in `extract_assets.py`.

## Use

```
python extract_assets.py
```

Or double-click `extract.bat` (installs the requirements, then runs the extractor). You can also drop your `.iso` on it.

The extractor asks for the ISO path, then one yes/no question per category (images, sounds and music, videos,
3D models). If you chose sounds or models, it finally asks whether to **keep duplicate files**:

- **no** (default behaviour): identical sounds and textures are saved once; `Sounds/index.tsv` lists every name that
  points to each sound file.
- **yes**: a copy under every name the game uses it with (sounds: ~505 files instead of ~292, about 20 MB more;
  model textures: also saved under every original path they appear in).

You can also pass the ISO path as an argument:

```sh
python extract_assets.py "The Dog Island.iso"
```

Naming a category skips the questions and extracts only what was named (the options combine):

```sh
python extract_assets.py "The Dog Island.iso" --images --sounds
python extract_assets.py "The Dog Island.iso" --all
```

All output is written to `extracted` next to the script:

| Category | Output | Size | Measured time |
|---|---|---|---|
| Images | `extracted/Icons`, `extracted/Interface`, `extracted/Particles` (PNG) | 48.69 MiB | 8 s |
| Sounds and music | `extracted/Sounds`, `extracted/Music` (WAV) | 670.77 MiB | 40 s |
| Videos | `extracted/Videos` (MP4) | 11.82 MiB | 7 s |
| 3D models | `extracted/accessories`, `breeds`, `characters`, `creatures`, `maps`, `unnamed` (GLB) | 6.37 GiB | ~20 min |
| Model textures | `extracted/originals` (deduplicated PNGs unless duplicates are kept) | 36.76 MiB | Included in 3D export |

Full export measured on this machine: **20 min 42 s**, **7.12 GiB** total,
with all supported animations. Times vary by hardware. MiB/GiB use powers of 1024.
Model times: accessories 2 s; breeds 18 min 15 s; characters 16 s; creatures 45 s;
maps approximately 20 s; unnamed 9 s. Texture generation is included in those times.
Some material references had no recovered texture: 52 in characters, 52 in
creatures, and 7 in unnamed; those models were still exported.

| Option | Effect |
|---|---|
| `--images` | Extract images without questions. |
| `--sounds` | Extract sounds and music without questions. |
| `--videos` | Extract videos without questions. |
| `--all` | Extract everything without questions: images, sounds, videos and 3D models. |
| `--models` | Extract 3D models without questions. |
| `--model-group NAME` | Select `accessories`, `breeds`, `characters`, `creatures`, `maps` or `unnamed`. Repeat for multiple groups. |
| `--model TEXT` | Filter by part of the model name, source name or map number. |
| `--limit N` | Process at most N models/maps in total. |
| `--animation-limit N` | Include at most N animation clips per model; 0 means none. |
| `--no-animations` | Omit animations. |
| `--no-textures` | Omit embedded and separate textures. |
| `--textures-only` | Export separate PNG textures without GLBs or animations. |
| `--night` | Maps as at night: their night lights in place of the day ones. |
| `--list-models` | List the selection without writing files. |
| `--out FOLDER` | Write to another folder instead of `extracted`. |
| `--duplicates` | Keep duplicate sounds/textures (a copy under every name the game uses them with). In the interactive mode this is asked instead. |

### Maps

A stage is made of layers, and each map's GLB has one node per layer the game shows:

| Node | What it is | How it is exported |
|---|---|---|
| `NNNN` | the ground, buildings and everything solid | opaque; a picture's alpha only cuts holes |
| `NNNN_t` | what blends over it: shadows, the soft edges between two grounds | blended by alpha |
| `NNNN_a` | what the game adds to the screen: water, sparkles | blended, its brightness turned into alpha |
| `NNNN_y` | lights: lit windows, lamps, the fire's glow | as `_a`. Indoors always; outdoors only with `--night` |
| `NNNN_h` | the day's own extras | as `_a`; left out with `--night` |
| `NNNN_sea` | not from the game: a dark blue-green plane under the water | see below |
| `Innn_n` | the objects placed on the map (trees, grass, fences...) | by each picture's own alpha |

Things to know:

- **Water** is drawn by the game in two passes over the same triangles: one picture only masks, the other is added
  through it. The GLB has one material for both, named after the second picture.
- **The sea has nothing under it** in a map's file: the game shows the lower half of its sky there. The export puts
  a plane of that color (`NNNN_sea`) below the map so the water looks like water. Delete it if you bring your own sky.
- **glTF has no additive blending.** The added layers come out as ordinary transparency that gives the same picture
  over dark things and a slightly darker one over bright things.
- **The glow** around lit windows and lights is an effect the game applies to the whole picture. The layers that
  only mark what glows (`_hdr`, `_hdd`, `_hdl`) are not exported.
- **Vertex colors** carry the map's painted light and shade (`COLOR_0`, in linear light as glTF asks).
- Some decorations exist in the file but the game only shows them at some point of the story (Puroro Town's
  festival tent, for example): they are exported with everything else.
- A map that was already exported is skipped: delete its GLB to export it again.

### Texture paths

Separate model textures follow the `original` paths in the Character catalogs, for example:

- `extracted/originals/acce/1001/tex04/00_t.png`
- `extracted/originals/chara/000/000_0/00_01.png`

Run `python extract_assets.py --help` to see all options.
