"""Optional GTK interaction test. Run with python3 tests/gtk_smoke.py on a display."""
import os
import tempfile
from pathlib import Path
from unittest.mock import Mock

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk

from test_core import load_module


def exercise(window, we):
    assert window.get_icon_name() == we.APP_NAME
    assert not window.flowbox.get_activate_on_single_click()
    window.search_entry.set_text("rain")
    assert window.selected_item.key == "a"
    window.search_entry.set_text("rain missing")
    assert window.selected_item is None
    window.search_entry.emit("activate")
    window._on_random_clicked()
    # Clearing a failed search can reveal the same previously selected child.
    window.search_entry.set_text("rain")
    assert window.selected_item.key == "a"
    window.fav_btn.set_active(True)
    window.favorites_only.set_active(True)
    window.search_entry.set_text("")
    assert window.visible_keys == {"a"}
    window.fav_btn.set_active(False)
    assert window.selected_item is None
    window.favorites_only.set_active(False)
    window.search_entry.set_text("dawn")
    window.reload_catalog()
    assert window.selected_item.key == "b"
    assert window._current_target_code() == "DP-1"
    window.target_dropdown.set_selected(3)
    assert window._current_target_code() == "span"

    # Exercise the Workshop without opening Steam or using the network.
    window._search_workshop = Mock()
    window._load_workshop_previews = Mock()
    window.side_stack.set_visible_child_name("workshop")
    assert window.gallery_stack.get_visible_child_name() == "workshop"
    window.ws_search.set_text("https://steamcommunity.com/sharedfiles/filedetails/?id=777777")
    window.ws_search.emit("activate")
    assert window.ws_entry.get_text() == "777777"
    window.ws_search.set_text("forest")
    window.ws_search.emit("activate")
    window._search_workshop.assert_called_with("forest", 1)
    page = we.WorkshopPage([
        we.WorkshopResult("123456", "Forest", "Sky", "", "", ("Scene",), 1, 2),
        we.WorkshopResult("654321", "Lake", "Sea", "", "", ("Video",), 3, 4),
    ], 1, 2, 45)
    generation = window.ws_generation
    window._show_results(generation, page, "")
    assert window.ws_entry.get_text() == "123456"
    window.ws_grid.select_child(window.ws_grid.get_child_at_index(1))
    assert window.ws_entry.get_text() == window.ws_selected.wid == "654321"
    window.ws_entry.set_text("https://steamcommunity.com/sharedfiles/filedetails/?id=999999")
    assert window.ws_selected is None
    window._reset_workshop("Searching…", busy=True)
    window._show_results(generation, page, "")
    assert window.ws_entry.get_text().endswith("id=999999") and not window.ws_selected
    window._open_workshop()
    we.open_in_steam.assert_called_once_with("steam://url/CommunityFilePage/999999")
    window._on_steam_toggled(None, False)
    window._show_results(generation, page, "")
    assert window.ws_page is None and not window.ws_search.is_sensitive()
    window.side_stack.set_visible_child_name("properties")
    assert window.selected_item.key == "b" and window.search_entry.get_text() == "dawn"


def main():
    if not Gtk.init_check():
        raise SystemExit("A GTK display is required.")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        we = load_module(home)
        we.APP_ID = f"org.example.WmweTest.p{os.getpid()}"
        we.runtime_dir = lambda: home / "runtime"
        we.get_monitors = lambda: [we.MonitorInfo("DP-1", active=True), we.MonitorInfo("DP-2")]
        we.session_engine_pids = lambda: []
        we.scan_wallpapers = lambda *_: [
            we.WallpaperItem("a", "a", "Rain", "video", "local", home),
            we.WallpaperItem("b", "b", "Dawn", "scene", "presets", home),
        ]
        we.ensure_thumbnail = lambda item: None
        we.open_in_steam = Mock(return_value=True)
        we.assign_and_apply = Mock(return_value=(True, "Applied"))
        failures = []

        def check():
            app = Gio.Application.get_default()
            try:
                exercise(app.win, we)
            except Exception as exc:
                failures.append(exc)
            finally:
                app.quit()
            return GLib.SOURCE_REMOVE

        GLib.idle_add(check)
        result = we.launch_gui()
        if failures:
            raise failures[0]
        assert result == 0
        we.assign_and_apply.assert_not_called()
        print("GTK smoke test passed")


if __name__ == "__main__":
    main()
