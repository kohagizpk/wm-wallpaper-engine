#!/usr/bin/env bash
# Installs wm-wallpaper-engine for the current user (no root needed).
# Links the script into ~/.local/bin and adds an app-menu entry.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bin_dir="${XDG_BIN_HOME:-$HOME/.local/bin}"
apps_dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

mkdir -p "$bin_dir" "$apps_dir"
chmod +x "$repo/wm-wallpaper-engine.py"
ln -sfn "$repo/wm-wallpaper-engine.py" "$bin_dir/wm-wallpaper-engine"

cat > "$apps_dir/wm-wallpaper-engine.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=WM Wallpaper Engine
Comment=Animated and video wallpapers for Wayland window managers
Exec=$bin_dir/wm-wallpaper-engine gui
Icon=preferences-desktop-wallpaper
Categories=Settings;DesktopSettings;
StartupWMClass=io.github.kohagizpk.WmWallpaperEngine
EOF

echo "Installed: $bin_dir/wm-wallpaper-engine"

missing=()
command -v linux-wallpaperengine >/dev/null || missing+=("linux-wallpaperengine (required)")
command -v ffmpeg >/dev/null || missing+=("ffmpeg (thumbnails and video import)")
python3 -c 'import gi; gi.require_version("Gtk", "4.0")' 2>/dev/null || missing+=("python-gobject + gtk4 (visual launcher)")
command -v wlr-randr >/dev/null || command -v mmsg >/dev/null || missing+=("wlr-randr (monitor detection)")
if ((${#missing[@]})); then
    printf 'Missing dependencies:\n'
    printf '  - %s\n' "${missing[@]}"
fi
case ":$PATH:" in *":$bin_dir:"*) ;; *) echo "Note: add $bin_dir to your PATH." ;; esac
