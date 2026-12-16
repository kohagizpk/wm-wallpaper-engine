"""Core checks that need no Steam, no GUI and no running compositor.

Run: python3 -m unittest discover -s tests
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]


def load_module(home: Path):
    os.environ["HOME"] = str(home)
    for var in ("XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        os.environ.pop(var, None)
    spec = importlib.util.spec_from_file_location("wmwe", ROOT / "wm-wallpaper-engine.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wmwe"] = mod
    spec.loader.exec_module(mod)
    return mod


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="wmwe-home-"))
        self.we = load_module(self.home)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def make_video(self) -> Path:
        out = self.home / "My Clip.mp4"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10",
             "-t", "2", "-pix_fmt", "yuv420p", str(out)],
            check=True,
        )
        return out

    def test_combined_library_filters(self):
        item = self.we.WallpaperItem(
            "123456", "wall", "Straße at Night", "scene", "workshop", self.home,
            workshop_id="123456", tags=["Neon City"], audio_reactive=True,
        )
        matches = self.we.matches_wallpaper
        self.assertTrue(matches(item, "workshop", "scene", True, {item.key}, "CITY 123456 strasse"))
        self.assertTrue(matches(item, "", "audio", False, set(), "  night   neon "))
        self.assertFalse(matches(item, "local", "", False, set(), ""))
        self.assertFalse(matches(item, "", "video", False, set(), ""))
        self.assertFalse(matches(item, "", "", True, set(), ""))
        self.assertFalse(matches(item, "", "", False, set(), "neon sunrise"))
        item.audio_reactive = False
        self.assertFalse(matches(item, "", "audio", False, set(), ""))

    def test_property_captions_preserve_values(self):
        props = self.we._parse_properties({"size": {
            "text": "ui_editor_properties_particle_size", "type": "combo", "value": "1",
            "options": [{"label": "ui_browse_properties_large", "value": "1"}],
        }})
        self.assertEqual(props[0].label, "Particle Size")
        self.assertEqual(props[0].options, [("Large", "1")])
        self.assertEqual(self.we._clean_label("<b>Music FX</b>", "key"), "Music FX")

    def test_window_preview_without_steam(self):
        we = self.we
        item = we.WallpaperItem("clip", "wall", "Clip", "video", "local", self.home)
        with patch.object(we, "find_assets_dir", return_value=None), patch("subprocess.Popen") as start:
            we.preview_in_window(item)
            cmd = start.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--assets-dir") + 1], str(we.ASSETS_STUB_DIR))
            self.assertTrue(we.ASSETS_STUB_DIR.is_dir())
            item.wp_type = "scene"
            with self.assertRaisesRegex(ValueError, "assets"):
                we.preview_in_window(item)
            start.assert_called_once()

    def test_gui_status_reuses_catalog_and_monitors(self):
        we = self.we
        with patch.object(we, "runtime_dir", return_value=self.home), \
                patch.object(we, "session_engine_pids", return_value=[]), \
                patch.object(we, "scan_wallpapers") as scan, patch.object(we, "get_monitors") as detect:
            status = we.daemon_status([we.MonitorInfo("DP-1")], [])
            self.assertEqual(status["active_wallpapers"], {})
            self.assertEqual(status["monitors"][0]["name"], "DP-1")
            scan.assert_not_called()
            detect.assert_not_called()

    def workshop_html(self, results, appid=431960):
        data = {
            "eresult": 1, "current_page": 2, "total_pages": 3, "total_count": 78,
            "results": results,
            "creator_player_link_details": [{"public_data": {"steamid": "42", "persona_name": "Sky"}}],
        }
        query = {"queryKey": ["workshop_browse", {"appid": appid}, 1], "state": {"data": data}}
        context = {"renderContext": {"queryData": json.dumps({"queries": [query]})}}
        return f'<script type="application/json" id="valve-ssr-data">{json.dumps(context)}</script>'

    def test_workshop_search(self):
        row = {
            "publishedfileid": "1234567890", "consumer_appid": 431960, "creator": "42",
            "title": "Rain & dusk", "file_size": "1048576", "subscriptions": 234,
            "tags": [{"tag": "Video"}, {"tag": "1920 x 1080"}],
        }
        html = self.workshop_html([row, dict(row, banned=True), dict(row, consumer_appid=1),
                                   dict(row, publishedfileid="not an ID")])
        with patch.object(self.we, "_steam_get", return_value=html.encode()) as fetch:
            page = self.we.workshop_search("rain & 雨", page=2, tag="Video")
            url = urlsplit(fetch.call_args.args[0])
            self.assertEqual(url.hostname, "steamcommunity.com")
            self.assertEqual(parse_qs(url.query), {
                "appid": ["431960"], "p": ["2"], "searchtext": ["rain & 雨"], "l": ["english"],
                "requiredtags[]": ["Video"], "browsesort": ["textsearch"],
            })
        self.assertEqual((page.page, page.pages, page.total), (2, 3, 78))
        self.assertEqual(len(page.items), 1)
        item = page.items[0]
        self.assertEqual((item.wid, item.title, item.creator), ("1234567890", "Rain & dusk", "Sky"))
        self.assertEqual(item.summary, "Video  ·  1920 x 1080  ·  1.0 MB")

    def test_workshop_empty_and_unexpected_responses(self):
        self.assertEqual(self.we.parse_workshop_page(self.workshop_html([])).items, [])
        for html in ("<html>Unavailable</html>", self.workshop_html([], appid=99)):
            with self.assertRaisesRegex(ValueError, "Workshop"):
                self.we.parse_workshop_page(html)

    def test_workshop_disabled_and_untrusted_previews_do_not_connect(self):
        self.we.save_state(dict(self.we.load_state(), steam_integration=False))
        with patch.object(self.we, "_steam_get") as fetch:
            with self.assertRaisesRegex(ValueError, "off"):
                self.we.workshop_search("forest")
            for url in ("file:///tmp/preview.jpg", "https://images.steamusercontent.com.example.org/ugc/1/abc/"):
                self.assertEqual(self.we.workshop_preview(url), b"")
            fetch.assert_not_called()

    def test_parse_workshop_id(self):
        p = self.we.parse_workshop_id
        self.assertEqual(p("3300031038"), "3300031038")
        self.assertEqual(p("https://steamcommunity.com/sharedfiles/filedetails/?id=1780506093&x=1"), "1780506093")
        self.assertIsNone(p("not an id"))
        self.assertIsNone(p("12 34"))
        ok, msg = self.we.workshop_download("1; rm -rf ~", "user")
        self.assertFalse(ok)
        self.assertIn("Invalid", msg)

    def test_rejects_non_video(self):
        bogus = self.home / "notes.txt"
        bogus.write_text("hi")
        with self.assertRaises(ValueError):
            self.we.import_video(bogus)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
    def test_import_list_remove_without_steam(self):
        we = self.we
        src = self.make_video()
        item = we.import_video(src)
        self.assertEqual(item.source, "local")
        self.assertEqual(item.wp_type, "video")
        self.assertEqual(item.title, "My Clip")
        self.assertTrue(item.video_path.is_file())
        self.assertTrue(src.is_file(), "original must be kept")

        keys = [w.key for w in we.scan_wallpapers()]
        self.assertIn(item.key, keys)

        # No Steam here: the engine must still get an (empty) assets dir for videos.
        st = we.load_state()
        st.update(mode="per-monitor", assignments={"OUT-1": item.key})
        cmd, primary = we.build_engine_command(st, [we.MonitorInfo(name="OUT-1", active=True)], we.scan_wallpapers())
        self.assertEqual(primary.key, item.key)
        self.assertEqual(cmd[cmd.index("--assets-dir") + 1], str(we.ASSETS_STUB_DIR))
        self.assertIn(str(item.folder), cmd)

        we.save_state({**st, "favorites": [item.key]})
        ok, _ = we.remove_local_item(item)
        self.assertTrue(ok)
        self.assertFalse(item.folder.exists())
        after = we.load_state()
        self.assertNotIn(item.key, after["assignments"].values())
        self.assertNotIn(item.key, after["favorites"])

    def test_install_desktop_roundtrip(self):
        we = self.we
        print_msg = we.install_desktop()
        desktop, icon, link = we._desktop_paths()
        self.assertIn(str(link), print_msg)
        self.assertTrue(icon.read_text().startswith("<svg"))
        self.assertEqual(icon.read_bytes(), (ROOT / "docs" / "wm-wallpaper-engine.svg").read_bytes())
        entry = desktop.read_text()
        self.assertIn(f'Exec="{link}" gui', entry)
        self.assertIn("Icon=wm-wallpaper-engine", entry)
        self.assertEqual(link.resolve(), (ROOT / "wm-wallpaper-engine.py").resolve())
        we.uninstall_desktop()
        self.assertFalse(desktop.exists() or icon.exists() or link.is_symlink())

    def test_self_command_ignores_foreign_appimage(self):
        os.environ["APPIMAGE"] = str(ROOT / "README.md")  # some other AppImage's env leaking in
        os.environ["APPDIR"] = "/tmp/.mount_other"
        try:
            self.assertEqual(self.we.self_command()[0], sys.executable)
        finally:
            os.environ.pop("APPIMAGE"); os.environ.pop("APPDIR")

    def test_steam_toggle_hides_steam_roots(self):
        steam = self.home / ".local/share/Steam/steamapps/workshop/content/431960/123456"
        steam.mkdir(parents=True)
        (steam / "project.json").write_text('{"title": "WS", "type": "video", "file": "v.mp4"}')
        self.assertIn("123456", [w.key for w in self.we.scan_wallpapers()])
        st = self.we.load_state()
        st["steam_integration"] = False
        self.we.save_state(st)
        self.assertEqual(self.we.scan_wallpapers(), [])
        ok, msg = self.we.workshop_download("123456", "user")
        self.assertFalse(ok)
        self.assertIn("off", msg)

    def test_malformed_project_json_does_not_crash_scan(self):
        ws = self.home / ".local/share/Steam/steamapps/workshop/content/431960"
        null_props = ws / "111111"
        null_props.mkdir(parents=True)
        (null_props / "project.json").write_text(json.dumps({
            "title": "Null Props",
            "type": "scene",
            "general": {
                "properties": {
                    "strength": {
                        "type": "slider",
                        "order": None,
                        "min": None,
                        "max": -5,
                        "step": 0,
                        "precision": None,
                        "value": 1,
                    },
                },
            },
        }))
        good = ws / "222222"
        good.mkdir(parents=True)
        (good / "project.json").write_text('{"title": "Good", "type": "video", "file": "v.mp4"}')

        found = {w.key: w for w in self.we.scan_wallpapers()}
        self.assertIn("111111", found)
        self.assertIn("222222", found)
        prop = found["111111"].properties[0]
        self.assertLessEqual(prop.min_val, prop.max_val)
        self.assertGreater(prop.step, 0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
    def test_gif_import_keeps_video_path_and_cleans_stills(self):
        we = self.we
        gif = self.home / "loop.gif"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=5",
             "-t", "1", str(gif)],
            check=True,
        )
        item = we.import_video(gif)
        self.assertIsNotNone(item.video_path)
        self.assertTrue(item.video_path.is_file())
        self.assertEqual(item.preview_path.name, "video.gif")

        still = we.still_cache_path(item)
        still.parent.mkdir(parents=True, exist_ok=True)
        still.write_bytes(b"still")
        ok, _ = we.remove_local_item(item)
        self.assertTrue(ok)
        self.assertFalse(still.exists())

    def test_workshop_preview_webp_legacy_cdn_and_cache(self):
        webp_bytes = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x000123456789ab"
        legacy_url = "https://steamuserimages-a.akamaihd.net/ugc/987654/abcdef0123/?imw=512&imh=512"
        with patch.object(self.we, "_steam_get", return_value=webp_bytes) as fetch:
            first = self.we.workshop_preview(legacy_url)
            second = self.we.workshop_preview(legacy_url)
            self.assertEqual(first, webp_bytes)
            self.assertEqual(second, webp_bytes)
            fetch.assert_called_once()
            called_url = fetch.call_args.args[0]
            self.assertEqual(called_url.count("?"), 1)
            self.assertTrue(called_url.startswith("https://steamuserimages-a.akamaihd.net/ugc/987654/abcdef0123/?"))

        # Even cached/valid Steam URLs must not return data when Steam integration is off.
        st = self.we.load_state()
        st["steam_integration"] = False
        self.we.save_state(st)
        self.assertEqual(self.we.workshop_preview(legacy_url), b"")

    def test_dual_monitor_properties_prioritize_focused_monitor(self):
        we = self.we
        p_color = we.PropertyDef("schemecolor", "color", "Scheme Color", "0 0 0")
        p_a = we.PropertyDef("only_a", "bool", "Only A", False)
        p_b = we.PropertyDef("only_b", "bool", "Only B", False)
        item_a = we.WallpaperItem("a", "/a", "A", "video", "local", self.home, properties=[p_color, p_a])
        item_b = we.WallpaperItem("b", "/b", "B", "video", "local", self.home, properties=[p_color, p_b])
        st = we.load_state()
        st.update(
            mode="per-monitor",
            assignments={"DP-1": "a", "DP-2": "b"},
            properties={
                "a": {"schemecolor": "1 0 0", "only_a": True},
                "b": {"schemecolor": "0 0 1", "only_b": True},
            },
        )
        monitors = [
            we.MonitorInfo("DP-1", x=0, active=False),
            we.MonitorInfo("DP-2", x=1920, active=True),
        ]
        cmd, primary = we.build_engine_command(st, monitors, [item_a, item_b])
        self.assertEqual(primary.key, "b")
        self.assertIn("only_a=1", cmd)
        self.assertIn("only_b=1", cmd)
        self.assertIn("schemecolor=0 0 1", cmd)
        self.assertNotIn("schemecolor=1 0 0", cmd)

    def test_mangowm_detection_and_fast_login_restore(self):
        we = self.we
        with patch.dict(os.environ, {"HYPRLAND_INSTANCE_SIGNATURE": "hypr"}, clear=False):
            os.environ.pop("MANGO_INSTANCE_SIGNATURE", None)
            self.assertFalse(we.is_mangowm_session())

        st = we.load_state()
        st.update(enabled=True, autostart=True, assignments={"DP-1": "clip"})
        we.save_state(st)
        with patch.object(we, "get_monitors", return_value=[we.MonitorInfo("DP-1", active=True)]), \
                patch.object(we, "start_or_restart_daemon", return_value=(True, "ok")) as start, \
                patch("time.sleep") as sleeper:
            rc = we.main(["restore", "--login"])
            self.assertEqual(rc, 0)
            start.assert_called_once()
            sleeper.assert_not_called()

    def test_clean_external_env_and_nixos_wrapper(self):
        self.assertTrue(self.we._is_engine_exe_name(".linux-wallpaperengine-wrapped"))
        cleaned = self.we.clean_external_env({
            "APPIMAGE": "/tmp/wm.AppImage",
            "APPDIR": "/tmp/.mount_wm",
            "OWD": "/tmp",
            "ARGV0": "wm",
            "WAYLAND_DISPLAY": "wayland-1",
        })
        self.assertEqual(cleaned, {"WAYLAND_DISPLAY": "wayland-1"})


if __name__ == "__main__":
    unittest.main()
