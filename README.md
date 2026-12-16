# WM Wallpaper Engine

A launcher for animated and video wallpapers on Wayland window managers (MangoWM, Hyprland, Sway, niri and other wlroots compositors). It drives [`linux-wallpaperengine`](https://github.com/Almamu/linux-wallpaperengine) and keeps it light while it runs in the background.

**No Steam needed.** Add your own videos and use them as wallpapers. If you own Wallpaper Engine on Steam, you can turn on the Steam integration to use your Workshop subscriptions and download new ones from the launcher.

## Features

- **Your own videos**: `mp4`, `webm`, `mkv`, `mov`, `avi`, `m4v` and `gif`. They are copied into a library, so moving or deleting the original won't break the wallpaper.
- **Multi-monitor**: a different wallpaper per output, the same one on all of them (clone), or one stretched across all of them (span).
- **Visual launcher (GTK4)**: thumbnails, animated previews, search, favorites and per-wallpaper properties. The window does not stay resident: closing it frees all of its memory.
- **Quick menu** in Rofi or Fuzzel.
- **Low background footprint**:
  - a small `LD_PRELOAD` helper returns freed heap memory to the system and swaps out libraries that are only needed at startup;
  - audio capture is turned off when no active wallpaper reacts to sound;
  - the engine runs at a lower CPU priority (`nice 10`);
  - the wallpaper pauses while a fullscreen app is active.
- **Optional Steam integration**: lists your Workshop items and Wallpaper Engine's presets, and downloads Workshop items through `steamcmd` or the Steam client.
- **Auto-detected extras**:
  - Wallust recoloring from the live wallpaper;
  - on MangoWM, unloading the engine to 0 MB while windows cover the wallpaper.

## Requirements

| Required | Optional |
| :--- | :--- |
| `python` 3.10+ | `python-gobject` + `gtk4`: visual launcher |
| `linux-wallpaperengine` | `rofi` or `fuzzel`: quick menu |
| `ffmpeg`: thumbnails and video import | `wallust`: recolor the desktop from the wallpaper |
| `wlr-randr` (or MangoWM's `mmsg`): monitor detection | `steam` / `steamcmd`: Workshop |

On Arch: `linux-wallpaperengine` (or `linux-wallpaperengine-git`) is in the AUR, and `steamcmd` is in the AUR and chaotic-aur.

## Install

### AppImage

Download `WM_Wallpaper_Engine-x86_64.AppImage` from the [latest release](https://github.com/kohagizpk/wm-wallpaper-engine/releases/latest), then:

```bash
chmod +x WM_Wallpaper_Engine-x86_64.AppImage
./WM_Wallpaper_Engine-x86_64.AppImage install-desktop
```

`install-desktop` adds the app to Rofi (`rofi -show drun`) and other app menus, with its icon and search keywords, and links `wm-wallpaper-engine` into `~/.local/bin`. Keep the AppImage where it is; if you move it, run `install-desktop` again. `uninstall-desktop` removes all of that.

The AppImage holds only the launcher. You still need the [requirements](#requirements) installed: `python3` (plus GTK4 for the window) and `linux-wallpaperengine`.

If you use AppImageLauncher, it may offer to move the AppImage to `~/Applications` and create its own menu entry. Both ways work.

### From source

```bash
git clone https://github.com/kohagizpk/wm-wallpaper-engine.git
cd wm-wallpaper-engine
./install.sh
```

This does the same as `install-desktop`, pointing at the cloned script so that `git pull` updates it, and lists any missing dependencies.

## Usage

```bash
wm-wallpaper-engine                         # open/close the visual launcher
wm-wallpaper-engine menu                    # quick picker in Rofi (or Fuzzel)
wm-wallpaper-engine import ~/Videos/rain.mp4 -m focused   # add a video and apply it
wm-wallpaper-engine apply "rain" -m all      # by title, key, Workshop ID or folder
wm-wallpaper-engine apply rain -m span       # one wallpaper across all monitors
wm-wallpaper-engine random -m HDMI-A-1
wm-wallpaper-engine list
wm-wallpaper-engine status                   # includes the engine's RAM use
wm-wallpaper-engine stop                     # or: stop -m DP-1
wm-wallpaper-engine remove "rain"            # delete an imported video from the library
```

`-m` takes `focused`, `all`, `span` or an output name. In the launcher, **＋ Video** adds files and 🗑 deletes an imported one.

### Restore on login

Add to your compositor's autostart:

```bash
wm-wallpaper-engine restore --login
```

### Keybind examples

```ini
# Hyprland
bind = SUPER SHIFT, F, exec, wm-wallpaper-engine toggle
# Sway
bindsym $mod+Shift+f exec wm-wallpaper-engine toggle
# MangoWM
bind=SUPER+SHIFT,f,spawn,wm-wallpaper-engine toggle
```

Inside the launcher: `Enter` applies, `Ctrl+F` searches, `Ctrl+R` picks a random wallpaper, `Ctrl+M` mutes, `Ctrl+S` stops and `Esc` closes.

## Steam integration (optional)

It is **on** by default and simply finds nothing if Steam is not installed. Turn it off in the **Workshop** tab or with:

```bash
wm-wallpaper-engine steam off      # on | off | status
```

When it is on:

- Workshop subscriptions, *My Projects* and the official presets from every Steam library are listed.
- **Downloading** works by pasting a Workshop link or ID in the **Workshop** tab, or from the terminal:

  ```bash
  wm-wallpaper-engine workshop "https://steamcommunity.com/sharedfiles/filedetails/?id=1234567890" --user STEAM_USER -m focused
  ```

  - **With `steamcmd`** the download happens directly. Log in once in a terminal (`steamcmd +login STEAM_USER +quit`) so the session is cached; the launcher never asks for or stores your password.
  - **Without `steamcmd`** the item opens in the Steam client. Click *Subscribe* and it shows up in the launcher once Steam has downloaded it.
- Workshop content is only available to accounts that own Wallpaper Engine.

### What works without Wallpaper Engine

| Wallpaper type | Without Steam | With Wallpaper Engine installed |
| :--- | :---: | :---: |
| Your own videos | ✅ | ✅ |
| Workshop *video* items | ✅ (once downloaded) | ✅ |
| Workshop *scene* / *web* items | ❌ need Wallpaper Engine's `assets` | ✅ |

## Compositor notes

- The wallpaper sits on the `bottom` layer by default, above a static wallpaper daemon (`swww`, `awww`, `swaybg`), so stopping it reveals your static wallpaper. Set `layer` to `background` in the state file if you prefer that layer (niri users: pair it with `place-within-backdrop`).
- `focused` follows the focused output on MangoWM, Hyprland, Sway and niri. On other compositors it uses the first output.
- *Auto-Unload When Covered* needs MangoWM (`mmsg`). On other compositors, the engine's own fullscreen pause still works.

## Files

| Path | Contents |
| :--- | :--- |
| `~/.local/state/wm-wallpaper-engine/state.json` | settings and assignments |
| `~/.local/share/wm-wallpaper-engine/library/` | imported videos |
| `~/.local/share/wm-wallpaper-engine/steamcmd/` | Workshop downloads made with `steamcmd` |
| `~/.cache/wm-wallpaper-engine/` | thumbnails, stills and the memory helper (safe to delete) |
| `$XDG_RUNTIME_DIR/wm-wallpaper-engine/` | PID files, lock and the engine log |

## Tests and building

```bash
python3 -m unittest discover -s tests
packaging/build-appimage.sh /path/to/appimagetool   # -> dist/WM_Wallpaper_Engine-x86_64.AppImage
```

Pushing a `v*` tag makes GitHub Actions run the tests, build the AppImage and attach it to the release.

## License

MIT. `linux-wallpaperengine` is a separate project under its own license. Wallpaper Engine and Steam are trademarks of their respective owners; this project is not affiliated with them.
