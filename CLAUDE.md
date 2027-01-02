# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Native Python 3 / GTK4 / PyGObject desktop app (no libadwaita) for Kali Linux (Xfce, X11): a macOS-style Finder, Quick Look and Spotlight in one process. UI strings, docstrings, comments and commit messages are in French; keep it that way.

## Commands

```bash
./setup.sh                                   # apt dependencies (uses sudo) + user .desktop launcher
python3 main.py                              # Finder + Spotlight ready in the background
python3 main.py --finder --path ~/Documents
python3 main.py --spotlight                  # toggles Spotlight; keeps the app resident
python3 main.py --quit                       # stops the running instance

python3 -m pytest -v
python3 -m pytest tests/test_file_ops.py::test_split_filename_stem_suffix
python3 -m compileall -q -x '\.git' .        # the only code check CI runs

bash packaging/build-deb.sh 1.0.0            # -> dist/fila_1.0.0_all.deb
./install.sh [--raccourcis] [--par-defaut]   # user install in ~/.local (a copy), optional GNOME shortcuts
```

- No linter or formatter is configured.
- Run pytest as `python3 -m pytest` from the repo root: tests import the root modules directly, and this puts the root on `sys.path`.
- The app is single-instance (`APP_ID` in `main.py`). If an instance is already running, a new `python3 main.py` only forwards its arguments to it, so run `--quit` first or your code changes won't be loaded.

## Release and packaging

- **Every push to `main` publishes a GitHub release** (`v1.0.<run_number>`) containing the `.deb`. CI does not run pytest, so run it before pushing.
- `build-deb.sh` ships only root-level `*.py` files, `style.css`, `icons/**/*.svg`, `fila.desktop` and `fila-indexer.service`. Modules in a subdirectory or other asset files need a change to that script.
- System dependencies are listed in three places: `setup.sh`, the `Depends`/`Recommends` fields in `build-deb.sh`, and the README. Only Python, PyGObject and GTK4 are hard dependencies; everything else (send2trash, poppler, ffmpeg, git, gvfs, rclone, python3-xlib) is optional and the code must degrade gracefully without it.
- CI runs `fila --help` without a display, which is why `main()` handles `--help` before starting GTK.

## Architecture

The app is called Fila (formerly Kali macOS Suite; the repo directory keeps the old name). `APP_ID`, the installed `.desktop` file and the icon must share the name `org.kali.Fila`, or GNOME shows a generic icon. `app_paths.py` defines the config and data folders and migrates the old config folder.

When an instance is running, `main.py` forwards the command line before importing GTK (`forward_to_running()`), which keeps it fast: keep heavy imports below that block. The installed launcher (`fila.sh`, used by `install.sh` and `build-deb.sh`) goes further for `--spotlight` and `--finder`: it triggers the `app.spotlight` or `app.finder` action of the running instance with `gapplication action` (never `gdbus`, which corrupts byte-string arguments), without starting Python, and falls back to `main.py`. `--background` (session autostart set by `install.sh --raccourcis`) prepares Spotlight without showing a window. Files and URIs passed by other apps (`fila %U`, or D-Bus `org.freedesktop.FileManager1`) go through `resolve_target()` and `FilaApp._open_targets()`, which opens tabs instead of replacing the current one; the D-Bus name is only owned when Fila is the default file manager. GNOME gives shortcut commands no activation token, so `_raise_finder()` remaps the window on Wayland to get focus.

`FilaApp` (`main.py`) owns at most one `FinderWindow` and one `SpotlightWindow` and connects them through constructor callbacks; the two windows never import each other. Closing the Finder quits the app unless it is resident (`--resident` or `--spotlight`). A running copy, archive or pull (`FinderWindow.is_working`) is left to finish first. Detect a closed window with `close-request`, never `destroy`: GTK only emits the latter once Python drops its last reference, and a destroyed window that is presented again can no longer be closed.

Layers:
- **UI**: `finder_window.py` is the Finder controller, with two mixins that use its state: `finder_menus.py` (menu model and context menu) and `finder_integrations.py` (Git, servers, Drive). `finder_views.py` holds the views, which only report events through callbacks; `finder_dialogs.py` the secondary windows (`MacDialog` is the base for every dialog). `quicklook.py` and `spotlight_window.py` are separate windows.
- **Logic**: `file_model.py` (`FileItem`, enumeration, `arrange_items` for sorting and grouping, undo), `file_ops.py`, `file_extras.py`, `file_tags.py`, `trash_store.py`, `app_settings.py`, `gio_location.py`, `spotlight_index.py`, `calculator.py`. `file_extras.py`, `file_tags.py`, `trash_store.py`, `app_settings.py` and `spotlight_index.py` contain no widget code and are unit tested.
- **Integrations**: `git_integration.py`, `network_gvfs.py`, `gdrive_rclone.py`, `x11_window.py`.

### Settings, actions and shortcuts

`AppSettings` validates and persists every preference and notifies listeners. Menus, switches and shortcuts only call `settings.set()`; `FinderWindow._on_setting_changed` and `FilaApp._apply_theme` react. A new preference needs an entry in `DEFAULTS` (and `CHOICES` if it is an enum).

Every Finder command is a `win.*` action. The accelerators in `finder_menus.py` are display only: the real key mapping is the table in `FinderWindow._shortcut`, so update both.

### Async pattern

Blocking work is written as a testable `*_sync` function plus an `*_async` wrapper that runs it in a daemon thread and returns to GTK through `GLib.idle_add`. Never touch widgets from a worker thread. Directory listing uses Gio async calls with a `Gio.Cancellable` instead of threads.

Late results are discarded using generation tokens: `_load_token` (Finder and Quick Look), `_search_token` (Spotlight). Any new async load must capture the token and compare it in its callback. Spotlight results also carry their token, and `_run_result` refuses to execute a stale one.

### File index

`file_indexer.py` is a separate process (systemd user service, no GTK) and the only writer of `~/.local/share/fila/index.db`; the app only reads it through `search_index()`, always from a worker thread. `search_index()` returns `None` when the index can't answer (missing, unknown root, or incomplete with `require_complete`), and callers must then fall back. Every unit of work in the indexer must call `Pacer.step()`: it is what keeps the PC cool. Directories have a `stage` (user folders, home, hidden, system) that sets the scan order, and unread ones (`scanned = 0`) form the persistent queue. Only stages 1-2 get inotify watches (a quarter of the system limit at most); the periodic `sweep()` compares directory mtimes for the rest. Bump `SCHEMA_VERSION` when changing the schema: the index is then rebuilt.

### Finder navigation

`_navigate_to()` changes folder. It calls `_set_location()` (history, title, breadcrumb, tabs, sidebar, monitor, Git, free space) then `_refresh_current_view()`. Selecting a folder in the column view calls `_set_location()` alone and appends a column, so anything that depends on the current folder belongs in `_set_location()`.

All listings go through `_fetch()`, which handles real folders, search results and virtual locations, then sorts and groups. Pass the paths to select to `_refresh_current_view(select=...)`; without it the current selection is kept. `select_paths_silently()` selects without notifying the window. Views are shared between tabs; a `Tab` only stores location, history, view mode and selection.

### Locations: local paths and URIs

A location string is a local path, a remote URI (`sftp://`, `smb://`) or a virtual listing (`recents://`, `tag://Rouge`). Check `_is_local_dir()` before creating, pasting or dropping anything. Use the `gio_location.py` helpers (`normalize_location`, `join_location`, `parent_location`, `to_gfile`) rather than `os.path`: `os.path.abspath` corrupts URIs. `file_ops.py`, Git and directory monitoring only support local paths. Google Drive is a local path, since rclone mounts it through FUSE under `~/.local/share/fila/mounts/<remote>`.

### Safety rules to preserve

- `file_ops.py` never overwrites: existence checks use `path_lexists` (so broken symlinks count), copies get a unique "(copie)" name, moves fail on collision, and a folder can't be copied or moved into itself. Deleting means moving to the trash; only `trash_store.py` deletes permanently, only direct children of the trash folder, and always after a confirmation. `file_extras.py` follows the same no-overwrite rule, and archive extraction must not write outside its destination.
- Git branches are changed only with `git switch`, never `--force`; subprocesses take argument lists, never `shell=True`.
- Spotlight `>` commands and system actions always require explicit confirmation. The calculator evaluates a restricted AST, never `eval`.
- `web_suggest.py` sends typed text to Google: only when the `web_suggestions` setting is on, and never for paths, folder browsing, `>` commands, calculations, clipboard, currency or definition queries.
- `clipboard_history.py` keeps copied text in memory only: never write it to disk or log it, and keep skipping copies flagged by password managers.
- `disk_usage_window.py` only moves files to the trash, and `removable()` must always leave one unchanged copy of each duplicate.
- Unknown SSH host keys are never accepted automatically; passwords go only to the system keyring; no OAuth client ID or secret belongs in the repo.

### Clipboard history on Wayland

GNOME does not let a background app read the Wayland clipboard, but mirrors it to X11, so `watch_clipboard()` listens through python3-xlib (XFIXES) in its own thread and connection. Without XWayland or python3-xlib the history stays empty. Spotlight's own `QuickLookWindow` takes the focus: `_previewing()` keeps Spotlight open meanwhile.

### Theming

`style.css` uses only named colors (`@fg`, `@accent`, `@bg_content`…). `theme.py` defines their light and dark values in a second provider that is reloaded when the appearance or accent changes. Never write a dark variant of a rule; add a color to `PALETTE` instead. The Liquid Glass look overrides some colors with translucent ones (`GLASS`) and adds `backdrop-filter` (`GLASS_CSS`), only when `glass_supported()` (GTK 4.24+ and a Wayland compositor with `ext-background-effect`, e.g. GNOME 51) and `reduce_transparency` is off; elsewhere everything stays opaque. Translucent backgrounds add up when nested, so only `.content-card` paints `@bg_content` in the Finder, and its children stay transparent. Text buttons need the `push` class (use `push_button()`). Custom icons live in `icons/` and are prefixed `kms-`. Never give an application's icon directly to a `Gtk.Image`: GTK draws SVGs itself and some freeze the UI for 30 seconds; use `app_icon_image()` (`app_icons.py`).

### Persistent state

`~/.config/fila/` holds `settings.json`, `favorites.json` (sidebar; entries have `kind` `local` or `remote`), `tags.json` (paths known to have tags; the file attribute is authoritative) and `spotlight_usage.json` (ranking). `AppSettings`, `FavoritesStore`, `TagIndex` and `UsageStore` accept a `path` argument; use it in tests to avoid touching the real files.

### Spotlight extensions

Typing `>` lists the extensions of `spotlight_extensions.py`; `> text` also offers to run `text` as a command. `_enter_extension()` puts Spotlight in a mode rendered by `_render_extension()`, like folder browsing. A unit category is one entry in `CATEGORIES` (`units.py`): its extension is generated.

### Spotlight placement (X11 and Wayland)

GTK4 can't position windows, so `x11_window.py` finds the Spotlight window by its title and moves it with python3-xlib, on the monitor containing the pointer. Changing the window title breaks this. Without python3-xlib, placement is left to the window manager. On Wayland no client can move itself, so `_position_near_top()` makes the window taller with a transparent area below the bar: once the compositor centers it, the bar sits at `TOP_RATIO`. Clicks in that area close Spotlight.
