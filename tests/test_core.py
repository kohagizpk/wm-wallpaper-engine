"""Core checks that need no Steam, no GUI and no running compositor.

Run: python3 -m unittest discover -s tests
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
