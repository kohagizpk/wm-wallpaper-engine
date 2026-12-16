<p align="center">
  <img src="docs/wm-wallpaper-engine.svg" width="96" height="96" alt="Tux inside the Wallpaper Engine gears">
</p>

<h1 align="center">WM Wallpaper Engine</h1>

<p align="center">
  Animated wallpapers for Wayland, from your own videos or the Steam Workshop.
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#steam-workshop">Workshop</a> ·
  <a href="#keyboard-shortcuts">Shortcuts</a> ·
  <a href="#command-line">Command line</a>
</p>

![The GTK launcher with nine favorites, Neon Sunset selected and its color and shading controls open on the right](docs/library.png)

Pick a wallpaper, choose a monitor and close the window. [linux-wallpaperengine](https://github.com/Almamu/linux-wallpaperengine) keeps playing the wallpaper after the launcher exits.

**You can start with an MP4 and skip Steam entirely.** Click **Add videos**, select a file and click **Apply**. The launcher keeps a copy in its library, so you can move the original later.

## Install

The launcher runs on MangoWM, Hyprland, Sway, niri and other Wayland compositors that support layer shell. The screenshots show the current `main` branch. Install from source for this interface and the built-in Workshop search.

### What you need

| Component | What it does |
| --- | --- |
| Python 3.10+ | Runs the launcher and command line |
| [linux-wallpaperengine](https://github.com/Almamu/linux-wallpaperengine) | Plays wallpapers |
| GTK 4.10+ and PyGObject | Opens the graphical launcher |
| FFmpeg, including `ffprobe` | Checks imported videos and makes thumbnails |
| `wlr-randr` or MangoWM's `mmsg` | Finds connected displays |

On Arch Linux, look for `linux-wallpaperengine` or `linux-wallpaperengine-git` in the AUR. The GTK packages are `gtk4` and `python-gobject`.

### From source

```bash
git clone https://github.com/kohagizpk/wm-wallpaper-engine.git
cd wm-wallpaper-engine
./install.sh
wm-wallpaper-engine
```

The installer checks dependencies, adds the launcher to your app menu and links `~/.local/bin/wm-wallpaper-engine` to the script in this checkout. Run `git pull` here to update it.

<details>
<summary>Install a published AppImage instead</summary>

Download [WM_Wallpaper_Engine-x86_64.AppImage](https://github.com/kohagizpk/wm-wallpaper-engine/releases/latest) and run these commands in the download directory.

```bash
chmod +x WM_Wallpaper_Engine-x86_64.AppImage
./WM_Wallpaper_Engine-x86_64.AppImage install-desktop
```

The AppImage packages the launcher script. It uses your system's Python, GTK and wallpaper engine. If you move the AppImage or AppImageLauncher relocates it, run `install-desktop` again from its new location.

</details>

With either installation, `wm-wallpaper-engine uninstall-desktop` removes the menu entry, icon and command link. Your library stays in place.

## Using the library

Click once to see a wallpaper's controls. The play button opens a preview window. Double-click to apply the wallpaper to the selected display.

- **Two different wallpapers** — Choose the first monitor and apply a wallpaper. Switch to the second monitor and pick another.
- **One wallpaper on both** — Choose **All displays (clone)** to repeat it, or **Span across displays** to stretch it across the desktop.
- **A random favorite** — Turn on the star filter and press `Ctrl+R`. Shuffle only picks from visible results.

Search looks at titles, tags and Workshop IDs. For example, `night city` can match a wallpaper called *Night* with the tag *City*. You can combine search with source, type and favorites filters.

The library accepts MP4, WebM, MKV, MOV, AVI, M4V and GIF files. The trash button removes only the imported copy.

## Steam Workshop

Open **Workshop** to see what's trending. Type a few words and press `Enter`. Try `rainy forest`, then choose **Video** to narrow the results. The back arrow returns to your library with its filters intact.

![Workshop search results for rainy forest with a preview, file size, resolution and download options](docs/workshop.png)

*Selected above — [Rainy Forest Ambience](https://steamcommunity.com/sharedfiles/filedetails/?id=3283138819) by s l a y e r.*

Search uses the [public Workshop](https://steamcommunity.com/workshop/browse/?appid=431960) and loads thumbnails from Steam. You can browse without signing in or supplying an API key. The results may differ from your signed-in feed.

### Getting a wallpaper

Downloading Workshop items requires a Steam account that owns Wallpaper Engine. Select a result or paste a Workshop link or ID in the sidebar.

- **Steam client** — Open the item in Steam and click **Subscribe**. Press `F5` to refresh the library after the download finishes.
- **SteamCMD** — Sign in once in a terminal with `steamcmd +login YOUR_USERNAME +quit`. Enter your Steam username in the launcher and click **Download**. SteamCMD handles the login. The launcher never asks for your password.

Videos can play without Steam once they're on disk. **Scene and web wallpapers need the assets from a Wallpaper Engine installation.**

Steam integration is on by default. It includes subscriptions, *My Projects* and built-in presets. To keep the library local, turn off the switch in **Workshop** or run `wm-wallpaper-engine steam off`. Use `wm-wallpaper-engine steam on` to enable it again or `wm-wallpaper-engine steam status` to check for assets.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| `Ctrl+O` | Add videos |
| `Ctrl+F` or `/` | Focus search |
| `Enter` | Apply the local selection or search the Workshop |
| `F5` | Refresh the library and displays, or repeat a Workshop search |
| `Ctrl+R` | Apply a random wallpaper from the filtered library |
| `Ctrl+M` | Mute or unmute wallpaper audio |
| `Ctrl+S` | Stop playback on all displays |
| `Esc` | Clear search, leave the Workshop or close the launcher |

## Command line

This imports a video and plays it on the focused monitor in one step.

```bash
wm-wallpaper-engine import ~/Videos/rain.mp4 -m focused
```

The same clip is now in your library. You can refer to it by title, key or folder. Workshop items also accept a numeric ID.

```bash
wm-wallpaper-engine list
wm-wallpaper-engine apply "rain" -m DP-1
wm-wallpaper-engine apply "rain" -m all
wm-wallpaper-engine apply "rain" -m span
wm-wallpaper-engine random -m focused
wm-wallpaper-engine status
wm-wallpaper-engine stop -m DP-1
wm-wallpaper-engine stop
```

`wm-wallpaper-engine menu` opens a quick picker in Rofi or Fuzzel. Set `WMWE_MENU=fuzzel` to prefer Fuzzel. Run `wm-wallpaper-engine remove "rain"` to delete the imported copy.

You can also download *Rainy Forest Ambience* with SteamCMD and apply it in one step.

```bash
wm-wallpaper-engine workshop 3283138819 --user YOUR_USERNAME -m focused
```

## Desktop setup

On MangoWM, the launcher opens in a resizable floating window. Other compositors may use their own placement rules. The `focused` target follows the active output on MangoWM, Hyprland, Sway and niri. Elsewhere it falls back to the first output.

To resume your last session, enable **Restore on login** in the **Engine** tab and add this command to your compositor's autostart.

```bash
wm-wallpaper-engine restore --login
```

<details>
<summary>Bind a key to open and close the launcher</summary>

Pick an unused shortcut in your compositor's configuration. These examples use `Super+Shift+F`.

```ini
# Hyprland
bind = SUPER SHIFT, F, exec, wm-wallpaper-engine toggle

# Sway
bindsym $mod+Shift+f exec wm-wallpaper-engine toggle

# MangoWM
bind=SUPER+SHIFT,f,spawn,wm-wallpaper-engine toggle
```

</details>

<details>
<summary>Playback, memory and desktop colors</summary>

The default `bottom` layer puts animated wallpapers above a static background from `swww`, `awww` or `swaybg`. Stop playback to reveal it again. The **Engine** tab also offers the `background` layer. On niri, pair that layer with `place-within-backdrop`.

The engine runs at lower CPU priority (`nice 10`). By default it pauses for a focused fullscreen app. On MangoWM, **Unload when covered** uses `mmsg` to stop the engine while windows cover the wallpaper and start it again when the desktop becomes visible.

Memory saver uses a small `LD_PRELOAD` helper to release unused heap memory and page out cold libraries. The launcher skips audio capture when no active wallpaper reacts to sound. Use `wm-wallpaper-engine status` to check memory use.

If you use Wallust, **Sync colors with Wallust** builds a palette from the wallpaper. Stopping playback leaves that palette in place.

</details>

<details>
<summary>Where files live</summary>

| Path | Contents |
| --- | --- |
| `~/.local/state/wm-wallpaper-engine/state.json` | Settings, favorites and display assignments |
| `~/.local/share/wm-wallpaper-engine/library/` | Imported videos |
| `~/.local/share/wm-wallpaper-engine/steamcmd/` | Workshop downloads made with SteamCMD |
| `~/.cache/wm-wallpaper-engine/` | Thumbnails, stills and the memory helper |
| `$XDG_RUNTIME_DIR/wm-wallpaper-engine/` | Per-session PID files, lock and engine log |

</details>

## Development

The core tests run without Steam or a display. The GTK smoke test needs a display and uses a temporary library.

```bash
python3 -m unittest discover -s tests
python3 tests/gtk_smoke.py
packaging/build-appimage.sh /path/to/appimagetool
```

The build writes `dist/WM_Wallpaper_Engine-x86_64.AppImage`. Pushing a `v*` tag runs the tests, builds the AppImage and attaches it to the GitHub release.

The icon lives in `APP_ICON_SVG` so the launcher can run as one Python file. After editing it, regenerate the README copy with `./wm-wallpaper-engine.py _icon > docs/wm-wallpaper-engine.svg`.

## Credits and license

WM Wallpaper Engine is an independent project licensed under the [MIT License](LICENSE). [Almamu's linux-wallpaperengine](https://github.com/Almamu/linux-wallpaperengine) handles playback.

The icon pairs the Wallpaper Engine gears with [Tux](https://kernel.org/faq.html#can-i-use-the-word-linux-or-the-tux-logo), the Linux penguin Larry Ewing drew in GIMP. The wallpapers shown here belong to their respective creators. Wallpaper Engine and Steam are trademarks of their respective owners.
