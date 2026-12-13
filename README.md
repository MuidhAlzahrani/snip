# snip

A fast, in-place screenshot tool for **Hyprland** and other wlroots-based Wayland compositors.

Press your shortcut and the screen freezes on every monitor. Drag out an area, mark it up right
there on the frozen screen, then copy it to the clipboard or save it. No separate editor window opens.

<p align="center">
  <img src="docs/screenshot.png" width="760"
       alt="snip's overlay: a selected window annotated with a highlight, a box, an arrow, a text note and a blurred API key, with the toolbar and the shapes menu open below it">
</p>

## Features

- **Select**: drag an area, or right-click to take a whole monitor. Works across multiple monitors.
- **Adjust**: after selecting, drag the edges or corners to resize and drag inside to move.
- **Annotate** with a toolbar that sits next to the selection:
  - **Pen**: freehand drawing, 3 sizes
  - **Highlighter**: translucent marker that keeps the text underneath readable
  - **Shapes**: rectangle, ellipse, arrow, line
  - **Text**: click and type, with full Unicode and right-to-left support (Pango)
  - **Blur**: hide sensitive information under a heavy blur
- **Colours**: each tool has its own colour. Pick one of 8 presets or a custom colour from a
  picker with an **eyedropper** and a pixel magnifier. Custom colours are remembered per tool.
- **Undo / redo**
- **Copy** to the clipboard (`wl-copy`) or **save** a PNG, with a desktop notification.
- **Fast**: the overlay appears in about 70 ms (see [Performance](#performance)).

## Controls

| Input | Action |
|---|---|
| Left-drag | Select an area (then drag its edges or corners to resize, or inside it to move) |
| Right-click | Select the whole monitor under the cursor |
| `R` | Clear the selection and start over |
| Hover a tool | Show its options: size, shape, colour |
| `I` | Eyedropper for the current tool |
| `Enter` / `Ctrl+C` | Copy to the clipboard and close |
| `Ctrl+S` | Save and close |
| `Ctrl+Z` | Undo |
| `Ctrl+Shift+Z` / `Ctrl+Y` | Redo |
| `Esc` | Close the picker or finish typing; otherwise cancel |

## Requirements

- A Wayland compositor with `wlr-layer-shell` and `wlr-screencopy` (Hyprland, sway, river, …)
- Python 3.8+ with PyGObject, pycairo and Pillow
- GTK 4 and [gtk4-layer-shell](https://github.com/wmww/gtk4-layer-shell)
- `grim`, `wl-clipboard`, and optionally `libnotify` (`notify-send`) for notifications

On Arch Linux:

```sh
sudo pacman -S python-gobject python-cairo python-pillow gtk4 gtk4-layer-shell grim wl-clipboard libnotify
```

## Install

```sh
git clone https://github.com/MuidhAlzahrani/snip.git ~/Projects/snip
```

Bind the launcher to a key.

**Hyprland, hyprlang config** (`hyprland.conf`):

```ini
bind = SUPER SHIFT, S, exec, ~/Projects/snip/snip
```

**Hyprland, Lua config:**

```lua
hl.bind("SUPER + SHIFT + S", hl.dsp.exec_cmd("~/Projects/snip/snip"))
```

**Recommended:** turn off the open and close animation for the overlay, so it appears and
disappears instantly. The layer namespace is `snip`. With the Lua config:

```lua
hl.layer_rule({
    name    = "snip-no-anim",
    match   = { namespace = "snip" },
    no_anim = true,
})
```

With hyprlang, add the equivalent "no animation" layer rule for the `snip` namespace. The exact
syntax depends on your Hyprland version.

## Usage

```
snip           take a screenshot (signals the resident process, or starts it)
snip --once    take a screenshot without leaving a resident process behind
snip --quit    stop the resident process
```

Environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `SNIP_SAVE_DIR` | `$XDG_PICTURES_DIR/Screenshots` | Where `Ctrl+S` saves |
| `SNIP_IDLE_SECS` | `600` | How long the resident process stays idle before it exits |

Custom colours are stored in `$XDG_STATE_HOME/snip/state.json` (usually `~/.local/state/snip/state.json`).

## How it works

- The first press starts a small **resident process**. It keeps GTK and the GPU renderer
  loaded, so later presses only send it a signal and pay for the screen capture.
- It **exits after 10 idle minutes**, so it uses no memory between bursts of use.
- Screens are captured with `grim`, one process per monitor, running in parallel.
- Each capture is uploaded to the GPU once and drawn with GTK's GPU renderer. Annotations and
  the toolbar are small cairo layers on top.
- The blurred backdrop is computed on a worker thread after the overlay is already on screen.
- On **copy or save** the overlay disappears first. Only the selected area is then encoded, with
  fast PNG compression.

## Performance

Measured on a two-monitor setup (2560×1440 + 1920×1080, Radeon RX 6600):

| | Time |
|---|---|
| Keypress → overlay visible (resident process running) | ~55–80 ms, mostly `grim` capturing |
| Keypress → overlay visible (first press / after idle exit) | ~190 ms |
| Copy / save → overlay gone | immediate; PNG encoding (~15 ms) happens afterwards |

Memory of the resident process: about 70 MB that only it uses. RSS reports about 200 MB, but
most of that is GPU driver and GTK library code that other applications share.

## License

MIT
