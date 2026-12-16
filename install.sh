#!/usr/bin/env bash
# Installs wm-wallpaper-engine for the current user (no root needed).
# Links the script into ~/.local/bin and adds a launcher entry (rofi drun, app menus).
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "$repo/wm-wallpaper-engine.py"
python3 "$repo/wm-wallpaper-engine.py" install-desktop

missing=()
command -v linux-wallpaperengine >/dev/null || missing+=("linux-wallpaperengine (required)")
command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null || missing+=("ffmpeg / ffprobe (thumbnails and video import)")
python3 -c 'import gi; gi.require_version("Gtk", "4.0")' 2>/dev/null || missing+=("python-gobject + gtk4 (visual launcher)")
command -v wlr-randr >/dev/null || command -v mmsg >/dev/null || missing+=("wlr-randr (monitor detection)")
if ((${#missing[@]})); then
    printf 'Missing dependencies:\n'
    printf '  - %s\n' "${missing[@]}"
fi
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "Note: add ~/.local/bin to your PATH." ;; esac
