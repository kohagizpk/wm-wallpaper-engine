#!/usr/bin/env python3
"""WM Wallpaper Engine: launcher & daemon controller for Wayland window managers.

Drives `linux-wallpaperengine` on any wlroots compositor (MangoWM, Hyprland, Sway,
niri, ...). Works without Steam using your own videos; Steam Workshop is an
optional feature. MangoWM/Victoria and Wallust integrations are auto-detected.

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
    wm-wallpaper-engine workshop [ID|URL] [--user U] [-m MON]  Download from Steam Workshop
"""
from __future__ import annotations

import argparse
import dataclasses
from dataclasses import dataclass, field
import fcntl
import hashlib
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
# Read once if STATE_FILE is missing: users coming from the Victoria dotfiles keep their setup.
LEGACY_STATE_FILE = _xdg("XDG_STATE_HOME", ".local/state") / "victoria/wallpaperengine.json"
CACHE_BASE = _xdg("XDG_CACHE_HOME", ".cache")
CACHE_DIR = CACHE_BASE / APP_NAME
THUMBS_DIR = CACHE_DIR / "thumbs"
STILLS_DIR = CACHE_DIR / "stills"
MEMOPT_SO = CACHE_DIR / "libwe_memopt.so"
MEMOPT_SRC_VERSION = "v4"
# Data (not cache) so a cache wipe never deletes the user's wallpapers.
DATA_DIR = _xdg("XDG_DATA_HOME", ".local/share") / APP_NAME
LIBRARY_DIR = DATA_DIR / "library"        # videos imported by the user
STEAMCMD_DIR = DATA_DIR / "steamcmd"      # optional Workshop downloads
ASSETS_STUB_DIR = DATA_DIR / "assets-stub"
# Optional MangoWM / Victoria dotfiles integration: every use checks the file exists.
MANGO_DIR = HOME / ".config/mango"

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
    "layer": "bottom",      # "bottom" (sits above awww, below windows) | "background"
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


def notify(title: str, body: str = "", urgency: str = "normal") -> None:
    if not shutil.which("notify-send"):
        return
    subprocess.run(
        ["notify-send", "-a", "WM Wallpaper Engine", "-u", urgency, "-t", "3000", title, body],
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


def session_engine_pids() -> list[int]:
    """Find linux-wallpaperengine processes running in this user's Wayland session."""
    uid = str(os.getuid())
    res = subprocess.run(
        ["pgrep", "-u", uid, "-f", r"(^|/)linux-wallpaperengine( |$)"],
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
                Path(part).name == "linux-wallpaperengine" for part in exe_parts[:3]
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
    src = STATE_FILE if STATE_FILE.is_file() else LEGACY_STATE_FILE
    if src.is_file():
        try:
            loaded = json.loads(src.read_text(encoding="utf-8"))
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
                    phys_w = round(logical_w * scale) if scale > 1.01 else logical_w
                    phys_h = round(logical_h * scale) if scale > 1.01 else logical_h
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
    if text == "ui_browse_properties_scheme_color":
        return "Scheme Color"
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
        order = int(spec.get("order", spec.get("index", idx)))
        label = _clean_label(str(spec.get("text") or ""), key)
        val = spec.get("value")
        min_v = float(spec.get("min", 0.0))
        max_v = float(spec.get("max", 100.0))
        fraction = bool(spec.get("fraction", False))
        precision = int(spec.get("precision", 2 if fraction else 0))
        default_step = 0.1 if fraction else (1.0 if (max_v - min_v) >= 5 else 0.05)
        step = float(spec.get("step", default_step) or default_step)
        options: list[tuple[str, str]] = []
        if ptype == "combo" and isinstance(spec.get("options"), list):
            for opt in spec["options"]:
                if isinstance(opt, dict) and "value" in opt:
                    options.append((str(opt.get("label", opt["value"])), str(opt["value"])))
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
        if cand.suffix.lower() in {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v"}:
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
            item = _parse_wallpaper_dir(real, source)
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
                item = _parse_wallpaper_dir(real, "custom")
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
        if _grab_frame(tmp / video_name, tmp / "preview.jpg"):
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
    shutil.rmtree(item.folder, ignore_errors=True)
    thumb_cache_path(item).unlink(missing_ok=True)
    return True, f"Removed “{item.title}”."


# ---------------------------------------------------------------------------
# Steam Workshop Downloads (steamcmd, or Steam client subscription fallback)
# ---------------------------------------------------------------------------

WORKSHOP_BROWSE_URI = f"steam://url/SteamWorkshopPage/{WORKSHOP_APP_ID}"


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
        strcmp(program_invocation_short_name, "linux-wallpaperengine") != 0) {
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
    except (OSError, subprocess.SubprocessError):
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

    # Apply saved per-wallpaper properties
    saved_props_all = state.get("properties") or {}
    applied_prop_keys: set[str] = set()
    for item in active_items:
        item_saved = saved_props_all.get(item.key)
        if not isinstance(item_saved, dict):
            continue
        prop_types = {p.key: p.prop_type for p in item.properties}
        for pkey, pval in item_saved.items():
            if pkey in applied_prop_keys or pkey not in prop_types:
                continue
            ptype = prop_types[pkey]
            if ptype == "group":
                continue
            applied_prop_keys.add(pkey)
            cmd += ["--set-property", f"{pkey}={format_property_value(ptype, pval)}"]

    if screenshot_target is not None:
        STILLS_DIR.mkdir(parents=True, exist_ok=True)
        screenshot_target.unlink(missing_ok=True)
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


def _restore_static_wallust_bg() -> None:
    """Re-apply Wallust palette from the active static `awww` wallpaper when WE stops."""
    theme_script = MANGO_DIR / "scripts/theme.py"
    reload_script = MANGO_DIR / "scripts/wallust-reload.sh"
    if not theme_script.is_file() or not reload_script.is_file():
        return
    try:
        res = subprocess.run(
            [sys.executable, str(theme_script), "active-wallpaper"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        active_img = res.stdout.strip()
        if res.returncode == 0 and active_img and Path(active_img).is_file():
            subprocess.Popen(
                ["bash", str(reload_script), active_img],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
    except (OSError, subprocess.SubprocessError):
        pass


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
        and shutil.which("mmsg")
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
        [sys.executable, str(Path(__file__).resolve()), "_occlusion-watcher"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def engine_spawn_env(state: dict[str, Any], has_web: bool) -> dict[str, str]:
    env = dict(os.environ)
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


def stop_daemon(update_enabled: bool = True, restore_theme: bool = True, keep_watcher: bool = False) -> bool:
    rt = runtime_dir()
    rt.mkdir(mode=0o700, parents=True, exist_ok=True)
    want_restore = False
    with (rt / "wallpaperengine.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stopped = _stop_running_unlocked(rt)
        if not keep_watcher:
            _stop_watcher_unlocked(rt)
        if update_enabled:
            state = load_state()
            was_enabled = bool(state.get("enabled"))
            want_restore = bool(restore_theme and (stopped or was_enabled) and state.get("wallust_sync", True))
            state["enabled"] = False
            state["suspended_for_performance"] = False
            save_state(state)
    if want_restore:
        _restore_static_wallust_bg()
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

        with log_path.open("w", encoding="utf-8") as log_handle:
            os.chmod(log_path, 0o600)
            log_handle.write(f"# Command: {shlex.join(cmd)}\n")
            log_handle.flush()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=log_handle,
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
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "_sync-wallust",
                str(shot_path),
                str(fallback) if fallback else "",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )

    return True, f"Running {primary_item.title if primary_item else 'Wallpaper Engine'} (PID {proc.pid})"


def daemon_status() -> dict[str, Any]:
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
    monitors = get_monitors()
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
    if not shutil.which("mmsg"):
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
                    time.sleep(0.5)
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
    victoria = MANGO_DIR / "scripts/wallust-reload.sh"
    if victoria.is_file():
        return ["bash", str(victoria)]
    if shutil.which("wallust"):
        return ["wallust", "run"]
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


def clear_monitor(target: str = "all", restore_theme: bool = True) -> tuple[bool, str]:
    """Clear Wallpaper Engine on one monitor or all monitors (revealing static awww)."""
    st = load_state()
    monitors = get_monitors()
    t = (target or "all").strip()
    if t in ("all", ""):
        stopped = stop_daemon(update_enabled=True, restore_theme=restore_theme)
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
        stop_daemon(update_enabled=True, restore_theme=restore_theme)
        return True, f"Cleared {mon_name}; no monitors left, engine stopped."
    return start_or_restart_daemon(st, sync_theme=False)


def preview_in_window(item: WallpaperItem, state: dict[str, Any] | None = None) -> None:
    st = state if state is not None else load_state()
    binary = shutil.which("linux-wallpaperengine") or "/usr/bin/linux-wallpaperengine"
    cmd = [binary, "--window", "0x0x1280x720", "--fps", str(int(st.get("fps", 60)))]
    assets = find_assets_dir()
    if assets:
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
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


# ---------------------------------------------------------------------------
# Fast Rofi / Fuzzel Quick Menu
# ---------------------------------------------------------------------------

def themed_config(gen_name: str, fallback_rel: str) -> Path | None:
    """Victoria's menu theme when present; None lets rofi/fuzzel use the user's own config."""
    for cand in (MANGO_DIR / "local/current" / gen_name, MANGO_DIR / fallback_rel):
        if cand.is_file():
            return cand
    return None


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

    if shutil.which("rofi") and (os.environ.get("WMWE_MENU") or os.environ.get("VICTORIA_MENU")) != "fuzzel":
        theme_path = themed_config("rofi-control-center.rasi", "config/rofi/control-center.rasi")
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
                *(["-theme", str(theme_path)] if theme_path else []),
                "-theme-str",
                override,
            ],
            input="\n".join(payload_lines),
            text=True,
            capture_output=True,
            check=False,
        )
    elif shutil.which("fuzzel"):
        fuzzel_cfg = themed_config("fuzzel.ini", "config/fuzzel.ini")
        payload = "\n".join(" ".join(lbl.splitlines()) for lbl, _, _ in entries)
        res = subprocess.run(
            [
                "fuzzel",
                "--dmenu",
                "--index",
                "--prompt",
                f"Wallpaper Engine ({foc}) ❯ ",
                *(["--config", str(fuzzel_cfg)] if fuzzel_cfg else []),
            ],
            input=payload,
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

def read_victoria_palette() -> dict[str, str]:
    colors = {
        "background": "#15131a",
        "foreground": "#ece7f0",
        "color0": "#1f1c26",
        "color5": "#b9413e",
        "color8": "#5e5869",
    }
    css_candidates = [
        MANGO_DIR / "local/current/waybar-colors.css",
        MANGO_DIR / "waybar/colors.css",
    ]
    for path in css_candidates:
        if path.is_file():
            try:
                found = dict(re.findall(r"@define-color\s+(\w+)\s+(#[0-9A-Fa-f]{6});", path.read_text()))
                colors.update(found)
                break
            except OSError:
                pass
    json_palette = CACHE_BASE / "wallust/victoria-palette.json"
    if json_palette.is_file():
        try:
            raw = json.loads(json_palette.read_text())
            for k, v in raw.items():
                if isinstance(v, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", v):
                    colors.setdefault(k, v)
        except (OSError, ValueError):
            pass
    # Ensure accent isn't near-grayscale pure black/dark if monochrome wallpaper was active
    accent = colors.get("color5", "#b9413e")
    settings_file = MANGO_DIR / "local/settings.json"
    if settings_file.is_file():
        try:
            s = json.loads(settings_file.read_text())
            if s.get("color_mode") == "fixed" and re.fullmatch(r"#[0-9A-Fa-f]{6}", s.get("accent", "")):
                colors["color5"] = s["accent"]
        except (OSError, ValueError):
            pass
    _ = accent
    return colors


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
    atomic_write_text(
        gui_pid_file,
        json.dumps({"pid": os.getpid(), "start": process_starttime(os.getpid())}) + "\n",
        mode=0o600,
    )

    class LauncherWindow(Gtk.ApplicationWindow):
        def __init__(self, app: Gtk.Application) -> None:
            super().__init__(
                application=app,
                title="WM Wallpaper Engine",
                default_width=1220,
                default_height=780,
            )
            self.state_data = load_state()
            self.monitors = get_monitors()
            self.catalog: list[WallpaperItem] = []
            self.selected_item: WallpaperItem | None = None
            self.active_filter = "all"
            self.search_text = ""
            self.card_widgets: dict[str, Gtk.FlowBoxChild] = {}
            self.card_pictures: dict[str, Gtk.Picture] = {}
            self.card_badges: dict[str, Gtk.Label] = {}
            self.card_fav_labels: dict[str, Gtk.Label] = {}
            self.anim_timer_id: int = 0
            self.anim_iter: Any = None
            self.updating_controls = False

            # Target choices: focused / individual monitors / All (Clone) / Span
            self.target_options: list[tuple[str, str]] = []
            foc = focused_monitor_name(self.monitors)
            for m in self.monitors:
                tag = " · Focused" if m.name == foc else ""
                self.target_options.append((m.name, f"{m.name} ({m.width}×{m.height}{tag})"))
            if len(self.monitors) > 1:
                self.target_options.append(("all", "All Monitors (Clone)"))
                span_names = " + ".join(m.name for m in self.monitors)
                self.target_options.append(("span", f"Span Monitors ({span_names})"))

            default_target_idx = 0
            if self.state_data.get("mode") == "span" and len(self.monitors) > 1:
                default_target_idx = len(self.target_options) - 1
            elif self.state_data.get("mode") == "clone" and len(self.monitors) > 1:
                default_target_idx = len(self.target_options) - 2
            else:
                for i, (code, _) in enumerate(self.target_options):
                    if code == foc:
                        default_target_idx = i
                        break

            self._apply_css()
            self._build_ui(default_target_idx)
            self._bind_keys()
            self.connect("close-request", self._on_close)

            self.reload_catalog()
            self.refresh_status_banner()
            GLib.timeout_add_seconds(3, self._periodic_status_tick)

        def _apply_css(self) -> None:
            colors = read_victoria_palette()
            bg = colors.get("background", "#15131a")
            fg = colors.get("foreground", "#ece7f0")
            accent = colors.get("color5", "#b9413e")
            css = f"""
            window, window.background {{
                background-color: {bg};
                background-image: none;
                color: {fg};
            }}
            headerbar {{
                background: alpha({fg}, 0.03);
                border-bottom: 1px solid alpha({fg}, 0.09);
                padding: 4px 8px;
            }}
            label {{ color: {fg}; }}
            .dim-label {{ color: alpha({fg}, 0.62); font-size: 12px; }}
            .mono-badge {{
                font-family: monospace;
                font-size: 11px;
                font-weight: 700;
                padding: 2px 8px;
                border-radius: 999px;
                background: alpha({fg}, 0.09);
                color: {fg};
            }}
            .accent-badge {{
                font-size: 11px;
                font-weight: 700;
                padding: 2px 8px;
                border-radius: 999px;
                background: alpha({accent}, 0.28);
                border: 1px solid alpha({accent}, 0.65);
                color: {fg};
            }}
            .status-running {{
                font-size: 12px;
                font-weight: 700;
                padding: 4px 10px;
                border-radius: 999px;
                background: alpha({accent}, 0.24);
                border: 1px solid alpha({accent}, 0.55);
            }}
            .status-stopped {{
                font-size: 12px;
                padding: 4px 10px;
                border-radius: 999px;
                background: alpha({fg}, 0.06);
                border: 1px solid alpha({fg}, 0.12);
                color: alpha({fg}, 0.65);
            }}
            button {{
                border-radius: 10px;
                padding: 6px 12px;
                background: alpha({fg}, 0.055);
                border: 1px solid alpha({fg}, 0.10);
                background-image: none;
                box-shadow: none;
            }}
            button:hover {{
                background: alpha({fg}, 0.10);
            }}
            button.suggested-action {{
                background: mix({accent}, {bg}, 0.15);
                border: 1px solid alpha({fg}, 0.18);
                color: {fg};
                font-weight: 700;
            }}
            button.suggested-action:hover {{
                background: {accent};
            }}
            button.destructive-action {{
                background: alpha(#e05a5a, 0.20);
                border: 1px solid alpha(#e05a5a, 0.45);
                color: {fg};
            }}
            button.chip {{
                border-radius: 999px;
                padding: 4px 12px;
                font-size: 12px;
            }}
            button.chip:checked {{
                background: alpha({accent}, 0.30);
                border-color: {accent};
                font-weight: 700;
            }}
            entry, searchentry, spinbutton, dropdown > button {{
                border-radius: 10px;
                background: alpha({fg}, 0.05);
                border: 1px solid alpha({fg}, 0.12);
                color: {fg};
            }}
            .monitor-strip {{
                background: alpha({fg}, 0.035);
                border-bottom: 1px solid alpha({fg}, 0.08);
                padding: 8px 16px;
            }}
            .monitor-pill {{
                background: alpha({fg}, 0.05);
                border: 1px solid alpha({fg}, 0.10);
                border-radius: 10px;
                padding: 4px 10px;
            }}
            .sidebar {{
                background: alpha({fg}, 0.028);
                border-left: 1px solid alpha({fg}, 0.09);
            }}
            .card-panel {{
                background: alpha({fg}, 0.045);
                border: 1px solid alpha({fg}, 0.09);
                border-radius: 14px;
                padding: 12px;
            }}
            flowboxchild {{
                border-radius: 14px;
                padding: 4px;
                outline: none;
            }}
            flowboxchild:selected .wp-card {{
                border: 2px solid {accent};
                background: alpha({accent}, 0.16);
            }}
            .wp-card {{
                background: alpha({fg}, 0.045);
                border: 1px solid alpha({fg}, 0.09);
                border-radius: 13px;
                padding: 8px;
            }}
            .wp-card:hover {{
                background: alpha({fg}, 0.08);
                border-color: alpha({fg}, 0.22);
            }}
            .thumb-frame {{
                border-radius: 9px;
                background: alpha({fg}, 0.06);
            }}
            .wp-title {{
                font-weight: 700;
                font-size: 13px;
            }}
            .section-heading {{
                font-weight: 700;
                font-size: 14px;
            }}
            scale highlight {{
                background: {accent};
            }}
            switch:checked {{
                background: {accent};
            }}
            stackswitcher button:checked {{
                background: alpha({accent}, 0.28);
                border-color: {accent};
                font-weight: 700;
            }}
            """
            provider = Gtk.CssProvider()
            provider.load_from_data(css.encode("utf-8"))
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(),
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_USER + 1,
            )

        def _build_ui(self, default_target_idx: int) -> None:
            header = Gtk.HeaderBar()
            self.set_titlebar(header)

            # Header Left: Status pill + Target Monitor selector + Random
            left_box = Gtk.Box(spacing=8)
            self.status_pill = Gtk.Label(label="○ Stopped")
            self.status_pill.add_css_class("status-stopped")
            left_box.append(self.status_pill)

            target_lbl = Gtk.Label(label="Target:")
            target_lbl.add_css_class("dim-label")
            left_box.append(target_lbl)

            self.target_dropdown = Gtk.DropDown.new_from_strings([lbl for _, lbl in self.target_options])
            self.target_dropdown.set_selected(default_target_idx)
            self.target_dropdown.set_tooltip_text("Choose which monitor(s) Apply will target")
            self.target_dropdown.connect("notify::selected", self._on_target_changed)
            left_box.append(self.target_dropdown)

            random_btn = Gtk.Button(label="🎲 Random")
            random_btn.set_tooltip_text("Apply random wallpaper to selected target (Ctrl+R)")
            random_btn.connect("clicked", self._on_random_clicked)
            left_box.append(random_btn)
            header.pack_start(left_box)

            # Header Center: Search
            self.search_entry = Gtk.SearchEntry()
            self.search_entry.set_placeholder_text("Search title, tag, or Workshop ID… (Ctrl+F)")
            self.search_entry.set_width_chars(32)
            self.search_entry.connect("search-changed", self._on_search_changed)
            header.set_title_widget(self.search_entry)

            # Header Right: Mute + Stop + Refresh
            right_box = Gtk.Box(spacing=8)
            self.mute_btn = Gtk.ToggleButton(label="🔇 Muted" if self.state_data.get("silent") else "🔊 Audio")
            self.mute_btn.set_active(bool(self.state_data.get("silent")))
            self.mute_btn.set_tooltip_text("Mute / unmute wallpaper sound output (Ctrl+M)")
            self.mute_btn.connect("toggled", self._on_quick_mute_toggled)
            right_box.append(self.mute_btn)

            add_btn = Gtk.Button(label="＋ Video")
            add_btn.add_css_class("suggested-action")
            add_btn.set_tooltip_text("Add your own videos as wallpapers (copied into the library)")
            add_btn.connect("clicked", self._on_add_videos_clicked)
            right_box.append(add_btn)

            refresh_btn = Gtk.Button(label="↻")
            refresh_btn.set_tooltip_text("Rescan the library (and Steam, when enabled)")
            refresh_btn.connect("clicked", lambda *_: self.reload_catalog())
            right_box.append(refresh_btn)

            self.stop_btn = Gtk.Button(label="⏹ Stop")
            self.stop_btn.add_css_class("destructive-action")
            self.stop_btn.set_tooltip_text("Stop Wallpaper Engine on all monitors (Ctrl+S)")
            self.stop_btn.connect("clicked", self._on_stop_all_clicked)
            right_box.append(self.stop_btn)
            header.pack_end(right_box)

            # Root layout
            root_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            self.set_child(root_vbox)

            # Top Monitor Summary + Filter Chips Strip
            strip = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            strip.add_css_class("monitor-strip")
            root_vbox.append(strip)

            self.monitors_row = Gtk.Box(spacing=10)
            strip.append(self.monitors_row)

            filter_row = Gtk.Box(spacing=6)
            strip.append(filter_row)

            self.filter_buttons: dict[str, Gtk.ToggleButton] = {}
            filters = [
                ("all", "All"),
                ("favorites", "★ Favorites"),
                ("local", "My Videos"),
                ("workshop", "Workshop"),
                ("presets", "Presets"),
                ("scene", "Scenes"),
                ("video", "Videos"),
                ("audio", "♪ Audio-Reactive"),
            ]
            for key, title in filters:
                btn = Gtk.ToggleButton(label=title)
                btn.add_css_class("chip")
                btn.set_active(key == "all")
                btn.connect("toggled", self._on_filter_toggled, key)
                filter_row.append(btn)
                self.filter_buttons[key] = btn

            spacer = Gtk.Box(hexpand=True)
            filter_row.append(spacer)
            self.count_label = Gtk.Label(label="")
            self.count_label.add_css_class("dim-label")
            filter_row.append(self.count_label)

            # Main Content Split: Gallery (left) + Inspector Sidebar (right)
            split = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0, vexpand=True)
            root_vbox.append(split)

            # Gallery Scroll
            gallery_scroll = Gtk.ScrolledWindow(
                hscrollbar_policy=Gtk.PolicyType.NEVER,
                vexpand=True,
                hexpand=True,
            )
            split.append(gallery_scroll)

            self.flowbox = Gtk.FlowBox()
            self.flowbox.set_valign(Gtk.Align.START)
            self.flowbox.set_max_children_per_line(6)
            self.flowbox.set_min_children_per_line(2)
            self.flowbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
            self.flowbox.set_homogeneous(True)
            self.flowbox.set_column_spacing(10)
            self.flowbox.set_row_spacing(10)
            for side in ("top", "bottom", "start", "end"):
                getattr(self.flowbox, f"set_margin_{side}")(14)
            self.flowbox.set_filter_func(self._filter_card)
            self.flowbox.connect("selected-children-changed", self._on_selection_changed)
            self.flowbox.connect("child-activated", self._on_card_activated)
            gallery_scroll.set_child(self.flowbox)

            # Right Sidebar (Inspector + Engine Settings)
            sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            sidebar.set_size_request(380, -1)
            sidebar.add_css_class("sidebar")
            for side in ("top", "bottom", "start", "end"):
                getattr(sidebar, f"set_margin_{side}")(14)
            split.append(sidebar)

            # Preview Card inside Sidebar
            preview_frame = Gtk.Frame()
            preview_frame.add_css_class("thumb-frame")
            preview_frame.set_size_request(348, 196)
            self.inspector_picture = Gtk.Picture()
            self.inspector_picture.set_content_fit(Gtk.ContentFit.COVER)
            self.inspector_picture.set_can_shrink(True)
            self.inspector_picture.set_size_request(348, 196)
            preview_frame.set_child(self.inspector_picture)
            sidebar.append(preview_frame)

            title_row = Gtk.Box(spacing=8)
            self.inspector_title = Gtk.Label(
                label="Select a wallpaper",
                xalign=0,
                hexpand=True,
                wrap=True,
                max_width_chars=32,
            )
            self.inspector_title.add_css_class("section-heading")
            title_row.append(self.inspector_title)

            self.fav_btn = Gtk.ToggleButton(label="☆")
            self.fav_btn.set_tooltip_text("Toggle favorite")
            self.fav_btn.connect("toggled", self._on_fav_toggled)
            title_row.append(self.fav_btn)
            sidebar.append(title_row)

            self.inspector_meta = Gtk.Label(label="", xalign=0, wrap=True)
            self.inspector_meta.add_css_class("dim-label")
            sidebar.append(self.inspector_meta)

            # Primary Action Buttons
            actions_row = Gtk.Box(spacing=8)
            self.apply_btn = Gtk.Button(label="Apply Wallpaper")
            self.apply_btn.add_css_class("suggested-action")
            self.apply_btn.set_hexpand(True)
            self.apply_btn.connect("clicked", self._on_apply_clicked)
            actions_row.append(self.apply_btn)

            self.preview_btn = Gtk.Button(label="Window")
            self.preview_btn.set_tooltip_text("Preview this wallpaper in a floating window")
            self.preview_btn.connect("clicked", self._on_window_preview_clicked)
            actions_row.append(self.preview_btn)

            self.folder_btn = Gtk.Button(label="📂")
            self.folder_btn.set_tooltip_text("Open wallpaper folder in file manager")
            self.folder_btn.connect("clicked", self._on_open_folder_clicked)
            actions_row.append(self.folder_btn)

            self.remove_btn = Gtk.Button(label="🗑")
            self.remove_btn.set_tooltip_text("Delete this imported video from the library")
            self.remove_btn.connect("clicked", self._on_remove_clicked)
            self.remove_btn.set_visible(False)
            actions_row.append(self.remove_btn)
            sidebar.append(actions_row)

            # StackSwitcher: Wallpaper Properties | Engine Settings | Workshop
            self.side_stack = Gtk.Stack(
                transition_type=Gtk.StackTransitionType.CROSSFADE,
                vexpand=True,
            )
            switcher = Gtk.StackSwitcher(stack=self.side_stack, halign=Gtk.Align.FILL)
            sidebar.append(switcher)
            sidebar.append(self.side_stack)

            # Tab 1: Per-Wallpaper Properties
            props_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
            self.props_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            self.props_box.set_margin_top(6)
            self.props_box.set_margin_bottom(8)
            props_scroll.set_child(self.props_box)
            self.side_stack.add_titled(props_scroll, "properties", "Properties")

            # Tab 2: Global Engine & Desktop Integration Controls
            engine_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
            engine_scroll.set_child(self._build_engine_tab())
            self.side_stack.add_titled(engine_scroll, "engine", "Engine & Theme")

            # Tab 3: Steam Workshop downloads
            ws_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
            ws_scroll.set_child(self._build_workshop_tab())
            self.side_stack.add_titled(ws_scroll, "workshop", "Workshop")

            # Bottom Footer Status Line
            self.footer_label = Gtk.Label(
                label="Tip: Double-click or press Enter to apply · Esc to close",
                xalign=0,
                ellipsize=Pango.EllipsizeMode.END,
            )
            self.footer_label.add_css_class("dim-label")
            sidebar.append(self.footer_label)
            self._update_apply_button_label()

        def _build_workshop_tab(self) -> Gtk.Widget:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            box.set_margin_top(6)
            box.set_margin_bottom(8)
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            card.add_css_class("card-panel")
            head_row = Gtk.Box(spacing=10)
            heading = Gtk.Label(label="Steam Workshop", xalign=0, hexpand=True)
            heading.add_css_class("section-heading")
            head_row.append(heading)
            steam_sw = Gtk.Switch(active=steam_enabled(), valign=Gtk.Align.CENTER)
            steam_sw.set_tooltip_text("Optional: scan Steam libraries and enable Workshop downloads")
            steam_sw.connect("state-set", self._on_steam_toggled)
            head_row.append(steam_sw)
            card.append(head_row)

            has_steamcmd = shutil.which("steamcmd") is not None
            hint = Gtk.Label(
                xalign=0,
                wrap=True,
                label=(
                    "Paste a Workshop link or ID and press Enter to download it with steamcmd."
                    if has_steamcmd
                    else "steamcmd is not installed: Download opens the item in Steam. Click Subscribe "
                    "there and it shows up here on its own."
                ),
            )
            hint.add_css_class("dim-label")
            card.append(hint)

            self.ws_entry = Gtk.Entry(placeholder_text="Workshop URL or ID (…/filedetails/?id=…)")
            self.ws_entry.connect("activate", self._on_workshop_download)
            card.append(self.ws_entry)

            self.ws_user_entry = Gtk.Entry(placeholder_text="Steam username (owns Wallpaper Engine)")
            self.ws_user_entry.set_text(str(self.state_data.get("steam_user") or ""))
            self.ws_user_entry.set_visible(has_steamcmd)
            card.append(self.ws_user_entry)

            btn_row = Gtk.Box(spacing=8, homogeneous=True)
            self.ws_dl_btn = Gtk.Button(label="⬇ Download")
            self.ws_dl_btn.add_css_class("suggested-action")
            self.ws_dl_btn.connect("clicked", self._on_workshop_download)
            btn_row.append(self.ws_dl_btn)
            browse_btn = Gtk.Button(label="🌐 Browse Workshop")
            browse_btn.set_tooltip_text("Open the Wallpaper Engine Workshop in Steam")
            browse_btn.connect("clicked", lambda *_: open_in_steam(WORKSHOP_BROWSE_URI))
            btn_row.append(browse_btn)
            card.append(btn_row)

            self.ws_status = Gtk.Label(xalign=0, wrap=True)
            self.ws_status.add_css_class("dim-label")
            card.append(self.ws_status)
            box.append(card)

            self.ws_controls = [self.ws_entry, self.ws_user_entry, btn_row, hint]
            self._sync_steam_controls()
            return box

        def _sync_steam_controls(self) -> None:
            on = steam_enabled()
            for w in self.ws_controls:
                w.set_sensitive(on)
            if not on:
                self.ws_status.set_text("Steam integration is off: only your own videos are listed.")
            elif not (steam_roots() or shutil.which("steamcmd") or shutil.which("steam")):
                self.ws_status.set_text("Steam was not found on this PC. Your own videos work without it.")
            else:
                self.ws_status.set_text("")

        def _on_steam_toggled(self, _sw: Gtk.Switch, active: bool) -> bool:
            st = load_state()
            st["steam_integration"] = bool(active)
            save_state(st)
            self.state_data["steam_integration"] = bool(active)
            self._sync_steam_controls()
            self.reload_catalog()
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
            self.footer_label.set_text(f"Importing {len(paths)} video(s)…")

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
                self.reload_catalog()
                if items and items[-1].key in self.card_widgets:
                    self.flowbox.select_child(self.card_widgets[items[-1].key])
                msg = f"Added {len(items)} video(s)."
                if errors:
                    msg += " Failed: " + "; ".join(errors)
                self.footer_label.set_text(msg)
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
                self.footer_label.set_text(msg)
                if ok:
                    self.reload_catalog()
                    self.refresh_status_banner()

            alert.choose(self, None, on_choice)

        def _on_workshop_download(self, *_args: Any) -> None:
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
            self.ws_dl_btn.set_sensitive(False)
            self.ws_status.set_text(f"Downloading {wid}… (videos can take a while)")

            def done(ok: bool, msg: str) -> bool:
                self.ws_dl_btn.set_sensitive(True)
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
            deadline = time.monotonic() + 900

            def poll() -> bool:
                if workshop_item_dir(wid):
                    self._show_workshop_item(wid, f"Steam finished downloading {wid}.")
                    return False
                if time.monotonic() > deadline:
                    self.ws_status.set_text(f"Still waiting on Steam for {wid}; press Refresh once it finishes.")
                    return False
                return True

            GLib.timeout_add_seconds(3, poll)

        def _show_workshop_item(self, wid: str, msg: str) -> None:
            self.reload_catalog()
            self.ws_status.set_text(msg)
            self.footer_label.set_text(msg)
            child = self.card_widgets.get(wid)
            if child is not None:
                self.flowbox.select_child(child)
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
                row = Gtk.Box(spacing=10)
                text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
                l1 = Gtk.Label(label=label_text, xalign=0)
                text_col.append(l1)
                if subtitle:
                    l2 = Gtk.Label(label=subtitle, xalign=0, wrap=True)
                    l2.add_css_class("dim-label")
                    text_col.append(l2)
                row.append(text_col)
                control.set_valign(Gtk.Align.CENTER)
                row.append(control)
                parent.append(row)

            # Card 0: RAM & Resource Optimization
            ram_card = make_card("RAM Optimization")

            mem_sw = Gtk.Switch(active=bool(self.state_data.get("memory_saver", True)))
            mem_sw.connect("state-set", lambda _w, s: self._switch_setting("memory_saver", s))
            add_row(
                ram_card,
                "Active RAM Optimizer",
                mem_sw,
                "Evicts cold libcef/LLVM pages, caps glibc arenas & strips idle audio (~45% less RAM)",
            )

            unload_modes = [
                ("off", "Off (Always Loaded)"),
                ("fullscreen", "Fullscreen / Maximized (0 MB)"),
                ("tiled", "Any Tiled Window (0 MB while working)"),
            ]
            ul_dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in unload_modes])
            cur_ul = self.state_data.get("auto_unload", "off")
            ul_dd.set_selected(next((i for i, (k, _) in enumerate(unload_modes) if k == cur_ul), 0))
            ul_dd.connect(
                "notify::selected",
                lambda w, _: self._on_auto_unload_changed(unload_modes[w.get_selected()][0]),
            )
            has_mmsg = shutil.which("mmsg") is not None
            ul_dd.set_sensitive(has_mmsg)
            add_row(
                ram_card,
                "Auto-Unload When Covered",
                ul_dd,
                "Unloads engine to 0 MB RAM when windows cover the wallpaper; instant resume"
                + ("" if has_mmsg else " (MangoWM only)"),
            )

            # Card 1: Performance & Display
            perf_card = make_card("Display & Performance")

            fps_spin = Gtk.SpinButton.new_with_range(15, 240, 5)
            fps_spin.set_value(int(self.state_data.get("fps", 30)))
            fps_spin.connect("value-changed", lambda w: self._save_engine_setting("fps", int(w.get_value())))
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
            ly_dd = Gtk.DropDown.new_from_strings(["bottom (coexists with awww)", "background"])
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
            vol_scale.connect("value-changed", lambda w: self._save_engine_setting("volume", int(w.get_value()), live=False))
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

            # Card 3: Desktop Integration (Wallust; Victoria/MangoWM when present)
            vic_card = make_card("Desktop Integration")

            wallust_sw = Gtk.Switch(active=bool(self.state_data.get("wallust_sync", True)))
            wallust_sw.connect("state-set", lambda _w, s: self._switch_setting("wallust_sync", s, restart=False))
            add_row(
                vic_card,
                "Sync Colors (Wallust)",
                wallust_sw,
                "Recolor the desktop from the live wallpaper"
                + ("" if theme_hook() else " (install wallust to enable)"),
            )

            auto_sw = Gtk.Switch(active=bool(self.state_data.get("autostart", True)))
            auto_sw.connect("state-set", lambda _w, s: self._switch_setting("autostart", s, restart=False))
            add_row(vic_card, "Restore on Login", auto_sw, "Auto-resume active wallpapers at session start")

            btn_row = Gtk.Box(spacing=8)
            restart_btn = Gtk.Button(label="↻ Restart Engine Now")
            restart_btn.set_hexpand(True)
            restart_btn.connect("clicked", self._on_restart_engine_clicked)
            btn_row.append(restart_btn)

            log_btn = Gtk.Button(label="Engine Log")
            log_btn.connect("clicked", self._on_show_log_clicked)
            btn_row.append(log_btn)
            vic_card.append(btn_row)

            return box

        def _bind_keys(self) -> None:
            ctrl = Gtk.EventControllerKey()

            def on_key(_c: Any, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
                mod = state & Gtk.accelerator_get_default_mod_mask()
                if keyval == Gdk.KEY_Escape:
                    if self.search_entry.has_focus() and self.search_entry.get_text():
                        self.search_entry.set_text("")
                        return True
                    self.close()
                    return True
                if mod == Gdk.ModifierType.CONTROL_MASK:
                    if keyval in (Gdk.KEY_f, Gdk.KEY_F):
                        self.search_entry.grab_focus()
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
                if keyval == Gdk.KEY_slash and not self.search_entry.has_focus():
                    self.search_entry.grab_focus()
                    return True
                return False

            ctrl.connect("key-pressed", on_key)
            self.add_controller(ctrl)

        # ---- Catalog & Thumbnails ----

        def reload_catalog(self) -> None:
            self.state_data = load_state()
            self.catalog = scan_wallpapers(self.state_data.get("extra_dirs"))
            while child := self.flowbox.get_first_child():
                self.flowbox.remove(child)
            self.card_widgets.clear()
            self.card_pictures.clear()
            self.card_badges.clear()
            self.card_fav_labels.clear()

            favs = set(self.state_data.get("favorites") or [])
            for item in self.catalog:
                fb_child = self._create_card(item, item.key in favs)
                self.flowbox.append(fb_child)
                self.card_widgets[item.key] = fb_child

            self._refresh_card_active_badges()
            self.flowbox.invalidate_filter()
            self._update_count_label()

            # Select currently active wallpaper if possible, else first
            initial_key = None
            foc = focused_monitor_name(self.monitors)
            if self.state_data.get("mode") == "span":
                initial_key = self.state_data.get("span_wallpaper")
            elif self.state_data.get("mode") == "clone":
                initial_key = self.state_data.get("clone_wallpaper")
            else:
                initial_key = (self.state_data.get("assignments") or {}).get(foc)
            if initial_key and initial_key in self.card_widgets:
                self.flowbox.select_child(self.card_widgets[initial_key])
            elif self.catalog:
                first_key = self.catalog[0].key
                self.flowbox.select_child(self.card_widgets[first_key])

            threading.Thread(target=self._load_thumbnails_bg, args=(list(self.catalog),), daemon=True).start()

        def _create_card(self, item: WallpaperItem, is_fav: bool) -> Gtk.FlowBoxChild:
            fb_child = Gtk.FlowBoxChild()
            fb_child.wp_item = item  # type: ignore[attr-defined]

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            card.add_css_class("wp-card")
            card.set_size_request(220, -1)

            overlay = Gtk.Overlay()
            overlay.add_css_class("thumb-frame")
            overlay.set_size_request(210, 120)

            pic = Gtk.Picture()
            pic.set_content_fit(Gtk.ContentFit.COVER)
            pic.set_can_shrink(True)
            pic.set_size_request(210, 120)
            overlay.set_child(pic)
            self.card_pictures[item.key] = pic

            # Top-left type + audio badge
            badge_text = item.wp_type.upper() + (" · ♪" if item.audio_reactive else "")
            type_badge = Gtk.Label(label=badge_text)
            type_badge.add_css_class("mono-badge")
            type_badge.set_halign(Gtk.Align.START)
            type_badge.set_valign(Gtk.Align.START)
            type_badge.set_margin_top(6)
            type_badge.set_margin_start(6)
            overlay.add_overlay(type_badge)

            # Top-right active monitor badge
            mon_badge = Gtk.Label(label="")
            mon_badge.add_css_class("accent-badge")
            mon_badge.set_halign(Gtk.Align.END)
            mon_badge.set_valign(Gtk.Align.START)
            mon_badge.set_margin_top(6)
            mon_badge.set_margin_end(6)
            mon_badge.set_visible(False)
            overlay.add_overlay(mon_badge)
            self.card_badges[item.key] = mon_badge

            card.append(overlay)

            bottom_row = Gtk.Box(spacing=6)
            title_lbl = Gtk.Label(
                label=item.title,
                xalign=0,
                hexpand=True,
                ellipsize=Pango.EllipsizeMode.END,
                max_width_chars=24,
            )
            title_lbl.add_css_class("wp-title")
            title_lbl.set_tooltip_text(item.title)
            bottom_row.append(title_lbl)

            fav_lbl = Gtk.Label(label="★" if is_fav else "")
            bottom_row.append(fav_lbl)
            self.card_fav_labels[item.key] = fav_lbl
            card.append(bottom_row)

            sub_parts = [item.source.capitalize()]
            if item.tags:
                sub_parts.append(item.tags[0])
            sub_lbl = Gtk.Label(
                label=" · ".join(sub_parts),
                xalign=0,
                ellipsize=Pango.EllipsizeMode.END,
            )
            sub_lbl.add_css_class("dim-label")
            card.append(sub_lbl)

            fb_child.set_child(card)
            return fb_child

        def _load_thumbnails_bg(self, items: list[WallpaperItem]) -> None:
            for item in items:
                thumb = ensure_thumbnail(item)
                if thumb and thumb.is_file():
                    GLib.idle_add(self._set_card_thumb, item.key, thumb)
            python_malloc_trim()

        def _set_card_thumb(self, key: str, path: Path) -> bool:
            pic = self.card_pictures.get(key)
            if pic is not None:
                try:
                    pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 320, 180, True)
                    pic.set_paintable(Gdk.Texture.new_for_pixbuf(pix))
                except GLib.Error:
                    pic.set_filename(str(path))
            return False

        # ---- Filtering & Status ----

        def _filter_card(self, child: Gtk.FlowBoxChild) -> bool:
            item: WallpaperItem = getattr(child, "wp_item", None)
            if item is None:
                return False
            f = self.active_filter
            if f == "favorites" and item.key not in set(self.state_data.get("favorites") or []):
                return False
            if f == "local" and item.source != "local":
                return False
            if f == "workshop" and item.source != "workshop":
                return False
            if f == "presets" and item.source != "presets":
                return False
            if f == "scene" and item.wp_type != "scene":
                return False
            if f == "video" and item.wp_type != "video":
                return False
            if f == "audio" and not item.audio_reactive:
                return False

            if self.search_text:
                haystack = " ".join(
                    [item.title, item.workshop_id, item.wp_type, item.source, *item.tags]
                ).lower()
                if self.search_text not in haystack:
                    return False
            return True

        def _update_count_label(self) -> None:
            visible = sum(1 for c in self.card_widgets.values() if self._filter_card(c))
            self.count_label.set_text(f"{visible} / {len(self.catalog)} wallpapers")

        def refresh_status_banner(self) -> None:
            self.state_data = load_state()
            st = daemon_status()
            running = st["running"]
            active_map: dict[str, str] = st["active_wallpapers"]

            self.status_pill.remove_css_class("status-running")
            self.status_pill.remove_css_class("status-stopped")
            if running:
                ram_txt = f" · {st['pss_mb']:.0f} MB" if st.get("pss_mb") else ""
                self.status_pill.set_text(f"● Active · {self.state_data.get('fps', 30)} FPS{ram_txt}")
                self.status_pill.add_css_class("status-running")
            elif st.get("occluded") and st.get("enabled"):
                self.status_pill.set_text("◐ Auto-Paused (Covered · 0 MB)")
                self.status_pill.add_css_class("status-running")
            else:
                self.status_pill.set_text("○ Stopped (0 MB)")
                self.status_pill.add_css_class("status-stopped")

            self.updating_controls = True
            self.mute_btn.set_active(bool(self.state_data.get("silent")))
            self.mute_btn.set_label("🔇 Muted" if self.state_data.get("silent") else "🔊 Audio")
            if hasattr(self, "silent_switch"):
                self.silent_switch.set_active(not bool(self.state_data.get("silent")))
            self.updating_controls = False

            # Rebuild per-monitor live pills
            while child := self.monitors_row.get_first_child():
                self.monitors_row.remove(child)

            for m in self.monitors:
                pill = Gtk.Box(spacing=8)
                pill.add_css_class("monitor-pill")
                active_title = active_map.get(m.name) if running else None
                txt = f"{m.name}: {active_title}" if active_title else f"{m.name}: Static (awww)"
                lbl = Gtk.Label(
                    label=txt,
                    ellipsize=Pango.EllipsizeMode.END,
                    max_width_chars=34,
                )
                pill.append(lbl)
                if active_title:
                    clr = Gtk.Button(label="×")
                    clr.set_tooltip_text(f"Clear Wallpaper Engine on {m.name} and show static wallpaper")
                    clr.connect("clicked", lambda _b, mn=m.name: self._on_clear_monitor(mn))
                    pill.append(clr)
                self.monitors_row.append(pill)

            self._refresh_card_active_badges(running=running)

        def _refresh_card_active_badges(self, running: bool | None = None) -> None:
            if running is None:
                running = daemon_status()["running"]
            key_mons: dict[str, list[str]] = {}
            if running:
                mode = self.state_data.get("mode", "per-monitor")
                if mode == "span" and self.state_data.get("span_wallpaper"):
                    key_mons.setdefault(self.state_data["span_wallpaper"], []).append("SPAN")
                elif mode == "clone" and self.state_data.get("clone_wallpaper"):
                    key_mons.setdefault(self.state_data["clone_wallpaper"], []).append("ALL")
                else:
                    for m in self.monitors:
                        k = (self.state_data.get("assignments") or {}).get(m.name)
                        if k:
                            key_mons.setdefault(k, []).append(m.name)

            for key, lbl in self.card_badges.items():
                mons = key_mons.get(key)
                if mons:
                    lbl.set_text(" · ".join(mons))
                    lbl.set_visible(True)
                else:
                    lbl.set_visible(False)

        def _periodic_status_tick(self) -> bool:
            self.refresh_status_banner()
            return True

        # ---- Inspector & Animated Preview ----

        def _stop_preview_anim(self) -> None:
            if self.anim_timer_id:
                GLib.source_remove(self.anim_timer_id)
                self.anim_timer_id = 0
            self.anim_iter = None

        def _start_preview_for(self, item: WallpaperItem) -> None:
            self._stop_preview_anim()
            prev = item.preview_path
            if prev and prev.is_file() and prev.suffix.lower() == ".gif":
                try:
                    anim = GdkPixbuf.PixbufAnimation.new_from_file(str(prev))
                    if not anim.is_static_image():
                        self.anim_iter = anim.get_iter(None)
                        pix = self.anim_iter.get_pixbuf()
                        self.inspector_picture.set_paintable(Gdk.Texture.new_for_pixbuf(pix))
                        delay = max(40, self.anim_iter.get_delay_time())
                        self.anim_timer_id = GLib.timeout_add(delay, self._advance_gif_frame)
                        return
                except GLib.Error:
                    pass
            thumb = ensure_thumbnail(item)
            if thumb and thumb.is_file():
                self.inspector_picture.set_filename(str(thumb))
            else:
                self.inspector_picture.set_paintable(None)

        def _advance_gif_frame(self) -> bool:
            if self.anim_iter is None:
                self.anim_timer_id = 0
                return False
            self.anim_iter.advance(None)
            pix = self.anim_iter.get_pixbuf()
            self.inspector_picture.set_paintable(Gdk.Texture.new_for_pixbuf(pix))
            delay = max(40, self.anim_iter.get_delay_time())
            self.anim_timer_id = GLib.timeout_add(delay, self._advance_gif_frame)
            return False

        def _on_selection_changed(self, _fb: Gtk.FlowBox) -> None:
            selected = self.flowbox.get_selected_children()
            if not selected:
                return
            item: WallpaperItem = getattr(selected[0], "wp_item", None)
            if item is None:
                return
            self.selected_item = item
            self.inspector_title.set_text(item.title)
            self.remove_btn.set_visible(item.source == "local")

            meta_bits = [item.source.capitalize(), item.wp_type.upper()]
            if item.workshop_id:
                meta_bits.append(f"ID {item.workshop_id}")
            if item.audio_reactive:
                meta_bits.append("♪ Audio-Reactive")
            if item.tags:
                meta_bits.append(", ".join(item.tags[:4]))
            self.inspector_meta.set_text(" · ".join(meta_bits))

            self.updating_controls = True
            is_fav = item.key in set(self.state_data.get("favorites") or [])
            self.fav_btn.set_active(is_fav)
            self.fav_btn.set_label("★" if is_fav else "☆")
            self.updating_controls = False

            self._start_preview_for(item)
            self._rebuild_properties_panel(item)

        def _rebuild_properties_panel(self, item: WallpaperItem) -> None:
            while child := self.props_box.get_first_child():
                self.props_box.remove(child)

            if item.description:
                exp = Gtk.Expander(label="Description")
                desc_lbl = Gtk.Label(label=item.description[:900], xalign=0, wrap=True, selectable=True)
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
            info_lbl = Gtk.Label(label=f"{len(editable)} customizable properties", xalign=0, hexpand=True)
            info_lbl.add_css_class("dim-label")
            top_bar.append(info_lbl)

            reset_btn = Gtk.Button(label="Reset Defaults")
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
                    hdr = Gtk.Label(label=prop.label, xalign=0)
                    hdr.add_css_class("section-heading")
                    current_card.append(hdr)
                    continue

                cur_val = saved_map.get(prop.key, prop.default)
                row = Gtk.Box(spacing=10)
                lbl = Gtk.Label(
                    label=prop.label,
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
                            it, pk, round(w.get_value(), pr) if pr > 0 else int(round(w.get_value()))
                        ),
                    )
                    row.append(spin)

                elif prop.prop_type == "combo" and prop.options:
                    labels = [o[0] for o in prop.options]
                    vals = [o[1] for o in prop.options]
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
                        lambda w, it=item, pk=prop.key: self._set_item_prop(it, pk, w.get_text(), live=False),
                    )
                    row.append(entry)

                current_card.append(row)
                card_has_rows = True

        def _on_color_prop_changed(self, item: WallpaperItem, key: str, rgba: Any) -> None:
            val = f"{rgba.red:.4f} {rgba.green:.4f} {rgba.blue:.4f}"
            self._set_item_prop(item, key, val)

        def _set_item_prop(self, item: WallpaperItem, key: str, value: Any, live: bool = True) -> bool:
            props = self.state_data.setdefault("properties", {})
            item_map = props.setdefault(item.key, {})
            item_map[key] = value
            save_state(self.state_data)
            if live and self._is_item_currently_active(item):
                self._restart_bg(sync_theme=False)
            return False

        def _reset_item_properties(self, item: WallpaperItem) -> None:
            (self.state_data.get("properties") or {}).pop(item.key, None)
            save_state(self.state_data)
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
                self.apply_btn.set_label("Apply to All Monitors")
            elif code == "span":
                self.apply_btn.set_label("Span Across Monitors")
            else:
                self.apply_btn.set_label(f"Apply to {code}")

        def _on_target_changed(self, *_args: Any) -> None:
            self._update_apply_button_label()

        def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
            self.search_text = entry.get_text().strip().lower()
            self.flowbox.invalidate_filter()
            self._update_count_label()

        def _on_filter_toggled(self, btn: Gtk.ToggleButton, key: str) -> None:
            if self.updating_controls:
                return
            if not btn.get_active():
                if self.active_filter == key:
                    self.updating_controls = True
                    btn.set_active(True)
                    self.updating_controls = False
                return
            self.updating_controls = True
            for k, other in self.filter_buttons.items():
                if k != key:
                    other.set_active(False)
            self.updating_controls = False
            self.active_filter = key
            self.flowbox.invalidate_filter()
            self._update_count_label()

        def _on_card_activated(self, _fb: Gtk.FlowBox, child: Gtk.FlowBoxChild) -> None:
            self.flowbox.select_child(child)
            self._on_apply_clicked()

        def _on_apply_clicked(self, *_args: Any) -> None:
            if not self.selected_item:
                return
            target = self._current_target_code()
            item = self.selected_item
            self.footer_label.set_text(f"Applying “{item.title}” to {target}…")
            self.apply_btn.set_sensitive(False)

            def work() -> tuple[bool, str]:
                return assign_and_apply(item, target=target)

            def done(ok: bool, msg: str) -> bool:
                self.apply_btn.set_sensitive(True)
                self.footer_label.set_text(msg)
                self.refresh_status_banner()
                return False

            threading.Thread(
                target=lambda: GLib.idle_add(done, *work()),
                daemon=True,
            ).start()

        def _on_random_clicked(self, *_args: Any) -> None:
            visible_items = [
                getattr(c, "wp_item")
                for c in self.card_widgets.values()
                if self._filter_card(c) and getattr(c, "wp_item", None) is not None
            ]
            pool = visible_items or self.catalog
            if not pool:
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
            preview_in_window(self.selected_item, self.state_data)
            self.footer_label.set_text(f"Opened window preview for “{self.selected_item.title}”")

        def _on_open_folder_clicked(self, *_args: Any) -> None:
            if not self.selected_item:
                return
            opener = "nemo" if shutil.which("nemo") else "xdg-open"
            subprocess.Popen(
                [opener, str(self.selected_item.folder)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        def _on_fav_toggled(self, btn: Gtk.ToggleButton) -> None:
            if self.updating_controls or not self.selected_item:
                return
            favs = list(self.state_data.get("favorites") or [])
            key = self.selected_item.key
            if btn.get_active():
                if key not in favs:
                    favs.append(key)
                btn.set_label("★")
            else:
                favs = [k for k in favs if k != key]
                btn.set_label("☆")
            self.state_data["favorites"] = favs
            save_state(self.state_data)
            if key in self.card_fav_labels:
                self.card_fav_labels[key].set_text("★" if btn.get_active() else "")
            if self.active_filter == "favorites":
                self.flowbox.invalidate_filter()
                self._update_count_label()

        def _on_quick_mute_toggled(self, btn: Gtk.ToggleButton) -> None:
            if self.updating_controls:
                return
            self.state_data["silent"] = bool(btn.get_active())
            save_state(self.state_data)
            self.refresh_status_banner()
            if self.state_data.get("enabled"):
                self._restart_bg(sync_theme=False)

        def _on_sound_switch(self, _sw: Gtk.Switch, active: bool) -> bool:
            if self.updating_controls:
                return False
            self.state_data["silent"] = not bool(active)
            save_state(self.state_data)
            self.refresh_status_banner()
            if self.state_data.get("enabled"):
                self._restart_bg(sync_theme=False)
            return False

        def _on_auto_unload_changed(self, policy: str) -> None:
            if self.updating_controls:
                return
            self.state_data["auto_unload"] = policy
            save_state(self.state_data)
            _sync_occlusion_watcher(self.state_data)
            if policy == "off" and self.state_data.get("enabled") and not daemon_status()["running"]:
                self._restart_bg(sync_theme=False)
            else:
                self.refresh_status_banner()

        def _switch_setting(self, key: str, value: bool, restart: bool = True) -> bool:
            self._save_engine_setting(key, value, live=restart)
            return False

        def _save_engine_setting(self, key: str, value: Any, live: bool = True) -> None:
            if self.updating_controls:
                return
            self.state_data[key] = value
            save_state(self.state_data)
            if live and self.state_data.get("enabled"):
                self._restart_bg(sync_theme=False)

        def _restart_bg(self, sync_theme: bool = False) -> None:
            st_copy = json.loads(json.dumps(self.state_data))

            def work() -> tuple[bool, str]:
                return start_or_restart_daemon(st_copy, sync_theme=sync_theme)

            def done(_ok: bool, msg: str) -> bool:
                self.footer_label.set_text(msg)
                self.refresh_status_banner()
                return False

            threading.Thread(target=lambda: GLib.idle_add(done, *work()), daemon=True).start()

        def _on_restart_engine_clicked(self, *_args: Any) -> None:
            self.footer_label.set_text("Restarting Wallpaper Engine…")
            self._restart_bg(sync_theme=True)

        def _on_clear_monitor(self, mon_name: str) -> None:
            def work() -> tuple[bool, str]:
                return clear_monitor(mon_name)

            def done(_ok: bool, msg: str) -> bool:
                self.footer_label.set_text(msg)
                self.refresh_status_banner()
                return False

            threading.Thread(target=lambda: GLib.idle_add(done, *work()), daemon=True).start()

        def _on_stop_all_clicked(self, *_args: Any) -> None:
            stop_daemon(update_enabled=True)
            self.footer_label.set_text("Stopped Wallpaper Engine · static wallpaper active")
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
            gui_pid_file.unlink(missing_ok=True)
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
        gui_pid_file.unlink(missing_ok=True)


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

    sub.add_parser("_occlusion-watcher")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "toggle"

    if cmd == "_sync-wallust":
        return _sync_wallust_worker(args.shot_path, args.fallback_path)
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
        ok, _ = clear_monitor(args.monitor, restore_theme=False)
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
            # Wait briefly for MangoWM IPC & outputs to come up at login
            for _ in range(30):
                if shutil.which("mmsg"):
                    r = subprocess.run(["mmsg", "get", "all-monitors"], capture_output=True, check=False)
                    if r.returncode == 0 and r.stdout.strip():
                        break
                time.sleep(0.2)
            # Don't run if Performance Mode overlay is currently active
            perf_conf = MANGO_DIR / "local/performance.conf"
            if perf_conf.is_file() and "animations=0" in perf_conf.read_text(encoding="utf-8", errors="replace"):
                state["suspended_for_performance"] = True
                save_state(state)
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
