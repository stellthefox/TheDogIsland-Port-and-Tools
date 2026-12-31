# The Dog Island Native Port Tools

An unofficial native Windows port of the **USA PlayStation 2 version of The Dog Island (`SLUS-21551`)**, with tools for extracting and modding its assets.

**Current version: 1.0.1**

> [!TIP]
> ## Join the Discord
>
> The port has its own Discord server: **[discord.gg/PgjvrSPvmZ](https://discord.gg/PgjvrSPvmZ)**

> [!IMPORTANT]
> ## Disclaimer
>
> This repository **does not contain or distribute any original assets, game files, copyrighted data, or a copy of The Dog Island**.
>
> The project only provides the tools and code required to:
>
> - Extract assets from a user-provided copy of the game.
> - Recreate and emulate parts of the original game's runtime behavior.
> - Run the supported PlayStation 2 version natively.
>
> You must provide your own copy of the **USA PS2 release of The Dog Island — `SLUS-21551`**.
>
> Other regional releases or revisions are not currently supported and will not work.

---

## What the Port Adds

- Native rendering at higher resolutions, with anti-aliasing, smoother models and texture filtering.
- Keyboard and mouse, gamepads and the Wii Remote, all with rebindable buttons. The on-screen button icons follow the device you are using.
- A pause menu (**Esc**) with every setting, changeable while you play.
- Save profiles, quick saves, and save import from PCSX2.
- A photo mode (**F3**): free camera, poses, depth of field, transparent background and high-resolution pictures.
- A title screen that shows your own dog and the place where you last saved.
- Mods: character skins, accessories and breeds, texture replacements, cutscene cast swaps and custom music.
- An in-game terminal (**F1**) with tools and cheats.

---

## Included Tools

### Native Port

Distributed as:

```text
release.zip
```

This contains everything required to run the native port, except the game itself.

### Asset Extraction Tool

Located in:

```text
assetTool/
```

A Python-based tool used to extract assets from your own copy of the game, for example to make texture or character mods.

The port does not need it to run. No original game assets are included in this repository.

---

## Basic Setup

1. Obtain your own copy of the **USA PS2 version of The Dog Island (`SLUS-21551`)** as an `.iso` file.
2. Extract `release.zip` to a folder of its own.
3. Launch `TheDogIslandPort.exe`.
4. The first time, the game asks for your `.iso` file. Select it.
5. Open the pause menu with **Esc** to change graphics, controls and everything else.
6. Have fun!

Your choices are kept in `settings.json`, next to the game. A `config.toml` from an older version of the port is converted automatically.

---

## Controls

The port supports three ways to play:

- **Keyboard and mouse**
- **Gamepad**
- **Wii Remote**

Every button can be changed in the pause menu (**Esc → Settings**). The button icons shown by the game follow the device you used last, including in the Tips book.

---

## Cheats and the Terminal

The in-game terminal opens with **F1**. Without cheats it only has commands that change nothing in the game, such as the photo mode's.

Cheats are turned on in the pause menu (**Esc → Settings → Cheats**), and each story keeps its own setting.

> [!WARNING]
> Once cheats have been turned on in a story, **that story's hearts turn blue for good**, even if you turn cheats off again.

No cheating in speedruns. 🙃

For the full list of terminal commands and cheats, see:

```text
COMMANDS.md
```

---

## Mods

Mods live in the `Mods/` folder of the extracted release:

```text
Mods/
├── Character/            skins, accessories and breeds of your dog and of each NPC
├── TextureReplacement/   replacement textures for the game's HUD, menus and maps
├── Cutscene/             swap who appears in a cutscene (see its README.txt)
└── Music/                your own music for the maps (see its README.txt)
```

Each folder has a guide file or README explaining what goes where. Mods can be turned off in the pause menu (**Esc → Settings → Mods**).

---

## Importing Your Save

Existing save files from **PCSX2** can be imported into the native port.

### PCSX2

Extract the following save folder from your PCSX2 memory card:

```text
BASLUS-21551WANCO
```

Then copy the entire folder directly into:

```text
saves/
```

inside the extracted release directory.

The resulting structure should look like:

```text
saves/
└── BASLUS-21551WANCO/
```

inside the extracted release directory, then start the game. It is converted automatically; the original file, and any save that was already there, are moved to a `backup` folder.

> [!NOTE]
> It is recommended to keep a backup of your original save before importing or modifying it.

---

## Repository Structure

```text
.
├── assetTool/
│   └── Python asset extraction tool
│
├── release.zip
│   └── Native port release
│
├── README.md
├── COMMANDS.md
└── KNOWN_ISSUES.md
```

---

## Supported Game Version

Currently supported:

```text
The Dog Island
Platform: PlayStation 2
Region: USA
Serial: SLUS-21551
```

No support for other versions.

---

## Future Plans

There are several things I would like to add or improve as development continues.

### Modding API

The port already loads character, texture, cutscene and music mods. The next goal is a proper **modding API and editor**, making it possible to create new missions, cutscenes and maps without having to modify the port itself.

### Stability and Compatibility

Continue improving the native port until the game is as **stable, functional and faithful to the original experience as possible**.

This includes fixing remaining crashes, rendering issues and other problems documented in `KNOWN_ISSUES.md`.

### The 20th Anniversary

I also have something special planned for **The Dog Island's 20th anniversary**.

What exactly?

You'll have to wait and see. 🙂

---

## Use of AI

AI assistance was used throughout the development of this project. In the interest of transparency, this is what it was used for:

- **Large-scale bug hunting:** automated test runs that visit every map, replay events and cutscenes from different points of the story, compare pictures and read the logs, so problems are found before players find them.
- **Organizing files and functions:** naming and documenting the thousands of functions recovered from the original game, keeping the code base and its notes consistent
- **Writing and reviewing code:** implementing features and fixes for the port and its tools, under human direction.

---

## Credits

- **Development:** StellTheFox
- **Beta testers:** Frye, Humbloom, Moh4wk, Remi and Winter Doggo
- **Special thanks:** xMcacutt
- **Explained the mysterious bug:** Winter Doggo
- **Input icons:** Kenney (kenney.nl)

---

## Legal Notice

The Dog Island and all original game content, trademarks, characters, models, textures, audio and other copyrighted materials belong to their respective owners.

This project is an independent technical project and does not distribute the original game or its assets.

Users are responsible for obtaining and using their own game data in accordance with the laws applicable to them.
