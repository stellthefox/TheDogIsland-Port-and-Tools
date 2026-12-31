# Terminal Commands

The in-game terminal opens with **F1**. **Tab** completes names and lists the options of each command, and `help` lists every command.

The terminal can be turned off in the pause menu (**Esc → Settings → Debug**).

## Cheats

Most commands change the game, so they only work with **Cheats** on (**Esc → Settings → Cheats**). Each story keeps its own setting.

> [!WARNING]
> Once cheats have been turned on in a story, **that story's hearts turn blue for good**, even if you turn cheats off again.

In the tables below, the **Cheat** column says which commands need it. The others always work.

## On and off

Everything that is on or off follows one rule:

- `<command> on` turns it on.
- `<command> off` turns it off.
- `<command>` alone switches it the other way.

The command then says how it stands. `true`, `false`, `1` and `0` are accepted too.

---

## General

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| help | `help` | | list the commands |
| clear | `clear` | | clear the terminal |

## Travel and position

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| map | `map <id\|name> [entry]` | yes | change map (Tab completes ids and names) |
| tp | `tp x y z` or `tp x z` | yes | teleport (with only `x z` the game puts your dog on the ground) |
| tpr / rtp | `tpr` | yes | teleport to a random valid spot in this map |
| move | `move dx dy dz` or `move <distance>` | yes | teleport relative to your current position; with one number, that far ahead of your dog (negative: behind) |
| pos | `pos` | | show and copy the current map and position |
| mark | `mark <name>` | | save the current map and position as a bookmark |
| marks | `marks` | | list your bookmarks |
| goto | `goto <name>` | yes | go to a bookmark (any map) |
| back | `back` | yes | return to where you were before the last teleport or map change |
| entries | `entries` | | list the entry points of this map |
| entry | `entry <n>` | yes | go to entry point `n` of this map |
| freecam | `freecam [on\|off]` | | detach the camera from your dog |
| | `freecam x y z heading pitch` | | put the camera at a position (heading in degrees, pitch: positive looks down) |

## World

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| time | `time` | yes | show the time of day |
| | `time hh:mm` | yes | set the time of day |
| | `time clock [on\|off]` | yes | stop or restart the clock |
| weather | `weather clear\|cloudy\|<0-1>` | yes | set the weather |
| temperature | `temperature [on\|off]` | yes | heat and cold damage (deserts, snowfields). Saved: the same switch as in Settings → Cheats |
| enemy | `enemy [on\|off]` | yes | enemies notice and attack your dog, or not |
| | `enemy vision\|range\|damage\|speed <multiplier>` | yes | how far they notice your dog, how far they chase, the damage of their hits, their speed (1 = original) |
| | `enemy effect poison\|paralysis\|both\|off [chance]` | yes | a chance of poisoning or paralysing with a hit |
| | `enemy roam [on\|off]` | yes | enemies wander the map |
| | `enemy reset` | yes | everything back to the original |

Changes made with `enemy` last until the game closes.

## Finding things

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| scents | `scents [on\|off\|common\|special] [active\|all]` | yes | show where items are buried: a glowing circle over the exact area where your dog can dig each one up (orange = common items, blue = quest items, purple = a quest item's scent trail). `active` (default) = what is buried now, `all` = every item the map holds at any point of the story |
| bugs | `bugs [on\|off]` | yes | show the insects of this map: a green circle over each one that is out now, a red one (with the hours it comes out) over each one that is away at this hour |
| | `bugs list` | yes | every insect of this map with its hours |
| fish | `fish` | yes | what can bite at this map's fishing spot and the chance of each fish, with the sizes; while fishing, also which fish is on the hook |
| | `fish table [on\|off]` | yes | standing by a fishing spot, a table of what can bite there and how long a bite takes |
| | `fish notice [on\|off]` | yes | a notice tells which fish took the bait |
| | `fish where` | yes | the maps with a fishing spot |

## Characters

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| summon | `summon <name\|id> [animation] [count]` | yes | bring a dog or creature, as many as you like (Tab lists them) |
| | `summon <name\|id> [animation] x y z [rotation]` | yes | bring it to a position, facing a direction |
| | `summon list` | yes | list who can be summoned |
| anim | `anim [list\|next\|prev\|off\|<code>]` | yes | make the nearest summoned character play one of its own animations |
| prop | `prop <model\|package file> [scale [x y z]]` | yes | an object for pictures: one of the game's item models (by number) or the model of another package; in photo mode you can move and turn it |
| despawn | `despawn [all]` | yes | remove the nearest summoned character or object (or all of them) |

Summoned characters and objects vanish on a map change. The ones brought while photo mode is on vanish when you leave it.

## Your dog

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| bones | `bones [amount]` | yes | show or set your bones (0-999) |
| item | `item <name\|number> [count]` | yes | add items or accessories to your bag (Tab lists all of them) |
| wear | `wear hat\|glasses\|other <number\|name\|none>` | yes | change your dog's accessories (not saved) |
| | `wear reset` | yes | back to what your dog really wears |
| breed | `breed <model\|name> [color]` | yes | change your dog's breed (not saved) |
| | `breed reset` | yes | back to your dog's own breed |
| quicksave | `quicksave` | yes | save the game right here. One quick save per story, replaced each time; on Continue it is the green one, and loading it puts your dog back on this spot |

## Photo mode

Photo mode also opens with **F3**. Its keys are at the end of **Settings → Keyboard and mouse** and **Settings → Controller**.

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| photo | `photo [on\|off]` | | photo mode: free camera and a panel (zoom, focus, time, weather, filter, size, grid) |
| | `photo hud [on\|off]` | | show or hide the HUD |
| | `photo freeze [on\|off]` | | freeze or unfreeze the characters |
| | `photo grid [on\|off]` | | a grid to frame the picture |
| | `photo bg [on\|off\|green\|blue\|magenta\|transparent\|#RRGGBB]` | | only the characters, over a color or over nothing (a PNG with real transparency) |
| | `photo shot [scale] [name]` | | save a PNG in `Screenshots/`; with a scale, a high-resolution picture |
| | `photo zoom <1-4>` | | zoom |
| | `photo filter <name>` | | a color filter |
| | `photo focus dog\|center\|<distance>\|off` | | depth of field: focus on your dog, the middle of the screen, a distance, or off |
| | `photo blur <0-1>` | | how blurry the out-of-focus areas get |

## Sound and music

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| bgm | `bgm <number\|name> [once\|repeat\|map]` | | play a track in place of the map's music. `once` (default) = at the end the map's music comes back; `repeat` = again and again until `bgm stop`; `map` = again and again until another `bgm` or a map change |
| | `bgm stop` | | back to the map's music |
| | `bgm list` | | list the tracks, your own in `Mods/Music` included |
| playsound | `playsound <bank> <program>` | | play a sound effect of the loaded banks |
| | `playsound <name>` | | play a named sound or jingle |
| | `playsound list` | | list the sounds |

## Mods

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| skins | `skins` (run it twice) | | list the textures of your dog, the characters on screen and their accessories, for `Mods/Character` |
| cutscene | `cutscene` | yes | the last cutscene that played: its number, who appears in it, and its file in `Mods/Cutscene` to swap them (see `Mods/Cutscene/README.txt`) |
| | `cutscene list` | yes | every cutscene of the game, with its number |
| | `cutscene play <number>` | yes | watch a cutscene now (it ends as in the story: the map and the time of day may change) |
| dialog | `dialog` | | show the line on screen (or the last one) |
| | `dialog edit <new text>` | | change its text; it shows like that every time. `#n#` starts a new line, `#red# ... #black#` colors words, `#name#` is your dog's name |
| | `dialog name <name>` | | change the speaker's name for this line only |
| | `dialog reset` | | restore the line |

## Story

These are meant for testing and for studying the game. Changing the story's state can leave a save in a state the game never expected: keep a backup.

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| story | `story` | | story progress: stage, chapter, quest, level, bones |
| quests | `quests` | | the quests that have started or finished |
| vars | `vars` | | list the script variables |
| var | `var <name>` or `var <name> <index>` | yes | show a script variable (Tab lists them) |
| | `var <name>[index] <value>` | yes | set a script variable |
| events | `events [group] [all]` | | the events of a group and their state (default: this map's) |
| | `events loaded` | | the events this map can run |
| | `events groups` | | list the groups |
| event | `event <group> <number>` | yes | run an event script (cutscene, dialogue, quest step) |
| eventtp | `eventtp <group> <number>` | yes | go to an event's place |
| state | `state save <name>` | yes | keep a snapshot of the story's state |
| | `state load <name>` | yes | restore a snapshot |
| | `state list` | yes | list the snapshots |
| | `state card <slot 1-4> [file]` | yes | load a save slot |

## The developers' debug menu

The game's developers left their own debug menu inside the game. It is off by default: turn on **Debug menu** in **Esc → Settings → Debug** and restart the game.

| Command | Syntax | Cheat | What it does |
|---|---|---|---|
| devmenu | `devmenu [on\|off]` | yes | the debug menu; L1/R1 change screen |
| | `devmenu screens` | yes | list its screens |
| | `devmenu screen <name>` | yes | go to a screen |

> [!WARNING]
> The debug menu changes the real game data: what you change with it **can end up in your save**.
