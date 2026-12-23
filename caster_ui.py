# Copyright (c) serrebidev and contributors
# This file is part of Caster
# SPDX-License-Identifier: MIT
"""GUI services for Caster: screen-reader speech, global hotkeys, the tray
icon, accessible control labelling and the settings dialog.

Split out of caster.py so the main window stays about casting.
"""

from __future__ import annotations

import ctypes
import os
import sys

import wx
import wx.adv

import caster_linux
from caster_config import QUALITY_PRESETS


# ---------------------------------------------------------------------------
# Screen-reader speech
# ---------------------------------------------------------------------------

class NvdaSpeaker:
    """Speaks through NVDA directly, when NVDA is running and its controller
    client library is available.

    A status bar update is not reliably announced: NVDA reads a status bar on
    request, not when it changes, so "Playing on Kitchen" or "Capture failed"
    can pass silently. Speaking outright is the difference between feedback
    and no feedback for the events that matter -- a cast starting, a cast
    failing, a device going away.

    Everything degrades quietly. Without NVDA, or without the DLL, this is a
    no-op and the status bar carries on as the fallback.
    """

    #: NV Access dropped the bitness suffix in NVDA 2024.1. The bundled
    #: 64-bit copy lives in bin/ and beside the frozen app's modules.
    DLL_NAME = "nvdaControllerClient.dll"

    def __init__(self) -> None:
        self._dll = None
        self._load()

    def _search_paths(self) -> list:
        here = os.path.dirname(os.path.abspath(
            sys.executable if getattr(sys, "frozen", False) else __file__))
        return [getattr(sys, "_MEIPASS", here), here,
                os.path.join(here, "bin")]

    def _load(self) -> None:
        for folder in self._search_paths():
            try:
                self._dll = ctypes.windll.LoadLibrary(
                    os.path.join(folder, self.DLL_NAME))
                return
            except Exception:
                continue

    @property
    def available(self) -> bool:
        if self._dll is None:
            return False
        try:
            # 0 means NVDA is running and listening.
            return self._dll.nvdaController_testIfRunning() == 0
        except Exception:
            return False

    def speak(self, text: str, interrupt: bool = False) -> None:
        if text and caster_linux.IS_LINUX:
            caster_linux.speak(text)
        if not text or self._dll is None:
            return
        try:
            if interrupt:
                self._dll.nvdaController_cancelSpeech()
            self._dll.nvdaController_speakText(ctypes.c_wchar_p(text))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Accessible labelling
# ---------------------------------------------------------------------------

class _NamedAccessible(wx.Accessible):
    """Pins a control's accessible name, leaving role, state and value to
    the native control underneath.

    Windows infers a control's name from the nearest static text created
    before it, which a wxSlider built with wxSL_LABELS quietly breaks: it
    inserts its own minimum, maximum and value statics in between, so the
    volume slider announced as "0". Stating the name outright is immune to
    whatever a control decides to build for itself.
    """

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name

    def GetName(self, childId):
        # childId 0 is the control itself; its parts keep their own names.
        if childId:
            return (wx.ACC_NOT_IMPLEMENTED, "")
        return (wx.ACC_OK, self._name)


def labelled(parent, sizer, text: str, build, proportion: int = 0,
             border: int = 8):
    """Build a control behind a real label and add both to `sizer`.

    A wx control with no label announces as bare "slider" or "edit", which
    for two sliders in a row means the volume and the position are
    indistinguishable by ear. `SetHelpText` does not fix that -- it feeds
    context help and tooltips, not the accessible name a screen reader
    reads. A visible wxStaticText immediately before the control does, and
    it also gives sighted users the same information.

    `build` is a callable taking the parent and returning the control,
    rather than a ready-made control, because "immediately before" means
    the creation order and not the sizer. Windows names a control after the
    nearest static text created before it, and wx gives a static's Alt
    mnemonic to whatever follows it. Building the control first put the
    static on the wrong side of both, so every control wore the *previous*
    one's name: the URL box announced "Devices:" and answered to Alt+D.
    Reordering the windows afterwards is not enough either -- a wxSpinCtrl
    is a buddy edit plus an up-down, and only the up-down can be moved, so
    the part that takes focus keeps the wrong label. Creating the static
    first is the only fix that reaches every control.
    """
    label = wx.StaticText(parent, label=text)
    sizer.Add(label, 0, wx.LEFT | wx.RIGHT | wx.TOP, border)
    control = build(parent)
    name = text.replace("&", "").rstrip(":")
    control.SetName(name)
    # Held on the control as well: the window owns the accessible, and a
    # Python-side reference keeps it from being collected under it.
    # wx.Accessible is MSAA, Windows only; GTK/macOS raise NotImplementedError
    # and take the name from the label and SetName natively.
    if wx.Platform == "__WXMSW__":
        control._accessible = _NamedAccessible(name)
        control.SetAccessible(control._accessible)
    else:
        caster_linux.name_control(control, name)
    sizer.Add(control, proportion,
              wx.LEFT | wx.RIGHT | wx.EXPAND | (wx.TOP if not text else 0),
              border)
    return control


# ---------------------------------------------------------------------------
# Global hotkeys
# ---------------------------------------------------------------------------

#: action -> (modifiers, key, description). Chosen to avoid the Windows and
#: NVDA defaults: NVDA owns Insert and Caps Lock combinations, and Windows
#: owns most Win+key ones.
DEFAULT_HOTKEYS = {
    "cast_audio": (wx.MOD_CONTROL | wx.MOD_ALT, ord("A"),
                   "Cast system audio"),
    "cast_screen": (wx.MOD_CONTROL | wx.MOD_ALT, ord("S"), "Cast screen"),
    "stop": (wx.MOD_CONTROL | wx.MOD_ALT, ord("X"), "Stop casting"),
    "mute": (wx.MOD_CONTROL | wx.MOD_ALT, ord("M"), "Mute or unmute"),
    "volume_up": (wx.MOD_CONTROL | wx.MOD_ALT, wx.WXK_UP, "Volume up"),
    "volume_down": (wx.MOD_CONTROL | wx.MOD_ALT, wx.WXK_DOWN, "Volume down"),
}


class HotkeyManager:
    """System-wide hotkeys, so casting does not require finding the window.

    Registration is best-effort per key: another application may already own
    a combination, and one refusal must not cost the rest.
    """

    #: Ids start high to stay clear of wx's own.
    BASE_ID = 0xB000

    def __init__(self, frame: wx.Frame, on_action) -> None:
        self.frame = frame
        self.on_action = on_action
        self._registered: dict = {}

    def register_all(self) -> list:
        """Register every default hotkey; returns the actions that failed.

        A hotkey another program already owns is an ordinary outcome, not an
        error worth interrupting anyone over -- but wx logs the failure, and
        its default log target on Windows is a modal dialog. That dialog
        appears behind the main window during startup, blocks the UI thread
        waiting for a click nobody knows to give, and takes the screen reader
        down with it. So the log is suppressed for the duration and the
        failures are returned for the caller to mention quietly instead.
        """
        failed = []
        blocker = wx.LogNull()          # released at the end of this call
        try:
            for index, (action, (mods, key, _)) in enumerate(
                    DEFAULT_HOTKEYS.items()):
                hotkey_id = self.BASE_ID + index
                try:
                    if self.frame.RegisterHotKey(hotkey_id, mods, key):
                        self._registered[hotkey_id] = action
                        self.frame.Bind(wx.EVT_HOTKEY, self._on_hotkey,
                                        id=hotkey_id)
                    else:
                        failed.append(action)
                except Exception:
                    failed.append(action)
        finally:
            del blocker
        return failed

    def unregister_all(self) -> None:
        for hotkey_id in list(self._registered):
            try:
                self.frame.UnregisterHotKey(hotkey_id)
            except Exception:
                pass
        self._registered.clear()

    def _on_hotkey(self, event) -> None:
        action = self._registered.get(event.GetId())
        if action:
            self.on_action(action)

    @staticmethod
    def describe() -> str:
        parts = []
        for mods, key, description in DEFAULT_HOTKEYS.values():
            name = {wx.WXK_UP: "Up arrow", wx.WXK_DOWN: "Down arrow"}.get(
                key, chr(key) if isinstance(key, int) and key < 256 else "?")
            combo = []
            if mods & wx.MOD_CONTROL:
                combo.append("Ctrl")
            if mods & wx.MOD_ALT:
                combo.append("Alt")
            if mods & wx.MOD_SHIFT:
                combo.append("Shift")
            combo.append(name)
            parts.append(f"{'+'.join(combo)}: {description}")
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# Tray icon
# ---------------------------------------------------------------------------

class TrayIcon(wx.adv.TaskBarIcon):
    """Keeps Caster reachable while its window is hidden.

    The menu duplicates what the hotkeys do, because a hotkey another app has
    already claimed leaves no other way in.
    """

    def __init__(self, frame, actions) -> None:
        super().__init__()
        self.frame = frame
        self.actions = actions      # [(label, callable), ...]
        self._sni = self._start_sni() if sys.platform.startswith("linux") else None
        if self._sni is None:
            # wxPython moved TaskBarIcon.SetIcon from wx.Icon to wx.BitmapBundle
            # partway through 4.x, and which one it wants decides whether there
            # is a tray icon at all -- so try both rather than pick.
            bitmap = wx.ArtProvider.GetBitmap(wx.ART_INFORMATION, wx.ART_OTHER,
                                              wx.Size(16, 16))
            for candidate in (bitmap, wx.Icon(bitmap)):
                try:
                    self.SetIcon(candidate, "Caster")
                    break
                except Exception:
                    continue
        self.Bind(wx.adv.EVT_TASKBAR_LEFT_DCLICK, lambda e: self.restore())

    def _start_sni(self):
        # Linux: a StatusNotifierItem instead of the wx GtkStatusIcon,
        # which panels expose to screen readers as a nameless icon with
        # no action (see sni_tray.py). None leaves the wx icon as fallback.
        try:
            from sni_tray import SniTray, argb_pixmap
        except Exception:
            return None
        image = wx.ArtProvider.GetBitmap(
            wx.ART_INFORMATION, wx.ART_OTHER, wx.Size(16, 16)).ConvertToImage()
        pixmap = argb_pixmap(
            image.GetWidth(), image.GetHeight(), image.GetData(),
            image.GetAlpha() if image.HasAlpha() else None)
        sni = SniTray(
            app_id="caster",
            title="Caster",
            tooltip="Caster",
            icon_pixmaps=[pixmap],
            menu_provider=self._sni_menu,
            on_activate=self.restore,
            on_select=self._sni_select,
            post=wx.CallAfter,
        )
        return sni if sni.start() else None

    def _sni_menu(self):
        items = []
        for index, (label, _handler) in enumerate(self.actions):
            if label == "-":
                items.append({"type": "separator"})
            else:
                items.append({"key": f"action:{index}",
                              "label": label.replace("&", "")})
        return items

    def _sni_select(self, key):
        if key.startswith("action:"):
            _label, handler = self.actions[int(key.split(":", 1)[1])]
            if handler is not None:
                handler()

    def is_available(self):
        if self._sni is not None:
            return self._sni.is_available()
        return self.IsIconInstalled()

    def dispose(self):
        if self._sni is not None:
            self._sni.dispose()
            self._sni = None
        else:
            self.RemoveIcon()
        self.Destroy()

    def CreatePopupMenu(self):
        menu = wx.Menu()
        for label, handler in self.actions:
            if label == "-":
                menu.AppendSeparator()
                continue
            item = menu.Append(wx.ID_ANY, label)
            self.Bind(wx.EVT_MENU, lambda e, h=handler: h(), item)
        return menu

    def restore(self) -> None:
        self.frame.Show()
        self.frame.Restore()
        self.frame.Raise()


# ---------------------------------------------------------------------------
# Cast dialog
# ---------------------------------------------------------------------------

class CastDialog(wx.Dialog):
    """Where to cast the computer or one window to: what the keyboard
    shortcuts open. It fills in while the search for devices runs."""

    def __init__(self, frame, windows: list | None, current: int) -> None:
        # A hidden parent would keep the dialog out of the window list.
        super().__init__(frame if frame.IsShown() else None,
                         title="Cast a window" if windows else "Cast this computer",
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.frame, self.windows = frame, windows or []
        self.labels: list = []
        box = wx.BoxSizer(wx.VERTICAL)
        self.window_list = None
        if windows:
            self.window_list = labelled(
                self, box, "&Window:",
                lambda p: wx.ListBox(p, choices=[title for _, title in windows]),
                proportion=1)
            ids = [xid for xid, _ in windows]
            self.window_list.SetSelection(ids.index(current) if current in ids else 0)
        self.device_list = labelled(
            self, box, "Cast to these &devices:",
            lambda p: wx.CheckListBox(p, choices=[]), proportion=1)
        row = wx.BoxSizer(wx.HORIZONTAL)
        self.cast = wx.Button(self, wx.ID_OK, "&Cast")
        self.cast.SetDefault()
        again = wx.Button(self, label="&Search again")
        stop = wx.Button(self, wx.ID_STOP, "S&top casting")
        stop.Enable(bool(frame._targets) and not frame._stop_flag)
        for button in (self.cast, again, stop, wx.Button(self, wx.ID_CANCEL, "Cancel")):
            row.Add(button, 0, wx.RIGHT, 8)
        box.Add(row, 0, wx.ALL, 8)
        self.SetSizerAndFit(box)
        self.SetMinSize(wx.Size(480, 380))
        self.SetSize(wx.Size(540, 460))
        if frame.IsShown():
            self.CentreOnParent()
        else:
            self.CentreOnScreen()
        again.Bind(wx.EVT_BUTTON, lambda e: frame.discover())
        stop.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.ID_STOP))
        self.Bind(wx.EVT_CHAR_HOOK, self._on_key)
        self.fill()
        (self.window_list or self.device_list).SetFocus()
        if caster_linux.IS_LINUX:
            wx.CallLater(200, caster_linux.focus_own_window, self.GetTitle())

    def _on_key(self, event) -> None:
        # GTK lists keep Enter for themselves.
        if (event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
                and isinstance(self.FindFocus(), wx.ListBox)):
            self.EndModal(wx.ID_OK)
        else:
            event.Skip()

    def fill(self) -> None:
        """Show the devices found so far, keeping what was chosen."""
        checked = {self.labels[i] for i in self.device_list.GetCheckedItems()}
        index = self.device_list.GetSelection()
        chosen = self.labels[index] if index != wx.NOT_FOUND else ""
        self.labels = sorted(self.frame.devices)
        self.device_list.Set([
            label if self.frame.devices[label].supports_video
            else label + ", sound only" for label in self.labels])
        for position, label in enumerate(self.labels):
            self.device_list.Check(position, label in checked)
        for label in (chosen, *self.frame.settings["last_devices"], *self.labels[:1]):
            if label in self.labels:
                self.device_list.SetSelection(self.labels.index(label))
                break
        self.cast.Enable(bool(self.labels))

    def devices(self) -> list:
        """The ticked devices, or the highlighted one when none is ticked."""
        picked = list(self.device_list.GetCheckedItems()) or [
            i for i in [self.device_list.GetSelection()] if i != wx.NOT_FOUND]
        return [self.frame.devices[self.labels[i]] for i in picked
                if self.labels[i] in self.frame.devices]

    def window(self) -> tuple:
        return self.windows[self.window_list.GetSelection()]


# ---------------------------------------------------------------------------
# Settings dialog
# ---------------------------------------------------------------------------

class SettingsDialog(wx.Dialog):
    """Preferences grouped into tabs so the dialog fits on any screen.

    Every control carries a visible label created immediately before it, and
    each tab keeps one column so tab order matches reading order.
    """

    def __init__(self, parent, settings, output_devices, input_devices) -> None:
        super().__init__(parent, title="Settings",
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.settings = settings
        self._outputs = output_devices or [("Default output", "")]
        self._inputs = input_devices or [("No microphone", "")]
        # A saved device that is unplugged stays listed: OK on any other
        # setting used to reset it to the default without a word.
        for key, pairs in (("capture_audio_device", self._outputs),
                           ("capture_mic_device", self._inputs)):
            saved = settings[key]
            if saved and saved not in [name for _, name in pairs]:
                pairs.append((f"{saved} (not connected)", saved))

        self.notebook = wx.Notebook(self)
        self.checks = {}

        # ---- Tab 1: General ----
        general_panel = wx.Panel(self.notebook)
        general_box = wx.BoxSizer(wx.VERTICAL)
        for key, label in (
                ("discover_on_launch", "Scan for &devices at startup"),
                ("reselect_last_device", "Reselect the &last device"),
                ("global_hotkeys", "System-&wide hotkeys"),
                ("minimise_to_tray", "Close to the &notification area"),
                ("auto_reconnect", "&Reconnect if a device drops"),
                ("speak_status", "Speak status through N&VDA")):
            check = wx.CheckBox(general_panel, label=label)
            check.SetValue(bool(settings[key]))
            general_box.Add(check, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
            self.checks[key] = check

        self.sleep = labelled(
            general_panel, general_box, "Sleep &timer in minutes (0 = off):",
            lambda p: wx.SpinCtrl(
                p, min=0, max=600,
                initial=int(settings["sleep_timer_minutes"])),
            border=10)
        general_box.AddSpacer(10)
        general_panel.SetSizer(general_box)
        self.notebook.AddPage(general_panel, "General")

        # ---- Tab 2: Capture & Audio ----
        capture_panel = wx.Panel(self.notebook)
        capture_box = wx.BoxSizer(wx.VERTICAL)
        quality_keys = list(QUALITY_PRESETS)
        self._quality_keys = quality_keys
        self.quality = labelled(
            capture_panel, capture_box, "Screen capture &quality:",
            lambda p: wx.Choice(
                p, choices=[QUALITY_PRESETS[k]["label"] for k in quality_keys]),
            border=10)
        current = settings["capture_quality"]
        self.quality.SetSelection(
            quality_keys.index(current) if current in quality_keys else 1)

        self.output = labelled(
            capture_panel, capture_box, "Capture sound &from:",
            lambda p: wx.Choice(p, choices=[d[0] for d in self._outputs]),
            border=10)
        self.output.SetSelection(self._index(self._outputs,
                                             settings["capture_audio_device"]))

        self.mic = labelled(
            capture_panel, capture_box, "Mix in &microphone:",
            lambda p: wx.Choice(p, choices=[d[0] for d in self._inputs]),
            border=10)
        self.mic.SetSelection(self._index(self._inputs,
                                          settings["capture_mic_device"]))

        self.offset = labelled(
            capture_panel, capture_box,
            "&Audio delay in ms (negative delays picture):",
            lambda p: wx.SpinCtrl(p, min=-2000, max=2000,
                                  initial=int(settings["av_offset_ms"])),
            border=10)
        capture_box.AddSpacer(10)
        capture_panel.SetSizer(capture_box)
        self.notebook.AddPage(capture_panel, "Capture & Audio")

        # ---- Tab 3: Devices ----
        devices_panel = wx.Panel(self.notebook)
        devices_box = wx.BoxSizer(wx.VERTICAL)
        # Values the Yamaha spec defines, with "leave alone" first so the
        # default changes nothing on a receiver the user has already set up.
        self._link_controls = ["", "speed", "standard", "stability"]
        self.link_control = labelled(
            devices_panel, devices_box, "MusicCast &link control:",
            lambda p: wx.Choice(p, choices=[
                "Leave as the receiver has it",
                "Speed (shallowest buffer, least delay)",
                "Standard",
                "Stability boost (deepest buffer)"]),
            border=10)
        self.link_control.SetSelection(
            self._pick(self._link_controls, settings["musiccast_link_control"]))

        self._link_delays = ["", "audio_sync", "balanced", "lip_sync"]
        self.link_delay = labelled(
            devices_panel, devices_box, "MusicCast link audio &delay:",
            lambda p: wx.Choice(p, choices=[
                "Leave as the receiver has it",
                "Audio sync (least delay)",
                "Balanced",
                "Lip sync (most delay)"]),
            border=10)
        self.link_delay.SetSelection(
            self._pick(self._link_delays,
                       settings["musiccast_link_audio_delay"]))

        for key, label in (
                ("musiccast_power_on", "Turn a &MusicCast receiver on to cast"),
                ("musiccast_restore_input",
                 "Put a MusicCast receiver back on its previous &input")):
            check = wx.CheckBox(devices_panel, label=label)
            check.SetValue(bool(settings[key]))
            devices_box.Add(check, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
            self.checks[key] = check

        self.seeds = labelled(
            devices_panel, devices_box,
            "&Sonos IPs on other subnets, comma separated:",
            lambda p: wx.TextCtrl(
                p, value=", ".join(settings["sonos_seed_ips"])),
            border=10)

        self.kodi_user = labelled(
            devices_panel, devices_box, "&Kodi username:",
            lambda p: wx.TextCtrl(p, value=settings["kodi_username"]),
            border=10)
        self.kodi_pass = labelled(
            devices_panel, devices_box, "Kodi &password:",
            lambda p: wx.TextCtrl(p, value=settings["kodi_password"],
                                  style=wx.TE_PASSWORD),
            border=10)
        devices_box.AddSpacer(10)
        devices_panel.SetSizer(devices_box)
        self.notebook.AddPage(devices_panel, "Devices")

        # The buttons belong to the dialog, not a tab panel, so they stay in
        # the dialog's own sizer and tab traversal.
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(self.notebook, 1, wx.ALL | wx.EXPAND, 8)
        buttons = self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
        outer.Add(buttons, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)
        self.SetSizer(outer)

        self.SetMinSize((480, 420))
        outer.Fit(self)
        self.CentreOnParent()
        self.notebook.SetFocus()

    @staticmethod
    def _index(pairs, value) -> int:
        for i, (_, name) in enumerate(pairs):
            if name == value:
                return i
        return 0

    @staticmethod
    def _pick(values: list, current) -> int:
        """Index of `current` in `values`, or 0 for anything unrecognised."""
        return values.index(current) if current in values else 0

    def apply(self) -> None:
        self.settings.update(
            musiccast_link_control=self._link_controls[
                max(self.link_control.GetSelection(), 0)],
            musiccast_link_audio_delay=self._link_delays[
                max(self.link_delay.GetSelection(), 0)],
            capture_quality=self._quality_keys[max(self.quality.GetSelection(), 0)],
            capture_audio_device=self._outputs[max(self.output.GetSelection(), 0)][1],
            capture_mic_device=self._inputs[max(self.mic.GetSelection(), 0)][1],
            av_offset_ms=int(self.offset.GetValue()),
            sleep_timer_minutes=int(self.sleep.GetValue()),
            sonos_seed_ips=[p.strip() for p in self.seeds.GetValue().split(",")
                            if p.strip()],
            kodi_username=self.kodi_user.GetValue().strip(),
            kodi_password=self.kodi_pass.GetValue(),
            **{key: bool(check.GetValue())
               for key, check in self.checks.items()})
