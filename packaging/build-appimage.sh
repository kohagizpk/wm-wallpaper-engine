#!/usr/bin/env bash
# Builds dist/WM_Wallpaper_Engine-x86_64.AppImage.
# The AppImage carries the launcher only: it runs on the system's python3 (+ GTK4 for the
# visual launcher) and needs linux-wallpaperengine installed, like the plain script.
# Usage: packaging/build-appimage.sh [path/to/appimagetool]
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tool="${1:-${APPIMAGETOOL:-$(command -v appimagetool || true)}}"
if [ -z "$tool" ] || [ ! -x "$tool" ]; then
    echo "appimagetool not found: pass its path or set APPIMAGETOOL." >&2
    exit 1
fi
version="${VERSION:-$(git -C "$repo" describe --tags --always 2>/dev/null || echo dev)}"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
app="$work/AppDir"

install -Dm755 "$repo/wm-wallpaper-engine.py" "$app/usr/bin/wm-wallpaper-engine.py"
ln -sf wm-wallpaper-engine.py "$app/usr/bin/wm-wallpaper-engine"
python3 "$repo/wm-wallpaper-engine.py" _icon > "$app/wm-wallpaper-engine.svg"
install -Dm644 "$app/wm-wallpaper-engine.svg" "$app/usr/share/icons/hicolor/scalable/apps/wm-wallpaper-engine.svg"
# appimagetool wants a PNG .DirIcon (future releases refuse an SVG one).
command -v rsvg-convert >/dev/null || { echo "rsvg-convert (librsvg) is required." >&2; exit 1; }
rsvg-convert -w 256 -h 256 "$app/wm-wallpaper-engine.svg" -o "$app/.DirIcon"
cp "$app/.DirIcon" "$app/wm-wallpaper-engine.png"

cat > "$app/wm-wallpaper-engine.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=WM Wallpaper Engine
GenericName=Animated Wallpapers
Comment=Animated and video wallpapers for Wayland window managers
Exec=wm-wallpaper-engine gui
Icon=wm-wallpaper-engine
Terminal=false
Categories=Settings;DesktopSettings;
Keywords=wallpaper;animated;live;video;background;steam;workshop;engine;
StartupWMClass=io.github.kohagizpk.WmWallpaperEngine
DESKTOP

cat > "$app/AppRun" <<'APPRUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
if ! command -v python3 >/dev/null 2>&1; then
    msg="WM Wallpaper Engine needs python3 (and GTK4 + python-gobject for the window)."
    echo "$msg" >&2
    command -v notify-send >/dev/null 2>&1 && notify-send "WM Wallpaper Engine" "$msg"
    exit 1
fi
exec python3 "$HERE/usr/bin/wm-wallpaper-engine.py" "$@"
APPRUN
chmod +x "$app/AppRun"

mkdir -p "$repo/dist"
out="$repo/dist/WM_Wallpaper_Engine-x86_64.AppImage"
ARCH=x86_64 VERSION="$version" "$tool" "$app" "$out"
echo "Built $out ($version)"
