# Copyright (c) serrebidev and contributors
# SPDX-License-Identifier: MIT
"""caster_linux.py, as far as it can be checked without a Linux desktop."""
import sys

import pytest

import caster_extras as ce
import caster_linux as cl


def graph(client=None, stream=None, channel="FL", linked=False):
    """A PipeWire dump with one playing program and our unconnected recorder."""
    def item(kind, number, **info):
        return {"id": number, "type": "PipeWire:Interface:" + kind, "info": info}
    objects = [
        item("Client", 1, props={"application.process.id": 500, **(client or {})}),
        item("Node", 2, props={"media.class": "Stream/Output/Audio",
                               "client.id": 1, **(stream or {})}),
        item("Node", 3, props={"node.name": "recorder"}),
        item("Port", 20, direction="output", props={"node.id": 2, "audio.channel": channel}),
        item("Port", 30, direction="input", props={"node.id": 3, "audio.channel": "FL"}),
        item("Port", 31, direction="input", props={"node.id": 3, "audio.channel": "FR"}),
    ]
    if linked:
        objects.append(item("Link", 40, **{"output-port-id": 20, "input-port-id": 30}))
    return objects


def test_a_stream_of_the_window_is_linked_once():
    assert cl.missing_links(graph(), {500: "app"}, {}, "recorder") == [(20, 30)]
    assert cl.missing_links(graph(linked=True), {500: "app"}, {}, "recorder") == []


def test_a_mono_stream_goes_to_both_sides():
    assert cl.missing_links(graph(channel="MONO"), {500: "app"}, {}, "recorder") == [
        (20, 30), (20, 31)]


def test_other_programs_and_recordings_are_left_out():
    assert cl.missing_links(graph(), {501: "app"}, {}, "recorder") == []
    recording = graph(stream={"media.class": "Stream/Input/Audio"})
    assert cl.missing_links(recording, {500: "app"}, {}, "recorder") == []


def test_a_sandboxed_program_needs_its_name_to_match_too():
    """Inside a Flatpak every program is pid 2 or so."""
    objects = graph(client={"application.process.id": 2,
                            "application.process.binary": "a-long-program-name"})
    assert cl.missing_links(objects, {900: "x"}, {2: "a-long-program-"}, "recorder")
    assert not cl.missing_links(objects, {900: "x"}, {2: "other"}, "recorder")


def test_the_screen_stream_is_refused_without_its_secret():
    import types
    import urllib.error
    import urllib.request
    source = ce.ScreenSource(container="wav")
    source.tap = types.SimpleNamespace(start=lambda: None, stop=lambda: None)
    source.pump = lambda write: write(b"sound")
    url = source.start()
    port = url.split(":")[2].split("/")[0]
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{port}/live.wav")
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(request, timeout=5)
        good = f"http://127.0.0.1:{port}/{source.token}/live.wav"
        with urllib.request.urlopen(good, timeout=5) as reply:
            assert reply.read(5) == b"sound"
    finally:
        source.stop()


@pytest.mark.skipif(not cl.IS_LINUX, reason="Linux")
def test_servers_and_searches_use_the_ports_the_firewall_allows():
    import http.server
    import socket
    server = ce.http_server(http.server.BaseHTTPRequestHandler)
    with server, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        cl.bind_udp(sock, "")
        assert server.server_address[1] in cl.PORTS
        assert sock.getsockname()[1] in cl.PORTS
        first, second = cl.airplay_port(), cl.airplay_port()
        assert first != second and {first, second} <= set(cl.PORTS)


@pytest.mark.skipif(not cl.IS_LINUX, reason="Linux")
def test_a_second_start_hands_its_request_over(monkeypatch, tmp_path):
    import queue
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert not cl.hand_over("screen")
    got = queue.Queue()
    with cl.claim_instance() as server:
        cl.serve_requests(server, got.put)
        assert cl.hand_over("window 77")
        assert got.get(timeout=5) == "window 77"
        # While it closes it takes no more: the next start opens its own window.
        cl.release_instance(server)
        assert not cl.hand_over("screen")
        with cl.claim_instance() as following:
            cl.serve_requests(following, got.put)
            assert cl.hand_over("screen")
            assert got.get(timeout=5) == "screen"
            cl.release_instance(following)


@pytest.mark.skipif(sys.platform == "darwin", reason="no capture on macOS")
def test_linux_grabs_the_screen_or_one_window(monkeypatch):
    monkeypatch.setattr(cl, "IS_LINUX", True)
    monkeypatch.setenv("DISPLAY", ":7")
    whole = ce.ScreenSource()._video_input()
    assert whole[-2:] == ["-i", ":7"] and "-window_id" not in whole
    one = ce.ScreenSource(hwnd=99)._video_input()
    assert one[one.index("-window_id") + 1] == "99"


def test_avahi_output_becomes_services():
    """Names and texts with special characters, and IPv6 twins left out."""
    kind = "_googlecast._tcp.local."
    line = (r'=;wlan0;IPv4;R\038B\032\226\128\153s;_googlecast._tcp;local;'
            r'tv.local;192.0.2.7;8009;"id=ab" "fn=Kid\195\169 \"TV\"; big" "md="')
    output = "\n".join(["+;wlan0;IPv4;x;_googlecast._tcp;local", line,
                        line.replace("IPv4", "IPv6"), "Failed to resolve"])
    info, = cl.parse_avahi(output, kind)
    assert info.name == "R&B \u2019s." + kind
    assert (ce.mdns_host(info), info.port) == ("192.0.2.7", 8009)
    assert info.properties[b"fn"].decode() == 'Kid\u00e9 "TV"; big'


def test_every_control_of_the_cast_dialog_has_its_own_alt_key():
    """Two controls with one key only take turns getting the focus."""
    import inspect
    import re
    from caster_ui import CastDialog
    keys = re.findall(r'"[^"&\n]*&(\w)[^"\n]*"', inspect.getsource(CastDialog.__init__))
    assert len(keys) == 5 and len({key.lower() for key in keys}) == 5
