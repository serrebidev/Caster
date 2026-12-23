# Copyright (c) serrebidev and contributors
# This file is part of Caster
# SPDX-License-Identifier: MIT
"""Regression tests for the 2026-12-22 audit."""
from __future__ import annotations

import http.server
import os
import socket
import subprocess
import sys
import threading
import time
import types

import pytest

import caster
import caster_extras
import caster_ui
from caster import Device, MainFrame, TsSource, probe_media, youtube_id


@pytest.fixture
def serve():
    """serve({path: (content type, body)}) -> base URL, on loopback."""
    servers = []

    def start(pages):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                kind, body = pages[self.path]
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _wait(condition, seconds=5.0):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.01)
    return condition()


@pytest.mark.parametrize("url,expected", [
    ("http://radio.example/song.mp3?v=1700000000", None),
    ("https://x.example/a.mp4?rev=abcdef12", None),
    ("https://notyoutube.com/watch?v=dQw4w9WgXcQ", None),
    ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://m.youtube.com/watch?a=1&v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://www.youtube.com/live/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
])
def test_only_youtube_addresses_are_youtube_videos(url, expected):
    assert youtube_id(url) == expected


FINISHED = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n"
GROWING = FINISHED.replace(b"#EXT-X-ENDLIST\n", b"")
MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvod.m3u8\n"


@pytest.mark.parametrize("path,live", [
    ("/vod.m3u8", False), ("/live.m3u8", True), ("/master.m3u8", False)])
def test_a_finished_playlist_is_not_live(serve, path, live):
    """Called live, a finished video was reloaded each time it ended."""
    base = serve({"/vod.m3u8": ("audio/x-mpegurl", FINISHED),
                  "/live.m3u8": ("application/vnd.apple.mpegurl", GROWING),
                  "/master.m3u8": ("application/x-mpegurl", MASTER)})
    began = time.monotonic()
    probe = probe_media(base + path)
    assert (probe["is_live"], probe["is_audio"]) == (live, False)
    assert time.monotonic() - began < 2, "a short playlist was retried"


def test_an_m4a_is_audio(serve):
    body = b"\0\0\0\x1cftypM4A " + b"\0" * 2000
    base = serve({"/a": ("application/octet-stream", body)})
    assert probe_media(base + "/a")["mime"] == "audio/mp4"


def test_stopping_a_quiet_source_does_not_wait_for_it():
    """close() waits for the read in progress: Stop froze for 13.5 s."""
    listener = socket.create_server(("127.0.0.1", 0))
    clients = []

    def accept():
        client, _ = listener.accept()
        clients.append(client)
        client.recv(4096)
        client.sendall(b"HTTP/1.1 200 OK\r\n\r\n" + b"\x47" * 100)
    threading.Thread(target=accept, daemon=True).start()
    source = TsSource(f"http://127.0.0.1:{listener.getsockname()[1]}/1",
                      types.SimpleNamespace(write=lambda data: None))
    source.start()
    assert _wait(lambda: source._response is not None)
    time.sleep(0.2)                         # let the reader block
    began = time.monotonic()
    source.stop()
    assert time.monotonic() - began < 2
    for item in clients + [listener]:
        item.close()


@pytest.mark.parametrize("status,expected", [
    (types.SimpleNamespace(current_time=0, adjusted_current_time=25.0,
                           duration=150), 35),
    (types.SimpleNamespace(current_time=0, adjusted_current_time=900.0,
                           duration=150), 149),
])
def test_forward_counts_from_where_the_receiver_is_now(
        frame, monkeypatch, status, expected):
    """current_time stays at its last report, so Forward 10s went back."""
    seeks = []
    frame.cast = types.SimpleNamespace(
        media_controller=types.SimpleNamespace(
            status=status, seek=lambda position, *a, **k: seeks.append(position)))
    frame._casts = {"TV": frame.cast}
    frame.set_status = lambda *args, **kwargs: None
    frame._ui = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    frame.seek_relative(10)
    assert _wait(lambda: seeks)
    assert int(seeks[0]) == expected


def test_a_capture_that_opens_after_a_newer_one_is_stopped(frame, monkeypatch):
    """It kept running, with Stop unable to reach it."""
    gate = threading.Event()
    made, sent = [], []

    class Source:
        mime, container = "audio/wav", "wav"

        def __init__(self):
            self.stopped = False
            made.append(self)
            self.url = f"u{len(made)}"

        def start(self, verify=True):
            if self is made[0]:
                gate.wait(5)

        def stop(self):
            self.stopped = True

        def wait_for_media(self):
            pass
    dev = Device("sonos", "Kitchen", {"ip": "192.0.2.2"})
    frame.selected_devices = lambda: [dev]
    frame.stop_silent = lambda: None
    frame.settings = types.SimpleNamespace(note_device=lambda label: None)
    frame.set_status = lambda *args, **kwargs: None
    frame._ui = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    frame._capture_source = lambda *args: Source()
    frame._musiccast_prepare = lambda devices: None
    frame._group_musiccast = frame._group_sonos = lambda devices: devices
    frame._dispatch = lambda dev, url, *args, **kwargs: sent.append(url)
    monkeypatch.setattr(caster, "_find_ffmpeg", lambda: "ffmpeg")
    frame._cast_capture("first", audio_only=True)
    assert _wait(lambda: len(made) == 1)
    frame._cast_capture("second", audio_only=True)
    assert _wait(lambda: sent == ["u2"])
    gate.set()
    assert _wait(lambda: made[0].stopped)
    assert sent == ["u2"] and not made[1].stopped


def test_stop_does_not_wait_for_a_receiver_that_is_gone(frame, monkeypatch):
    release, stopped = threading.Event(), []

    def slow(url):
        release.wait(5)
        stopped.append(url)
    monkeypatch.setattr(caster, "upnp_stop", slow)
    frame.stream_task = frame._ffmpeg_proc = frame._file_server = None
    frame._relay_lock, frame._relays = threading.Lock(), []
    frame.current, frame._casts = None, {}
    frame._targets = [Device("upnp", "Amp", {"control_url": "u"})]
    began = time.monotonic()
    frame.stop_silent()
    assert time.monotonic() - began < 1
    release.set()
    frame._wait_stopping()                  # what the next cast does
    assert stopped == ["u"]


def test_two_televisions_with_one_name_are_both_listed(frame, monkeypatch):
    infos = {f"tv{n}": types.SimpleNamespace(
        addresses=[bytes([192, 0, 2, n])], port=8009,
        parsed_addresses=lambda *args, n=n: [f"192.0.2.{n}"],
        properties={b"fn": b"TV", b"id": f"{n:032x}".encode()})
        for n in (1, 2)}
    zc = types.SimpleNamespace(
        get_service_info=lambda type_, name, *args: infos[name])

    class Browser:
        def __init__(self, zc_, type_, listener=None, **kwargs):
            for name in infos:
                listener.add_service(zc_, type_, name)

        def cancel(self):
            pass
    monkeypatch.setattr(caster.zeroconf, "ServiceBrowser", Browser)
    monkeypatch.setattr(caster, "DISCOVER_SECONDS", 0.5)
    found = frame._scan_chromecast(zc)
    assert len({device.label for device in found.values()}) == 2


def test_microphone_names_are_read_as_utf8(monkeypatch):
    line = '[dshow] "Mikrofon (Logitech® für PC)" (audio)\n'.encode("utf-8")
    real = subprocess.run
    monkeypatch.setattr(caster_extras, "_find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: real(
        [sys.executable, "-c",
         f"import sys; sys.stderr.buffer.write({line!r})"], **kwargs))
    if sys.platform == "win32":
        assert "Mikrofon (Logitech® für PC)" in [
            name for _, name in caster_extras.list_input_devices()]


@pytest.mark.skipif(sys.platform != "win32", reason="NVDA is Windows only")
def test_the_nvda_library_is_found_and_shipped():
    """No release up to 0.5.38 had it, so NVDA was never told anything."""
    assert caster_ui.NvdaSpeaker()._dll is not None
    root = os.path.dirname(os.path.abspath(caster.__file__))
    with open(os.path.join(root, "caster.spec"), encoding="utf-8") as spec:
        assert "bin/nvdaControllerClient.dll" in spec.read()
