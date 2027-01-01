# ![](https://raw.githubusercontent.com/scanmem/scanmem/main/gui/GameConqueror_48x48.png) GameConqueror

Game Conqueror is a graphical game cheating tool under Linux; a frontend for scanmem.


## Requirements

```
libscanmem (latest version)
Python (2.x / 3.x)
PyGObject
GTK+ 3
policykit
capstone 4 or 5 (optional, for the opcodes in the memory editor; its Python bindings are not needed)
```

## Usage

The interface is similar to the Windows-only Cheat Engine.

- Select the process of the game by clicking the computer icon at the top left
  * The "Applications" tab has only applications and games. The "Processes" tab has everything
  * The list is kept updated while it is open
  * The filter also searches the full command which is shown when hovering over a process
  * Look in the "Processes" tab if a game is missing, e.g. because it is run by a script or Java
- A message appears when the selected process exits. Its locked values and scripts are turned off, but the scan results stay visible for reference
  * Click "Attach" in the message when the program is running again. This resets the scans in all tabs
- Enter a value to search in the Value entry, then press Enter or the scan buttons
  * Check supported syntax by clicking the help icon next to the 'Value' input
  * Choose how to compare with "Scan Type". More types are available after the first scan, e.g. "Increased value"
  * "Value between..." shows a second Value entry. Both limits are included
  * With "Exact Value" the full search syntax can be used in the Value entry, e.g. `> 5`
  * Choose the data type and the search scope before the first scan. The memory regions that will be scanned are shown below the scope
  * "Start" and "Stop" limit the scan to a range of addresses. Both addresses are included. Click "Choose region..." to set the range to memory regions of the process
  * Regions that a previous scan could not read are shown in a warning color in that list, with the status "Not readable"
  * The range goes back to all addresses when another process is selected because memory addresses usually change when a game is restarted
  * Click the help icon next to the data type for an explanation of each type and its other names
  * Number of matches will be shown in 'Found: XX' at topleft
  * Matches will be displayed in the left list if there are not too many
  * Values that changed since the last scan are shown in bold red. They go back to normal if the old value returns
- Click "Undo scan" to go back to the matches from before the last scan, e.g. after a typo
  * This can be repeated, with a separate history for each tab. There is no redo
  * After very large scans the oldest steps are dropped to save memory. The last scan can always be undone
- Use tabs to search for several values at once
  * Each tab has its own matches, scan type, data type, search scope, and address range. The process and the list below are shared
  * Open a tab with the '+' button or Ctrl+T, and close it with its 'x' or Ctrl+W
  * Rename a tab with a double-click, its context-menu, or F2
  * Drag a tab to move it. Switch tabs with a click or Ctrl+PageUp/PageDown
  * Selecting another process clears the matches in all tabs
- Add a candidate address to the list below by double-click on it or use the context-menu
- There you can edit the description and the value. Check the box in the "Active" column to lock the value
- To copy the address of an entry in the cheat list, click it in the "Address" column and press Ctrl+C
- Use "Scan near this address" in the context-menu of the cheat list to find related values, e.g. other items of an inventory
  * Choose a distance. This opens a new tab with "Start" and "Stop" filled in, so you only have to enter the value and start the scan
  * If several entries are selected, the range goes from the first address to the last one, with the distance added on both sides. Entries without a readable address are ignored
  * The data type is selected as well if all selected entries have the same one. Signed and unsigned types of the same size count as the same
- Use "Browse this address" in the context-menu of both lists to open the memory editor
  * The address and the bytes of the value you opened it for stay highlighted, so you can find your way back
  * The upper table has the opcodes. It only moves to an address if there is code
  * Click a byte or character and type to change it. A byte is written after its second digit, or when you press Enter or move away
  * "Display" at the top right changes how the bytes are displayed. Numbers are written when you press Enter or move away
  * Changes are shown in red until the process has the new value. Press Escape to drop them
  * Memory that is not writable cannot be changed. The access is shown above the table, e.g. `rw-p`
  * Select bytes with the mouse or Shift and copy them with Ctrl+C
  * Click an address to fill it in below, then choose its type and add it to the cheat list
  * If you opened it for a pointer in the cheat list, addresses in the same memory region are shown as e.g. `P->2851fb36c` and are added as pointers too. Only their last offset is different. Hover over the address to see its offsets. Remove `P->` to add the plain address
- Add a cheat table of Cheat Engine (`.ct`) to the cheat library with "Add file" or Ctrl+O, then double-click it to load it
  * Select the process of the game, then check the box of a script in the "Active" column to enable it. Uncheck it to disable it again. A spinner replaces the box while the script is loading
  * Scripts that are still enabled are disabled when you close Game Conqueror
  * Change the values below a script like any other value. Values with a list of choices show their names
  * If a setting of a script can only be turned on or off, use the box in the "Active" column. Its value is not shown, and the box is disabled until the script is enabled
  * Groups only have a checkbox if it also enables or disables the entries below them. Settings of a script with a list of other choices have none because only you change them, so there is no need to lock them
  * Values show `??` until their script is enabled and the game has loaded what they belong to
  * If a script is made for another version of the game, a message lists what was not found. Nothing is changed in the game then
  * Drag entries to move them or to put them into a group
  * Press Delete to remove the selected entries. Ctrl+Z brings them back to their old place together with the entries below them. Press it again to undo earlier removals. This is possible until you load another file or start a new list
  * Save the list with the "Save" button or Ctrl+S. "unsaved changes" is shown next to it while there is something to save. Values and locks do not count, since the game changes values too
  * The extension of a file decides its format. A `.json` file always stays JSON and a `.ct` file stays a cheat table. New lists are saved as `.json`, except for those that have the contents of a `.ct` file
  * Cheat Engine can open `.ct` files too. To get one from a `.json` file, use "Export" in the cheat library and end the name with `.ct`. This also works in the other direction. The notes, the version, the store and the dates are in additional elements of the file (`GameConqueror` and `GameConquerorNotes`)
  * In `.json` files, every address is an object in `cheats` with the properties `description`, `address`, `type`, `value` and `notes`. Strings and byte arrays also have their `length` in bytes. Addresses are saved as hexadecimal text, e.g. `"285645a6c"`, or relative to a program or library, e.g. `"GameAssembly.dll+5C586C8"`. Pointers also have `offsets`, e.g. `["B8", "0", "90", "60", "2C"]`, in the same order as in "Change address...". Names without a known extension are in quotes, e.g. `"\"game\"+1A2B"`. The value is `null` if it could not be read. `metadata.version` is the version of this format. It is `3` if the file has anything from the next point and `2` if not. `metadata` also has the `note` of the file and the times when it was `created` and `updated`. Files of older versions can still be opened
  * Scripts in `.json` files are objects in `cheats` with the `type` `script` and their code in `script`. Groups have the type `group`. The entries below another one are in its own `cheats`. The Lua code of the file is in `lua`, and its symbols are in `symbols` with a `name` and an `address`. Addresses and offsets can also use symbols, e.g. `"gold+4"`. Everything else from a cheat table, such as colors, options, lists of choices and hotkeys, is in `cheat_engine` as objects with `name`, `attributes`, `text` and `children`
  * The `executable` property has the name and base address of the selected process. They are kept if no process is selected while you save. Its `version` is the version of the game, which can be entered in the cheat library. If that is empty, a text is saved that reminds you to add the version before you distribute the file. Its `store` is where the game comes from: `amazon`, `battlenet`, `ea`, `epic`, `gog`, `itch`, `microsoft`, `steam`, `ubisoft` or `other`. It is left out if no store was chosen
- Click "Cheat library" to show the saved lists next to the main window
  * New lists are saved in `~/.local/share/gameconqueror/cheats/`, in a folder with the name of the selected program. The files belong to the user who started Game Conqueror, not to root
  * Double-click a file to load it. The loaded one is marked with a check mark
  * If no process is selected or the selected one has exited, loading a JSON file also selects the running program that is named in the `executable` property of the file. This needs version 2 of the format
  * If you attach to another program while a file is open, you are asked whether to start a new list. If you keep the list, "Save" still writes to the open file
  * The files of the selected process are highlighted
  * To edit the name, the version or the note of a file, select it and click the cell again, press F2, or use the context-menu. This changes the file immediately
  * Set the store of a file in the same way or with "Set store" in the context-menu. The versions of a game from different stores often need different cheats. Choose the store that the game was bought from, also if another launcher starts it, e.g. Epic Games or GOG for games in Heroic. This is the same for Linux and Windows games. Choose "Other" for games that are not from any of the stores
  * The version and the store of the game are detected when you select its process, and are shown next to its name. Saving the cheat list fills them in if the file does not have them yet. Saving never changes what you entered yourself
    * "Fill metadata" in the cheat library writes them to the selected file immediately. It can be used when a process is attached and a file is selected. It asks before it replaces a version or a store, and before it uses a process that is not the program of the file
    * The version comes from the files of the game (Unity, Unreal Engine, Godot, Source, Ren'Py, Electron or the properties of the Windows program), or from Heroic, Legendary or the installer of the store
    * Steam does not know the version of a game. If the game does not tell it either, the number of the Steam build is used, e.g. `build 27227031`. It is a different one after every update
    * Some games cannot be recognized, e.g. those with encrypted files. Enter their version in the library
  * Files that do not name their program, e.g. most tables of Cheat Engine, are listed first under "No executable". Drag a file to another group to move it there, or use "Set executable" in the context-menu. Both save the name of the program in the file and move it to the folder of that program. "Use currently attached process" in the dialog enters the name of the selected process. If the name is empty, the file goes back to "No executable"
  * "Set executable" does not move a file that is not saved in your library, but "Import" then copies it to the right folder. Dragging such a file to a group imports it into that group
  * "Add file" (Ctrl+O) lists files from other places without loading them. They can also be dropped on the cheat list or on the library. They stay where they are until "Import" copies them to the library
  * "Export" saves a copy of the selected file somewhere else. The file is converted if you change the extension of the name to `.json` or `.ct`. JSON files made from a cheat table have no values until you save them while the game is running. The other possible addresses from "Find permanent address..." are not exported
  * "Edit Lua" opens the Lua code of the selected file in place of the library. "Save changes" writes it to the file. If the file is loaded, this is the same as "Lua code of the table..." in the cheat list. Both `.ct` and `.json` files can have Lua code
  * "Edit raw text" opens the whole file as text. If the file is loaded, the cheat list is loaded again after you save the text. JSON files that consist of a single line are split into several lines
  * Press Escape or click the empty space of the list to deselect the file. Escape also deselects the rows of the cheat list
- The "Address" column of the cheat list shows if an entry can still be found after the game was started again
  * `GameAssembly.dll+5C586C8` is relative to a program or library, so it stays valid until the game is updated. Addresses that belong to one are added like this automatically
  * `P->2851fb36c` is a pointer. The number is the place where it points to now. `P->??` means that it leads nowhere at the moment, for example because the game has not loaded the object yet
  * `2851fb36c` is a fixed address in memory that the game allocated. It is probably wrong after a restart
  * Point at an address of the first two kinds to see its definition and its current address
- Use "Find permanent address..." in the context-menu of the cheat list to keep a value after a restart of the game
  * This is for entries with a fixed address. The search starts immediately and has no settings. The game can keep running
  * Then close the game, start it again and load your save. The window notices this, attaches to the game and asks for the value that the game shows now. This removes the addresses that only worked by chance
  * The window asks for more restarts until one address is left or a restart removes none. Several addresses can be permanent, so at least two restarts are needed to accept more than one. Change something between the restarts if you can, such as the save that you load. This removes addresses that only work in some situations
  * If no address has that value even though it is right, choose "Search more thoroughly" or "Start over". Scan for the value again and use "Find permanent address..." on the new entry. That search is then a thorough one
  * If several addresses have that value, change it in the game and enter the new one
  * The entry only gets the new address after this check. If no address has the value, or if you cancel, it keeps the old one
  * "Use the best one now" ends this early with the most likely address. It may stop working after a restart
  * The other possible addresses are kept with the entry, up to 1000 of them. If the address stops working, use "Find permanent address..." on the entry again. This checks the others without a new scan
  * Save the cheat list to keep the address and the other possible ones. Changing the address by hand removes the others
- Use the context-menu of the cheat list to create scripts and groups, to edit a script or to make a pointer with "Change address..."
- "Lua code of the table..." in the same menu opens the code in place of the cheat library
  * "Save changes" puts the code into the cheat list and asks whether to run it. Save the cheat list to write it to the file
  * "Reset changes" goes back to the code that was saved last. Ctrl+Z undoes this too
  * Ctrl+Z undoes a change, and Ctrl+Shift+Z or Ctrl+Y redoes it. This also works in the window of "Edit script..."
  * Press Escape or click the cross to return to the library. Unsaved code stays there if you hide the panel with "Cheat library"
- "Manually add an entry" also takes symbols, places in a file such as `game.exe+1A2B`, and offsets for pointers. It shows the address that they lead to. Hexadecimal numbers are converted to upper case, and names keep their case
- Click the settings icon at the top left to choose the theme, the language, and the columns of both lists
  * Check the columns to show. Drag them or use the arrow buttons to change their order. "Address" and "Value" are always shown first
  * "Previous" is the value during the last scan
  * "Value (hex)" adds a column to the cheat list. It can be edited like "Value" but only takes hexadecimal values that fit the data type. Floats are shown as the bits in memory

## Cheat tables

Scripts are changed into machine code by Game Conqueror itself and are written into the memory of the game from the outside.
Nothing is started inside Wine, so its version does not matter.

| | Supported | Not supported |
|---|---|---|
| Programs | 32-bit and 64-bit x86, native or in Wine and Proton | Other processors |
| Values | Integers, floats, UTF-8 strings, arrays of bytes, pointers, drop-down lists | Unicode strings, bits, custom types |
| Scripts | `aobscan`, `aobscanmodule`, `aobscanregion`, `assert`, `alloc`, `globalalloc`, `dealloc`, `label`, `define`, `registersymbol`, `struct`, `readmem`, `reassemble`, `db` to `dq`, `{$lua}`, `luacall` | `createthread`, `loadlibrary`, `include`, `loadbinary`, `{$c}`, `{$try}`, kernel commands |
| Lua | Calculations, memory, symbols, timers, messages, entries of the list, `autoAssemble`, `openProcess` | Files, programs, windows, Mono, the debugger |

- Entries that are not supported stay in the list and are kept when you save
- Hotkeys and forms are also kept but have no function
- The Lua code of a table is checked before any of it runs. If it uses anything else, it does not run at all, and a message shows what is missing. Otherwise you are asked first
- Only enable scripts that you trust. A script changes the code of the game, and could make it do anything that the game itself can do

## Screenshot

![](https://raw.githubusercontent.com/scanmem/scanmem/main/gui/screenshot.png)

## Authors

WANG Lu            <coolwanglu(a)gmail.com>
Andrea Stacchiotti <andreastacchiotti(a)gmail.com>

## License

GPLv3
