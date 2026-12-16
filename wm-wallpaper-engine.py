#!/usr/bin/env python3
"""WM Wallpaper Engine: launcher & daemon controller for Wayland window managers.

Drives `linux-wallpaperengine` on any wlroots compositor (MangoWM, Hyprland, Sway,
niri, ...). Works without Steam using your own videos; Steam Workshop is an
optional feature. MangoWM (mmsg) and Wallust integrations are auto-detected.

Usage:
    wm-wallpaper-engine [gui|toggle]              Toggle or open GTK4 visual launcher
    wm-wallpaper-engine menu                      Fast Rofi/Fuzzel menu with thumbnails
    wm-wallpaper-engine import <video>... [-m MON] Add your own videos as wallpapers
    wm-wallpaper-engine remove <item>             Delete an imported video
    wm-wallpaper-engine apply <id|path> [-m MON]  Apply wallpaper (focused, all, span, <output>)
    wm-wallpaper-engine random [-m MON]           Apply a random wallpaper
    wm-wallpaper-engine stop [-m MON]             Stop all or clear a specific monitor
    wm-wallpaper-engine clear-monitor [MON]       Clear engine on a monitor (static picker hook)
    wm-wallpaper-engine restore [--login]         Restore saved session
    wm-wallpaper-engine toggle-mute               Toggle audio mute and restart engine
    wm-wallpaper-engine suspend-performance       Temporarily stop (game/performance mode)
    wm-wallpaper-engine resume-performance        Resume after performance mode ends
    wm-wallpaper-engine status [--json]           Show current daemon & monitor status
    wm-wallpaper-engine list [--json]             List discovered wallpapers
    wm-wallpaper-engine steam on|off|status       Toggle the optional Steam integration
    wm-wallpaper-engine install-desktop           Add to rofi/app menus and ~/.local/bin
    wm-wallpaper-engine workshop [ID|URL] [--user U] [-m MON]  Download from Steam Workshop
"""
from __future__ import annotations

import argparse
import dataclasses
from dataclasses import dataclass, field
import fcntl
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

sys.dont_write_bytecode = True

APP_NAME = "wm-wallpaper-engine"
HOME = Path.home()


def _xdg(var: str, fallback: str) -> Path:
    return Path(os.environ.get(var) or HOME / fallback)


STATE_DIR = _xdg("XDG_STATE_HOME", ".local/state") / APP_NAME
STATE_FILE = STATE_DIR / "state.json"
CACHE_BASE = _xdg("XDG_CACHE_HOME", ".cache")
CACHE_DIR = CACHE_BASE / APP_NAME
THUMBS_DIR = CACHE_DIR / "thumbs"
STILLS_DIR = CACHE_DIR / "stills"
MEMOPT_SO = CACHE_DIR / "libwe_memopt.so"
MEMOPT_SRC_VERSION = "v5"
# Data (not cache) so a cache wipe never deletes the user's wallpapers.
DATA_DIR = _xdg("XDG_DATA_HOME", ".local/share") / APP_NAME
LIBRARY_DIR = DATA_DIR / "library"        # videos imported by the user
STEAMCMD_DIR = DATA_DIR / "steamcmd"      # optional Workshop downloads
ASSETS_STUB_DIR = DATA_DIR / "assets-stub"

APP_ID = "io.github.kohagizpk.WmWallpaperEngine"
WORKSHOP_APP_ID = "431960"
VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".gif"}

DEFAULT_STATE: dict[str, Any] = {
    "schema_version": 1,
    "enabled": False,
    "autostart": True,
    "suspended_for_performance": False,
    "mode": "per-monitor",  # "per-monitor" | "clone" | "span"
    "assignments": {},      # {"DP-3": "3300031038", "HDMI-A-1": "local:sunset-1a2b3c"}
    "clone_wallpaper": "",
    "span_wallpaper": "",
    "fps": 30,
    "memory_saver": True,   # glibc arena cap + libwe_memopt.so cold pageout + smart audio strip
    "auto_unload": "off",   # "off" | "fullscreen" | "tiled"
    "scaling": "fill",      # "fill" | "fit" | "stretch" | "default"
    "clamp": "border",      # "border" | "clamp" | "repeat"
    "layer": "bottom",      # "bottom" (above a static wallpaper daemon, below windows) | "background"
    "silent": False,
    "volume": 15,
    "automute": True,
    "audio_processing": True,
    "fullscreen_pause": "active",  # "active" | "all" | "off"
    "fullscreen_ignore_appids": [],
    "disable_mouse": False,
    "disable_parallax": False,
    "disable_particles": False,
    "hwdec": "auto",        # "auto" | "nvdec-copy" | "no"
    "wallust_sync": True,
    "favorites": [],
    "extra_dirs": [],
    "steam_integration": True,  # scan Steam libraries + Workshop downloads (optional feature)
    "steam_user": "",       # steamcmd account (must own Wallpaper Engine; login cached once)
    "properties": {},       # {"3300031038": {"bloom": True, ...}}
}


def runtime_dir() -> Path:
    """Per-session runtime directory: two compositors of one user never share it."""
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or CACHE_BASE)
    display = re.sub(r"[^A-Za-z0-9_.-]", "_", os.environ.get("WAYLAND_DISPLAY") or "no-display")
    return base / APP_NAME / display


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def self_command() -> list[str]:
    """argv that re-runs this program for detached helpers.

    Inside an AppImage our files live on a mount that vanishes when the launching
    process exits, so helpers re-run the AppImage itself instead.
    """
    appimage, appdir = os.environ.get("APPIMAGE"), os.environ.get("APPDIR")
    me = Path(__file__).resolve()
    if appimage and appdir and Path(appimage).is_file() and me.is_relative_to(Path(appdir).resolve()):
        return [appimage]
    return [sys.executable, str(me)]


APP_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">
  <rect x="3" y="3" width="122" height="122" rx="26" fill="#063bc3"/>
  <g fill="none" stroke-width="7">
    <path stroke="#55c3ff" d="M38 32A13 13 0 0 1 51 19H97A13 13 0 0 1 110 32V76A13 13 0 0 1 97 89H64A25 25 0 0 1 45 48"/>
    <path stroke="white" d="M90 99A12 12 0 0 1 78 111H31A13 13 0 0 1 18 98V52A13 13 0 0 1 31 39H64A25 25 0 0 1 83 80"/>
  </g>
  <path fill="#55c3ff" d="M40 57H30Q28 57 28 59V69Q28 71 30 71H40L46 82 58 89V97Q58 99 60 99H68Q70 99 70 97V84L46 50Z"/>
  <path fill="white" d="M88 71H98Q100 71 100 69V59Q100 57 98 57H89L85 50 92 43Q94 41 92 39L86 33Q84 31 82 33L75 40 65 37 78 71Z"/>
  <path fill="#0b1422" d="M64 26C51 26 46 36 46 49 46 62 30 72 35 86L44 90Q64 101 84 90L93 86C98 72 82 62 82 49 82 36 77 26 64 26Z"/>
  <path fill="white" d="M47 80C47 71 52 63 56 58H72C76 64 81 71 81 80 81 96 47 96 47 80Z"/>
  <g fill="white">
    <ellipse cx="57" cy="47" rx="6" ry="9"/>
    <ellipse cx="71" cy="47" rx="6.5" ry="9"/>
  </g>
  <g fill="#0b1422">
    <ellipse cx="59" cy="48" rx="2.8" ry="4.6"/>
    <ellipse cx="69.5" cy="48" rx="3" ry="4.6"/>
  </g>
  <g fill="white">
    <circle cx="58.5" cy="46" r="1.1"/>
    <circle cx="69" cy="46" r="1.1"/>
  </g>
  <g fill="#ffbd24" stroke="#0b1422" stroke-width="2.5" stroke-linejoin="round">
    <path d="M51 55Q64 43 77 55C76 59 67 64 64 64 60 64 52 59 51 55Z"/>
    <path d="M57 92C59 89 51 77 47 77 44 77 43 81 40 81Q35 81 35 85L32 90Q31 93 36 93L50 96Q55 97 57 92Z"/>
    <path d="M71 92C69 89 77 77 81 77 84 77 85 81 88 81Q93 81 93 85L96 90Q97 93 92 93L78 96Q73 97 71 92Z"/>
  </g>
  <path fill="#b95a05" d="M54 55Q64 59 74 55 65 62 54 55Z"/>
</svg>
"""


def desktop_entry(exec_path: str) -> str:
    quoted = '"' + exec_path.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$") + '"'
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=WM Wallpaper Engine\n"
        "GenericName=Animated Wallpapers\n"
        "Comment=Animated and video wallpapers for Wayland window managers\n"
        f"Exec={quoted} gui\n"
        f"Icon={APP_NAME}\n"
        "Terminal=false\n"
        "Categories=Settings;DesktopSettings;\n"
        "Keywords=wallpaper;animated;live;video;background;steam;workshop;engine;\n"
        f"StartupWMClass={APP_ID}\n"
    )


def _desktop_paths() -> tuple[Path, Path, Path]:
    data = _xdg("XDG_DATA_HOME", ".local/share")
    return (
        data / "applications" / f"{APP_NAME}.desktop",
        data / "icons/hicolor/scalable/apps" / f"{APP_NAME}.svg",
        HOME / ".local/bin" / APP_NAME,
    )


def clean_external_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Strip AppImage mount variables so external child processes never hold FUSE mounts."""
    env = dict(os.environ if base is None else base)
    for var in ("APPIMAGE", "APPDIR", "OWD", "ARGV0"):
        env.pop(var, None)
    return env


def install_desktop() -> str:
    """Register the app in launchers (rofi drun, app menus) and put a command on PATH."""
    desktop, icon, link = _desktop_paths()
    cmd = self_command()
    target = cmd[0] if len(cmd) == 1 else cmd[1]  # the AppImage, or this script
    target_path = Path(target)
    if len(cmd) > 1 and target_path.is_file():
        try:
            mode = stat.S_IMODE(target_path.stat().st_mode)
            if not (mode & stat.S_IXUSR):
                target_path.chmod(mode | 0o755)
        except OSError:
            pass
    atomic_write_text(icon, APP_ICON_SVG)
    atomic_write_text(desktop, desktop_entry(str(link)))
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target)
    for refresh in (["update-desktop-database", str(desktop.parent)], ["gtk-update-icon-cache", "-qtf", str(icon.parents[3])]):
        if shutil.which(refresh[0]):
            subprocess.run(refresh, capture_output=True, check=False)
    return f"Installed {link} -> {target}\nLauncher entry: {desktop}"


def uninstall_desktop() -> str:
    removed = [str(p) for p in _desktop_paths() if p.is_symlink() or p.exists()]
    for path in _desktop_paths():
        if path.is_symlink() or path.exists():
            path.unlink()
    return "Removed: " + (", ".join(removed) if removed else "nothing to remove")


def notify(title: str, body: str = "", urgency: str = "normal") -> None:
    if not shutil.which("notify-send"):
        return
    subprocess.run(
        ["notify-send", "-a", "WM Wallpaper Engine", "-i", APP_NAME, "-u", urgency, "-t", "3000", title, body],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


# ---------------------------------------------------------------------------
# Process & Session Helpers
# ---------------------------------------------------------------------------

def process_starttime(pid: int) -> str | None:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rest = stat_text.rsplit(") ", 1)[1].split()
        return rest[19]
    except (OSError, IndexError):
        return None


def process_alive(pid: int, start_token: str | None = None) -> bool:
    if pid <= 0:
        return False
    current = process_starttime(pid)
    if current is None:
        return False
    return True if start_token is None else (current == start_token)


def _is_engine_exe_name(name: str) -> bool:
    return name in ("linux-wallpaperengine", ".linux-wallpaperengine-wrapped")


def session_engine_pids() -> list[int]:
    """Find linux-wallpaperengine processes running in this user's Wayland session."""
    uid = str(os.getuid())
    res = subprocess.run(
        ["pgrep", "-u", uid, "-f", r"(^|/)\.?linux-wallpaperengine(-wrapped)?( |$)"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    my_pid = os.getpid()
    wayland_display = os.environ.get("WAYLAND_DISPLAY", "")
    pids: list[int] = []
    for line in res.stdout.splitlines():
        if not line.strip().isdigit():
            continue
        pid = int(line.strip())
        if pid == my_pid:
            continue
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
            exe_parts = [p.decode("utf-8", "replace") for p in cmdline if p]
            if not exe_parts:
                continue
            # Ignore preview windows launched without --screen-root / --screen-span
            is_engine_bin = any(
                _is_engine_exe_name(Path(part).name) for part in exe_parts[:4]
            )
            if not is_engine_bin:
                continue
            if "--screen-root" not in exe_parts and "--screen-span" not in exe_parts:
                continue
            if wayland_display:
                env_bytes = Path(f"/proc/{pid}/environ").read_bytes().split(b"\x00")
                target = f"WAYLAND_DISPLAY={wayland_display}".encode()
                if target not in env_bytes:
                    continue
            pids.append(pid)
        except OSError:
            continue
    return pids


def terminate_pid(pid: int, start_token: str | None = None, timeout_sec: float = 2.5) -> None:
    if not process_alive(pid, start_token):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not process_alive(pid, start_token):
            return
        time.sleep(0.05)
    if process_alive(pid, start_token):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return


# ---------------------------------------------------------------------------
# State Loading & Saving
# ---------------------------------------------------------------------------

def load_state() -> dict[str, Any]:
    state = json.loads(json.dumps(DEFAULT_STATE))
    if STATE_FILE.is_file():
        try:
            loaded = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for key, default_val in DEFAULT_STATE.items():
                    if key in loaded and isinstance(loaded[key], type(default_val)):
                        state[key] = loaded[key]
        except (OSError, ValueError):
            pass
    state["fps"] = max(10, min(360, int(state.get("fps", 60))))
    state["volume"] = max(0, min(100, int(state.get("volume", 15))))
    if state["mode"] not in ("per-monitor", "clone", "span"):
        state["mode"] = "per-monitor"
    if state["scaling"] not in ("fill", "fit", "stretch", "default"):
        state["scaling"] = "fill"
    if state["clamp"] not in ("border", "clamp", "repeat"):
        state["clamp"] = "border"
    if state["layer"] not in ("bottom", "background"):
        state["layer"] = "bottom"
    if state["fullscreen_pause"] not in ("active", "all", "off"):
        state["fullscreen_pause"] = "active"
    if state["hwdec"] not in ("auto", "nvdec-copy", "no"):
        state["hwdec"] = "auto"
    if state.get("auto_unload") not in ("off", "fullscreen", "tiled"):
        state["auto_unload"] = "off"
    return state


def save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Monitor Detection (MangoWM mmsg, wlr-randr, then DRM sysfs)
# ---------------------------------------------------------------------------

@dataclass
class MonitorInfo:
    name: str
    width: int = 1920
    height: int = 1080
    x: int = 0
    y: int = 0
    scale: float = 1.0
    active: bool = False


def is_mangowm_session() -> bool:
    """True only when mmsg is installed AND a live MangoWM IPC socket answers."""
    if not shutil.which("mmsg"):
        return False
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or os.environ.get("SWAYSOCK") or os.environ.get("NIRI_SOCKET"):
        if not os.environ.get("MANGO_INSTANCE_SIGNATURE"):
            return False
    if os.environ.get("MANGO_INSTANCE_SIGNATURE"):
        return True
    try:
        res = subprocess.run(
            ["mmsg", "get", "version"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def get_monitors() -> list[MonitorInfo]:
    if shutil.which("mmsg"):
        try:
            res = subprocess.run(
                ["mmsg", "get", "all-monitors"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                raw = json.loads(res.stdout)
                items = raw.get("monitors", []) if isinstance(raw, dict) else raw
                monitors: list[MonitorInfo] = []
                for item in items:
                    if not isinstance(item, dict) or not item.get("name"):
                        continue
                    scale = float(item.get("scale") or 1.0)
                    logical_w = int(item.get("width") or 1920)
                    logical_h = int(item.get("height") or 1080)
                    scaled = scale > 0 and abs(scale - 1.0) > 0.01
                    phys_w = round(logical_w * scale) if scaled else logical_w
                    phys_h = round(logical_h * scale) if scaled else logical_h
                    monitors.append(
                        MonitorInfo(
                            name=str(item["name"]),
                            width=phys_w,
                            height=phys_h,
                            x=int(item.get("x") or 0),
                            y=int(item.get("y") or 0),
                            scale=scale,
                            active=bool(item.get("active")),
                        )
                    )
                if monitors:
                    monitors.sort(key=lambda m: (m.x, m.y, m.name))
                    return monitors
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    if shutil.which("wlr-randr"):
        try:
            res = subprocess.run(
                ["wlr-randr", "--json"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                items = json.loads(res.stdout)
                monitors = []
                for idx, item in enumerate(items):
                    if not item.get("enabled", True):
                        continue
                    pos = item.get("position") or {}
                    w, h = 1920, 1080
                    for mode in item.get("modes", []):
                        if mode.get("current"):
                            w = int(mode.get("width", 1920))
                            h = int(mode.get("height", 1080))
                            break
                    monitors.append(
                        MonitorInfo(
                            name=str(item["name"]),
                            width=w,
                            height=h,
                            x=int(pos.get("x", idx * 1920)),
                            y=int(pos.get("y", 0)),
                            scale=float(item.get("scale", 1.0)),
                            active=(idx == 0),
                        )
                    )
                if monitors:
                    monitors.sort(key=lambda m: (m.x, m.y, m.name))
                    _mark_focused(monitors)
                    return monitors
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    # Last resort: connected DRM connectors (their names match Wayland output names).
    monitors = []
    for status_file in sorted(Path("/sys/class/drm").glob("card*-*/status")):
        try:
            if status_file.read_text(encoding="utf-8").strip() != "connected":
                continue
        except OSError:
            continue
        name = status_file.parent.name.split("-", 1)[1]
        monitors.append(MonitorInfo(name=name, x=len(monitors) * 1920, active=not monitors))
    if monitors:
        _mark_focused(monitors)
        return monitors
    return [MonitorInfo(name="default", active=True)]


def _focused_output_hint() -> str | None:
    """Focused output on compositors without mmsg (Hyprland, Sway, niri)."""
    probes = [
        (["hyprctl", "-j", "activeworkspace"], lambda d: d.get("monitor")),
        (["swaymsg", "-r", "-t", "get_outputs"], lambda d: next((o["name"] for o in d if o.get("focused")), None)),
        (["niri", "msg", "-j", "focused-output"], lambda d: d.get("name")),
    ]
    for argv, pick in probes:
        if not shutil.which(argv[0]):
            continue
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=2, check=False)
            if res.returncode == 0 and res.stdout.strip():
                name = pick(json.loads(res.stdout))
                if name:
                    return str(name)
        except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError, AttributeError):
            continue
    return None


def _mark_focused(monitors: list[MonitorInfo]) -> None:
    hint = _focused_output_hint()
    if hint and any(m.name == hint for m in monitors):
        for m in monitors:
            m.active = m.name == hint


def focused_monitor_name(monitors: list[MonitorInfo] | None = None) -> str:
    mons = monitors if monitors is not None else get_monitors()
    for m in mons:
        if m.active:
            return m.name
    return mons[0].name if mons else "default"


# ---------------------------------------------------------------------------
# Steam Workshop & Wallpaper Discovery
# ---------------------------------------------------------------------------

@dataclass
class PropertyDef:
    key: str
    prop_type: str  # "bool" | "slider" | "combo" | "color" | "textinput" | "group"
    label: str
    default: Any
    order: int = 0
    min_val: float = 0.0
    max_val: float = 100.0
    step: float = 1.0
    precision: int = 2
    options: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class WallpaperItem:
    key: str            # Workshop numeric ID (e.g. "3300031038") or "preset:deep_space" / folder path
    bg_arg: str         # Exact argument to pass to `linux-wallpaperengine --bg`
    title: str
    wp_type: str        # "scene" | "video" | "web" | "application"
    source: str         # "workshop" | "myprojects" | "presets" | "custom"
    folder: Path
    preview_path: Path | None = None
    video_path: Path | None = None
    tags: list[str] = field(default_factory=list)
    description: str = ""
    workshop_id: str = ""
    audio_reactive: bool = False
    properties: list[PropertyDef] = field(default_factory=list)


def steam_enabled() -> bool:
    return bool(load_state().get("steam_integration", True))


def steam_roots() -> list[Path]:
    if not steam_enabled():
        return []
    candidates = [
        HOME / ".local/share/Steam",
        HOME / ".steam/steam",
        HOME / ".steam/root",
        HOME / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]
    roots: list[Path] = []
    seen: set[Path] = set()

    def add_root(p: Path) -> None:
        try:
            real = p.resolve()
        except OSError:
            return
        if real.is_dir() and real not in seen:
            seen.add(real)
            roots.append(real)

    for cand in candidates:
        add_root(cand)
        vdf = cand / "steamapps/libraryfolders.vdf"
        if vdf.is_file():
            try:
                text = vdf.read_text(encoding="utf-8", errors="replace")
                for match in re.finditer(r'"path"\s+"([^"]+)"', text):
                    raw_path = match.group(1).replace("\\\\", "/")
                    add_root(Path(raw_path))
            except OSError:
                pass
    return roots


def find_assets_dir() -> Path | None:
    for root in steam_roots():
        assets = root / "steamapps/common/wallpaper_engine/assets"
        if assets.is_dir():
            return assets
    for fallback in (
        Path("/opt/linux-wallpaperengine/assets"),
        HOME / ".local/share/wallpaper_engine/assets",
    ):
        if fallback.is_dir():
            return fallback
    return None


def _clean_label(raw: str, fallback: str) -> str:
    text = (raw or "").strip()
    if not text:
        return fallback
    # Built-in projects often store a localization key instead of a caption.
    prefix = re.match(r"ui_(?:browse|editor)_properties_(.+)$", text)
    if prefix:
        return prefix[1].replace("_", " ").title().replace(" Fx", " FX")
    text = re.sub(r"<[^>]+>", "", text).strip()
    return text or fallback


def _parse_json_lenient(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except ValueError:
        cleaned = re.sub(r",\s*([}\]])", r"\1", raw)
        try:
            data = json.loads(cleaned)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None


def _safe_int(val: Any, default: int) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
        return num if num == num and num not in (float("inf"), float("-inf")) else default
    except (TypeError, ValueError):
        return default


def _parse_properties(raw_props: Any) -> list[PropertyDef]:
    if not isinstance(raw_props, dict):
        return []
    props: list[PropertyDef] = []
    for idx, (key, spec) in enumerate(raw_props.items()):
        if not isinstance(spec, dict):
            continue
        ptype = str(spec.get("type") or "").strip().lower()
        if ptype not in ("bool", "slider", "combo", "color", "textinput", "text", "group"):
            continue
        if ptype == "text":
            ptype = "textinput"
        raw_order = spec.get("order")
        if raw_order is None:
            raw_order = spec.get("index")
        order = _safe_int(raw_order, idx)
        label = _clean_label(str(spec.get("text") or ""), str(key))
        val = spec.get("value")
        min_v = _safe_float(spec.get("min"), 0.0)
        max_v = _safe_float(spec.get("max"), 100.0)
        if max_v < min_v:
            min_v, max_v = max_v, min_v
        fraction = bool(spec.get("fraction", False))
        precision = _safe_int(spec.get("precision"), 2 if fraction else 0)
        default_step = 0.1 if fraction else (1.0 if (max_v - min_v) >= 5 else 0.05)
        step = _safe_float(spec.get("step"), default_step)
        if step <= 0:
            step = default_step
        options: list[tuple[str, str]] = []
        if ptype == "combo" and isinstance(spec.get("options"), list):
            for opt in spec["options"]:
                if isinstance(opt, dict) and "value" in opt:
                    value = str(opt["value"])
                    options.append((_clean_label(str(opt.get("label", value)), value), value))
        props.append(
            PropertyDef(
                key=key,
                prop_type=ptype,
                label=label,
                default=val,
                order=order,
                min_val=min_v,
                max_val=max_v,
                step=step,
                precision=max(0, min(4, precision)),
                options=options,
            )
        )
    props.sort(key=lambda p: (p.order, p.key))
    return props


def _parse_wallpaper_dir(folder: Path, source: str) -> WallpaperItem | None:
    proj_file = folder / "project.json"
    if not proj_file.is_file():
        return None
    data = _parse_json_lenient(proj_file)
    if not data:
        return None

    title = str(data.get("title") or folder.name).strip() or folder.name
    wp_type = str(data.get("type") or "scene").strip().lower()
    raw_tags = data.get("tags")
    if isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tags = [raw_tags.strip()]
    else:
        tags = []

    preview_name = str(data.get("preview") or "").strip()
    preview_path: Path | None = None
    if preview_name and (folder / preview_name).is_file():
        preview_path = folder / preview_name
    else:
        for candidate in ("preview.jpg", "preview.gif", "preview.png", "preview.webp"):
            if (folder / candidate).is_file():
                preview_path = folder / candidate
                break

    file_rel = str(data.get("file") or "").strip()
    video_path: Path | None = None
    if file_rel and (folder / file_rel).is_file():
        cand = folder / file_rel
        if cand.suffix.lower() in VIDEO_EXTS:
            video_path = cand

    general = data.get("general") if isinstance(data.get("general"), dict) else {}
    audio_reactive = bool(general.get("supportsaudioprocessing"))
    properties = _parse_properties(general.get("properties"))

    workshop_id = str(data.get("workshopid") or (folder.name if source == "workshop" and folder.name.isdigit() else ""))
    if source == "workshop" and folder.name.isdigit():
        key = folder.name
        # Pass absolute folder path so linux-wallpaperengine works across all Steam libraries
        bg_arg = str(folder)
    else:
        key = f"{source}:{folder.name}"
        bg_arg = str(folder)

    return WallpaperItem(
        key=key,
        bg_arg=bg_arg,
        title=title,
        wp_type=wp_type,
        source=source,
        folder=folder,
        preview_path=preview_path,
        video_path=video_path,
        tags=tags,
        description=str(data.get("description") or "").strip(),
        workshop_id=workshop_id,
        audio_reactive=audio_reactive,
        properties=properties,
    )


def scan_wallpapers(extra_dirs: list[str] | None = None) -> list[WallpaperItem]:
    items: list[WallpaperItem] = []
    seen_folders: set[Path] = set()

    def scan_parent(parent: Path, source: str) -> None:
        if not parent.is_dir():
            return
        try:
            children = sorted(parent.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue  # dot-dirs are in-progress imports
            try:
                real = child.resolve()
            except OSError:
                continue
            if real in seen_folders:
                continue
            try:
                item = _parse_wallpaper_dir(real, source)
            except Exception:
                continue
            if item:
                seen_folders.add(real)
                items.append(item)

    scan_parent(LIBRARY_DIR, "local")
    for root in steam_roots():
        scan_parent(root / "steamapps/workshop/content" / WORKSHOP_APP_ID, "workshop")
        scan_parent(root / "steamapps/common/wallpaper_engine/projects/myprojects", "myprojects")
        scan_parent(root / "steamapps/common/wallpaper_engine/projects/defaultprojects", "presets")
    if steam_enabled():
        scan_parent(STEAMCMD_DIR / "steamapps/workshop/content" / WORKSHOP_APP_ID, "workshop")

    for raw in extra_dirs or []:
        p = Path(os.path.expanduser(raw))
        if (p / "project.json").is_file():
            try:
                real = p.resolve()
            except OSError:
                continue
            if real not in seen_folders:
                try:
                    item = _parse_wallpaper_dir(real, "custom")
                except Exception:
                    item = None
                if item:
                    seen_folders.add(real)
                    items.append(item)
        else:
            scan_parent(p, "custom")

    source_rank = {"local": 0, "workshop": 1, "myprojects": 2, "custom": 3, "presets": 4}
    items.sort(key=lambda w: (source_rank.get(w.source, 9), w.title.lower(), w.key))
    return items


def resolve_wallpaper(query: str, catalog: list[WallpaperItem] | None = None) -> WallpaperItem | None:
    items = catalog if catalog is not None else scan_wallpapers(load_state().get("extra_dirs"))
    q = query.strip()
    if not q:
        return None
    for item in items:
        if q in (item.key, item.workshop_id, str(item.folder), item.folder.name):
            return item
    expanded = Path(os.path.expanduser(q))
    if (expanded / "project.json").is_file():
        return _parse_wallpaper_dir(expanded.resolve(), "custom")
    q_low = q.lower()
    for item in items:
        if q_low in item.title.lower():
            return item
    return None


# ---------------------------------------------------------------------------
# Local Video Library (works without Steam)
# ---------------------------------------------------------------------------

def _grab_frame(video: Path, out: Path) -> bool:
    if not shutil.which("ffmpeg"):
        return False
    for seek in ("1", "0"):  # clips shorter than 1s have no frame at 1s
        res = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", seek, "-i", str(video),
             "-frames:v", "1", "-vf", "scale=960:-2", str(out)],
            capture_output=True, timeout=30, check=False,
        )
        if res.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return True
    return False


def import_video(src: Path, title: str = "") -> WallpaperItem:
    """Copy a user video into the library as a Wallpaper Engine "video" project."""
    src = src.expanduser()
    if not src.is_file():
        raise ValueError(f"Not a file: {src}")
    ext = src.suffix.lower()
    if ext not in VIDEO_EXTS:
        raise ValueError(f"Unsupported format {ext or '(none)'}: use {', '.join(sorted(VIDEO_EXTS))}")
    if shutil.which("ffprobe"):
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", str(src)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if "video" not in probe.stdout:
            raise ValueError(f"{src.name} has no playable video stream.")
    title = title.strip() or re.sub(r"[_.]+", " ", src.stem).strip() or "Video"
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "video"

    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".import-", dir=LIBRARY_DIR))
    try:
        video_name = f"video{ext}"
        shutil.copyfile(src, tmp / video_name)
        project: dict[str, Any] = {
            "title": title,
            "type": "video",
            "file": video_name,
            "tags": ["My Videos"],
            "description": f"Imported from {src.name}",
        }
        if ext == ".gif":
            project["preview"] = video_name
        elif _grab_frame(tmp / video_name, tmp / "preview.jpg"):
            project["preview"] = "preview.jpg"
        (tmp / "project.json").write_text(json.dumps(project, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o755)
        dest = LIBRARY_DIR / f"{slug}-{uuid.uuid4().hex[:6]}"
        os.rename(tmp, dest)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    item = _parse_wallpaper_dir(dest, "local")
    if item is None:
        raise ValueError("Import failed: project.json could not be read back.")
    return item


def remove_local_item(item: WallpaperItem) -> tuple[bool, str]:
    """Delete an imported video and drop every reference to it."""
    try:
        inside = item.folder.resolve().parent == LIBRARY_DIR.resolve()
    except OSError:
        inside = False
    if item.source != "local" or not inside:
        return False, "Only videos you imported can be removed."
    st = load_state()
    in_use = item.key in (st.get("assignments") or {}).values() or item.key in (
        st.get("clone_wallpaper"),
        st.get("span_wallpaper"),
    )
    st["assignments"] = {m: k for m, k in (st.get("assignments") or {}).items() if k != item.key}
    for field_name in ("clone_wallpaper", "span_wallpaper"):
        if st.get(field_name) == item.key:
            st[field_name] = ""
    st["favorites"] = [k for k in st.get("favorites") or [] if k != item.key]
    (st.get("properties") or {}).pop(item.key, None)
    save_state(st)
    if in_use and st.get("enabled"):
        start_or_restart_daemon(st, sync_theme=False)  # stops the engine if nothing is left
    fallback_still = STILLS_DIR / f"fallback-{hashlib.sha1(str(item.folder).encode()).hexdigest()[:12]}.png"
    still_file = still_cache_path(item)
    thumb_file = thumb_cache_path(item)
    shutil.rmtree(item.folder, ignore_errors=True)
    thumb_file.unlink(missing_ok=True)
    still_file.unlink(missing_ok=True)
    fallback_still.unlink(missing_ok=True)
    return True, f"Removed “{item.title}”."


# ---------------------------------------------------------------------------
# Steam Workshop Downloads (steamcmd, or Steam client subscription fallback)
# ---------------------------------------------------------------------------

WORKSHOP_BROWSE_URI = f"steam://url/SteamWorkshopPage/{WORKSHOP_APP_ID}"


WORKSHOP_SORTS = (
    ("textsearch", "Relevance"), ("trend", "Trending"),
    ("mostrecent", "Newest"), ("totaluniquesubscribers", "Most subscribed"),
)
WORKSHOP_TAGS = ("", "Scene", "Video", "Web", "Audio responsive", "Approved", "Customizable")


@dataclass(frozen=True)
class WorkshopResult:
    wid: str
    title: str
    creator: str
    preview: str
    description: str
    tags: tuple[str, ...]
    size: int
    subscribers: int

    @property
    def summary(self) -> str:
        kind = next((tag for tag in self.tags if tag in ("Scene", "Video", "Web")), "Wallpaper")
        resolution = next((tag for tag in self.tags if re.search(r"\d+ x \d+", tag)), "")
        size = f"{self.size / 1048576:.1f} MB" if self.size else ""
        return "  ·  ".join(part for part in (kind, resolution, size) if part)


@dataclass(frozen=True)
class WorkshopPage:
    items: list[WorkshopResult]
    page: int
    pages: int
    total: int


def parse_workshop_page(html: str) -> WorkshopPage:
    """Read the public Workshop's embedded search data without running page scripts."""
    match = re.search(r'<script\b[^>]*\bid="valve-ssr-data"[^>]*>(.*?)</script>', html, re.S)
    if match:
        try:
            context = json.loads(match[1])["renderContext"]
            queries = json.loads(context["queryData"])["queries"]
            data = next(q["state"]["data"] for q in queries
                        if q["queryKey"][0] == "workshop_browse"
                        and str(q["queryKey"][1]["appid"]) == WORKSHOP_APP_ID)
            if data.get("eresult") != 1 or not isinstance(data["results"], list):
                raise ValueError
            authors = {}
            for creator in data.get("creator_player_link_details", []):
                public = creator.get("public_data", {})
                authors[str(public.get("steamid"))] = str(public.get("persona_name") or "")
            items = []
            for row in data["results"]:
                wid = str(row.get("publishedfileid", ""))
                if (not re.fullmatch(r"[0-9]{5,12}", wid) or row.get("banned")
                        or str(row.get("consumer_appid")) != WORKSHOP_APP_ID):
                    continue
                items.append(WorkshopResult(
                    wid, str(row.get("title") or wid), authors.get(str(row.get("creator")), ""),
                    str(row.get("preview_url") or ""), str(row.get("short_description") or ""),
                    tuple(str(t["tag"]) for t in row.get("tags", []) if t.get("tag")),
                    int(row.get("file_size") or 0), int(row.get("subscriptions") or 0),
                ))
            return WorkshopPage(items, int(data["current_page"]), int(data["total_pages"]), int(data["total_count"]))
        except (ValueError, TypeError, AttributeError, KeyError, IndexError, StopIteration):
            pass
    raise ValueError("Steam did not return a readable Workshop page. Retry or browse in Steam.")


STEAM_ALLOWED_HOSTS = frozenset({
    "steamcommunity.com",
    "images.steamusercontent.com",
    "steamuserimages-a.akamaihd.net",
})
STEAM_PREVIEW_HOSTS = frozenset({
    "images.steamusercontent.com",
    "steamuserimages-a.akamaihd.net",
})
WS_THUMBS_DIR = CACHE_DIR / "workshop-thumbs"


def _is_valid_image_bytes(data: bytes) -> bool:
    if data.startswith((b"GIF8", b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        return True
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _steam_get(url: str, limit: int) -> bytes:
    from urllib.parse import urljoin, urlsplit
    from urllib.request import HTTPRedirectHandler, Request, build_opener

    class SafeSteamRedirect(HTTPRedirectHandler):
        def redirect_request(self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Request | None:
            resolved = urljoin(req.full_url, newurl)
            parsed = urlsplit(resolved)
            if parsed.scheme != "https" or parsed.hostname not in STEAM_ALLOWED_HOSTS:
                return None
            return super().redirect_request(req, fp, code, msg, headers, resolved)

    request = Request(url, headers={"User-Agent": "WM-Wallpaper-Engine/1.0"})
    with build_opener(SafeSteamRedirect).open(request, timeout=12) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("Steam response exceeded the size limit.")
    return body


def workshop_search(query: str, page: int = 1, sort: str = "textsearch", tag: str = "") -> WorkshopPage:
    from urllib.parse import urlencode

    if not steam_enabled():
        raise ValueError("Steam integration is off.")
    if sort not in dict(WORKSHOP_SORTS) or tag not in WORKSHOP_TAGS or page < 1:
        raise ValueError("Invalid Workshop filters.")
    params = {
        "appid": WORKSHOP_APP_ID, "l": "english", "p": str(page), "searchtext": query.strip(),
        "browsesort": "trend" if not query.strip() and sort == "textsearch" else sort,
    }
    if tag:
        params["requiredtags[]"] = tag
    url = "https://steamcommunity.com/workshop/browse/?" + urlencode(params)
    return parse_workshop_page(_steam_get(url, 5 * 1024 * 1024).decode("utf-8", "replace"))


def workshop_preview(url: str) -> bytes:
    from urllib.parse import urlsplit

    if not steam_enabled():
        return b""
    # The preview URL comes from remote metadata. Only fetch Steam-hosted UGC images.
    parsed = urlsplit((url or "").strip())
    if parsed.scheme != "https" or parsed.hostname not in STEAM_PREVIEW_HOSTS:
        return b""
    if not re.fullmatch(r"/ugc/[0-9]+/[a-fA-F0-9]+/?", parsed.path):
        return b""

    clean_path = parsed.path.rstrip("/") + "/"
    cache_key = hashlib.sha1(clean_path.encode("utf-8")).hexdigest()[:20]
    cached_file = WS_THUMBS_DIR / f"{cache_key}.img"
    if cached_file.is_file():
        try:
            cached = cached_file.read_bytes()
            if _is_valid_image_bytes(cached):
                return cached
        except OSError:
            pass

    fetch_url = f"https://{parsed.hostname}{clean_path}?imw=480&imh=270&ima=fit&impolicy=Letterbox"
    data = _steam_get(fetch_url, 4 * 1024 * 1024)
    if not _is_valid_image_bytes(data):
        return b""
    try:
        WS_THUMBS_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".ws-", dir=WS_THUMBS_DIR)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, cached_file)
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    except OSError:
        pass
    return data


def parse_workshop_id(text: str) -> str | None:
    """Accept a bare Workshop ID or any steamcommunity URL carrying ?id=<n>."""
    t = (text or "").strip()
    m = re.search(r"[?&]id=(\d{5,12})\b", t) or re.fullmatch(r"(\d{5,12})", t)
    return m.group(1) if m else None


def workshop_item_dir(wid: str) -> Path | None:
    roots = steam_roots()  # empty when the Steam integration is off
    bases = [r / "steamapps/workshop/content" / WORKSHOP_APP_ID for r in roots]
    if roots or steam_enabled():
        bases.append(STEAMCMD_DIR / "steamapps/workshop/content" / WORKSHOP_APP_ID)
    for base in bases:
        if (base / wid / "project.json").is_file():
            return base / wid
    return None


def open_in_steam(uri: str) -> bool:
    opener = shutil.which("steam") or shutil.which("xdg-open")
    if not opener:
        return False
    subprocess.Popen(
        [opener, uri],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(HOME),
        env=clean_external_env(),
        start_new_session=True,
    )
    return True


def workshop_download(wid: str, steam_user: str) -> tuple[bool, str]:
    """Download a Workshop item. Returns (done_now, message).

    Without steamcmd, opens the item in the Steam client: subscribing there makes
    Steam download it into the library folder we already scan (done_now=False).
    """
    if not re.fullmatch(r"\d{5,12}", wid or ""):
        return False, f"Invalid Workshop ID: {wid!r}"
    if not steam_enabled():
        return False, "Steam integration is off (enable it in the Workshop tab or `steam on`)."
    steamcmd = shutil.which("steamcmd")
    if not steamcmd:
        if open_in_steam(f"steam://url/CommunityFilePage/{wid}"):
            return False, "Opened in Steam: click Subscribe and it downloads automatically (install steamcmd for one-click downloads)."
        return False, "Neither steamcmd nor the Steam client is installed."
    user = (steam_user or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{2,64}", user):
        return False, "Set your Steam username first (the account that owns Wallpaper Engine)."

    STEAMCMD_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [
        steamcmd,
        "+@NoPromptForPassword", "1",  # fail instead of hanging on a password prompt
        "+force_install_dir", str(STEAMCMD_DIR),
        "+login", user,
        "+workshop_download_item", WORKSHOP_APP_ID, wid,
        "+quit",
    ]
    try:
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=1800, check=False
        )
    except subprocess.TimeoutExpired:
        return False, "steamcmd timed out after 30 minutes."
    except OSError as exc:
        return False, f"Could not run steamcmd: {exc}"
    out = res.stdout + res.stderr
    if "Success. Downloaded item" in out and workshop_item_dir(wid):
        return True, f"Downloaded Workshop item {wid}."
    if re.search(r"password|Cached credentials|Login Failure|Two-factor|Steam Guard", out, re.I):
        return False, f"Steam login needed once: run `steamcmd +login {user} +quit` in a terminal, then retry."
    tail = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip()), f"exit {res.returncode}")
    return False, f"steamcmd failed: {tail}"


# ---------------------------------------------------------------------------
# Thumbnail & Still-Image Extraction
# ---------------------------------------------------------------------------

def thumb_cache_path(item: WallpaperItem) -> Path:
    digest = hashlib.sha1(str(item.folder).encode("utf-8")).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", item.key)[:40]
    return THUMBS_DIR / f"{safe}-{digest}.jpg"


def still_cache_path(item: WallpaperItem) -> Path:
    digest = hashlib.sha1(str(item.folder).encode("utf-8")).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", item.key)[:40]
    return STILLS_DIR / f"{safe}-{digest}.png"


def ensure_thumbnail(item: WallpaperItem) -> Path | None:
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    target = thumb_cache_path(item)
    source = item.preview_path or item.video_path
    if source is None or not source.is_file():
        return None
    try:
        if target.is_file() and target.stat().st_mtime >= source.stat().st_mtime and target.stat().st_size > 0:
            return target
    except OSError:
        pass

    ext = source.suffix.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp"} and shutil.which("ffmpeg") is None:
        try:
            shutil.copy2(source, target)
            return target
        except OSError:
            return source

    if shutil.which("ffmpeg"):
        fd, tmp_str = tempfile.mkstemp(prefix=".thumb-", suffix=".jpg", dir=THUMBS_DIR)
        os.close(fd)
        tmp = Path(tmp_str)
        try:
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
            if source == item.video_path:
                cmd += ["-ss", "00:00:01"]
            cmd += [
                "-i",
                str(source),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:270:force_original_aspect_ratio=increase,crop=480:270",
                "-q:v",
                "3",
                str(tmp),
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=10, check=False)
            if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                os.replace(tmp, target)
                return target
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            tmp.unlink(missing_ok=True)

    return source if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"} else None


def extract_fallback_still(item: WallpaperItem) -> Path | None:
    """High-res still fallback when a live screenshot hasn't landed yet."""
    STILLS_DIR.mkdir(parents=True, exist_ok=True)
    fallback = STILLS_DIR / f"fallback-{hashlib.sha1(str(item.folder).encode()).hexdigest()[:12]}.png"
    source = item.video_path or item.preview_path
    if source is None or not source.is_file():
        return None
    if source.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"} and source != item.video_path:
        return source
    if shutil.which("ffmpeg"):
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if source == item.video_path:
            cmd += ["-ss", "00:00:01"]
        cmd += ["-i", str(source), "-frames:v", "1", str(fallback)]
        res = subprocess.run(cmd, capture_output=True, timeout=12, check=False)
        if res.returncode == 0 and fallback.is_file() and fallback.stat().st_size > 0:
            return fallback
    return ensure_thumbnail(item)


# ---------------------------------------------------------------------------
# Command Builder & Daemon Lifecycle
# ---------------------------------------------------------------------------

MEMOPT_C_SOURCE = r"""
#define _GNU_SOURCE
#include <errno.h>
#include <malloc.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#ifndef MADV_PAGEOUT
#define MADV_PAGEOUT 21
#endif

static int is_hot_runtime_lib(const char *path) {
    return strstr(path, "liblinux-wallpaperengine-lib.so") != NULL ||
           strstr(path, "/libc.so") != NULL ||
           strstr(path, "/libm.so") != NULL ||
           strstr(path, "/libstdc++.so") != NULL ||
           strstr(path, "/libwayland-") != NULL ||
           strstr(path, "/libEGL") != NULL ||
           strstr(path, "/libGL") != NULL ||
           strstr(path, "/libgallium") != NULL ||
           strstr(path, "/libdrm") != NULL;
}

static void reclaim_pass(int skip_cef, int aggressive) {
    malloc_trim(0);
    FILE *f = fopen("/proc/self/maps", "r");
    if (!f) return;
    char line[1024];
    while (fgets(line, sizeof(line), f)) {
        unsigned long lo = 0, hi = 0;
        char perms[8] = {0};
        int path_off = 0;
        if (sscanf(line, "%lx-%lx %7s %*s %*s %*s %n", &lo, &hi, perms, &path_off) < 3)
            continue;
        if (hi <= lo || perms[0] == '-')
            continue;
        const char *path = (path_off > 0) ? line + path_off : "";
        while (*path == ' ' || *path == '\t') path++;
        char clean_path[512] = {0};
        strncpy(clean_path, path, sizeof(clean_path) - 1);
        char *nl = strchr(clean_path, '\n');
        if (nl) *nl = 0;

        if (clean_path[0] == '/' && strncmp(clean_path, "/dev/", 5) != 0) {
            if (skip_cef && strstr(clean_path, "libcef.so"))
                continue;
            if (strchr(perms, 'w') != NULL)
                continue;
            if (!aggressive && is_hot_runtime_lib(clean_path))
                continue;
            madvise((void *)lo, hi - lo, MADV_PAGEOUT);
        }
    }
    fclose(f);
    malloc_trim(0);
}

static void *worker(void *arg) {
    (void)arg;
    int skip_cef = getenv("WMWE_HAS_WEB") != NULL;
    sleep(3);
    reclaim_pass(skip_cef, 1);
    sleep(8);
    reclaim_pass(skip_cef, 0);
    /* Steady state: cheap heap trims; pageout rarely, since pages still in use
       would just fault back in (CPU + IO) right after every pass. */
    for (unsigned tick = 1;; tick++) {
        sleep(60);
        if (tick % 10 == 0)
            reclaim_pass(skip_cef, 0);
        else
            malloc_trim(0);
    }
    return NULL;
}

__attribute__((constructor))
static void init_memopt(void) {
    if (!program_invocation_short_name ||
        (strcmp(program_invocation_short_name, "linux-wallpaperengine") != 0 &&
         strcmp(program_invocation_short_name, ".linux-wallpaperengine-wrapped") != 0)) {
        return;
    }
    mallopt(M_ARENA_MAX, 2);
    mallopt(M_MMAP_THRESHOLD, 64 * 1024);
    mallopt(M_TRIM_THRESHOLD, 64 * 1024);
    mallopt(M_TOP_PAD, 0);
    pthread_t th;
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
    pthread_attr_setstacksize(&attr, 65536);
    if (pthread_create(&th, &attr, worker, NULL) == 0) {
        pthread_setname_np(th, "we-memopt");
    }
    pthread_attr_destroy(&attr);
}
"""


def ensure_memopt_preload() -> Path | None:
    """Compile the lightweight malloc_trim + cold-library pageout helper once."""
    stamp_file = CACHE_DIR / "libwe_memopt.version"
    if MEMOPT_SO.is_file() and stamp_file.is_file():
        try:
            if stamp_file.read_text(encoding="utf-8").strip() == MEMOPT_SRC_VERSION:
                return MEMOPT_SO
        except OSError:
            pass

    compiler = shutil.which("gcc") or shutil.which("cc") or shutil.which("clang")
    if not compiler:
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    c_path = CACHE_DIR / "we_memopt.c"
    tmp_so = CACHE_DIR / f".libwe_memopt.{os.getpid()}.so"
    try:
        c_path.write_text(MEMOPT_C_SOURCE, encoding="utf-8")
        res = subprocess.run(
            [compiler, "-O2", "-shared", "-fPIC", str(c_path), "-o", str(tmp_so), "-lpthread"],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and tmp_so.is_file():
            os.replace(tmp_so, MEMOPT_SO)
            atomic_write_text(stamp_file, MEMOPT_SRC_VERSION + "\n")
            return MEMOPT_SO
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    finally:
        tmp_so.unlink(missing_ok=True)
    return None


def process_pss_mb(pid: int | None) -> tuple[float, float] | None:
    """Return (pss_mb, private_dirty_mb) from /proc/<pid>/smaps_rollup."""
    if not pid or pid <= 0:
        return None
    try:
        text = Path(f"/proc/{pid}/smaps_rollup").read_text(encoding="utf-8", errors="replace")
        pss_kb = 0
        priv_kb = 0
        for line in text.splitlines():
            if line.startswith("Pss:"):
                pss_kb = int(line.split()[1])
            elif line.startswith("Private_Dirty:"):
                priv_kb = int(line.split()[1])
        if pss_kb > 0:
            return round(pss_kb / 1024.0, 1), round(priv_kb / 1024.0, 1)
    except (OSError, ValueError, IndexError):
        pass
    return None


def python_malloc_trim() -> None:
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def format_property_value(prop_type: str, val: Any) -> str:
    if prop_type == "bool":
        return "1" if bool(val) else "0"
    if prop_type == "slider":
        if isinstance(val, float) and not val.is_integer():
            return f"{val:.4f}".rstrip("0").rstrip(".")
        return str(val)
    return str(val)


def active_plan(
    state: dict[str, Any],
    monitors: list[MonitorInfo],
    catalog_by_key: dict[str, WallpaperItem],
) -> tuple[str, dict[str, WallpaperItem], WallpaperItem | None]:
    """Return (mode, per_monitor_items, span_item) for connected monitors."""
    mode = state.get("mode", "per-monitor")
    mon_names = [m.name for m in monitors]

    if mode == "span":
        key = state.get("span_wallpaper") or state.get("clone_wallpaper") or ""
        item = catalog_by_key.get(key)
        if not item and state.get("assignments"):
            for k in state["assignments"].values():
                if k in catalog_by_key:
                    item = catalog_by_key[k]
                    break
        if item and len(mon_names) >= 2:
            return "span", {}, item
        if item and mon_names:
            return "per-monitor", {mon_names[0]: item}, None
        return "span", {}, None

    if mode == "clone":
        key = state.get("clone_wallpaper") or ""
        item = catalog_by_key.get(key)
        if not item and state.get("assignments"):
            for k in state["assignments"].values():
                if k in catalog_by_key:
                    item = catalog_by_key[k]
                    break
        if item:
            return "clone", {m: item for m in mon_names}, None
        return "clone", {}, None

    # per-monitor
    assigned: dict[str, WallpaperItem] = {}
    raw_map = state.get("assignments") or {}
    for m in mon_names:
        key = raw_map.get(m)
        if key and key in catalog_by_key:
            assigned[m] = catalog_by_key[key]
    return "per-monitor", assigned, None


def build_engine_command(
    state: dict[str, Any],
    monitors: list[MonitorInfo],
    catalog: list[WallpaperItem],
    screenshot_target: Path | None = None,
) -> tuple[list[str], WallpaperItem | None]:
    binary = shutil.which("linux-wallpaperengine") or "/usr/bin/linux-wallpaperengine"
    by_key = {item.key: item for item in catalog}
    mode, per_mon, span_item = active_plan(state, monitors, by_key)

    if mode == "span" and span_item is None:
        return [], None
    if mode != "span" and not per_mon:
        return [], None

    nice = shutil.which("nice")
    # Lower CPU priority so the wallpaper never competes with foreground apps.
    cmd: list[str] = ([nice, "-n", "10"] if nice else []) + [
        binary,
        "--layer",
        str(state.get("layer", "bottom")),
        "--fps",
        str(int(state.get("fps", 60))),
    ]

    hwdec = str(state.get("hwdec", "auto"))
    if hwdec in ("auto", "nvdec-copy", "no"):
        cmd += ["--hwdec", hwdec]

    # Video wallpapers only need *an* assets folder to exist; scenes need the real one.
    assets = find_assets_dir()
    if assets is None:
        ASSETS_STUB_DIR.mkdir(parents=True, exist_ok=True)
        assets = ASSETS_STUB_DIR
    cmd += ["--assets-dir", str(assets)]

    fs_pause = state.get("fullscreen_pause", "active")
    if fs_pause == "off":
        cmd.append("--no-fullscreen-pause")
    elif fs_pause == "active":
        cmd.append("--fullscreen-pause-only-active")
    for appid in state.get("fullscreen_ignore_appids") or []:
        if str(appid).strip():
            cmd += ["--fullscreen-pause-ignore-appid", str(appid).strip()]

    if state.get("silent", False):
        cmd.append("--silent")
    else:
        cmd += ["--volume", str(int(state.get("volume", 15)))]

    if not state.get("automute", True):
        cmd.append("--noautomute")

    if state.get("disable_particles", False):
        cmd.append("--disable-particles")
    if state.get("disable_mouse", False):
        cmd.append("--disable-mouse")
    if state.get("disable_parallax", False):
        cmd.append("--disable-parallax")

    scaling = str(state.get("scaling", "fill"))
    clamp = str(state.get("clamp", "border"))

    primary_item: WallpaperItem | None = None
    active_items: list[WallpaperItem] = []

    if mode == "span" and span_item is not None:
        span_arg = ",".join(m.name for m in monitors)
        cmd += [
            "--screen-span",
            span_arg,
            "--bg",
            span_item.bg_arg,
            "--scaling",
            scaling,
            "--clamp",
            clamp,
        ]
        primary_item = span_item
        active_items.append(span_item)
    else:
        foc = focused_monitor_name(monitors)
        for m in monitors:
            item = per_mon.get(m.name)
            if not item:
                continue
            cmd += [
                "--screen-root",
                m.name,
                "--bg",
                item.bg_arg,
                "--scaling",
                scaling,
                "--clamp",
                clamp,
            ]
            active_items.append(item)
            if m.name == foc or primary_item is None:
                primary_item = item

    # Skip PipeWire/PulseAudio loopback + FFT threads whenever disabled OR when
    # Memory Saver is active and no running wallpaper uses audio reactivity.
    any_audio_reactive = any(it.audio_reactive for it in active_items)
    if not state.get("audio_processing", True) or (
        state.get("memory_saver", True) and not any_audio_reactive
    ):
        cmd.append("--no-audio-processing")

    # Apply saved per-wallpaper properties. Give the focused/primary wallpaper
    # precedence when two active wallpapers share a generic property name
    # (e.g. schemecolor, bloom), while still keeping all unique keys from every screen.
    saved_props_all = state.get("properties") or {}
    merged_props: dict[str, str] = {}
    ordered_items = [it for it in active_items if it is not primary_item]
    if primary_item is not None:
        ordered_items.append(primary_item)
    for item in ordered_items:
        item_saved = saved_props_all.get(item.key)
        if not isinstance(item_saved, dict):
            continue
        prop_types = {p.key: p.prop_type for p in item.properties}
        for pkey, pval in item_saved.items():
            if pkey not in prop_types:
                continue
            ptype = prop_types[pkey]
            if ptype == "group":
                continue
            merged_props[pkey] = format_property_value(ptype, pval)
    for pkey, formatted in merged_props.items():
        cmd += ["--set-property", f"{pkey}={formatted}"]

    if screenshot_target is not None:
        STILLS_DIR.mkdir(parents=True, exist_ok=True)
        cmd += ["--screenshot", str(screenshot_target), "--screenshot-delay", "30"]

    return cmd, primary_item


def _stop_running_unlocked(rt: Path) -> bool:
    pid_file = rt / "wallpaperengine.pid.json"
    stopped_any = False
    if pid_file.is_file():
        try:
            rec = json.loads(pid_file.read_text(encoding="utf-8"))
            pid = int(rec.get("pid", 0))
            token = rec.get("start")
            if process_alive(pid, token):
                terminate_pid(pid, token)
                stopped_any = True
        except (OSError, ValueError):
            pass
        pid_file.unlink(missing_ok=True)

    for stray_pid in session_engine_pids():
        terminate_pid(stray_pid)
        stopped_any = True
    return stopped_any


def _stop_watcher_unlocked(rt: Path) -> None:
    wpid_file = rt / "wallpaperengine-occlusion.pid.json"
    if wpid_file.is_file():
        try:
            rec = json.loads(wpid_file.read_text(encoding="utf-8"))
            pid = int(rec.get("pid", 0))
            if pid != os.getpid() and process_alive(pid, rec.get("start")):
                terminate_pid(pid, rec.get("start"), timeout_sec=1.5)
        except (OSError, ValueError):
            pass
        wpid_file.unlink(missing_ok=True)
    (rt / "wallpaperengine.occluded").unlink(missing_ok=True)


def _sync_occlusion_watcher(state: dict[str, Any]) -> None:
    rt = runtime_dir()
    rt.mkdir(mode=0o700, parents=True, exist_ok=True)
    want = bool(
        state.get("enabled", False)
        and not state.get("suspended_for_performance", False)
        and state.get("auto_unload", "off") in ("fullscreen", "tiled")
        and is_mangowm_session()
    )
    wpid_file = rt / "wallpaperengine-occlusion.pid.json"
    if not want:
        _stop_watcher_unlocked(rt)
        return
    if wpid_file.is_file():
        try:
            rec = json.loads(wpid_file.read_text(encoding="utf-8"))
            if process_alive(int(rec.get("pid", 0)), rec.get("start")):
                return
        except (OSError, ValueError):
            pass
    subprocess.Popen(
        self_command() + ["_occlusion-watcher"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(HOME),
        start_new_session=True,
        close_fds=True,
    )


def engine_spawn_env(state: dict[str, Any], has_web: bool) -> dict[str, str]:
    env = clean_external_env()
    if state.get("memory_saver", True):
        env["MALLOC_ARENA_MAX"] = "2"
        env["MALLOC_MMAP_THRESHOLD_"] = "65536"
        env["MALLOC_TRIM_THRESHOLD_"] = "65536"
        env["MALLOC_TOP_PAD_"] = "0"
        env["mesa_glthread"] = "false"
        so = ensure_memopt_preload()
        if so is not None and so.is_file():
            existing = env.get("LD_PRELOAD", "").strip()
            env["LD_PRELOAD"] = f"{so}:{existing}" if existing else str(so)
        if has_web:
            env["WMWE_HAS_WEB"] = "1"
        else:
            env.pop("WMWE_HAS_WEB", None)
    return env


def stop_daemon(update_enabled: bool = True, keep_watcher: bool = False) -> bool:
    rt = runtime_dir()
    rt.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (rt / "wallpaperengine.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stopped = _stop_running_unlocked(rt)
        if not keep_watcher:
            _stop_watcher_unlocked(rt)
        if update_enabled:
            state = load_state()
            state["enabled"] = False
            state["suspended_for_performance"] = False
            save_state(state)
    return stopped


def start_or_restart_daemon(
    state: dict[str, Any] | None = None,
    sync_theme: bool = True,
    from_watcher: bool = False,
) -> tuple[bool, str]:
    if not shutil.which("linux-wallpaperengine") and not Path("/usr/bin/linux-wallpaperengine").exists():
        return False, "linux-wallpaperengine is not installed."

    st = state if state is not None else load_state()
    catalog = scan_wallpapers(st.get("extra_dirs"))
    if not catalog:
        return False, "No Steam Workshop or preset wallpapers found."

    monitors = get_monitors()
    by_key = {item.key: item for item in catalog}
    mode, per_mon, span_item = active_plan(st, monitors, by_key)
    if (mode == "span" and span_item is None) or (mode != "span" and not per_mon):
        stop_daemon(update_enabled=True)
        return False, "No monitors have an active Wallpaper Engine wallpaper."

    planned = [span_item] if (mode == "span" and span_item is not None) else list(per_mon.values())
    needs_assets = [it.title for it in planned if it.wp_type != "video"]
    if needs_assets and find_assets_dir() is None:
        return False, (
            f"“{needs_assets[0]}” is a {planned[0].wp_type if len(planned) == 1 else 'scene/web'} wallpaper: "
            "it needs Wallpaper Engine's assets (Steam). Video wallpapers work without them."
        )
    has_web = any(it.wp_type == "web" for it in planned)
    spawn_env = engine_spawn_env(st, has_web=has_web)

    primary_preview_item = span_item if mode == "span" else (
        per_mon.get(focused_monitor_name(monitors)) or next(iter(per_mon.values()))
    )
    want_wallust = bool(
        sync_theme and st.get("wallust_sync", True) and primary_preview_item is not None and theme_hook()
    )
    shot_path = still_cache_path(primary_preview_item) if (want_wallust and primary_preview_item) else None

    cmd, primary_item = build_engine_command(st, monitors, catalog, screenshot_target=shot_path)
    if not cmd:
        stop_daemon(update_enabled=True)
        return False, "Nothing to launch."

    rt = runtime_dir()
    rt.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_path = rt / "wallpaperengine.log"
    pid_file = rt / "wallpaperengine.pid.json"

    with (rt / "wallpaperengine.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _stop_running_unlocked(rt)
        (rt / "wallpaperengine.occluded").unlink(missing_ok=True)
        if shot_path is not None:
            shot_path.unlink(missing_ok=True)

        with log_path.open("w", encoding="utf-8") as log_handle:
            os.chmod(log_path, 0o600)
            log_handle.write(f"# Command: {shlex.join(cmd)}\n")
            log_handle.flush()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=log_handle,
                cwd=str(HOME),
                env=spawn_env,
                start_new_session=True,
                close_fds=True,
            )

        time.sleep(0.35)
        if proc.poll() is not None:
            err = ""
            try:
                err = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-6:])
            except OSError:
                pass
            return False, f"linux-wallpaperengine exited immediately ({proc.returncode}). {err}".strip()

        token = process_starttime(proc.pid)
        atomic_write_text(
            pid_file,
            json.dumps(
                {
                    "pid": proc.pid,
                    "start": token,
                    "started_at": time.time(),
                    "cmd": cmd,
                },
                indent=2,
            )
            + "\n",
            mode=0o600,
        )

        st["enabled"] = True
        st["suspended_for_performance"] = False
        save_state(st)

    if not from_watcher:
        _sync_occlusion_watcher(st)

    if want_wallust and primary_item is not None and shot_path is not None:
        fallback = extract_fallback_still(primary_item)
        subprocess.Popen(
            self_command() + ["_sync-wallust", str(shot_path), str(fallback) if fallback else ""],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(HOME),
            start_new_session=True,
            close_fds=True,
        )

    return True, f"Running {primary_item.title if primary_item else 'Wallpaper Engine'} (PID {proc.pid})"


def daemon_status(monitors: list[MonitorInfo] | None = None,
                  catalog: list[WallpaperItem] | None = None) -> dict[str, Any]:
    rt = runtime_dir()
    pid_file = rt / "wallpaperengine.pid.json"
    running_pid: int | None = None
    if pid_file.is_file():
        try:
            rec = json.loads(pid_file.read_text(encoding="utf-8"))
            pid = int(rec.get("pid", 0))
            if process_alive(pid, rec.get("start")):
                running_pid = pid
        except (OSError, ValueError):
            pass
    if running_pid is None:
        pids = session_engine_pids()
        if pids:
            running_pid = pids[0]

    state = load_state()
    if monitors is None:
        monitors = get_monitors()
    if catalog is None:
        catalog = scan_wallpapers(state.get("extra_dirs"))
    by_key = {w.key: w for w in catalog}
    mode, per_mon, span_item = active_plan(state, monitors, by_key)

    active_monitors: dict[str, str] = {}
    if mode == "span" and span_item:
        for m in monitors:
            active_monitors[m.name] = f"{span_item.title} (Span)"
    else:
        for m_name, item in per_mon.items():
            active_monitors[m_name] = item.title

    mem = process_pss_mb(running_pid)
    occluded = (rt / "wallpaperengine.occluded").is_file()

    return {
        "running": running_pid is not None,
        "occluded": occluded,
        "pid": running_pid,
        "pss_mb": mem[0] if mem else 0.0,
        "private_mb": mem[1] if mem else 0.0,
        "enabled": state.get("enabled", False),
        "autostart": state.get("autostart", True),
        "suspended_for_performance": state.get("suspended_for_performance", False),
        "mode": mode,
        "fps": state.get("fps", 30),
        "memory_saver": state.get("memory_saver", True),
        "auto_unload": state.get("auto_unload", "off"),
        "silent": state.get("silent", False),
        "volume": state.get("volume", 15),
        "wallust_sync": state.get("wallust_sync", True),
        "monitors": [dataclasses.asdict(m) for m in monitors],
        "active_wallpapers": active_monitors,
        "log_path": str(rt / "wallpaperengine.log"),
    }


def _engine_pid_alive(rt: Path) -> bool:
    try:
        rec = json.loads((rt / "wallpaperengine.pid.json").read_text(encoding="utf-8"))
        return process_alive(int(rec.get("pid", 0)), rec.get("start"))
    except (OSError, ValueError):
        return False


def _monitors_all_covered(target_monitors: set[str], policy: str) -> bool:
    """Return True if every monitor in target_monitors is covered per `policy`."""
    if not target_monitors or policy not in ("fullscreen", "tiled") or not shutil.which("mmsg"):
        return False
    try:
        res = subprocess.run(
            ["mmsg", "get", "all-clients"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return False
        clients = json.loads(res.stdout).get("clients", [])
    except (OSError, ValueError, subprocess.SubprocessError):
        return False

    covered: set[str] = set()
    for c in clients:
        if not isinstance(c, dict):
            continue
        mon = str(c.get("monitor") or "")
        if mon not in target_monitors:
            continue
        if not c.get("is_visible") or c.get("is_minimized"):
            continue
        if str(c.get("appid") or "") == APP_ID:
            continue
        is_fs = bool(c.get("is_fullscreen") or c.get("is_maximized") or c.get("is_fakefullscreen"))
        if is_fs:
            covered.add(mon)
        elif policy == "tiled" and not bool(c.get("is_floating")):
            covered.add(mon)
    return target_monitors.issubset(covered)


def _run_occlusion_watcher() -> int:
    """Event-driven watcher (no GTK import) that unloads engine to 0 MB when covered."""
    if not is_mangowm_session():
        return 0
    rt = runtime_dir()
    rt.mkdir(mode=0o700, parents=True, exist_ok=True)
    wpid_file = rt / "wallpaperengine-occlusion.pid.json"
    occluded_flag = rt / "wallpaperengine.occluded"

    if wpid_file.is_file():
        try:
            rec = json.loads(wpid_file.read_text(encoding="utf-8"))
            old_pid = int(rec.get("pid", 0))
            if old_pid != os.getpid() and process_alive(old_pid, rec.get("start")):
                return 0
        except (OSError, ValueError):
            pass

    atomic_write_text(
        wpid_file,
        json.dumps({"pid": os.getpid(), "start": process_starttime(os.getpid())}) + "\n",
        mode=0o600,
    )
    python_malloc_trim()

    watch_proc: subprocess.Popen[str] | None = None
    covered_since: float | None = None
    # Window events fire on every title change; only rescan the catalog/monitors
    # when the state file changes or every 30s (monitor hotplug).
    plan_cache: dict[str, Any] = {"sig": None, "at": 0.0, "st": None, "mons": set()}

    def evaluate() -> bool:
        nonlocal covered_since
        try:
            sig = STATE_FILE.stat().st_mtime_ns
        except OSError:
            sig = None
        now = time.monotonic()
        if sig != plan_cache["sig"] or now - plan_cache["at"] > 30:
            st = load_state()
            monitors = get_monitors()
            by_key = {w.key: w for w in scan_wallpapers(st.get("extra_dirs"))}
            mode, per_mon, span_item = active_plan(st, monitors, by_key)
            mons = {m.name for m in monitors} if (mode == "span" and span_item) else set(per_mon.keys())
            plan_cache.update(sig=sig, at=now, st=st, mons=mons)
        st = plan_cache["st"]
        assigned_mons = plan_cache["mons"]
        policy = st.get("auto_unload", "off")
        if not st.get("enabled") or st.get("suspended_for_performance") or policy not in ("fullscreen", "tiled"):
            return False
        if not assigned_mons:
            return False

        all_cov = _monitors_all_covered(assigned_mons, policy)
        is_running = _engine_pid_alive(rt)

        if all_cov:
            if is_running:
                now = time.monotonic()
                if covered_since is None:
                    covered_since = now
                elif now - covered_since >= 2.5:
                    with (rt / "wallpaperengine.lock").open("w") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        _stop_running_unlocked(rt)
                        occluded_flag.touch()
                    covered_since = None
        else:
            covered_since = None
            if not is_running:
                occluded_flag.unlink(missing_ok=True)
                start_or_restart_daemon(st, sync_theme=False, from_watcher=True)
        return True

    try:
        import select
        consecutive_eofs = 0
        while evaluate():
            if watch_proc is None or watch_proc.poll() is not None:
                watch_proc = subprocess.Popen(
                    ["mmsg", "watch", "all-clients"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            assert watch_proc.stdout is not None
            # Sleep until the next window event unless an unload countdown is pending.
            timeout = 1.5 if covered_since is not None else None
            ready, _, _ = select.select([watch_proc.stdout], [], [], timeout)
            if ready:
                line = watch_proc.stdout.readline()
                if not line:
                    consecutive_eofs += 1
                    if consecutive_eofs >= 5:
                        break
                    time.sleep(0.5)
                    continue
                consecutive_eofs = 0
                # Drain any burst of rapid events in one batch
                while select.select([watch_proc.stdout], [], [], 0.15)[0]:
                    if not watch_proc.stdout.readline():
                        break
    except KeyboardInterrupt:
        pass
    finally:
        if watch_proc is not None and watch_proc.poll() is None:
            watch_proc.terminate()
        wpid_file.unlink(missing_ok=True)
    return 0


def theme_hook() -> list[str] | None:
    """Command that recolors the desktop from an image (image path is appended)."""
    if shutil.which("wallust"):
        return ["wallust", "run", "-s", "-q"]
    return None


def _sync_wallust_worker(shot_path_str: str, fallback_str: str) -> int:
    """Wait briefly for linux-wallpaperengine's --screenshot, then run the theme hook."""
    hook = theme_hook()
    if hook is None:
        return 0
    shot = Path(shot_path_str) if shot_path_str else None
    chosen: Path | None = None
    if shot is not None:
        deadline = time.monotonic() + 5.5
        last_size = -1
        while time.monotonic() < deadline:
            try:
                if shot.is_file():
                    sz = shot.stat().st_size
                    if sz > 1024 and sz == last_size:
                        chosen = shot
                        break
                    last_size = sz
            except OSError:
                pass
            time.sleep(0.2)
        if chosen is None and shot.is_file() and shot.stat().st_size > 1024:
            chosen = shot

    if chosen is None and fallback_str:
        fb = Path(fallback_str)
        if fb.is_file() and fb.stat().st_size > 0:
            chosen = fb

    if chosen is not None:
        subprocess.run(
            hook + [str(chosen)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=25,
            check=False,
        )
    return 0


def assign_and_apply(
    item: WallpaperItem,
    target: str = "focused",
    state: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Assign `item` to `target` ('focused', 'all', 'clone', 'span', or monitor name) and launch."""
    st = state if state is not None else load_state()
    monitors = get_monitors()
    t = (target or "focused").strip()

    if t == "span":
        st["mode"] = "span"
        st["span_wallpaper"] = item.key
    elif t in ("all", "clone"):
        st["mode"] = "clone"
        st["clone_wallpaper"] = item.key
        for m in monitors:
            st["assignments"][m.name] = item.key
    else:
        mon_name = focused_monitor_name(monitors) if t == "focused" else t
        if st.get("mode") in ("clone", "span"):
            # Preserve existing wallpaper on the other monitors when switching to per-monitor
            prev = st.get("clone_wallpaper") or st.get("span_wallpaper")
            if prev:
                for m in monitors:
                    st["assignments"].setdefault(m.name, prev)
        st["mode"] = "per-monitor"
        st["assignments"][mon_name] = item.key

    save_state(st)
    return start_or_restart_daemon(st, sync_theme=True)


def clear_monitor(target: str = "all") -> tuple[bool, str]:
    """Clear the engine on one or all monitors (revealing the static wallpaper underneath)."""
    st = load_state()
    monitors = get_monitors()
    t = (target or "all").strip()
    if t in ("all", ""):
        stopped = stop_daemon(update_enabled=True)
        return True, "Wallpaper Engine stopped on all monitors." if stopped else "Already stopped."

    mon_name = focused_monitor_name(monitors) if t == "focused" else t
    if st.get("mode") in ("clone", "span"):
        prev = st.get("clone_wallpaper") or st.get("span_wallpaper")
        st["mode"] = "per-monitor"
        st["assignments"] = {m.name: prev for m in monitors if prev and m.name != mon_name}
    else:
        st.get("assignments", {}).pop(mon_name, None)

    remaining = [m.name for m in monitors if st.get("assignments", {}).get(m.name)]
    save_state(st)
    if not remaining:
        stop_daemon(update_enabled=True)
        return True, f"Cleared {mon_name}; no monitors left, engine stopped."
    return start_or_restart_daemon(st, sync_theme=False)


def _stop_preview_window() -> None:
    rt = runtime_dir()
    pfile = rt / "wallpaperengine-preview.pid.json"
    if pfile.is_file():
        try:
            rec = json.loads(pfile.read_text(encoding="utf-8"))
            pid = int(rec.get("pid", 0))
            if isinstance(pid, int) and pid > 0:
                terminate_pid(pid, rec.get("start"), timeout_sec=1.0)
        except (OSError, ValueError, TypeError):
            pass
        pfile.unlink(missing_ok=True)


def preview_in_window(item: WallpaperItem, state: dict[str, Any] | None = None) -> None:
    st = state if state is not None else load_state()
    binary = shutil.which("linux-wallpaperengine") or "/usr/bin/linux-wallpaperengine"
    cmd = [binary, "--window", "0x0x1280x720", "--fps", str(int(st.get("fps", 60)))]
    assets = find_assets_dir()
    if assets is None:
        if item.wp_type != "video":
            raise ValueError("Previewing this wallpaper requires Wallpaper Engine’s Steam assets.")
        ASSETS_STUB_DIR.mkdir(parents=True, exist_ok=True)
        assets = ASSETS_STUB_DIR
    cmd += ["--assets-dir", str(assets)]
    if st.get("silent"):
        cmd.append("--silent")
    else:
        cmd += ["--volume", str(int(st.get("volume", 15)))]
    saved_props = (st.get("properties") or {}).get(item.key) or {}
    prop_types = {p.key: p.prop_type for p in item.properties}
    for k, v in saved_props.items():
        if k in prop_types and prop_types[k] != "group":
            cmd += ["--set-property", f"{k}={format_property_value(prop_types[k], v)}"]
    cmd.append(item.bg_arg)
    _stop_preview_window()
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(HOME),
            env=clean_external_env(),
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise ValueError("linux-wallpaperengine is not installed.") from exc
    if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0:
        rt = runtime_dir()
        rt.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_text(
            rt / "wallpaperengine-preview.pid.json",
            json.dumps({"pid": proc.pid, "start": process_starttime(proc.pid)}) + "\n",
            mode=0o600,
        )


# ---------------------------------------------------------------------------
# Fast Rofi / Fuzzel Quick Menu
# ---------------------------------------------------------------------------

def run_quick_menu() -> int:
    state = load_state()
    catalog = scan_wallpapers(state.get("extra_dirs"))
    status = daemon_status()
    monitors = get_monitors()
    foc = focused_monitor_name(monitors)

    # Warm thumbnails quickly in parallel before opening Rofi
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        thumbs = list(pool.map(ensure_thumbnail, catalog))

    active_by_title = status.get("active_wallpapers", {})
    running = status["running"]
    muted = state.get("silent", False)

    entries: list[tuple[str, str | None, tuple[str, Any]]] = []
    entries.append(("🖥  Open Visual Launcher (Inspector & Properties)…", None, ("gui", None)))
    entries.append((f"🎲  Random Wallpaper ({foc})", None, ("random", foc)))
    if len(monitors) > 1:
        entries.append(("🎲  Random Wallpaper (All Monitors)", None, ("random", "all")))
    if running:
        entries.append(
            (
                "🔊  Unmute Wallpaper Audio" if muted else "🔇  Mute Wallpaper Audio",
                None,
                ("toggle-mute", None),
            )
        )
        if len(monitors) > 1 and foc in active_by_title:
            entries.append((f"⏹  Clear Wallpaper Engine on {foc} (show static)", None, ("clear", foc)))
        entries.append(("⏹  Stop Wallpaper Engine (All Monitors)", None, ("stop", None)))
    elif state.get("assignments") or state.get("clone_wallpaper") or state.get("span_wallpaper"):
        entries.append(("▶  Resume Saved Session", None, ("restore", None)))

    by_mon_keys: dict[str, list[str]] = {}
    if running:
        if state.get("mode") == "span" and state.get("span_wallpaper"):
            by_mon_keys.setdefault(state["span_wallpaper"], []).append("Span")
        elif state.get("mode") == "clone" and state.get("clone_wallpaper"):
            by_mon_keys.setdefault(state["clone_wallpaper"], []).append("All")
        else:
            for m_name, k in (state.get("assignments") or {}).items():
                by_mon_keys.setdefault(k, []).append(m_name)

    favs = set(state.get("favorites") or [])
    for item, thumb in zip(catalog, thumbs):
        badges: list[str] = []
        if item.key in by_mon_keys:
            badges.append("● " + ",".join(by_mon_keys[item.key]))
        if item.key in favs:
            badges.append("★")
        badges.append(item.wp_type.upper())
        if item.audio_reactive:
            badges.append("♪")
        prefix = f"[{' · '.join(badges)}] "
        label = f"{prefix}{item.title}"
        entries.append((label, str(thumb) if thumb else None, ("apply", item)))

    if shutil.which("rofi") and os.environ.get("WMWE_MENU") != "fuzzel":
        payload_lines: list[str] = []
        for label, icon, _ in entries:
            clean = " ".join(label.splitlines())
            if icon:
                payload_lines.append(f"{clean}\0icon\x1f{icon}")
            else:
                payload_lines.append(clean)
        override = (
            "configuration { show-icons: true; } "
            "window { width: 780px; } "
            "listview { lines: 10; spacing: 6px; } "
            "element { spacing: 14px; padding: 8px 12px; orientation: horizontal; children: [element-icon, element-text]; } "
            "element-icon { size: 54px; border-radius: 8px; } "
            "element-text { vertical-align: 0.5; }"
        )
        prompt = f"Wallpaper Engine ({foc})"
        res = subprocess.run(
            [
                "rofi",
                "-dmenu",
                "-i",
                "-format",
                "i",
                "-p",
                prompt,
                "-theme-str",
                override,
            ],
            input="\n".join(payload_lines),
            text=True,
            capture_output=True,
            check=False,
        )
    elif shutil.which("fuzzel"):
        payload_lines = []
        for lbl, icon, _ in entries:
            clean = " ".join(lbl.splitlines())
            payload_lines.append(f"{clean}\0icon\x1f{icon}" if icon else clean)
        res = subprocess.run(
            [
                "fuzzel",
                "--dmenu",
                "--index",
                "--prompt",
                f"Wallpaper Engine ({foc}) ❯ ",
            ],
            input="\n".join(payload_lines),
            text=True,
            capture_output=True,
            check=False,
        )
    else:
        return launch_gui()

    if res.returncode != 0 or not res.stdout.strip().isdigit():
        return 0
    idx = int(res.stdout.strip())
    if not (0 <= idx < len(entries)):
        return 0

    action, arg = entries[idx][2]
    if action == "gui":
        return launch_gui()
    if action == "random":
        if not catalog:
            notify("Wallpaper Engine", "No wallpapers in your library yet.", "critical")
            return 1
        pick = random.choice(catalog)
        ok, msg = assign_and_apply(pick, target=str(arg))
        notify("Wallpaper Engine", pick.title if ok else msg, "normal" if ok else "critical")
        return 0 if ok else 1
    if action == "toggle-mute":
        state["silent"] = not state.get("silent", False)
        save_state(state)
        ok, msg = start_or_restart_daemon(state, sync_theme=False)
        notify("Wallpaper Engine", "Audio muted" if state["silent"] else "Audio enabled")
        return 0 if ok else 1
    if action == "clear":
        ok, msg = clear_monitor(str(arg))
        notify("Wallpaper Engine", msg)
        return 0 if ok else 1
    if action == "stop":
        stop_daemon(update_enabled=True)
        notify("Wallpaper Engine", "Stopped on all monitors")
        return 0
    if action == "restore":
        ok, msg = start_or_restart_daemon(state, sync_theme=True)
        notify("Wallpaper Engine", msg, "normal" if ok else "critical")
        return 0 if ok else 1
    if action == "apply" and isinstance(arg, WallpaperItem):
        ok, msg = assign_and_apply(arg, target=foc)
        notify("Wallpaper Engine", f"{arg.title} → {foc}" if ok else msg, "normal" if ok else "critical")
        return 0 if ok else 1
    return 0


# ---------------------------------------------------------------------------
# GTK4 Visual Launcher
# ---------------------------------------------------------------------------

SOURCES = (("", "All sources"), ("local", "My videos"), ("workshop", "Workshop"),
           ("presets", "Presets"), ("myprojects", "My projects"), ("custom", "Custom"))
KINDS = (("", "All types"), ("scene", "Scenes"), ("video", "Videos"), ("web", "Web"),
         ("application", "Applications"), ("audio", "Audio reactive"))
SOURCE_NAMES = dict(SOURCES)


def matches_wallpaper(item: WallpaperItem, source: str, kind: str, favorites_only: bool,
                      favorites: set[str], query: str) -> bool:
    if source and item.source != source:
        return False
    if favorites_only and item.key not in favorites:
        return False
    if kind == "audio":
        if not item.audio_reactive:
            return False
    elif kind and item.wp_type != kind:
        return False
    terms = query.casefold().split()
    if not terms:
        return True
    text = " ".join([item.title, item.workshop_id, item.wp_type, item.source, *item.tags]).casefold()
    return all(term in text for term in terms)


def toggle_existing_gui() -> bool:
    """If our GTK launcher is already running in this session, close it and return True."""
    rt = runtime_dir()
    gui_pid_file = rt / "wallpaperengine-gui.pid.json"
    if gui_pid_file.is_file():
        try:
            rec = json.loads(gui_pid_file.read_text(encoding="utf-8"))
            pid = int(rec.get("pid", 0))
            token = rec.get("start")
            if pid != os.getpid() and process_alive(pid, token):
                terminate_pid(pid, token, timeout_sec=1.5)
                gui_pid_file.unlink(missing_ok=True)
                return True
        except (OSError, ValueError):
            pass
        gui_pid_file.unlink(missing_ok=True)
    return False


def launch_gui(toggle: bool = False) -> int:
    if toggle and toggle_existing_gui():
        return 0

    # Use Cairo software renderer for the picker window (~90 MB less RAM than Vulkan/GL,
    # The window exits completely on close.
    os.environ.pop("QT_QUICK_BACKEND", None)
    os.environ.setdefault("GSK_RENDERER", "cairo")

    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango
    except (ImportError, ValueError) as exc:
        sys.stderr.write(f"GTK4 unavailable ({exc}); falling back to Rofi menu.\n")
        return run_quick_menu()

    rt = runtime_dir()
    rt.mkdir(mode=0o700, parents=True, exist_ok=True)
    gui_pid_file = rt / "wallpaperengine-gui.pid.json"

    def _unlink_own_gui_pid() -> None:
        if not gui_pid_file.is_file():
            return
        try:
            rec = json.loads(gui_pid_file.read_text(encoding="utf-8"))
            if int(rec.get("pid", 0)) != os.getpid():
                return
        except (OSError, ValueError, TypeError):
            pass
        gui_pid_file.unlink(missing_ok=True)

    def texture_from_pixbuf(pix: GdkPixbuf.Pixbuf) -> Gdk.Texture:
        fmt = Gdk.MemoryFormat.R8G8B8A8 if pix.get_has_alpha() else Gdk.MemoryFormat.R8G8B8
        return Gdk.MemoryTexture.new(pix.get_width(), pix.get_height(), fmt,
                                     pix.read_pixel_bytes(), pix.get_rowstride())

    class Cover(Gtk.Picture):
        """Keep a 16:9 frame independent of the source image's natural size."""
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(content_fit=Gtk.ContentFit.COVER, can_shrink=True, **kwargs)

        def do_get_request_mode(self) -> Gtk.SizeRequestMode:
            return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

        def do_measure(self, orientation: Gtk.Orientation, size: int) -> tuple[int, int, int, int]:
            if orientation == Gtk.Orientation.HORIZONTAL:
                return 128, 222, -1, -1
            height = round((size if size > 0 else 222) * 9 / 16)
            return height, height, -1, -1

    class LauncherWindow(Gtk.ApplicationWindow):
        def __init__(self, app: Gtk.Application) -> None:
            super().__init__(
                application=app,
                title="WM Wallpaper Engine",
                icon_name=APP_NAME,
                resizable=False,
            )
            self.state_data = load_state()
            self.monitors = get_monitors()
            focused = next((m for m in self.monitors if m.active), self.monitors[0])
            scale = focused.scale if focused.scale > 0 else 1.0
            self.set_default_size(
                min(1220, round(focused.width / scale * 0.9)),
                min(808, round(focused.height / scale * 0.9)),
            )
            self.connect("map", self._on_map)
            atomic_write_text(
                gui_pid_file,
                json.dumps({"pid": os.getpid(), "start": process_starttime(os.getpid())}) + "\n",
                mode=0o600,
            )
            self.sigterm_source = 0
            if hasattr(GLib, "unix_signal_add"):
                self.sigterm_source = GLib.unix_signal_add(
                    GLib.PRIORITY_DEFAULT,
                    signal.SIGTERM,
                    lambda *_: (self.close(), GLib.SOURCE_REMOVE)[1],
                )
            self.catalog: list[WallpaperItem] = []
            self.selected_item: WallpaperItem | None = None
            self.visible_keys: set[str] = set()
            self.favorites: set[str] = set()
            self.feedback_timer = 0
            self.restart_timer_id = 0
            self.ws_poll_timers: dict[str, int] = {}
            self.thumb_generation = 0
            self.displayed_assignments: dict[str, str] | None = None
            self.card_widgets: dict[str, Gtk.FlowBoxChild] = {}
            self.card_pictures: dict[str, Gtk.Picture] = {}
            self.card_badges: dict[str, Gtk.Label] = {}
            self.card_stars: dict[str, Gtk.Image] = {}
            self.anim_timer_id: int = 0
            self.anim_iter: Any = None
            self.updating_controls = False

            self._apply_css()
            self._build_ui()
            self._set_targets()
            self._bind_keys()
            self.connect("close-request", self._on_close)

            self.reload_catalog()
            self.status_timer = GLib.timeout_add_seconds(3, self._periodic_status_tick)

        def _on_map(self, *_args: Any) -> None:
            # MangoWM floats fixed-size windows at map time. Release the size
            # constraint after the first frame so users can still resize it.
            if self.get_resizable():
                return
            clock = self.get_frame_clock()
            if clock is None:
                GLib.idle_add(lambda: (self.set_resizable(True), False)[1])
                return

            def allow_resize(clk: Gdk.FrameClock) -> None:
                clk.disconnect(handler)
                self.set_resizable(True)

            handler = clock.connect("after-paint", allow_resize)

        def _apply_css(self) -> None:
            self.add_css_class("wmwe")
            css = """
            .wmwe, .wmwe .library, .wmwe flowbox {
                background: #161719;
                color: #f3f2ef;
            }
            .wmwe headerbar, .wmwe .inspector, .wmwe .playback {
                background: #202124;
                color: #f3f2ef;
                box-shadow: none;
            }
            .wmwe headerbar { padding: 7px 12px; border-bottom: 1px solid #343538; }
            .wmwe .inspector { border-left: 1px solid #343538; }
            .wmwe .playback { padding: 7px 16px; border-top: 1px solid #343538; }
            .wmwe label, .wmwe image, .wmwe text {
                color: inherit;
                text-shadow: none;
                -gtk-icon-shadow: none;
            }
            .wmwe .brand { font-size: 15px; font-weight: 700; }
            .wmwe .heading { font-size: 20px; font-weight: 700; }
            .wmwe .section-heading { font-weight: 700; font-size: 14px; }
            .wmwe .dim-label { color: #abaeb5; opacity: 1; font-size: 12px; }
            .wmwe .count { color: #a4a6ac; font-size: 14px; }
            .wmwe separator { background: #393b40; min-height: 1px; min-width: 1px; }
            .wmwe button, .wmwe entry, .wmwe searchentry, .wmwe spinbutton {
                background: #303136;
                color: #eeedef;
                border: 1px solid #404146;
                border-radius: 6px;
                min-height: 32px;
                padding: 0 10px;
                box-shadow: none;
                text-shadow: none;
                transition: background-color 100ms ease;
            }
            .wmwe searchentry, .wmwe entry { background: #17181b; }
            .wmwe placeholder { color: #a2a5ab; }
            .wmwe searchentry:focus-within, .wmwe entry:focus-within { border-color: #ffbb77; }
            .wmwe button.image-button { min-width: 32px; padding: 0; }
            .wmwe button.flat, .wmwe windowcontrols button, .wmwe spinbutton button {
                border-color: transparent;
                background: transparent;
                color: #c5c7cd;
            }
            .wmwe windowcontrols button { min-width: 28px; padding: 0; }
            .wmwe button:hover, .wmwe button.flat:hover { background: #404146; color: white; }
            .wmwe button:active { background: #4a4b51; }
            .wmwe button:disabled { opacity: 0.45; }
            .wmwe button:focus-visible, .wmwe flowboxchild:focus-visible {
                outline: 2px solid #ffd1a1;
                outline-offset: 1px;
            }
            .wmwe button.suggested-action {
                background: #ffbb77;
                color: #24180e;
                border-color: transparent;
                font-weight: 700;
                min-height: 36px;
            }
            .wmwe button.suggested-action:hover { background: #ffcd98; }
            .wmwe button.favorite:checked, .wmwe .star, .wmwe .muted { color: #ffbb77; }
            .wmwe button.favorite:checked { background: #483627; }
            .wmwe button.stop:hover { color: #ffa39a; background: #493030; }
            .wmwe .running { color: #94d6b2; }
            .wmwe .tabs { border-bottom: 1px solid #393b40; }
            .wmwe .tabs button {
                color: #b1b3b9;
                font-weight: 600;
                padding: 0 8px;
                border: none;
                border-radius: 0;
                background: transparent;
                min-height: 51px;
            }
            .wmwe .tabs button:hover { color: #ffffff; background: #292a2e; }
            .wmwe .tabs button:checked { color: #ffbb77; box-shadow: inset 0 -2px #ffbb77; }
            .wmwe .tabs button:focus-visible { outline-offset: -4px; }
            .wmwe .card-panel { padding: 0 0 10px; }
            .wmwe .card-panel + .card-panel { padding-top: 16px; border-top: 1px solid #393b40; }
            .wmwe flowboxchild, .wmwe flowboxchild:selected {
                padding: 3px;
                border: none;
                border-radius: 8px;
                background: transparent;
                color: #efefef;
                box-shadow: none;
            }
            .wmwe .thumb-frame, .wmwe .preview { background: #2c2e32; border-radius: 6px; }
            .wmwe flowboxchild:hover .thumb-frame { box-shadow: 0 0 0 2px #75777c; }
            .wmwe flowboxchild:selected .thumb-frame { box-shadow: 0 0 0 2px #ffbb77; }
            .wmwe flowboxchild:selected .wp-title { color: #ffbb77; }
            .wmwe .wp-title { font-size: 14px; font-weight: 600; }
            .wmwe .monitor-label {
                background: rgba(15, 16, 18, 0.88);
                color: #ffcf9b;
                font-size: 11px;
                font-weight: bold;
                padding: 3px 6px;
                border-radius: 4px;
            }
            .wmwe scale highlight, .wmwe switch:checked { background: #ffbb77; }
            .wmwe switch { font-size: 12px; }
            .wmwe switch image { opacity: 0; }
            .wmwe switch:checked slider { background: #25201c; }
            .wmwe popover contents, .wmwe popover listview {
                background: #292a2e;
                color: #f3f2ef;
            }
            .wmwe popover row:selected { background: #53412f; color: #fff1dd; }
            .wmwe popover row:hover { background: #404146; }
            """
            provider = Gtk.CssProvider()
            if hasattr(provider, "load_from_string"):
                provider.load_from_string(css)
            else:
                provider.load_from_data(css.encode())
            Gtk.StyleContext.add_provider_for_display(
                self.get_display(), provider, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1,
            )

        @staticmethod
        def _button(icon: str, hint: str, callback: Any, *, toggle: bool = False) -> Gtk.Button:
            btn = Gtk.ToggleButton() if toggle else Gtk.Button()
            btn.set_icon_name(icon + "-symbolic")
            btn.set_tooltip_text(hint)
            btn.update_property([Gtk.AccessibleProperty.LABEL], [hint])
            btn.add_css_class("flat")
            btn.connect("toggled" if toggle else "clicked", callback)
            return btn

        @staticmethod
        def _page(content: Gtk.Widget) -> Gtk.ScrolledWindow:
            for side in ("top", "bottom", "start", "end"):
                getattr(content, f"set_margin_{side}")(18)
            page = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
            page.set_child(content)
            return page

        def _set_targets(self, preferred: str | None = None) -> None:
            # Target choices: focused / individual monitors / All (Clone) / Span
            focused = focused_monitor_name(self.monitors)
            options = []
            for monitor in self.monitors:
                tag = " · Focused" if monitor.name == focused else ""
                label = f"{monitor.name}  ·  {monitor.width}×{monitor.height}{tag}"
                options.append((monitor.name, label))
            if len(self.monitors) > 1:
                options.extend([("all", "All displays (clone)"), ("span", "Span across displays")])
            if preferred is None:
                preferred = {"span": "span", "clone": "all"}.get(self.state_data.get("mode"), focused)
            names = [code for code, _ in options]
            self.target_options = options
            self.target_dropdown.set_model(Gtk.StringList.new([label for _, label in options]))
            self.target_dropdown.set_selected(names.index(preferred if preferred in names else focused))
            self._update_apply_button_label()

        def _refresh_library(self, *_args: Any) -> None:
            target = self._current_target_code()
            self.monitors = get_monitors()
            self._set_targets(target)
            self.reload_catalog()
            if self._in_workshop():
                self._submit_search()

        def _build_ui(self) -> None:
            header = Gtk.HeaderBar()
            self.set_titlebar(header)
            # Header Left: Status pill + Target Monitor selector + Random moved to their respective controls.
            try:
                stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(APP_ICON_SVG.encode()))
                logo = GdkPixbuf.Pixbuf.new_from_stream_at_scale(stream, 64, 64, True)
                header.pack_start(Gtk.Image(paintable=texture_from_pixbuf(logo), pixel_size=30))
            except GLib.Error:
                header.pack_start(Gtk.Image(icon_name="image-x-generic-symbolic"))
            header.pack_start(Gtk.Label(label="WM Wallpaper Engine", css_classes=["brand"]))

            # Header Center: Search
            self.search_entry = Gtk.SearchEntry(placeholder_text="Search wallpapers")
            self.search_entry.set_tooltip_text("Search by title, tag or Workshop ID (Ctrl+F)")
            self.search_entry.set_width_chars(26)
            self.search_entry.connect("changed", self._update_results)
            self.search_entry.connect("activate", self._on_apply_clicked)
            self.search_stack = Gtk.Stack()
            self.search_stack.add_named(self.search_entry, "library")
            self.ws_search_box = Gtk.Box(spacing=6)
            self.ws_search = Gtk.SearchEntry(placeholder_text="Search Workshop", hexpand=True)
            self.ws_search.set_width_chars(19)
            self.ws_search.connect("activate", self._submit_search)
            self.ws_search_box.append(self.ws_search)
            submit = Gtk.Button(label="Search")
            submit.connect("clicked", self._submit_search)
            self.ws_search_box.append(submit)
            self.search_stack.add_named(self.ws_search_box, "workshop")
            header.set_title_widget(self.search_stack)

            # Header Right: Mute + Stop + Refresh are split between playback and library actions.
            add_btn = Gtk.Button(tooltip_text="Copy videos into the library (Ctrl+O)")
            add_label = Gtk.Box(spacing=6)
            add_label.append(Gtk.Image(icon_name="list-add-symbolic"))
            add_label.append(Gtk.Label(label="Add videos"))
            add_btn.set_child(add_label)
            add_btn.connect("clicked", self._on_add_videos_clicked)
            header.pack_end(add_btn)
            header.pack_end(self._button("view-refresh", "Refresh library and displays (F5)", self._refresh_library))

            # Root layout
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["library"])
            self.set_child(root)
            # Main Content Split: Gallery (left) + Inspector Sidebar (right)
            split = Gtk.Box(vexpand=True)
            root.append(split)
            library = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, css_classes=["library"])
            self.gallery_stack = Gtk.Stack(hexpand=True, hhomogeneous=False, vhomogeneous=False)
            self.gallery_stack.add_named(library, "library")
            self.gallery_stack.add_named(self._build_workshop_gallery(), "workshop")
            split.append(self.gallery_stack)

            # Top Monitor Summary + Filter Chips Strip now uses a separate playback bar and filters.
            tools = Gtk.Box(spacing=8, margin_start=20, margin_end=20, margin_top=14, margin_bottom=12)
            library.append(tools)
            tools.append(Gtk.Label(label="Library", css_classes=["heading"]))
            self.count_label = Gtk.Label(xalign=0, hexpand=True, css_classes=["count"])
            tools.append(self.count_label)
            self.source_filter = Gtk.DropDown.new_from_strings([title for _, title in SOURCES])
            self.kind_filter = Gtk.DropDown.new_from_strings([title for _, title in KINDS])
            for dropdown, hint in ((self.source_filter, "Filter by source"), (self.kind_filter, "Filter by type")):
                dropdown.set_tooltip_text(hint)
                dropdown.connect("notify::selected", self._update_results)
                tools.append(dropdown)
            self.favorites_only = self._button("starred", "Show favorites only", self._update_results, toggle=True)
            self.favorites_only.add_css_class("favorite")
            tools.append(self.favorites_only)
            self.random_btn = self._button("media-playlist-shuffle", "Apply a random result (Ctrl+R)", self._on_random_clicked)
            tools.append(self.random_btn)

            # Gallery Scroll
            gallery_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
            library.append(gallery_scroll)
            self.flowbox = self._new_grid()
            self.flowbox.set_filter_func(self._filter_card)
            self.flowbox.connect("selected-children-changed", self._on_selection_changed)
            self.flowbox.connect("child-activated", self._on_card_activated)
            gallery_scroll.set_child(self.flowbox)
            self.gallery_scroll = gallery_scroll

            self.empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, vexpand=True,
                                 halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
            self.empty.append(Gtk.Image(icon_name="image-x-generic-symbolic", pixel_size=40, css_classes=["dim-label"]))
            self.empty_title = Gtk.Label(css_classes=["heading"])
            self.empty_hint = Gtk.Label(css_classes=["dim-label"], wrap=True)
            self.empty_btn = Gtk.Button(halign=Gtk.Align.CENTER, margin_top=6)
            self.empty_btn.connect("clicked", self._empty_action)
            for widget in (self.empty_title, self.empty_hint, self.empty_btn):
                self.empty.append(widget)
            library.append(self.empty)

            # Right Sidebar (Inspector + Engine Settings)
            sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, width_request=364, css_classes=["inspector"])
            sidebar.set_hexpand(False)
            split.append(sidebar)
            # StackSwitcher: Wallpaper Properties | Engine Settings | Workshop
            self.side_stack = Gtk.Stack(vexpand=True)
            switcher = Gtk.StackSwitcher(stack=self.side_stack)
            switcher.add_css_class("tabs")
            sidebar.append(switcher)
            sidebar.append(self.side_stack)
            # Tab 1: Per-Wallpaper Properties
            self.details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            panel.append(self.details)
            self.shortcuts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
            self.shortcuts.append(Gtk.Label(label="Keyboard shortcuts", xalign=0, css_classes=["section-heading"]))
            for text, key in (("Add videos", "Ctrl+O"), ("Search", "Ctrl+F"), ("Refresh library", "F5"),
                              ("Apply selection", "Enter"), ("Shuffle", "Ctrl+R"), ("Mute audio", "Ctrl+M"),
                              ("Stop all displays", "Ctrl+S"), ("Clear search or close", "Esc")):
                row = Gtk.Box()
                row.append(Gtk.Label(label=text, xalign=0, hexpand=True))
                row.append(Gtk.Label(label=key, css_classes=["dim-label"]))
                self.shortcuts.append(row)
            panel.append(self.shortcuts)
            self.details_page = self._page(panel)
            self.side_stack.add_titled(self.details_page, "properties", "Wallpaper")
            # Tab 2: Global Engine & Desktop Integration Controls
            self.side_stack.add_titled(self._page(self._build_engine_tab()), "engine", "Engine")
            # Tab 3: Steam Workshop downloads
            self.side_stack.add_titled(self._page(self._build_workshop_tab()), "workshop", "Workshop")
            self.side_stack.connect("notify::visible-child", self._switch_view)

            # Preview Card inside Sidebar
            self.inspector_picture = Cover(css_classes=["preview"], overflow=Gtk.Overflow.HIDDEN)
            self.details.append(self.inspector_picture)
            title_row = Gtk.Box(spacing=8)
            self.inspector_title = Gtk.Label(
                xalign=0, hexpand=True, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                lines=2, ellipsize=Pango.EllipsizeMode.END, max_width_chars=18, css_classes=["heading"],
            )
            title_row.append(self.inspector_title)
            self.fav_btn = self._button("non-starred", "Toggle favorite", self._on_fav_toggled, toggle=True)
            self.fav_btn.add_css_class("favorite")
            self.fav_btn.set_valign(Gtk.Align.START)
            title_row.append(self.fav_btn)
            self.details.append(title_row)
            self.inspector_meta = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                            max_width_chars=36, css_classes=["dim-label"])
            self.details.append(self.inspector_meta)

            target = Gtk.Box(spacing=10, margin_top=6)
            target.append(Gtk.Image(icon_name="video-display-symbolic"))
            self.target_dropdown = Gtk.DropDown()
            self.target_dropdown.set_hexpand(True)
            self.target_dropdown.set_tooltip_text("Choose the display for Apply and Shuffle")
            self.target_dropdown.connect("notify::selected", self._on_target_changed)
            target.append(self.target_dropdown)
            self.details.append(target)
            # Primary Action Buttons
            actions = Gtk.Box(spacing=6)
            self.apply_btn = Gtk.Button(hexpand=True, css_classes=["suggested-action"])
            self.apply_btn.connect("clicked", self._on_apply_clicked)
            actions.append(self.apply_btn)
            actions.append(self._button("media-playback-start", "Preview in a window", self._on_window_preview_clicked))
            actions.append(self._button("folder-open", "Open wallpaper folder", self._on_open_folder_clicked))
            self.remove_btn = self._button("user-trash", "Delete library copy", self._on_remove_clicked)
            self.remove_btn.add_css_class("stop")
            actions.append(self.remove_btn)
            self.details.append(actions)
            self.details.append(Gtk.Separator(margin_top=6))
            self.props_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            self.details.append(self.props_box)
            # Bottom Footer Status Line
            self.footer_label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, visible=False,
                                          margin_start=20, margin_end=20, margin_top=8, margin_bottom=8)
            root.append(self.footer_label)
            playback = Gtk.Box(spacing=10, css_classes=["playback"])
            root.append(playback)
            self.status_label = Gtk.Label()
            playback.append(self.status_label)
            self.monitors_row = Gtk.Box(spacing=16, hexpand=True, margin_start=16)
            playback.append(self.monitors_row)
            self.mute_btn = self._button("audio-volume-high", "Mute audio (Ctrl+M)", self._on_quick_mute_toggled, toggle=True)
            playback.append(self.mute_btn)
            self.stop_btn = self._button("media-playback-stop", "Stop on all displays (Ctrl+S)", self._on_stop_all_clicked)
            self.stop_btn.add_css_class("stop")
            playback.append(self.stop_btn)

        def _show_feedback(self, text: str) -> None:
            label = self.footer_label
            label.set_text(text)
            label.set_tooltip_text(text)
            label.set_visible(True)
            if self.feedback_timer:
                GLib.source_remove(self.feedback_timer)

            def hide() -> bool:
                self.feedback_timer = 0
                label.set_visible(False)
                return False

            self.feedback_timer = GLib.timeout_add_seconds(8, hide)

        @staticmethod
        def _new_grid() -> Gtk.FlowBox:
            return Gtk.FlowBox(
                valign=Gtk.Align.START, min_children_per_line=1, max_children_per_line=8,
                selection_mode=Gtk.SelectionMode.BROWSE, homogeneous=True, activate_on_single_click=False,
                column_spacing=12, row_spacing=14, margin_top=3, margin_bottom=18, margin_start=17, margin_end=17,
            )

        def _build_workshop_gallery(self) -> Gtk.Widget:
            self.ws_generation = 0
            self.ws_fetch_slots = threading.BoundedSemaphore(4)
            self.ws_page: WorkshopPage | None = None
            self.ws_query = ""
            self.ws_pictures: dict[str, Gtk.Picture] = {}
            self.ws_selected: WorkshopResult | None = None
            self.ws_search_set_id = ""
            self.ws_downloading = False
            panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["library"])
            bar = Gtk.Box(spacing=8, margin_start=20, margin_end=20, margin_top=14, margin_bottom=12)
            panel.append(bar)
            bar.append(self._button("go-previous", "Back to library",
                                    lambda *_: self.side_stack.set_visible_child_name("properties")))
            bar.append(Gtk.Label(label="Workshop", css_classes=["heading"]))
            self.ws_count = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                                      css_classes=["count"])
            bar.append(self.ws_count)
            self.ws_tag = Gtk.DropDown.new_from_strings(["All tags", *WORKSHOP_TAGS[1:]])
            self.ws_sort = Gtk.DropDown.new_from_strings([title for _, title in WORKSHOP_SORTS])
            for widget in (self.ws_tag, self.ws_sort):
                widget.connect("notify::selected", self._submit_search)
                bar.append(widget)

            self.ws_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
            self.ws_grid = self._new_grid()
            self.ws_grid.set_selection_mode(Gtk.SelectionMode.SINGLE)
            self.ws_grid.connect("selected-children-changed", self._select_result)
            self.ws_grid.connect("child-activated", lambda *_: self._on_workshop_download())
            self.ws_scroll.set_child(self.ws_grid)
            panel.append(self.ws_scroll)
            self.ws_message = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, vexpand=True,
                                      halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
            self.ws_spinner = Gtk.Spinner(width_request=24, height_request=24)
            self.ws_hint = Gtk.Label(wrap=True, max_width_chars=44, justify=Gtk.Justification.CENTER)
            self.ws_retry = Gtk.Button(label="Retry", halign=Gtk.Align.CENTER)
            self.ws_retry.connect("clicked", self._submit_search)
            for child in (self.ws_spinner, self.ws_hint, self.ws_retry):
                self.ws_message.append(child)
            panel.append(self.ws_message)
            self.ws_pager = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, margin_top=6, margin_bottom=6)
            self.ws_prev = self._button("go-previous", "Previous page", lambda *_: self._change_page(-1))
            self.ws_next = self._button("go-next", "Next page", lambda *_: self._change_page(1))
            self.ws_number = Gtk.Label(css_classes=["dim-label"])
            for child in (self.ws_prev, self.ws_number, self.ws_next):
                self.ws_pager.append(child)
            panel.append(self.ws_pager)
            return panel

        def _build_workshop_tab(self) -> Gtk.Widget:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            head = Gtk.Box(spacing=10)
            head.append(Gtk.Label(label="Steam Workshop", xalign=0, hexpand=True, css_classes=["section-heading"]))
            steam_sw = Gtk.Switch(active=steam_enabled(), valign=Gtk.Align.CENTER)
            self.steam_switch = steam_sw
            steam_sw.set_tooltip_text("Scan Steam libraries and enable online search and downloads")
            steam_sw.connect("state-set", self._on_steam_toggled)
            head.append(steam_sw)
            box.append(head)

            self.ws_details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False)
            self.ws_preview = Cover(css_classes=["preview"], overflow=Gtk.Overflow.HIDDEN)
            self.ws_title = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                      lines=2, ellipsize=Pango.EllipsizeMode.END, css_classes=["heading"])
            self.ws_author = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
            self.ws_meta = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, css_classes=["dim-label"])
            for child in (self.ws_preview, self.ws_title, self.ws_author, self.ws_meta):
                self.ws_details.append(child)
            box.append(self.ws_details)

            self.ws_entry = Gtk.Entry(placeholder_text="Workshop link or ID")
            self.ws_entry.set_tooltip_text("Selected Workshop ID. Paste another link or ID to open it directly.")
            self.ws_entry.connect("activate", self._on_workshop_download)
            self.ws_entry.connect("changed", self._sync_download_action)
            box.append(self.ws_entry)
            self.ws_user_entry = Gtk.Entry(placeholder_text="Steam username for steamcmd")
            self.ws_user_entry.set_text(str(self.state_data.get("steam_user") or ""))
            box.append(self.ws_user_entry)
            actions = Gtk.Box(spacing=8)
            self.ws_dl_btn = Gtk.Button(hexpand=True, css_classes=["suggested-action"])
            self.ws_dl_btn.connect("clicked", self._on_workshop_download)
            actions.append(self.ws_dl_btn)
            self.ws_browse = Gtk.Button(label="Browse in Steam")
            self.ws_browse.connect("clicked", self._open_workshop)
            actions.append(self.ws_browse)
            box.append(actions)
            self.ws_status = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                       css_classes=["dim-label"])
            self.ws_status.connect("notify::label", lambda label, _: label.set_visible(bool(label.get_text())))
            self.ws_status.set_visible(False)
            box.append(self.ws_status)
            self.ws_description = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                            max_width_chars=36, selectable=True, css_classes=["dim-label"])
            box.append(self.ws_description)
            self.ws_controls = [self.ws_entry, self.ws_user_entry, actions, self.ws_search_box,
                                self.ws_sort, self.ws_tag]
            self._sync_steam_controls()
            return box

        def _in_workshop(self) -> bool:
            return self.side_stack.get_visible_child_name() == "workshop"

        def _switch_view(self, *_args: Any) -> None:
            online = self._in_workshop()
            self.gallery_stack.set_visible_child_name("workshop" if online else "library")
            self.search_stack.set_visible_child_name("workshop" if online else "library")
            self._sync_preview()
            if online and steam_enabled():
                self.ws_search.grab_focus()
                if self.ws_page is None:
                    self._submit_search()
                else:
                    self._load_workshop_previews()
            else:
                self.ws_generation += 1

        def _sync_steam_controls(self) -> None:
            enabled = steam_enabled()
            for widget in self.ws_controls:
                widget.set_sensitive(enabled)
            self._sync_download_action()
            if not enabled:
                self.ws_generation += 1
                self._reset_workshop("Turn on Steam Workshop to search online.")
                self.ws_status.set_text("Steam integration is off. Local videos still work.")
            else:
                self.ws_status.set_text("")
                if self._in_workshop():
                    self._submit_search()

        def _open_workshop(self, *_args: Any) -> None:
            wid = parse_workshop_id(self.ws_entry.get_text())
            uri = f"steam://url/CommunityFilePage/{wid}" if wid else WORKSHOP_BROWSE_URI
            if not open_in_steam(uri):
                self.ws_status.set_text("Steam could not be opened.")

        def _sync_download_action(self, *_args: Any) -> None:
            wid = parse_workshop_id(self.ws_entry.get_text())
            installed = wid in self.card_widgets
            has_cmd = bool(shutil.which("steamcmd"))
            label = "Show in library" if installed else ("Download" if has_cmd else "Subscribe in Steam")
            self.ws_dl_btn.set_label(label)
            self.ws_dl_btn.set_sensitive(bool(wid) and not self.ws_downloading)
            self.ws_browse.set_visible(has_cmd or installed or not wid)
            self.ws_browse.set_label("Open in Steam" if wid else "Browse in Steam")
            self.ws_user_entry.set_visible(has_cmd and not installed)
            if self.ws_selected and wid != self.ws_selected.wid:
                self.ws_selected = None
                self.ws_grid.unselect_all()
                self.ws_details.set_visible(False)
                self.ws_description.set_text("")

        def _reset_workshop(self, message: str, *, busy: bool = False, retry: bool = False) -> None:
            self.ws_page = None
            self.ws_count.set_text("")
            self.ws_grid.unselect_all()
            while child := self.ws_grid.get_first_child():
                self.ws_grid.remove(child)
            self.ws_pictures.clear()
            if self.ws_selected:
                self.ws_entry.set_text("")
            self.ws_selected = None
            self.ws_preview.set_paintable(None)
            self.ws_details.set_visible(False)
            self.ws_description.set_text("")
            self.ws_scroll.set_visible(False)
            self.ws_pager.set_visible(False)
            self.ws_message.set_visible(True)
            self.ws_hint.set_text(message)
            self.ws_spinner.set_visible(busy)
            self.ws_spinner.set_spinning(busy)
            self.ws_retry.set_visible(retry)

        def _submit_search(self, *_args: Any) -> None:
            query = self.ws_search.get_text().strip()
            pasted_wid = parse_workshop_id(query)
            if pasted_wid:
                self.ws_search_set_id = pasted_wid
                self.ws_entry.set_text(pasted_wid)
            elif self.ws_search_set_id and self.ws_entry.get_text().strip() == self.ws_search_set_id:
                self.ws_search_set_id = ""
                self.ws_entry.set_text("")
            self._search_workshop(query, 1)

        def _change_page(self, delta: int) -> None:
            if self.ws_page:
                self._search_workshop(self.ws_query, self.ws_page.page + delta)

        def _search_workshop(self, query: str, page: int) -> None:
            if not self._in_workshop() or not steam_enabled():
                return
            self.ws_generation += 1
            generation = self.ws_generation
            self.ws_query = query
            sort = WORKSHOP_SORTS[self.ws_sort.get_selected()][0]
            tag = WORKSHOP_TAGS[self.ws_tag.get_selected()]
            self._reset_workshop("Searching the Workshop…", busy=True)
            if not self.ws_downloading:
                self.ws_status.set_text("")

            def work() -> None:
                try:
                    result = workshop_search(query, page, sort, tag)
                except (OSError, ValueError, HTTPException) as exc:
                    GLib.idle_add(self._show_results, generation, None, str(exc))
                else:
                    GLib.idle_add(self._show_results, generation, result, "")

            threading.Thread(target=work, daemon=True).start()

        def _show_results(self, generation: int, result: WorkshopPage | None, error: str) -> bool:
            if generation != self.ws_generation:
                return False
            if result is None:
                self._reset_workshop(f"Workshop search failed. {error}", retry=True)
                return False
            if not result.items:
                self._reset_workshop("No wallpapers found. Try another search or tag.")
                self.ws_page = result
                return False
            self.ws_spinner.stop()
            self.ws_message.set_visible(False)
            self.ws_scroll.set_visible(True)
            self.ws_page = result
            self.ws_count.set_text(f"{result.total:,}")
            self.ws_number.set_text(f"Page {result.page} of {result.pages:,}")
            self.ws_pager.set_visible(result.pages > 1)
            self.ws_prev.set_sensitive(result.page > 1)
            self.ws_next.set_sensitive(result.page < result.pages)
            for item in result.items:
                child = Gtk.FlowBoxChild()
                card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                frame = Gtk.Overlay(css_classes=["thumb-frame"], overflow=Gtk.Overflow.HIDDEN)
                pic = Cover()
                frame.set_child(pic)
                self.ws_pictures[item.wid] = pic
                if item.wid in self.card_widgets:
                    frame.add_overlay(Gtk.Label(label="In library", css_classes=["monitor-label"],
                                                halign=Gtk.Align.START, valign=Gtk.Align.START,
                                                margin_start=8, margin_top=8))
                card.append(frame)
                card.append(Gtk.Label(label=item.title, tooltip_text=item.title, xalign=0, margin_top=5,
                                      max_width_chars=16, ellipsize=Pango.EllipsizeMode.END, css_classes=["wp-title"]))
                card.append(Gtk.Label(label=item.summary, xalign=0, max_width_chars=20,
                                      ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label"]))
                child.set_child(card)
                self.ws_grid.append(child)
            self.ws_scroll.get_vadjustment().set_value(0)
            # A pasted ID must win over results arriving in the background.
            if not self.ws_entry.get_text().strip():
                self.ws_grid.select_child(self.ws_grid.get_child_at_index(0))
            self._load_workshop_previews()
            return False

        def _select_result(self, grid: Gtk.FlowBox) -> None:
            selected = grid.get_selected_children()
            if not self.ws_page:
                return
            if not selected:
                if self.ws_selected:
                    self.ws_entry.set_text("")
                return
            item = self.ws_page.items[selected[0].get_index()]
            # Gtk.Entry emits "changed" as it deletes and inserts text.
            self.ws_selected = None
            self.ws_entry.set_text(item.wid)
            self.ws_selected = item
            self.ws_preview.set_paintable(self.ws_pictures[item.wid].get_paintable())
            self.ws_title.set_text(item.title)
            self.ws_title.set_tooltip_text(item.title)
            self.ws_author.set_text(item.creator)
            self.ws_meta.set_text(f"{item.summary}\n{item.subscribers:,} subscribers")
            self.ws_description.set_text(item.description)
            self.ws_details.set_visible(True)
            tab = self.side_stack.get_visible_child()
            if isinstance(tab, Gtk.ScrolledWindow):
                tab.get_vadjustment().set_value(0)
            if not self.ws_downloading:
                self.ws_status.set_text("")

        def _load_workshop_previews(self) -> None:
            if not self.ws_page:
                return
            generation = self.ws_generation
            pending = [item for item in self.ws_page.items if not self.ws_pictures[item.wid].get_paintable()]

            def load(items: list[WorkshopResult]) -> None:
                for item in items:
                    if generation != self.ws_generation:
                        return
                    try:
                        with self.ws_fetch_slots:
                            if generation != self.ws_generation:
                                return
                            raw = workshop_preview(item.preview)
                        if not raw:
                            continue
                        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(raw))
                        pix = GdkPixbuf.Pixbuf.new_from_stream_at_scale(stream, 480, 270, True)
                    except (OSError, ValueError, HTTPException, GLib.Error):
                        continue
                    GLib.idle_add(self._set_workshop_preview, generation, item.wid, pix)

            for i in range(min(4, len(pending))):
                threading.Thread(target=load, args=(pending[i::4],), daemon=True).start()

        def _set_workshop_preview(self, generation: int, wid: str, pix: GdkPixbuf.Pixbuf) -> bool:
            if generation == self.ws_generation:
                texture = texture_from_pixbuf(pix)
                self.ws_pictures[wid].set_paintable(texture)
                if self.ws_selected and self.ws_selected.wid == wid:
                    self.ws_preview.set_paintable(texture)
            return False

        def _on_steam_toggled(self, _sw: Gtk.Switch, active: bool) -> bool:
            st = self._mutate_state(lambda s: s.__setitem__("steam_integration", bool(active)))
            self._sync_steam_controls()
            self.reload_catalog()
            if not active and (st.get("enabled") or session_engine_pids()):
                self._restart_bg(sync_theme=False)
            return False

        def _on_add_videos_clicked(self, *_args: Any) -> None:
            dialog = Gtk.FileDialog(title="Add videos as wallpapers", modal=True)
            flt = Gtk.FileFilter(name="Videos")
            flt.add_mime_type("video/*")
            flt.add_mime_type("image/gif")
            for ext in VIDEO_EXTS:
                flt.add_suffix(ext.lstrip("."))
            filters = Gio.ListStore.new(Gtk.FileFilter)
            filters.append(flt)
            dialog.set_filters(filters)
            dialog.set_default_filter(flt)

            def on_done(dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
                try:
                    files = dlg.open_multiple_finish(result)
                except GLib.Error:
                    return  # dialog cancelled
                paths = [Path(f.get_path()) for f in files if f.get_path()]
                if paths:
                    self._import_paths(paths)

            dialog.open_multiple(self, None, on_done)

        def _import_paths(self, paths: list[Path]) -> None:
            self._show_feedback("Importing video…" if len(paths) == 1 else f"Importing {len(paths)} videos…")

            def work() -> tuple[list[WallpaperItem], list[str]]:
                done_items: list[WallpaperItem] = []
                errors: list[str] = []
                for path in paths:
                    try:
                        done_items.append(import_video(path))
                    except (OSError, ValueError, subprocess.SubprocessError) as exc:
                        errors.append(f"{path.name}: {exc}")
                return done_items, errors

            def done(items: list[WallpaperItem], errors: list[str]) -> bool:
                if items:
                    self._clear_filters()
                    self.reload_catalog(preferred=items[-1].key)
                    self.side_stack.set_visible_child_name("properties")
                    if child := self.card_widgets.get(items[-1].key):
                        child.grab_focus()
                msg = "Added 1 video." if len(items) == 1 else f"Added {len(items)} videos."
                if errors:
                    msg += " Failed: " + "; ".join(errors)
                self._show_feedback(msg)
                return False

            threading.Thread(target=lambda: GLib.idle_add(done, *work()), daemon=True).start()

        def _on_remove_clicked(self, *_args: Any) -> None:
            item = self.selected_item
            if item is None or item.source != "local":
                return
            alert = Gtk.AlertDialog(
                message=f"Delete “{item.title}”?",
                detail="The copy in the library is deleted. Your original file is not touched.",
                buttons=["Cancel", "Delete"],
                cancel_button=0,
                default_button=0,
            )

            def on_choice(dlg: Gtk.AlertDialog, result: Gio.AsyncResult) -> None:
                try:
                    if dlg.choose_finish(result) != 1:
                        return
                except GLib.Error:
                    return
                ok, msg = remove_local_item(item)
                self._show_feedback(msg)
                if ok:
                    self.reload_catalog()

            alert.choose(self, None, on_choice)

        def _on_workshop_download(self, *_args: Any) -> None:
            if not steam_enabled() or self.ws_downloading:
                return
            wid = parse_workshop_id(self.ws_entry.get_text())
            if wid is None:
                self.ws_status.set_text("Paste a Workshop URL (…?id=123456) or a numeric ID.")
                return
            if workshop_item_dir(wid):
                self._show_workshop_item(wid, f"Workshop item {wid} is already downloaded.")
                return
            user = self.ws_user_entry.get_text().strip()
            if user != self.state_data.get("steam_user", ""):
                st = load_state()
                st["steam_user"] = user
                save_state(st)
                self.state_data["steam_user"] = user
            if not self.ws_dl_btn.get_sensitive():
                return
            self.ws_downloading = True
            self._sync_download_action()
            self.ws_status.set_text(f"Downloading {wid}…" if shutil.which("steamcmd") else "Opening Steam…")

            def done(ok: bool, msg: str) -> bool:
                self.ws_downloading = False
                self._sync_download_action()
                if not steam_enabled():
                    return False
                self.ws_status.set_text(msg)
                if ok:
                    self._show_workshop_item(wid, msg)
                elif not shutil.which("steamcmd") and (shutil.which("steam") or shutil.which("xdg-open")):
                    self._wait_for_steam_download(wid)
                return False

            threading.Thread(
                target=lambda: GLib.idle_add(done, *workshop_download(wid, user)),
                daemon=True,
            ).start()

        def _wait_for_steam_download(self, wid: str) -> None:
            """Poll (only while the launcher is open) until the Steam client finishes the subscription."""
            if wid in self.ws_poll_timers:
                return
            deadline = time.monotonic() + 900

            def poll() -> bool:
                if not steam_enabled():
                    self.ws_poll_timers.pop(wid, None)
                    return False
                if workshop_item_dir(wid):
                    self.ws_poll_timers.pop(wid, None)
                    self._show_workshop_item(wid, f"Steam finished downloading {wid}.")
                    return False
                if time.monotonic() > deadline:
                    self.ws_poll_timers.pop(wid, None)
                    self.ws_status.set_text(f"Still waiting on Steam for {wid}; press Refresh once it finishes.")
                    return False
                return True

            self.ws_poll_timers[wid] = GLib.timeout_add_seconds(3, poll)

        def _show_workshop_item(self, wid: str, msg: str) -> None:
            self._clear_filters()
            self.reload_catalog(preferred=wid)
            self.ws_status.set_text(msg)
            self._show_feedback(msg)
            child = self.card_widgets.get(wid)
            if child is not None:
                self.side_stack.set_visible_child_name("properties")
                child.grab_focus()

        def _build_engine_tab(self) -> Gtk.Widget:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            box.set_margin_top(6)
            box.set_margin_bottom(8)

            def make_card(heading: str) -> Gtk.Box:
                card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
                card.add_css_class("card-panel")
                lbl = Gtk.Label(label=heading, xalign=0)
                lbl.add_css_class("section-heading")
                card.append(lbl)
                box.append(card)
                return card

            def add_row(parent: Gtk.Box, label_text: str, control: Gtk.Widget, subtitle: str = "") -> None:
                stacked = isinstance(control, Gtk.DropDown)
                row = Gtk.Box(spacing=5 if stacked else 10, orientation=(
                    Gtk.Orientation.VERTICAL if stacked else Gtk.Orientation.HORIZONTAL))
                text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
                l1 = Gtk.Label(label=label_text, xalign=0, wrap=True)
                text_col.append(l1)
                if subtitle:
                    l2 = Gtk.Label(label=subtitle, xalign=0, wrap=True, max_width_chars=30)
                    l2.add_css_class("dim-label")
                    text_col.append(l2)
                row.append(text_col)
                control.set_valign(Gtk.Align.CENTER)
                row.append(control)
                parent.append(row)

            # Card 0: RAM & Resource Optimization
            ram_card = make_card("Memory")

            mem_sw = Gtk.Switch(active=bool(self.state_data.get("memory_saver", True)))
            mem_sw.connect("state-set", lambda _w, s: self._switch_setting("memory_saver", s))
            add_row(
                ram_card,
                "Memory saver",
                mem_sw,
                "Release unused memory and skip idle audio processing.",
            )

            unload_modes = [
                ("off", "Off"),
                ("fullscreen", "Fullscreen or maximized"),
                ("tiled", "Any tiled window"),
            ]
            ul_dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in unload_modes])
            cur_ul = self.state_data.get("auto_unload", "off")
            ul_dd.set_selected(next((i for i, (k, _) in enumerate(unload_modes) if k == cur_ul), 0))
            ul_dd.connect(
                "notify::selected",
                lambda w, _: self._on_auto_unload_changed(unload_modes[w.get_selected()][0]),
            )
            has_mmsg = is_mangowm_session()
            ul_dd.set_sensitive(has_mmsg)
            add_row(
                ram_card,
                "Unload when covered",
                ul_dd,
                "Resume when the desktop is visible."
                + ("" if has_mmsg else " (MangoWM only)"),
            )

            # Card 1: Performance & Display
            perf_card = make_card("Display & Performance")

            fps_spin = Gtk.SpinButton.new_with_range(15, 240, 5)
            fps_spin.set_value(int(self.state_data.get("fps", 30)))
            fps_spin.connect("value-changed", lambda w: self._save_engine_setting("fps", int(w.get_value()), debounce=True))
            add_row(perf_card, "Frame Rate Limit (FPS)", fps_spin)

            fps_presets = Gtk.Box(spacing=4)
            for val in (30, 60, 120, 165, 180):
                b = Gtk.Button(label=str(val))
                b.set_hexpand(True)
                b.connect("clicked", lambda _b, v=val: fps_spin.set_value(v))
                fps_presets.append(b)
            perf_card.append(fps_presets)

            scalings = ["fill", "fit", "stretch", "default"]
            sc_dd = Gtk.DropDown.new_from_strings(scalings)
            sc_dd.set_selected(
                scalings.index(self.state_data["scaling"]) if self.state_data.get("scaling") in scalings else 0
            )
            sc_dd.connect(
                "notify::selected",
                lambda w, _: self._save_engine_setting("scaling", scalings[w.get_selected()]),
            )
            add_row(perf_card, "Scaling Mode", sc_dd)

            layers = ["bottom", "background"]
            ly_dd = Gtk.DropDown.new_from_strings(["bottom", "background"])
            ly_dd.set_selected(0 if self.state_data.get("layer", "bottom") == "bottom" else 1)
            ly_dd.connect(
                "notify::selected",
                lambda w, _: self._save_engine_setting("layer", layers[w.get_selected()]),
            )
            add_row(perf_card, "Wayland Layer", ly_dd, "bottom keeps static wallpapers underneath")

            fs_modes = [("active", "Focused fullscreen"), ("all", "Any fullscreen"), ("off", "Never pause")]
            fs_dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in fs_modes])
            cur_fs = self.state_data.get("fullscreen_pause", "active")
            fs_dd.set_selected(next((i for i, (k, _) in enumerate(fs_modes) if k == cur_fs), 0))
            fs_dd.connect(
                "notify::selected",
                lambda w, _: self._save_engine_setting("fullscreen_pause", fs_modes[w.get_selected()][0]),
            )
            add_row(perf_card, "Fullscreen GPU Pause", fs_dd)

            hwdecs = ["auto", "nvdec-copy", "no"]
            hw_dd = Gtk.DropDown.new_from_strings(hwdecs)
            hw_dd.set_selected(
                hwdecs.index(self.state_data["hwdec"]) if self.state_data.get("hwdec") in hwdecs else 0
            )
            hw_dd.connect(
                "notify::selected",
                lambda w, _: self._save_engine_setting("hwdec", hwdecs[w.get_selected()]),
            )
            add_row(perf_card, "Video Hardware Decode", hw_dd)

            # Card 2: Audio & Interactivity
            audio_card = make_card("Audio & Interactivity")

            self.silent_switch = Gtk.Switch(active=not bool(self.state_data.get("silent", False)))
            self.silent_switch.connect("state-set", self._on_sound_switch)
            add_row(audio_card, "Wallpaper Sound Output", self.silent_switch, "Play music/SFX from the scene")

            vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 5)
            vol_scale.set_value(int(self.state_data.get("volume", 15)))
            vol_scale.set_size_request(140, -1)
            vol_scale.set_draw_value(True)
            vol_scale.set_value_pos(Gtk.PositionType.LEFT)
            vol_scale.connect("value-changed", lambda w: self._save_engine_setting("volume", int(w.get_value()), debounce=True))
            add_row(audio_card, "Volume", vol_scale)

            automute_sw = Gtk.Switch(active=bool(self.state_data.get("automute", True)))
            automute_sw.connect("state-set", lambda _w, s: self._switch_setting("automute", s))
            add_row(audio_card, "Auto-mute When Apps Play Audio", automute_sw)

            audioproc_sw = Gtk.Switch(active=bool(self.state_data.get("audio_processing", True)))
            audioproc_sw.connect("state-set", lambda _w, s: self._switch_setting("audio_processing", s))
            add_row(
                audio_card,
                "Audio Visualizer Capture",
                audioproc_sw,
                "Lets equalizers react to Spotify/desktop audio even when muted",
            )

            mouse_sw = Gtk.Switch(active=not bool(self.state_data.get("disable_mouse", False)))
            mouse_sw.connect("state-set", lambda _w, s: self._switch_setting("disable_mouse", not s))
            add_row(audio_card, "Mouse Interaction", mouse_sw, "Click & cursor trail effects")

            parallax_sw = Gtk.Switch(active=not bool(self.state_data.get("disable_parallax", False)))
            parallax_sw.connect("state-set", lambda _w, s: self._switch_setting("disable_parallax", not s))
            add_row(audio_card, "Parallax Effect", parallax_sw)

            particles_sw = Gtk.Switch(active=not bool(self.state_data.get("disable_particles", False)))
            particles_sw.connect("state-set", lambda _w, s: self._switch_setting("disable_particles", not s))
            add_row(audio_card, "Particle Effects", particles_sw)

            # Card 3: Desktop Integration (Wallust)
            desktop_card = make_card("Desktop Integration")

            wallust_sw = Gtk.Switch(active=bool(self.state_data.get("wallust_sync", True)))
            wallust_sw.connect("state-set", lambda _w, s: self._switch_setting("wallust_sync", s, restart=False))
            add_row(
                desktop_card,
                "Sync colors with Wallust",
                wallust_sw,
                "Recolor the desktop from the live wallpaper"
                + ("" if theme_hook() else " (install wallust to enable)"),
            )

            auto_sw = Gtk.Switch(active=bool(self.state_data.get("autostart", True)))
            auto_sw.connect("state-set", lambda _w, s: self._switch_setting("autostart", s, restart=False))
            add_row(desktop_card, "Restore on login", auto_sw, "Requires restore --login in your compositor’s autostart.")

            btn_row = Gtk.Box(spacing=8)
            restart_btn = Gtk.Button(label="Restart engine")
            restart_btn.set_hexpand(True)
            restart_btn.connect("clicked", self._on_restart_engine_clicked)
            btn_row.append(restart_btn)

            log_btn = Gtk.Button(label="Engine Log")
            log_btn.connect("clicked", self._on_show_log_clicked)
            btn_row.append(log_btn)
            desktop_card.append(btn_row)

            return box

        def _bind_keys(self) -> None:
            ctrl = Gtk.EventControllerKey()

            def on_key(_c: Any, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
                mod = state & Gtk.accelerator_get_default_mod_mask()
                search = self.ws_search if self._in_workshop() else self.search_entry
                if keyval == Gdk.KEY_F5:
                    self._refresh_library()
                    return True
                if keyval == Gdk.KEY_Escape:
                    if search.get_text():
                        search.set_text("")
                        return True
                    if self._in_workshop():
                        self.side_stack.set_visible_child_name("properties")
                        return True
                    self.close()
                    return True
                if mod == Gdk.ModifierType.CONTROL_MASK:
                    if keyval in (Gdk.KEY_o, Gdk.KEY_O):
                        self._on_add_videos_clicked()
                        return True
                    if keyval in (Gdk.KEY_f, Gdk.KEY_F):
                        search.grab_focus()
                        return True
                    if keyval in (Gdk.KEY_r, Gdk.KEY_R):
                        self._on_random_clicked()
                        return True
                    if keyval in (Gdk.KEY_s, Gdk.KEY_S):
                        self._on_stop_all_clicked()
                        return True
                    if keyval in (Gdk.KEY_m, Gdk.KEY_M):
                        self.mute_btn.set_active(not self.mute_btn.get_active())
                        return True
                if keyval == Gdk.KEY_slash and not search.has_focus():
                    search.grab_focus()
                    return True
                return False

            ctrl.connect("key-pressed", on_key)
            self.add_controller(ctrl)

        # ---- Catalog & Thumbnails ----

        def reload_catalog(self, preferred: str | None = None) -> None:
            self.state_data = load_state()
            self.catalog = scan_wallpapers(self.state_data.get("extra_dirs"))
            if not preferred and self.selected_item:
                preferred = self.selected_item.key
            # Select currently active wallpaper if possible, else first
            mode, assignments, span = active_plan(self.state_data, self.monitors, {w.key: w for w in self.catalog})
            current = span or assignments.get(self._current_target_code())
            if not current and mode == "clone":
                current = next(iter(assignments.values()), None)
            if preferred is None and current:
                preferred = current.key

            while child := self.flowbox.get_first_child():
                self.flowbox.remove(child)
            self.card_widgets.clear()
            self.card_pictures.clear()
            self.card_badges.clear()
            self.card_stars.clear()
            self.favorites = set(self.state_data.get("favorites") or [])
            for item in self.catalog:
                child = self._create_card(item)
                self.flowbox.append(child)
                self.card_widgets[item.key] = child

            self._update_results(preferred=preferred)
            self._sync_download_action()
            self.displayed_assignments = None
            self.refresh_status_banner()
            self.thumb_generation += 1
            # Show the current wallpaper first, even on a cold thumbnail cache.
            pending = sorted(self.catalog, key=lambda item: item != self.selected_item)
            threading.Thread(target=self._load_thumbnails_bg, args=(pending, self.thumb_generation),
                             daemon=True).start()

        def _create_card(self, item: WallpaperItem) -> Gtk.FlowBoxChild:
            child = Gtk.FlowBoxChild()
            child.wp_item = item  # type: ignore[attr-defined]
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            overlay = Gtk.Overlay(css_classes=["thumb-frame"], overflow=Gtk.Overflow.HIDDEN)
            pic = Cover()
            overlay.set_child(pic)
            self.card_pictures[item.key] = pic
            # Top-right active monitor badge moved to the leading edge.
            badge = Gtk.Label(halign=Gtk.Align.START, valign=Gtk.Align.START, margin_top=8,
                              margin_start=8, visible=False, css_classes=["monitor-label"])
            overlay.add_overlay(badge)
            self.card_badges[item.key] = badge
            card.append(overlay)

            row = Gtk.Box(spacing=6, margin_top=5)
            title = Gtk.Label(label=item.title, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                              max_width_chars=16, css_classes=["wp-title"])
            title.set_tooltip_text(item.title)
            row.append(title)
            star = Gtk.Image(icon_name="starred-symbolic", visible=item.key in self.favorites,
                             pixel_size=14, css_classes=["star"])
            row.append(star)
            self.card_stars[item.key] = star
            card.append(row)
            # Top-left type + audio badge now appears below the title.
            source = SOURCE_NAMES.get(item.source, item.source.capitalize())
            text = f"{source}  ·  {item.wp_type.capitalize()}"
            if item.audio_reactive:
                text += "  ·  Audio reactive"
            card.append(Gtk.Label(label=text, xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                  max_width_chars=20, css_classes=["dim-label"]))
            child.set_child(card)
            return child

        def _load_thumbnails_bg(self, items: list[WallpaperItem], generation: int) -> None:
            for item in items:
                if generation != self.thumb_generation:
                    return
                path = ensure_thumbnail(item)
                if path:
                    try:
                        pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 480, 270, True)
                    except GLib.Error:
                        continue
                    GLib.idle_add(self._set_card_thumb, item.key, generation, pix)
            python_malloc_trim()

        def _set_card_thumb(self, key: str, generation: int, pix: GdkPixbuf.Pixbuf) -> bool:
            if generation == self.thumb_generation and key in self.card_pictures:
                texture = texture_from_pixbuf(pix)
                self.card_pictures[key].set_paintable(texture)
                if self.selected_item and key == self.selected_item.key and self.anim_iter is None:
                    self.inspector_picture.set_paintable(texture)
            return False

        # ---- Filtering & Status ----

        def _filter_card(self, child: Gtk.FlowBoxChild) -> bool:
            return child.wp_item.key in self.visible_keys

        def _update_results(self, *_args: Any, preferred: str | None = None) -> None:
            source = SOURCES[self.source_filter.get_selected()][0]
            kind = KINDS[self.kind_filter.get_selected()][0]
            starred = self.favorites_only.get_active()
            query = self.search_entry.get_text()
            self.visible_keys = {
                item.key for item in self.catalog
                if matches_wallpaper(item, source, kind, starred, self.favorites, query)
            }
            self.flowbox.invalidate_filter()
            total, count = len(self.catalog), len(self.visible_keys)
            self.count_label.set_text(str(count) if count == total else f"{count} / {total}")
            self.gallery_scroll.set_visible(bool(count))
            self.random_btn.set_sensitive(bool(count))
            self.empty.set_visible(not count)
            self.details.set_visible(bool(count))
            self.shortcuts.set_visible(not count)
            if not count:
                self.selected_item = None
                self._stop_preview_anim()
                self.inspector_picture.set_paintable(None)
                self.empty_title.set_text("No matches" if total else "Your library is empty")
                self.empty_hint.set_text("Try a different search or filter." if total
                                         else "Add a video or get a wallpaper from the Workshop.")
                self.empty_btn.set_label("Clear filters" if total else "Add videos")
                return
            if not preferred and self.selected_item:
                preferred = self.selected_item.key
            if preferred not in self.visible_keys:
                preferred = next(w.key for w in self.catalog if w.key in self.visible_keys)
            child = self.card_widgets[preferred]
            self.flowbox.select_child(child)
            # BROWSE keeps its selection when filtering hides every child. Showing
            # the same child again doesn't emit selected-children-changed.
            if self.selected_item is None:
                self._on_selection_changed(self.flowbox)
            if not self.get_mapped():
                child.grab_focus()

        def _clear_filters(self) -> None:
            self.search_entry.set_text("")
            self.source_filter.set_selected(0)
            self.kind_filter.set_selected(0)
            self.favorites_only.set_active(False)

        def _empty_action(self, *_args: Any) -> None:
            if self.catalog:
                self._clear_filters()
            else:
                self._on_add_videos_clicked()

        def refresh_status_banner(self) -> None:
            self.state_data = load_state()
            st = daemon_status(self.monitors, self.catalog)
            running = st["running"]
            paused = st["occluded"] and st["enabled"]
            if running:
                ram = f"   {st['pss_mb']:.0f} MB" if st["pss_mb"] else ""
                self.status_label.set_text(f"●  Running   {st['fps']} FPS{ram}")
                self.status_label.set_css_classes(["running"])
            else:
                self.status_label.set_text("●  Paused while covered" if paused else "●  Stopped")
                self.status_label.set_css_classes(["dim-label"])
            self.stop_btn.set_sensitive(bool(running or st["enabled"]))
            self.updating_controls = True
            muted = st["silent"]
            self.mute_btn.set_active(muted)
            self.mute_btn.set_icon_name("audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")
            self.mute_btn.set_tooltip_text("Unmute audio (Ctrl+M)" if muted else "Mute audio (Ctrl+M)")
            self.mute_btn.set_css_classes(["flat", "image-button"] + (["muted"] if muted else []))
            self.silent_switch.set_active(not muted)
            self.updating_controls = False

            active = st["active_wallpapers"] if running or paused else {}
            # Rebuild per-monitor live pills only when assignments change.
            if self.displayed_assignments != active:
                self.displayed_assignments = active
                while child := self.monitors_row.get_first_child():
                    self.monitors_row.remove(child)
                for m in self.monitors:
                    row = Gtk.Box(spacing=6)
                    row.append(Gtk.Image(icon_name="video-display-symbolic", css_classes=["dim-label"]))
                    row.append(Gtk.Label(label=m.name))
                    title = active.get(m.name, "Static")
                    row.append(Gtk.Label(label=title, tooltip_text=title, ellipsize=Pango.EllipsizeMode.END,
                                         max_width_chars=24, css_classes=["dim-label"]))
                    if m.name in active:
                        row.append(self._button("window-close", f"Clear {m.name}",
                                                lambda _b, name=m.name: self._on_clear_monitor(name)))
                    self.monitors_row.append(row)
                self._refresh_card_active_badges(running or paused)

        def _refresh_card_active_badges(self, running: bool) -> None:
            key_mons: dict[str, list[str]] = {}
            if running:
                mode, assigned, span = active_plan(self.state_data, self.monitors, {w.key: w for w in self.catalog})
                if span:
                    key_mons[span.key] = ["Span"]
                elif mode == "clone" and assigned:
                    key_mons[next(iter(assigned.values())).key] = ["All displays"]
                else:
                    for name, item in assigned.items():
                        key_mons.setdefault(item.key, []).append(name)

            for key, lbl in self.card_badges.items():
                mons = key_mons.get(key)
                if mons:
                    lbl.set_text(" · ".join(mons))
                    lbl.set_visible(True)
                else:
                    lbl.set_visible(False)

        def _periodic_status_tick(self) -> bool:
            self.refresh_status_banner()
            enabled = self.state_data["steam_integration"]
            if self.steam_switch.get_active() != enabled:
                # Reflect changes made with the CLI without saving over them.
                self.steam_switch.set_active(enabled)
            return True

        # ---- Inspector & Animated Preview ----

        def _stop_preview_anim(self) -> None:
            if self.anim_timer_id:
                GLib.source_remove(self.anim_timer_id)
                self.anim_timer_id = 0
            self.anim_iter = None

        def _sync_preview(self, *_args: Any) -> None:
            self._stop_preview_anim()
            item = self.selected_item
            if item is None or self.side_stack.get_visible_child() != self.details_page:
                return
            prev = item.preview_path
            if prev and prev.is_file() and prev.suffix.lower() == ".gif":
                try:
                    anim = GdkPixbuf.PixbufAnimation.new_from_file(str(prev))
                    if not anim.is_static_image():
                        self.anim_iter = anim.get_iter(None)
                        pix = self.anim_iter.get_pixbuf()
                        self.inspector_picture.set_paintable(texture_from_pixbuf(pix))
                        delay = max(40, self.anim_iter.get_delay_time())
                        self.anim_timer_id = GLib.timeout_add(delay, self._advance_gif_frame)
                        return
                except GLib.Error:
                    pass
            self.inspector_picture.set_paintable(self.card_pictures[item.key].get_paintable())

        def _advance_gif_frame(self) -> bool:
            if self.anim_iter is None:
                self.anim_timer_id = 0
                return False
            self.anim_iter.advance(None)
            pix = self.anim_iter.get_pixbuf()
            self.inspector_picture.set_paintable(texture_from_pixbuf(pix))
            delay = max(40, self.anim_iter.get_delay_time())
            self.anim_timer_id = GLib.timeout_add(delay, self._advance_gif_frame)
            return False

        def _on_selection_changed(self, _fb: Gtk.FlowBox) -> None:
            selected = self.flowbox.get_selected_children()
            if not selected:
                self.selected_item = None
                self._stop_preview_anim()
                return
            item: WallpaperItem = getattr(selected[0], "wp_item", None)
            if item is None:
                return
            self.selected_item = item
            self.details_page.get_vadjustment().set_value(0)
            self.inspector_title.set_text(item.title)
            self.inspector_title.set_tooltip_text(item.title)
            self.remove_btn.set_visible(item.source == "local")

            meta_bits = [SOURCE_NAMES.get(item.source, item.source.capitalize()), item.wp_type.capitalize()]
            if item.workshop_id:
                meta_bits.append(f"ID {item.workshop_id}")
            if item.audio_reactive:
                meta_bits.append("Audio reactive")
            tags = [tag for tag in item.tags if tag.casefold() != meta_bits[0].casefold()]
            if tags:
                meta_bits.append(", ".join(tags[:4]))
            self.inspector_meta.set_text(" · ".join(meta_bits))

            self.updating_controls = True
            is_fav = item.key in set(self.state_data.get("favorites") or [])
            self.fav_btn.set_active(is_fav)
            self.fav_btn.set_icon_name("starred-symbolic" if is_fav else "non-starred-symbolic")
            self.updating_controls = False

            self._sync_preview()
            self._rebuild_properties_panel(item)

        def _rebuild_properties_panel(self, item: WallpaperItem) -> None:
            while child := self.props_box.get_first_child():
                self.props_box.remove(child)

            if item.description:
                exp = Gtk.Expander(label="Description")
                desc_lbl = Gtk.Label(label=item.description[:900], xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=36, selectable=True)
                desc_lbl.add_css_class("dim-label")
                desc_lbl.set_margin_top(6)
                exp.set_child(desc_lbl)
                self.props_box.append(exp)

            editable = [p for p in item.properties if p.prop_type != "group"]
            if not editable:
                empty = Gtk.Label(
                    label="This wallpaper has no customizable properties.",
                    xalign=0,
                    wrap=True,
                )
                empty.add_css_class("dim-label")
                self.props_box.append(empty)
                return

            saved_map = (self.state_data.get("properties") or {}).get(item.key) or {}

            top_bar = Gtk.Box(spacing=8)
            info_lbl = Gtk.Label(label="Properties", xalign=0, hexpand=True)
            info_lbl.add_css_class("section-heading")
            top_bar.append(info_lbl)

            reset_btn = Gtk.Button(label="Reset")
            reset_btn.connect("clicked", lambda *_: self._reset_item_properties(item))
            top_bar.append(reset_btn)
            self.props_box.append(top_bar)

            current_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            current_card.add_css_class("card-panel")
            self.props_box.append(current_card)
            card_has_rows = False

            for prop in item.properties:
                if prop.prop_type == "group":
                    if card_has_rows:
                        current_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
                        current_card.add_css_class("card-panel")
                        self.props_box.append(current_card)
                        card_has_rows = False
                    hdr = Gtk.Label(label=prop.label, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
                    hdr.add_css_class("section-heading")
                    current_card.append(hdr)
                    continue

                cur_val = saved_map.get(prop.key, prop.default)
                row = Gtk.Box(spacing=10)
                lbl = Gtk.Label(
                    label=prop.label,
                    wrap_mode=Pango.WrapMode.WORD_CHAR,
                    xalign=0,
                    hexpand=True,
                    wrap=True,
                    max_width_chars=24,
                )
                row.append(lbl)

                if prop.prop_type == "bool":
                    sw = Gtk.Switch(active=bool(cur_val))
                    sw.set_valign(Gtk.Align.CENTER)
                    sw.connect(
                        "state-set",
                        lambda _w, s, it=item, pk=prop.key: self._set_item_prop(it, pk, bool(s)),
                    )
                    row.append(sw)

                elif prop.prop_type == "slider":
                    try:
                        fval = float(cur_val)
                    except (TypeError, ValueError):
                        fval = prop.min_val
                    step = prop.step if prop.step > 0 else 0.1
                    spin = Gtk.SpinButton.new_with_range(prop.min_val, max(prop.max_val, prop.min_val + step), step)
                    spin.set_digits(prop.precision)
                    spin.set_value(fval)
                    spin.set_valign(Gtk.Align.CENTER)
                    spin.connect(
                        "value-changed",
                        lambda w, it=item, pk=prop.key, pr=prop.precision: self._set_item_prop(
                            it, pk, round(w.get_value(), pr) if pr > 0 else int(round(w.get_value())),
                            debounce=True,
                        ),
                    )
                    row.append(spin)

                elif prop.prop_type == "combo" and prop.options:
                    labels = [o[0] for o in prop.options]
                    vals = [o[1] for o in prop.options]
                    row.set_orientation(Gtk.Orientation.VERTICAL)
                    dd = Gtk.DropDown.new_from_strings(labels)
                    sel = vals.index(str(cur_val)) if str(cur_val) in vals else 0
                    dd.set_selected(sel)
                    dd.set_valign(Gtk.Align.CENTER)
                    dd.connect(
                        "notify::selected",
                        lambda w, _p, it=item, pk=prop.key, vs=vals: self._set_item_prop(
                            it, pk, vs[w.get_selected()]
                        ),
                    )
                    row.append(dd)

                elif prop.prop_type == "color":
                    rgba = Gdk.RGBA()
                    parts = str(cur_val or "0.5 0.5 0.5").replace(",", " ").split()
                    try:
                        nums = [float(x) for x in parts[:3]]
                        if any(n > 1.0 for n in nums):
                            nums = [n / 255.0 for n in nums]
                        rgba.red, rgba.green, rgba.blue, rgba.alpha = nums[0], nums[1], nums[2], 1.0
                    except (ValueError, IndexError):
                        rgba.parse("#808080")
                    dialog = Gtk.ColorDialog()
                    cbtn = Gtk.ColorDialogButton(dialog=dialog, rgba=rgba)
                    cbtn.set_valign(Gtk.Align.CENTER)
                    cbtn.connect(
                        "notify::rgba",
                        lambda w, _p, it=item, pk=prop.key: self._on_color_prop_changed(it, pk, w.get_rgba()),
                    )
                    row.append(cbtn)

                else:
                    entry = Gtk.Entry()
                    entry.set_text(str(cur_val or ""))
                    entry.set_width_chars(12)
                    entry.connect(
                        "changed",
                        lambda w, it=item, pk=prop.key: self._set_item_prop(it, pk, w.get_text(), debounce=True),
                    )
                    entry.connect(
                        "activate",
                        lambda w, it=item, pk=prop.key: self._set_item_prop(it, pk, w.get_text(), live=True),
                    )
                    row.append(entry)

                current_card.append(row)
                card_has_rows = True

        def _on_color_prop_changed(self, item: WallpaperItem, key: str, rgba: Any) -> None:
            val = f"{rgba.red:.4f} {rgba.green:.4f} {rgba.blue:.4f}"
            self._set_item_prop(item, key, val, debounce=True)

        def _mutate_state(self, mutator: Any) -> dict[str, Any]:
            st = load_state()
            mutator(st)
            save_state(st)
            self.state_data = st
            return st

        def _set_item_prop(
            self,
            item: WallpaperItem,
            key: str,
            value: Any,
            live: bool = True,
            debounce: bool = False,
        ) -> bool:
            def update(st: dict[str, Any]) -> None:
                st.setdefault("properties", {}).setdefault(item.key, {})[key] = value

            self._mutate_state(update)
            if live and self._is_item_currently_active(item):
                if debounce:
                    self._schedule_restart_bg(sync_theme=False)
                else:
                    self._restart_bg(sync_theme=False)
            return False

        def _reset_item_properties(self, item: WallpaperItem) -> None:
            self._mutate_state(lambda st: (st.get("properties") or {}).pop(item.key, None))
            self._rebuild_properties_panel(item)
            if self._is_item_currently_active(item):
                self._restart_bg(sync_theme=False)

        def _is_item_currently_active(self, item: WallpaperItem) -> bool:
            if not self.state_data.get("enabled"):
                return False
            mode = self.state_data.get("mode")
            if mode == "span":
                return self.state_data.get("span_wallpaper") == item.key
            if mode == "clone":
                return self.state_data.get("clone_wallpaper") == item.key
            return item.key in (self.state_data.get("assignments") or {}).values()

        # ---- Actions & Callbacks ----

        def _current_target_code(self) -> str:
            idx = self.target_dropdown.get_selected()
            if 0 <= idx < len(self.target_options):
                return self.target_options[idx][0]
            return focused_monitor_name(self.monitors)

        def _update_apply_button_label(self) -> None:
            code = self._current_target_code()
            if code == "all":
                self.apply_btn.set_label("Apply to all displays")
            elif code == "span":
                self.apply_btn.set_label("Span across displays")
            else:
                self.apply_btn.set_label(f"Apply to {code}")

        def _on_target_changed(self, *_args: Any) -> None:
            self._update_apply_button_label()

        def _on_card_activated(self, _fb: Gtk.FlowBox, child: Gtk.FlowBoxChild) -> None:
            self.flowbox.select_child(child)
            self._on_apply_clicked()

        def _on_apply_clicked(self, *_args: Any) -> None:
            if not self.selected_item or not self.apply_btn.get_sensitive():
                return
            target = self._current_target_code()
            item = self.selected_item
            self._show_feedback(f"Applying “{item.title}”…")
            self.apply_btn.set_sensitive(False)

            def work() -> tuple[bool, str]:
                return assign_and_apply(item, target=target)

            def done(ok: bool, msg: str) -> bool:
                self.apply_btn.set_sensitive(True)
                self._show_feedback(msg)
                self.refresh_status_banner()
                return False

            threading.Thread(
                target=lambda: GLib.idle_add(done, *work()),
                daemon=True,
            ).start()

        def _on_random_clicked(self, *_args: Any) -> None:
            if self._in_workshop():
                return
            pool = [w for w in self.catalog if w.key in self.visible_keys]
            if not pool or not self.apply_btn.get_sensitive():
                return
            choices = [w for w in pool if self.selected_item is None or w.key != self.selected_item.key] or pool
            pick = random.choice(choices)
            if pick.key in self.card_widgets:
                self.flowbox.select_child(self.card_widgets[pick.key])
                self.card_widgets[pick.key].grab_focus()
            self._on_apply_clicked()

        def _on_window_preview_clicked(self, *_args: Any) -> None:
            if not self.selected_item:
                return
            try:
                preview_in_window(self.selected_item, self.state_data)
            except (OSError, ValueError) as exc:
                self._show_feedback(str(exc))
                return
            self._show_feedback(f"Opened window preview for “{self.selected_item.title}”")

        def _on_open_folder_clicked(self, *_args: Any) -> None:
            if not self.selected_item:
                return
            opener = "nemo" if shutil.which("nemo") else "xdg-open"
            subprocess.Popen(
                [opener, str(self.selected_item.folder)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=str(HOME),
                env=clean_external_env(),
                start_new_session=True,
            )

        def _on_fav_toggled(self, btn: Gtk.ToggleButton) -> None:
            if self.updating_controls or not self.selected_item:
                return
            key = self.selected_item.key
            want_fav = bool(btn.get_active())

            def update(st: dict[str, Any]) -> None:
                favs_list = list(st.get("favorites") or [])
                if want_fav:
                    if key not in favs_list:
                        favs_list.append(key)
                else:
                    favs_list = [k for k in favs_list if k != key]
                st["favorites"] = favs_list

            st = self._mutate_state(update)
            btn.set_icon_name("starred-symbolic" if want_fav else "non-starred-symbolic")
            self.favorites = set(st.get("favorites") or [])
            self.card_stars[key].set_visible(want_fav)
            if self.favorites_only.get_active():
                self._update_results()

        def _on_quick_mute_toggled(self, btn: Gtk.ToggleButton) -> None:
            if self.updating_controls:
                return
            st = self._mutate_state(lambda s: s.__setitem__("silent", bool(btn.get_active())))
            self.refresh_status_banner()
            if st.get("enabled"):
                self._restart_bg(sync_theme=False)

        def _on_sound_switch(self, _sw: Gtk.Switch, active: bool) -> bool:
            if self.updating_controls:
                return False
            st = self._mutate_state(lambda s: s.__setitem__("silent", not bool(active)))
            self.refresh_status_banner()
            if st.get("enabled"):
                self._restart_bg(sync_theme=False)
            return False

        def _on_auto_unload_changed(self, policy: str) -> None:
            if self.updating_controls:
                return
            st = self._mutate_state(lambda s: s.__setitem__("auto_unload", policy))
            _sync_occlusion_watcher(st)
            if policy == "off" and st.get("enabled") and not daemon_status()["running"]:
                self._restart_bg(sync_theme=False)
            else:
                self.refresh_status_banner()

        def _switch_setting(self, key: str, value: bool, restart: bool = True) -> bool:
            self._save_engine_setting(key, value, live=restart)
            return False

        def _save_engine_setting(
            self,
            key: str,
            value: Any,
            live: bool = True,
            debounce: bool = False,
        ) -> None:
            if self.updating_controls:
                return
            st = self._mutate_state(lambda s: s.__setitem__(key, value))
            if live and st.get("enabled"):
                if debounce:
                    self._schedule_restart_bg(sync_theme=False)
                else:
                    self._restart_bg(sync_theme=False)

        def _cancel_restart_timer(self) -> None:
            if self.restart_timer_id:
                GLib.source_remove(self.restart_timer_id)
                self.restart_timer_id = 0

        def _schedule_restart_bg(self, sync_theme: bool = False, delay_ms: int = 320) -> None:
            self._cancel_restart_timer()

            def fire() -> bool:
                self.restart_timer_id = 0
                self._restart_bg(sync_theme=sync_theme)
                return False

            self.restart_timer_id = GLib.timeout_add(delay_ms, fire)

        def _restart_bg(self, sync_theme: bool = False) -> None:
            self._cancel_restart_timer()
            st_copy = json.loads(json.dumps(load_state()))

            def work() -> tuple[bool, str]:
                return start_or_restart_daemon(st_copy, sync_theme=sync_theme)

            def done(_ok: bool, msg: str) -> bool:
                self._show_feedback(msg)
                self.refresh_status_banner()
                return False

            threading.Thread(target=lambda: GLib.idle_add(done, *work()), daemon=True).start()

        def _on_restart_engine_clicked(self, *_args: Any) -> None:
            self._show_feedback("Restarting Wallpaper Engine…")
            self._restart_bg(sync_theme=True)

        def _on_clear_monitor(self, mon_name: str) -> None:
            def work() -> tuple[bool, str]:
                return clear_monitor(mon_name)

            def done(_ok: bool, msg: str) -> bool:
                self._show_feedback(msg)
                self.refresh_status_banner()
                return False

            threading.Thread(target=lambda: GLib.idle_add(done, *work()), daemon=True).start()

        def _on_stop_all_clicked(self, *_args: Any) -> None:
            stop_daemon(update_enabled=True)
            self._show_feedback("Stopped Wallpaper Engine on all displays.")
            self.refresh_status_banner()

        def _on_show_log_clicked(self, *_args: Any) -> None:
            log_path = runtime_dir() / "wallpaperengine.log"
            text = (
                log_path.read_text(encoding="utf-8", errors="replace")[-8000:]
                if log_path.is_file()
                else "No engine log generated in this session yet."
            )
            dlg = Gtk.Window(
                title="Wallpaper Engine Log",
                transient_for=self,
                modal=True,
                default_width=680,
                default_height=420,
            )
            sc = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
            tv = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            for side in ("top", "bottom", "start", "end"):
                getattr(tv, f"set_margin_{side}")(12)
            tv.get_buffer().set_text(text)
            sc.set_child(tv)
            dlg.set_child(sc)
            dlg.present()

        def _on_close(self, *_args: Any) -> bool:
            self._stop_preview_anim()
            self._cancel_restart_timer()
            self.thumb_generation += 1
            self.ws_generation += 1
            GLib.source_remove(self.status_timer)
            if self.feedback_timer:
                GLib.source_remove(self.feedback_timer)
                self.feedback_timer = 0
            for tid in list(self.ws_poll_timers.values()):
                GLib.source_remove(tid)
            self.ws_poll_timers.clear()
            if self.sigterm_source:
                GLib.source_remove(self.sigterm_source)
                self.sigterm_source = 0
            _unlink_own_gui_pid()
            return False

    class App(Gtk.Application):
        def __init__(self) -> None:
            super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
            self.win: LauncherWindow | None = None

        def do_activate(self) -> None:
            if self.win is None:
                self.win = LauncherWindow(self)
            self.win.present()

    app = App()
    try:
        return int(app.run([]))
    finally:
        if app.win is not None:
            _unlink_own_gui_pid()


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("gui", help="Open the GTK4 visual launcher")
    sub.add_parser("toggle", help="Toggle the GTK4 visual launcher window")
    sub.add_parser("menu", help="Open fast Rofi/Fuzzel menu with thumbnails")

    p_apply = sub.add_parser("apply", help="Apply a wallpaper by ID, path, or title")
    p_apply.add_argument("wallpaper", help="Workshop ID, folder path, or title")
    p_apply.add_argument("-m", "--monitor", default="focused", help="focused | all | span | <output name>")

    p_rand = sub.add_parser("random", help="Apply a random wallpaper")
    p_rand.add_argument("-m", "--monitor", default="focused", help="focused | all | span | <output name>")

    p_stop = sub.add_parser("stop", help="Stop Wallpaper Engine")
    p_stop.add_argument("-m", "--monitor", default="all", help="all | focused | <output name>")

    p_clear = sub.add_parser("clear-monitor", help="Clear Wallpaper Engine on monitor (static picker hook)")
    p_clear.add_argument("monitor", nargs="?", default="all")

    p_restore = sub.add_parser("restore", help="Restore saved Wallpaper Engine session")
    p_restore.add_argument("--login", action="store_true", help="Respect autostart setting & wait for outputs")

    sub.add_parser("toggle-mute", help="Mute or unmute wallpaper audio")
    sub.add_parser("suspend-performance", help="Pause the engine while a performance/game mode is active")
    sub.add_parser("resume-performance", help="Resume the engine when performance/game mode ends")

    p_imp = sub.add_parser("import", help="Add your own videos as wallpapers (copied into the library)")
    p_imp.add_argument("files", nargs="+", help="Video files (mp4, webm, mkv, mov, avi, m4v, gif)")
    p_imp.add_argument("--title", default="", help="Title (only with a single file)")
    p_imp.add_argument("-m", "--apply", metavar="MONITOR", default=None, help="Apply the last imported video")

    p_rm = sub.add_parser("remove", help="Delete an imported video from the library")
    p_rm.add_argument("item", help="Key (local:...), folder or title")

    p_steam = sub.add_parser("steam", help="Turn the optional Steam integration on or off")
    p_steam.add_argument("action", choices=["on", "off", "status"])

    p_ws = sub.add_parser("workshop", help="Download a Steam Workshop wallpaper (or browse the Workshop)")
    p_ws.add_argument("item", nargs="?", default="", help="Workshop ID or URL; omit to open the Workshop in Steam")
    p_ws.add_argument("--user", default=None, help="Steam account for steamcmd (saved for next time)")
    p_ws.add_argument("-m", "--apply", metavar="MONITOR", default=None, help="Apply after download: focused | all | span | <output name>")

    p_status = sub.add_parser("status", help="Show daemon & monitor status")
    p_status.add_argument("--json", action="store_true")

    p_list = sub.add_parser("list", help="List discovered wallpapers")
    p_list.add_argument("--json", action="store_true")

    p_sync = sub.add_parser("_sync-wallust")
    p_sync.add_argument("shot_path")
    p_sync.add_argument("fallback_path", nargs="?", default="")

    sub.add_parser("install-desktop", help="Add to app launchers (rofi, menus) and to ~/.local/bin")
    sub.add_parser("uninstall-desktop", help="Remove the launcher entry, icon and command link")
    sub.add_parser("_icon", help=argparse.SUPPRESS)

    sub.add_parser("_occlusion-watcher")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "toggle"

    if cmd == "_sync-wallust":
        return _sync_wallust_worker(args.shot_path, args.fallback_path)
    if cmd == "install-desktop":
        print(install_desktop())
        return 0
    if cmd == "uninstall-desktop":
        print(uninstall_desktop())
        return 0
    if cmd == "_icon":
        sys.stdout.write(APP_ICON_SVG)
        return 0
    if cmd == "_occlusion-watcher":
        return _run_occlusion_watcher()

    if cmd == "gui":
        return launch_gui(toggle=False)
    if cmd == "toggle":
        return launch_gui(toggle=True)
    if cmd == "menu":
        return run_quick_menu()

    if cmd == "list":
        catalog = scan_wallpapers(load_state().get("extra_dirs"))
        if args.json:
            print(
                json.dumps(
                    [
                        {
                            "key": w.key,
                            "title": w.title,
                            "type": w.wp_type,
                            "source": w.source,
                            "workshop_id": w.workshop_id,
                            "audio_reactive": w.audio_reactive,
                            "tags": w.tags,
                            "folder": str(w.folder),
                        }
                        for w in catalog
                    ],
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            for w in catalog:
                wid = w.workshop_id or w.key
                print(f"{wid:<22}  [{w.wp_type:<5}] ({w.source:<10})  {w.title}")
        return 0

    if cmd == "import":
        if args.title and len(args.files) > 1:
            sys.stderr.write("--title only works with a single file.\n")
            return 2
        last: WallpaperItem | None = None
        failed = 0
        for raw in args.files:
            try:
                last = import_video(Path(raw), args.title)
                print(f"Imported {last.title} as {last.key}")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                failed += 1
                sys.stderr.write(f"{raw}: {exc}\n")
        if last is not None and args.apply:
            ok, msg = assign_and_apply(last, target=args.apply)
            print(msg, file=sys.stdout if ok else sys.stderr)
            failed += 0 if ok else 1
        return 1 if failed else 0

    if cmd == "remove":
        catalog = [w for w in scan_wallpapers(load_state().get("extra_dirs")) if w.source == "local"]
        item = resolve_wallpaper(args.item, catalog)
        if item is None:
            sys.stderr.write(f"No imported video matches: {args.item}\n")
            return 1
        ok, msg = remove_local_item(item)
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    if cmd == "steam":
        state = load_state()
        if args.action != "status":
            state["steam_integration"] = args.action == "on"
            save_state(state)
            if not state["steam_integration"] and (state.get("enabled") or session_engine_pids()):
                start_or_restart_daemon(state, sync_theme=False)
        print(f"Steam integration: {'on' if state.get('steam_integration', True) else 'off'}"
              f" · assets: {find_assets_dir() or 'not found (video wallpapers only)'}")
        return 0

    if cmd == "workshop":
        if not args.item:
            return 0 if open_in_steam(WORKSHOP_BROWSE_URI) else 1
        wid = parse_workshop_id(args.item)
        if wid is None:
            sys.stderr.write(f"Not a Workshop ID or URL: {args.item}\n")
            return 1
        state = load_state()
        if args.user is not None:
            state["steam_user"] = args.user.strip()
            save_state(state)
        if workshop_item_dir(wid):
            ok, msg = True, f"Workshop item {wid} is already downloaded."
        else:
            ok, msg = workshop_download(wid, state.get("steam_user", ""))
        print(msg, file=sys.stdout if ok else sys.stderr)
        if ok and args.apply:
            item = resolve_wallpaper(wid)
            if item is None:
                sys.stderr.write(f"Downloaded, but {wid} has no usable project.json.\n")
                return 1
            ok, msg = assign_and_apply(item, target=args.apply)
            print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    if cmd == "status":
        st = daemon_status()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            if st["running"]:
                ram_info = f" · PSS={st['pss_mb']} MB (Private={st['private_mb']} MB)"
                state_str = f"RUNNING (PID {st['pid']}){ram_info}"
            elif st.get("occluded") and st.get("enabled"):
                state_str = "OCCLUDED / AUTO-PAUSED (0 MB engine RAM)"
            else:
                state_str = "STOPPED (0 MB)"
            print(f"Wallpaper Engine: {state_str} · mode={st['mode']} · {st['fps']} FPS")
            for m, title in st["active_wallpapers"].items():
                print(f"  {m}: {title}")
        return 0

    if cmd == "apply":
        catalog = scan_wallpapers(load_state().get("extra_dirs"))
        item = resolve_wallpaper(args.wallpaper, catalog)
        if item is None:
            sys.stderr.write(f"Wallpaper not found: {args.wallpaper}\n")
            return 1
        ok, msg = assign_and_apply(item, target=args.monitor)
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    if cmd == "random":
        state = load_state()
        catalog = scan_wallpapers(state.get("extra_dirs"))
        if not catalog:
            sys.stderr.write("No wallpapers found.\n")
            return 1
        pick = random.choice(catalog)
        ok, msg = assign_and_apply(pick, target=args.monitor)
        if ok:
            notify("Wallpaper Engine", f"{pick.title} ({args.monitor})")
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    if cmd == "stop":
        ok, msg = clear_monitor(args.monitor)
        print(msg)
        return 0 if ok else 1

    if cmd == "clear-monitor":
        # Only touch the engine if it is currently active or running
        st = load_state()
        if not st.get("enabled") and not session_engine_pids():
            return 0
        ok, _ = clear_monitor(args.monitor)
        return 0 if ok else 1

    if cmd == "toggle-mute":
        state = load_state()
        state["silent"] = not state.get("silent", False)
        save_state(state)
        if state.get("enabled"):
            ok, msg = start_or_restart_daemon(state, sync_theme=False)
            notify("Wallpaper Engine", "Audio muted" if state["silent"] else "Audio enabled")
            return 0 if ok else 1
        return 0

    if cmd == "suspend-performance":
        state = load_state()
        if state.get("enabled") or session_engine_pids():
            stop_daemon(update_enabled=False)
            state["suspended_for_performance"] = True
            save_state(state)
        return 0

    if cmd == "resume-performance":
        state = load_state()
        if state.get("suspended_for_performance") and state.get("enabled"):
            state["suspended_for_performance"] = False
            save_state(state)
            ok, _ = start_or_restart_daemon(state, sync_theme=False)
            return 0 if ok else 1
        return 0

    if cmd == "restore":
        state = load_state()
        if args.login:
            if not state.get("autostart", True) or not state.get("enabled", False):
                return 0
            # Wait briefly for Wayland compositor outputs to come up at login
            for _ in range(30):
                mons = get_monitors()
                if any(m.name != "default" for m in mons):
                    break
                time.sleep(0.2)
            # Stay paused if a performance/game mode suspended us (resume-performance restarts it)
            if state.get("suspended_for_performance"):
                return 0
            ok, msg = start_or_restart_daemon(state, sync_theme=False)
            return 0 if ok else 1

        if not state.get("enabled", False) and not (
            state.get("assignments") or state.get("clone_wallpaper") or state.get("span_wallpaper")
        ):
            sys.stderr.write("No saved Wallpaper Engine session to restore.\n")
            return 1
        ok, msg = start_or_restart_daemon(state, sync_theme=False)
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
