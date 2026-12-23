# Copyright (c) serrebidev and contributors
# This file is part of Caster
# SPDX-License-Identifier: MIT
"""Regression tests for MainFrame and SettingsDialog UI improvements."""
from __future__ import annotations

import inspect
import re
import types

import caster
import caster_ui


def test_format_time_handles_minutes_hours_and_negatives():
    assert caster._format_time(-5) == "00:00"
    assert caster._format_time(0) == "00:00"
    assert caster._format_time(65) == "01:05"
    assert caster._format_time(3661) == "1:01:01"


def test_discover_ignores_overlapping_scan_requests(frame, monkeypatch):
    started = []
    monkeypatch.setattr(
        caster.threading, "Thread",
        lambda target, **kw: types.SimpleNamespace(start=lambda: started.append(target)))
    frame._discovering = False
    statuses = []
    frame.set_status = lambda text, speak=True: statuses.append((text, speak))
    frame.discover()
    frame.discover()
    assert len(started) == 1
    assert statuses[-1] == ("Already scanning...", False)


def test_apply_devices_preserves_checked_multiroom_devices(frame):
    class FakeCheckListBox:
        def __init__(self):
            self.items = []
            self.checked = set()
            self.sel = -1

        def Clear(self):
            self.items.clear()
            self.checked.clear()
            self.sel = -1

        def Append(self, label):
            self.items.append(label)

        def GetCount(self):
            return len(self.items)

        def GetString(self, idx):
            return self.items[idx]

        def GetCheckedItems(self):
            return sorted(self.checked)

        def Check(self, idx, state):
            if state:
                self.checked.add(idx)
            else:
                self.checked.discard(idx)

        def GetSelection(self):
            return self.sel

        def SetSelection(self, idx):
            self.sel = idx

        def FindString(self, label):
            return self.items.index(label) if label in self.items else -1

    box = FakeCheckListBox()
    dev_a = caster.Device("sonos", "Kitchen", {"ip": "192.0.2.1"})
    dev_b = caster.Device("sonos", "Living", {"ip": "192.0.2.2"})
    dev_c = caster.Device("chromecast", "TV", {"host": "192.0.2.3", "uuid": "0" * 32})

    frame.device_list = box
    frame._cast_dialog = None
    frame.settings = {"reselect_last_device": False, "last_devices": []}
    frame.set_status = lambda *a, **k: None

    # Initial scan
    frame._apply_devices({"Kitchen": dev_a, "Living": dev_b})
    box.Check(0, True)
    box.Check(1, True)
    box.SetSelection(1)

    # Rescan adds TV; existing ticks and selection must be preserved.
    frame._apply_devices({"Kitchen": dev_a, "Living": dev_b, "TV": dev_c})
    checked_labels = {box.GetString(i) for i in box.GetCheckedItems()}
    assert checked_labels == {dev_a.label, dev_b.label}
    assert box.GetString(box.GetSelection()) == dev_b.label


def test_play_routes_local_file_path_to_cast_file(frame, tmp_path):
    sample = tmp_path / "song.mp3"
    sample.write_bytes(b"ID3" + b"\x00" * 16)
    casted = []
    frame.selected_devices = lambda: [
        caster.Device("chromecast", "TV", {"host": "192.0.2.1", "uuid": "0" * 32})]
    frame.url_box = types.SimpleNamespace(
        GetValue=lambda: f'"{sample}"', SetFocus=lambda: None)
    frame.cast_file = lambda path: casted.append(path)
    frame.set_status = lambda *a, **k: None

    frame.play()
    assert casted == [str(sample)]


def test_seek_release_ignored_during_programmatic_slider_update(frame):
    seeks = []
    frame._updating_slider = True
    frame.pos_slider = types.SimpleNamespace(GetValue=lambda: 42)
    frame._seek_slider = lambda value: seeks.append(value)
    frame._on_seek_release(None)
    assert seeks == []


def test_status_timer_clamps_chromecast_position_and_formats_clock(frame):
    recorded = []
    slider_values = []
    frame.set_status = lambda text, speak=True: recorded.append((text, speak))
    frame.pos_slider = types.SimpleNamespace(
        SetRange=lambda *a: None,
        SetValue=lambda v: slider_values.append(v),
        Max=120)
    status = types.SimpleNamespace(
        player_state="PLAYING", duration=120,
        adjusted_current_time=150, current_time=150)
    frame.cast = types.SimpleNamespace(
        media_controller=types.SimpleNamespace(status=status))
    frame._on_status_timer(None)
    assert slider_values == [120]
    assert recorded == [("Playing — 02:00 / 02:00.", False)]


def test_mainframe_ui_has_no_duplicate_alt_mnemonics():
    """Every Alt-key across the MainFrame controls and top-level menus is unique."""
    build_src = inspect.getsource(caster.MainFrame._build_ui)
    menu_src = inspect.getsource(caster.MainFrame._make_menu)
    panel_keys = re.findall(r'"[^"&\n]*&(\w)[^"\n]*"', build_src)
    # Top-level menu titles passed to mb.Append(..., "&Name")
    menu_keys = re.findall(r'mb\.Append\([^,]+,\s*"[^"&\n]*&(\w)[^"\n]*"\)', menu_src)
    all_keys = [k.lower() for k in panel_keys + menu_keys]
    assert len(all_keys) == len(set(all_keys)), f"Duplicate Alt keys: {all_keys}"


def test_settings_dialog_tabs_have_no_duplicate_alt_mnemonics():
    """Each tab page in SettingsDialog has unique Alt mnemonics."""
    src = inspect.getsource(caster_ui.SettingsDialog.__init__)
    # Split by tab section markers
    sections = src.split("# ---- Tab ")[1:]
    assert len(sections) == 3
    for idx, section in enumerate(sections, start=1):
        keys = [k.lower() for k in re.findall(r'"[^"&\n]*&(\w)[^"\n]*"', section)]
        assert len(keys) == len(set(keys)), f"Duplicate Alt keys in tab {idx}: {keys}"
