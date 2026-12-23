# Copyright (c) serrebidev and contributors
# This file is part of Caster
# SPDX-License-Identifier: MIT
"""Startup and receiver-freeze regressions, without external services."""
import types
import subprocess

import pytest

import caster


def test_unresponsive_encoder_drivers_have_one_startup_budget(monkeypatch):
    clock = [0.0]
    waits = []

    def hangs(cmd, **kwargs):
        waits.append(kwargs["timeout"])
        clock[0] += kwargs["timeout"]
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(caster, "_encoder_cache", None)
    monkeypatch.setattr(caster, "_find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(caster.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(caster.subprocess, "run", hangs)
    assert caster.pick_h264_encoder() == "libx264"
    assert sum(waits) <= caster.ENCODER_PROBE_BUDGET
    assert max(waits) <= caster.ENCODER_PROBE_TIMEOUT


def playlist(path, durations, target=2):
    lines = ["#EXTM3U", f"#EXT-X-TARGETDURATION:{target}",
             "#EXT-X-MEDIA-SEQUENCE:0"]
    for i, duration in enumerate(durations):
        lines += [f"#EXTINF:{duration},", f"seg{i:05d}.ts"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_fractional_framerate_can_start_with_three_segments(tmp_path, monkeypatch):
    relay = caster.HlsRelay("http://example.invalid/live.ts", codecs=["h264", "aac"])
    relay.root = str(tmp_path)
    path = tmp_path / "live.m3u8"
    playlist(path, [2.002] * 3)
    monkeypatch.setattr(caster.time, "sleep", lambda _: pytest.fail("unnecessary startup wait"))
    assert relay._prime(str(path), 3) is False


def test_prime_respects_the_declared_target_duration(tmp_path, monkeypatch):
    relay = caster.HlsRelay("http://example.invalid/live.ts", codecs=["h264", "aac"])
    relay.root = str(tmp_path)
    relay.proc = types.SimpleNamespace(poll=lambda: None)
    path = tmp_path / "live.m3u8"
    playlist(path, [2.002] * 3, target=3)
    waited = []

    def advance(_):
        waited.append(True)
        playlist(path, [2.002] * 5, target=3)

    monkeypatch.setattr(caster.time, "sleep", advance)
    assert relay._prime(str(path), 3) is False
    assert waited == [True]


def test_throttled_connection_is_rotated_during_startup(tmp_path, monkeypatch):
    relay = caster.HlsRelay("http://example.invalid/live.ts", codecs=["h264", "aac"], live=True)
    relay.root = str(tmp_path)
    relay.proc = types.SimpleNamespace(poll=lambda: None)
    relay._proc_born = 0
    path = tmp_path / "live.m3u8"
    playlist(path, [2.002])
    clock = [12.0]
    rotations = []

    def rotate():
        rotations.append(clock[0])
        playlist(path, [2.002] * 3)

    relay.ts_source = types.SimpleNamespace(rotate=rotate)
    monkeypatch.setattr(caster.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(caster.time, "sleep", lambda _: clock.__setitem__(0, clock[0] + 1))
    assert relay._prime(str(path), 3) is False
    assert rotations == [27.0]


def test_served_cushion_uses_the_ratchet_target(tmp_path):
    relay = caster.HlsRelay("http://example.invalid/live.ts", trail_seconds=0)
    relay.root = str(tmp_path)
    path = tmp_path / "live.m3u8"
    playlist(path, [10] * 3, target=10)
    relay.trailing_playlist()
    playlist(path, [2] * 20, target=2)
    body = relay.trailing_playlist().decode()
    assert "#EXT-X-TARGETDURATION:10" in body
    durations = [float(line.split(":")[1].rstrip(",")) for line in body.splitlines()
                 if line.startswith("#EXTINF:")]
    assert sum(durations) >= 30


@pytest.mark.parametrize("live,expected_wait", [(True, True), (False, False)])
def test_startup_cushion_counts_seconds_only_for_live_media(tmp_path, monkeypatch, live, expected_wait):
    relay = caster.HlsRelay("http://example.invalid/live.ts", codecs=["h264", "aac"],
                            live=live, startup_seconds=12)
    relay.root = str(tmp_path)
    relay.proc = types.SimpleNamespace(poll=lambda: None)
    path = tmp_path / "live.m3u8"
    playlist(path, [2.002] * 3)
    waits = []

    def advance(_):
        waits.append(True)
        playlist(path, [2.002] * 6)

    monkeypatch.setattr(caster.time, "sleep", advance)
    assert relay._prime(str(path), 3) is False
    assert bool(waits) is expected_wait


def test_cast_uses_buffer_only_for_its_own_live_relay(frame):
    url = "http://192.0.2.1:1234/live.m3u8"
    relay = types.SimpleNamespace(play_url=url, live=True)
    frame._relays = [relay]
    assert frame._cast_load_options(url) == {"current_time": 0}
    assert frame._cast_load_options("https://example.invalid/live.m3u8") == {}
    relay.live = False
    assert frame._cast_load_options(url) == {}


def test_long_gop_is_promoted_before_waiting_for_startup_cushion(tmp_path, monkeypatch):
    relay = caster.HlsRelay("http://example.invalid/live.ts", codecs=["h264", "aac"],
                            live=True, startup_seconds=16)
    relay.root = str(tmp_path)
    path = tmp_path / "live.m3u8"
    playlist(path, [7.5], target=8)
    monkeypatch.setattr(caster.time, "sleep", lambda _: pytest.fail("waited for more long GOPs"))
    assert relay._prime(str(path), 3) is True


@pytest.fixture
def watchdog(frame, monkeypatch):
    clock = [100.0]
    calls = []
    status = types.SimpleNamespace(player_state="BUFFERING", current_time=16.0,
                                   media_session_id=7, last_updated=0)

    def update_status():
        # A receiver that answers: every request brings a newer report.
        status.last_updated += 1

    mc = types.SimpleNamespace(status=status, update_status=update_status,
                               play_media=lambda *a, **kw: calls.append((a, kw)))
    cast = types.SimpleNamespace(media_controller=mc)
    frame._cast_live_loads["TV"] = (cast, "http://example.invalid/live.m3u8",
                                     "application/vnd.apple.mpegurl", "LIVE")
    frame._ensure_receiver = lambda _: None
    frame._await_playing = lambda *a: True
    frame._ui = lambda *a, **kw: None
    monkeypatch.setattr(caster.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(caster.threading, "Thread", lambda target, **kw:
                        types.SimpleNamespace(start=target))
    return frame, status, clock, calls


@pytest.mark.parametrize("state", ["BUFFERING", "PLAYING"])
def test_frozen_receiver_reloads_existing_media_with_cooldown(watchdog, state):
    frame, status, clock, calls = watchdog
    status.player_state = state
    frame._recover_live_casts()
    clock[0] += frame.CAST_STALL_TIMEOUT - 1
    frame._recover_live_casts()
    assert not calls
    clock[0] += 1
    frame._recover_live_casts()
    assert len(calls) == 1
    assert calls[0][0][0] == "http://example.invalid/live.m3u8"
    clock[0] += 1
    frame._recover_live_casts()
    assert len(calls) == 1


def test_an_unrefreshed_position_is_not_a_stall(watchdog):
    """Steady playback sends no updates; silence must not trigger a reload."""
    frame, status, clock, calls = watchdog
    status.player_state = "PLAYING"
    requests = []
    frame._cast_live_loads["TV"][0].media_controller.update_status = (
        lambda: requests.append(1))
    for _ in range(6):
        frame._recover_live_casts()
        clock[0] += 15
    assert requests
    assert not calls


def test_progress_pause_and_new_session_reset_freeze_detection(watchdog):
    frame, status, clock, calls = watchdog
    for i in range(4):
        status.current_time += 1
        clock[0] += 21
        frame._recover_live_casts()
    status.player_state = "PAUSED"
    clock[0] += 50
    frame._recover_live_casts()
    status.player_state = "BUFFERING"
    frame._recover_live_casts()
    clock[0] += 25
    status.media_session_id += 1
    frame._recover_live_casts()
    assert not calls


def test_stopped_frozen_load_is_not_restarted(watchdog):
    frame, status, clock, calls = watchdog
    frame._recover_live_casts()
    clock[0] += 21
    frame._ensure_receiver = lambda _: frame._cast_live_loads.clear()
    frame._recover_live_casts()
    assert not calls


def test_idle_recovery_is_rate_limited_and_uses_owned_relay_buffer(watchdog):
    frame, status, clock, calls = watchdog
    url = frame._cast_live_loads["TV"][1]
    frame._relays = [types.SimpleNamespace(play_url=url, live=True)]
    status.player_state = "IDLE"
    frame._recover_live_casts()
    assert calls[0][1]["current_time"] == 0
    clock[0] += frame.CAST_RECOVERY_INTERVAL - 1
    frame._recover_live_casts()
    assert len(calls) == 1
    clock[0] += 1
    frame._recover_live_casts()
    assert len(calls) == 2


def _served_target(body: str) -> int:
    return int(next(line.split(":", 1)[1] for line in body.splitlines()
                    if line.startswith("#EXT-X-TARGETDURATION:")))


def test_live_relay_advertises_a_target_that_holds_the_receiver_back(tmp_path):
    """Cast plays a live playlist about 3x TARGETDURATION behind its edge.

    Measured on RB Room with 2s segments: the receiver jumped past the
    startup cushion and sat 0.1-6s behind the newest segment, so a feed at
    0.87x froze it within minutes. The advertised target is the only lever
    that moves where it plays; segments stay 2s long.
    """
    relay = caster.HlsRelay("http://example.invalid/live.ts", live=True,
                            startup_seconds=16, trail_seconds=0)
    relay.root = str(tmp_path)
    playlist(tmp_path / "live.m3u8", [2.002] * 20)
    body = relay.trailing_playlist().decode()
    assert _served_target(body) == 6
    durations = [float(line.split(":")[1].rstrip(",")) for line in body.splitlines()
                 if line.startswith("#EXTINF:")]
    assert max(durations) <= 6        # RFC 8216: EXTINF never exceeds it


def test_finite_relay_keeps_the_encoder_target(tmp_path):
    relay = caster.HlsRelay("http://example.invalid/movie.ts", live=False,
                            startup_seconds=16, trail_seconds=0)
    relay.root = str(tmp_path)
    playlist(tmp_path / "live.m3u8", [2.002] * 20)
    assert _served_target(relay.trailing_playlist().decode()) == 2


def test_prime_waits_for_three_advertised_targets(tmp_path, monkeypatch):
    """The receiver refuses to start below 3x the target it is SHOWN."""
    relay = caster.HlsRelay("http://example.invalid/live.ts", codecs=["h264", "aac"],
                            live=True, startup_seconds=16)
    relay.root = str(tmp_path)
    relay.proc = types.SimpleNamespace(poll=lambda: None)
    path = tmp_path / "live.m3u8"
    playlist(path, [2.002] * 8)       # 16.0s: meets the cushion, not 3 x 6
    waits = []

    def advance(_):
        waits.append(True)
        playlist(path, [2.002] * 9)   # 18.0s

    monkeypatch.setattr(caster.time, "sleep", advance)
    assert relay._prime(str(path), 3) is False
    assert waits == [True]


def test_prime_can_be_cancelled_before_any_media(tmp_path):
    relay = caster.HlsRelay("http://example.invalid/live.ts", live=True)
    relay.root = str(tmp_path)
    with pytest.raises(RuntimeError, match="relay stopped while starting"):
        relay._prime(str(tmp_path / "live.m3u8"), 3)


class _Collect:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    def flush(self):
        pass

    def close(self):
        pass


def test_replayed_encoder_gets_the_tail_then_the_live_stream():
    """A re-primed encoder starts on history with no byte lost or doubled."""
    sink = caster._Sink()
    source = caster.TsSource("http://example.invalid/live.ts", sink)
    first = _Collect()
    sink.attach(first)
    source._forward(b"abcdef")
    second = _Collect()
    source.attach_with_replay(second, limit=4)
    source._forward(b"ghi")
    assert first.data == b"abcdef"
    assert second.data == b"cdefghi"


def test_a_channel_needing_keyframes_starts_that_way_next_time(monkeypatch):
    url = "http://example.invalid/needs-keyframes.ts"
    monkeypatch.setattr(caster.HlsRelay, "_keyframe_urls", set())
    assert not caster.HlsRelay(url, live=True).force_keyframes
    caster.HlsRelay._keyframe_urls.add(url)
    assert caster.HlsRelay(url, live=True).force_keyframes
    assert not caster.HlsRelay(url, live=False).force_keyframes


# ---------------------------------------------------------------------------
# Sonos reconnect watchdog (issue #5)
# ---------------------------------------------------------------------------

def _sonos_frame(frame, monkeypatch, state):
    dev = types.SimpleNamespace(kind="sonos", label="Play:3", name="Play:3",
                                key={"ip": "192.0.2.1"})
    frame._targets = [dev]
    frame._ui = lambda *a, **kw: None
    frame.set_status = lambda *a, **kw: None
    plays = []
    frame._play_sonos = lambda *a, **kw: plays.append(a)
    monkeypatch.setattr(caster, "sonos_transport_state", lambda ip: state)
    monkeypatch.setattr(caster.threading, "Thread",
                        lambda target, **kw: types.SimpleNamespace(
                            start=target))
    source = types.SimpleNamespace(url="http://192.0.2.2:9/live.wav",
                                   mime="audio/wav")
    return frame, source, plays


def test_a_sonos_that_stopped_on_its_own_is_reconnected(frame, monkeypatch):
    """Guards against issue #5: a Sonos that drops a live cast stayed
    stopped until the user cast again by hand (Ctrl+Alt+A)."""
    frame, source, plays = _sonos_frame(frame, monkeypatch, "STOPPED")
    frame._check_sonos_reconnect(source)
    assert len(plays) == 1
    # The retry cooldown stops every watchdog tick re-dispatching.
    frame._check_sonos_reconnect(source)
    assert len(plays) == 1


@pytest.mark.parametrize("state", ["PLAYING", "PAUSED_PLAYBACK",
                                   "TRANSITIONING", ""])
def test_a_sonos_not_stopped_is_left_alone(frame, monkeypatch, state):
    """A deliberate pause (PAUSED_PLAYBACK) must never be resumed."""
    frame, source, plays = _sonos_frame(frame, monkeypatch, state)
    frame._check_sonos_reconnect(source)
    assert not plays


class FakeReceiver:
    """A Chromecast that starts `lag` seconds behind and obeys its speed."""

    def __init__(self, clock, lag, dry_at=0.0, commands=8192):
        self.clock, self.lag, self.dry_at = clock, lag, dry_at
        self.rate, self.rates, self.dried = 1.0, [], 0
        self.status = types.SimpleNamespace(
            player_state="PLAYING", supported_media_commands=commands,
            adjusted_current_time=0.0, content_id="http://pc/live.mp4")
        self.app_id = caster.MainFrame.CAST_APP_ID
        self.asked = 0
        self.seen = clock[0]

    def update_status(self):
        self.asked += 1
        self.lag -= (self.clock[0] - self.seen) * (self.rate - 1.0)
        self.seen = self.clock[0]
        self.status.player_state = "PLAYING"
        if self.lag < self.dry_at:
            self.dried += 1
            self.lag += 0.8
            self.status.player_state = "BUFFERING"
        self.status.adjusted_current_time = self.clock[0] - self.lag

    def set_playback_rate(self, rate):
        self.rate = rate
        self.rates.append(rate)


def keep_close(monkeypatch, receiver, clock, seconds=120):
    src = types.SimpleNamespace(joined={"tv": 0.0}, url="http://pc/live.mp4")
    frame = types.SimpleNamespace(
        _sources=[src], _is_current=lambda session: clock[0] < seconds,
        **{name: getattr(caster.MainFrame, name) for name in (
            "CAPTURE_LAG", "CAPTURE_LAG_DRIFT", "CATCH_UP_RATE",
            "CATCH_UP_LIMIT", "CAST_APP_ID")})
    monkeypatch.setattr(caster.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(caster.time, "sleep",
                        lambda s: clock.__setitem__(0, clock[0] + s))
    caster.MainFrame._keep_close(frame, receiver, receiver, src, "tv", [])


def test_a_chromecast_left_for_another_app_is_not_taken_back(monkeypatch):
    clock = [0.0]
    tv = FakeReceiver(clock, 4.3)
    tv.app_id = "SomethingElse"
    keep_close(monkeypatch, tv, clock)
    assert tv.asked == 0 and tv.rates == []


def test_someone_elses_video_is_not_sped_up(monkeypatch):
    clock = [0.0]
    tv = FakeReceiver(clock, 4.3)
    tv.status.content_id = "http://phone/film.mp4"
    keep_close(monkeypatch, tv, clock)
    assert tv.rates == []


def test_a_chromecast_catches_up_with_the_screen_once(monkeypatch):
    clock = [0.0]
    tv = FakeReceiver(clock, 4.3)
    keep_close(monkeypatch, tv, clock)
    assert tv.rates == [1.2, 1.0]
    assert 1.2 < tv.lag <= caster.MainFrame.CAPTURE_LAG


def test_a_chromecast_that_runs_dry_gets_more_room(monkeypatch):
    clock = [0.0]
    tv = FakeReceiver(clock, 4.3, dry_at=1.9)
    keep_close(monkeypatch, tv, clock)
    assert tv.rate == 1.0
    assert tv.dried <= 2


def test_a_chromecast_without_speeds_is_left_alone(monkeypatch):
    clock = [0.0]
    tv = FakeReceiver(clock, 4.3, commands=15)
    keep_close(monkeypatch, tv, clock)
    assert tv.rates == []


def live_pcm(*chunks):
    """A LivePcm that has read `chunks` and whose capture goes on."""
    import threading
    pending, waiting, forever = list(chunks), threading.Event(), threading.Event()

    def read(_size):
        if pending:
            return pending.pop(0)
        waiting.set()
        forever.wait(5)
        return b""

    source = caster.LivePcm(read)
    assert waiting.wait(5)
    return source, forever


def test_live_airplay_sound_starts_at_the_newest_and_never_piles_up():
    import asyncio
    # Three seconds captured while the receiver was still connecting.
    frames = b"".join(i.to_bytes(4, "big") for i in range(3 * 44100))
    source, end = live_pcm(*[frames[i:i + 4096] for i in range(0, len(frames), 4096)])
    first = asyncio.run(source.readframes(352))
    assert len(first) == 352 * 4
    behind = 3 * 44100 - int.from_bytes(first[:4], "big")
    assert behind <= 0.25 * 44100
    end.set()


def test_live_airplay_sends_silence_while_waiting_and_ends_with_the_capture():
    import asyncio, time
    source, end = live_pcm()
    assert asyncio.run(source.readframes(352)) == bytes(352 * 4)
    end.set()
    deadline = time.monotonic() + 5
    while not source._ended and time.monotonic() < deadline:
        time.sleep(0.01)
    assert asyncio.run(source.readframes(352)) == b""


def test_only_a_live_capture_shortens_the_airplay_hold():
    import contextvars
    from pyatv.protocols.raop.protocols import StreamContext

    def hold(seconds):
        caster._airplay_hold.set(seconds)
        context = StreamContext()
        context.reset()
        return context.latency

    run = lambda s: contextvars.copy_context().run(hold, s)
    assert run(caster.AIRPLAY_LIVE_HOLD) == int(0.3 * 44100)
    assert run(0.0) == 22050 + 44100


def test_a_still_screen_still_fills_the_receivers_buffer():
    """Padding keeps the rate up, wherever the encoder's output is split."""
    import struct
    import caster_extras as ce

    def box(kind, body):
        return struct.pack(">I4s", 8 + len(body), kind) + body

    boxes = [box(b"ftyp", b"isom"), box(b"moov", b"")]
    for i in range(10):
        boxes += [box(b"moof", b"m" * 20), box(b"mdat", bytes([i]) * 50)]
    stream = b"".join(boxes)
    padder, out = ce.Mp4Padder(1000), b""
    for i in range(0, len(stream), 7):
        padder.waited += 0.05
        out += padder.feed(stream[i:i + 7])
    # A write the network held up for a minute asks for no filler.
    assert len(padder.feed(boxes[-1])) <= len(boxes[-1])
    kept, at, filler = [], 0, 0
    while at < len(out):
        size, kind = struct.unpack(">I4s", out[at:at + 8])
        if kind == b"free":
            filler += size
        else:
            kept.append(out[at:at + size])
        at += size
    assert kept == boxes            # nothing of the video changed
    assert filler and 0.9 <= len(out) / (padder.waited * 1000) <= 1.0
