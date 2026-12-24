# Copyright (c) serrebidev and contributors
# This file is part of Caster
# SPDX-License-Identifier: MIT
"""Caster — send any URL, screen, or system audio to a Chromecast,
UPnP/DLNA renderer, or AirPlay device.

NVDA-friendly wx GUI. One asyncio loop runs on a daemon thread and owns
all pyatv (AirPlay) work; PyChromecast is synchronous and is called from
worker threads.

Usage: py caster.py
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import functools
import http.server
import io
import mimetypes
import os
import math
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import urllib.error
import urllib.parse
import uuid as uuidlib
from dataclasses import replace
from typing import Any, Optional

import wx

from about_dialog import report_issue, serrebi_links, show_about

import pychromecast
import pyatv
import zeroconf
from pyatv.const import PairingRequirement, Protocol
from pyatv.storage.file_storage import FileStorage
from pychromecast.const import CAST_TYPE_CHROMECAST
from pychromecast.controllers.media import METADATA_TYPE_MUSICTRACK
from pychromecast.controllers.youtube import YouTubeController
from pychromecast.models import CastInfo, HostServiceInfo

try:
    import yt_dlp
except ImportError:
    yt_dlp = None  # type: ignore[assignment]


def _srptools_compat() -> None:
    """Let pyatv 0.18.0 open RAOP sessions with srptools 2.0.

    srptools 2.0 (2026-10-26) made SRPClientSession's private key
    keyword-only, and pyatv 0.18.0 passes it positionally: every AirPlay
    stream died with "SRPClientSession.__init__() takes 2 positional
    arguments but 3 were given" on any fresh install, release builds too.
    shortcut: wraps the client session only, the part Caster uses; drop it
    once a pyatv release passes private= itself (postlund/pyatv PR 2947).
    """
    import inspect
    import srptools
    from pyatv.auth import hap_srp
    from pyatv.protocols.airplay import srp
    param = inspect.signature(srptools.SRPClientSession).parameters.get(
        "private")
    if param is None or param.kind is not param.KEYWORD_ONLY:
        return

    class _Session(srptools.SRPClientSession):
        def __init__(self, context, private="", **kwargs):
            super().__init__(context, private=private, **kwargs)

    for module in (hap_srp, srp):
        if getattr(module, "SRPClientSession", None) is srptools.SRPClientSession:
            module.SRPClientSession = _Session


try:
    _srptools_compat()
except Exception:
    pass        # a pyatv that moved these modules has its own fix

import contextvars

from pyatv.protocols import raop as _raop
from pyatv.protocols.raop.audio_source import AudioSource
from pyatv.protocols.raop.protocols import StreamContext

#: Seconds an AirPlay receiver holds sound before playing it. pyatv always
#: asks for 1.5. PipeWire's own AirPlay output asks for 0.25.
AIRPLAY_LIVE_HOLD = 0.3
_airplay_hold = contextvars.ContextVar("caster_airplay_hold", default=0.0)


def _airplay_live_compat() -> None:
    """Teach pyatv a short hold and a source that is already raw sound."""
    reset, open_source = StreamContext.reset, _raop.open_source

    def reset_with_hold(self) -> None:
        reset(self)
        if _airplay_hold.get():
            self.latency = int(_airplay_hold.get() * self.sample_rate)

    async def open_any(source, *args):
        if isinstance(source, AudioSource):
            return source
        return await open_source(source, *args)

    StreamContext.reset, _raop.open_source = reset_with_hold, open_any


_airplay_live_compat()


class LivePcm(AudioSource):
    """A live capture for AirPlay that never lets sound pile up.

    The usual way is FLAC through three buffers measured in bytes. Speech is
    a few kilobytes a second in FLAC, so those held seconds of it, and all
    that was captured while the receiver connected stayed in the way too.
    """

    sample_rate, channels, sample_size, duration = 44100, 2, 2, 0
    FRAME = 4
    KEEP = int(0.08 * 44100) * FRAME        # what is left after a trim
    MOST = int(0.25 * 44100) * FRAME        # more than this is trimmed

    def __init__(self, read) -> None:
        self._read = read
        self._data = bytearray()
        self._lock = threading.Lock()
        self._ended = False
        self._started = False
        threading.Thread(target=self._fill, daemon=True,
                         name="airplay-live").start()

    def _fill(self) -> None:
        try:
            while chunk := self._read(4096):
                with self._lock:
                    self._data += chunk
                    self._trim(self.MOST)
        except (OSError, ValueError):
            pass            # the pipe was closed under the read: stopped
        self._ended = True

    def _trim(self, most: int) -> None:
        if len(self._data) > most:
            extra = len(self._data) - self.KEEP
            del self._data[:extra - extra % self.FRAME]

    async def readframes(self, nframes: int) -> bytes:
        wanted = nframes * self.FRAME
        with self._lock:
            if not self._started:
                self._started = True
                self._trim(self.KEEP)
            if len(self._data) >= wanted:
                frames = bytes(self._data[:wanted])
                del self._data[:wanted]
                return frames
        # Nothing yet: silence keeps the receiver's clock going.
        return self.NO_FRAMES if self._ended else bytes(wanted)

    async def get_metadata(self):
        return _raop.MediaMetadata()


import caster_extras as ce
import caster_linux
from caster_extras import (
    list_windows,
    window_pid,
    ProcessAudioError,
    list_output_devices,
    list_input_devices,
    ScreenSource,
    upnp_discover,
    upnp_play,
    upnp_stop,
    upnp_set_volume,
    FileServer,
    mdns_host,
    upnp_host,
    _no_window_creationflags,
)

from caster_config import Settings, preset
from caster_metadata import TrackMetadata, read_local_track
from caster_devices import (
    kodi_discover,
    kodi_pause,
    kodi_play,
    kodi_set_volume,
    kodi_stop,
    looks_like_sonos,
    roku_discover,
    roku_key,
    roku_play,
    roku_stop,
    sonos_discover,
    sonos_group,
    sonos_play,
    sonos_set_volume,
    yxc_available,
    yxc_set_input,
    yxc_set_power,
    yxc_set_volume,
    yxc_set_mute,
    yxc_get_volume,
    yxc_volume_db,
    yxc_current_input,
    yxc_status,
    yxc_set_link_control,
    yxc_set_link_audio_delay,
    musiccast_discover_at,
    musiccast_group,
    musiccast_ungroup,
    sonos_stop,
    sonos_transport_state,
)
from caster_radio import radio_candidate, read_station_metadata
from caster_ui import (
    CastDialog,
    HotkeyManager,
    NvdaSpeaker,
    SettingsDialog,
    TrayIcon,
    labelled,
)
import caster_update

APP_TITLE = "Caster"
CAN_CAPTURE = sys.platform == "win32" or caster_linux.IS_LINUX
CAPTURE_UNSUPPORTED = "Screen, window and system audio casting need Windows or Linux."
APP_VERSION = "0.6.4"

#: Diagnostic timeline, off unless CASTER_TRACE names a file. Buffering is a
#: timing problem and timing problems are invisible from a status bar, so this
#: records what happened and when: every probe, every encoder, every state the
#: receiver reported. Costs one environment lookup when it is off.
_TRACE_PATH = os.environ.get("CASTER_TRACE", "")
_trace_lock = threading.Lock()
_trace_t0 = time.monotonic()


_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+")


def _redact_urls(text: str) -> str:
    """Strip source URLs out of anything that may be written down.

    An IPTV URL carries the subscription's username and password in its own
    path. ffmpeg names its input in most of its errors, so a diagnostic that
    quotes ffmpeg verbatim would publish those credentials into a trace file.
    """
    return _URL_RE.sub("<source>", text)


def trace(event: str, detail: str = "") -> None:
    if not _TRACE_PATH:
        return
    line = (f"{time.monotonic() - _trace_t0:8.2f}s  "
            f"{threading.current_thread().name:22} {event:26} {detail}\n")
    try:
        with _trace_lock:
            with open(_TRACE_PATH, "a", encoding="utf-8") as handle:
                handle.write(line)
    except OSError:
        pass

#: How long each discovery protocol listens for replies. SSDP and mDNS
#: answer over a few seconds rather than at once, so this is the floor on
#: how quick a scan can be -- and, because the protocols now run in
#: parallel, very nearly the whole cost of one.
DISCOVER_SECONDS = 5

YT_ID_RE = re.compile(
    r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{6,})"
)


def youtube_id(url: str) -> Optional[str]:
    try:
        host = (urllib.parse.urlsplit(
            url if "://" in url else "//" + url).hostname or "").lower()
    except ValueError:
        return None
    # `song.mp3?v=1700000000` is a cache-buster, not a video id.
    if not re.fullmatch(r"(.+\.)?(youtube(-nocookie)?\.com|youtu\.be)", host):
        return None
    m = YT_ID_RE.search(url)
    return m.group(1) if m else None


def url_path(url: str) -> str:
    """The URL with its query and fragment removed."""
    return url.split("?")[0].split("#")[0]


def guess_mime(url: str) -> str:
    mt, _ = mimetypes.guess_type(url_path(url))
    if mt:
        return mt
    if "aac" in url.lower():
        return "audio/aac"
    # Nothing in the URL says what this is. Radio streams are the common
    # extension-less case, so audio is the useful guess -- but it is only a
    # guess, which is why probe_media leaves is_audio unknown rather than
    # treating it as a fact. See the fallback branch there.
    return "audio/mpeg"


def roku_mime(url: str) -> str:
    """The media type to tell Roku Media Player for a plain URL.

    Roku has to be told the format up front. Defaulting every URL to MP4 sent
    HLS playlists and audio links to its video player labelled as MP4.
    """
    path = url_path(url).lower()
    if path.endswith((".m3u8", ".m3u")):
        return "application/vnd.apple.mpegurl"
    mt, _ = mimetypes.guess_type(path)
    if mt in ("audio/x-wav", "audio/wave"):
        return "audio/wav"
    if mt and mt.startswith("audio/"):
        return mt
    return "video/mp4"


# Content-Type prefixes mapped to (mime, is_audio) for extension-less URLs
# (IPTV portals, provider VOD links, etc.).
_CT_VIDEO = {"video/mp4", "video/webm", "video/mp2t", "video/mpeg",
             "video/x-matroska", "video/quicktime", "video/x-msvideo"}
_CT_AUDIO = {"audio/mpeg", "audio/aac", "audio/aacp", "audio/mp4", "audio/x-m4a",
             "audio/ogg", "audio/flac", "audio/x-flac", "audio/wav", "audio/x-wav"}


#: Bytes read to identify a stream. Enough to find the packet stride several
#: times over even when the response begins mid-packet.
PROBE_BYTES = 2048
#: URL inspection selects a safe transport path, but must not turn five
#: individual socket timeouts into a minute of silence before playback starts.
PROBE_ATTEMPT_TIMEOUT = 3.0
PROBE_TOTAL_TIMEOUT = 8.0


def _looks_like_mpegts(head: bytes) -> bool:
    """Whether these bytes are really MPEG-TS.

    The sync byte is 0x47, which is also ASCII "G", so on its own it says
    almost nothing: a text file, a subtitle or a GIF starting with that
    letter all pass it. What identifies the format is the byte repeating at
    the packet stride -- every 188 bytes, or every 192 for M2TS.

    The stride is what to look for, but NOT at byte 0. A live server does not
    owe anyone a packet boundary: the stream is joined mid-flight, so byte 0
    is wherever the connection happened to land. Demanding the sync byte
    there misread one provider's live channels about a third of the time --
    as audio/mpeg, off a chance 0xff 0xfb pair in the payload -- and a live
    channel misread as VOD loses the piped reader, the replay dedupe and the
    under-feed rotation all at once. That was an encoder restarting 26 times
    in 70 seconds against a server which then refused it outright.

    So find an offset whose stride repeats. Four consecutive hits is not a
    coincidence any text or image will produce, and too few bytes to prove a
    stride stays an unproven claim rather than a generous one.
    """
    # An aligned buffer proves itself at byte 0 with one stride, which is
    # all a short local file can offer and what this has always accepted.
    if head.startswith(b"G"):
        if len(head) >= 189 and head[188] == 0x47:
            return True                 # 188-byte packets
        if len(head) >= 193 and head[192] == 0x47:
            return True                 # M2TS
    # A mid-packet start has to be searched for, so it is held to more
    # proof: scanning every offset makes a two-hit coincidence far too
    # cheap (about 1 in 340 on random bytes), while four is out of reach.
    for stride in (188, 192):
        for start in range(1, stride):
            if start + 3 * stride >= len(head):
                break
            if all(head[start + n * stride] == 0x47 for n in range(4)):
                return True
    return False


#: Longest segment a portal's own HLS playlist may contain before Caster
#: serves the channel through its own relay instead. A receiver that reaches
#: the live edge waits for the next segment to finish, so segment length is
#: the worst-case stall, and the relay's own segments are hls_time long (2s).
#: Measured 2026-09-08 on one portal: three channels' native playlists ran
#: 9.9-16.7s per segment against a 6-segment window, one of them advertising
#: TARGETDURATION 17 then 12, while the relay served the same channel in
#: steady 2.00s segments. 8s sits above ordinary practice (6s is the usual
#: convention, and Apple's authoring guidance recommends it) and below every
#: one of those, so a portal that builds its playlist normally is still
#: preferred and one that cannot be played smoothly is not.
NATIVE_HLS_SEGMENT_LIMIT = 8.0


def _native_hls_url(url: str) -> Optional[str]:
    """Validate a live IPTV portal's sibling HLS feed before remuxing TS.

    Some portals replay buffered TS whenever a connection is reopened. Their
    HLS endpoint supplies stable sequence numbers instead. Only try the
    numeric channel URL convention, and keep the TS fallback for everything
    that does not return an actual live media playlist.

    Preferring that feed is worth it only while it plays better than what the
    relay would build. TsSource now hides the replay this preference was
    introduced to dodge, so a portal playlist whose segments are long enough
    to stall the receiver has nothing left to offer over the relay.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if not re.fullmatch(r"/(?:live/)?[^/]+/[^/]+/\d+\.ts", parts.path,
                        flags=re.IGNORECASE):
        return None
    candidate = urllib.parse.urlunsplit(parts._replace(path=parts.path[:-3] + ".m3u8"))
    try:
        req = urllib.request.Request(candidate, headers={"User-Agent": "caster/1.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            body = response.read(65537)
        if len(body) > 65536:
            return None
        lines = body.decode("utf-8-sig").splitlines()
        if (lines and lines[0] == "#EXTM3U"
                and any(line.startswith("#EXT-X-TARGETDURATION:") for line in lines)
                and any(line.startswith("#EXTINF:") for line in lines)
                and any(line and not line.startswith("#") for line in lines)
                and "#EXT-X-ENDLIST" not in lines):
            # Judge the durations it actually lists, not the TARGETDURATION
            # it advertises: that tag has been seen both understating the
            # segments below it and changing between reloads.
            longest = 0.0
            for line in lines:
                if line.startswith("#EXTINF:"):
                    try:
                        longest = max(longest, float(
                            line.split(":", 1)[1].split(",")[0]))
                    except ValueError:
                        return None    # unparsable playlist; use the relay
            if longest > NATIVE_HLS_SEGMENT_LIMIT:
                return None
            return candidate
    except (OSError, ValueError, UnicodeError):
        pass
    return None


def _hls_is_live(url: str) -> bool:
    """Whether an HLS playlist is still growing. Unreadable counts as live.

    A finished playlist ends with ENDLIST. A master playlist never does, so
    its first variant is what answers.
    """
    try:
        for _ in range(2):
            req = urllib.request.Request(
                url, headers={"User-Agent": "caster/1.0"})
            with urllib.request.urlopen(
                    req, timeout=PROBE_ATTEMPT_TIMEOUT) as response:
                text = response.read(4 << 20).decode("utf-8", "replace")
                url = response.geturl()
            if "#EXT-X-STREAM-INF" not in text:
                return "#EXT-X-ENDLIST" not in text
            url = urllib.parse.urljoin(url, next(
                line.strip() for line in text.splitlines()
                if line.strip() and not line.startswith("#")))
    except Exception:
        pass
    return True


def probe_media(url: str) -> dict:
    """Probe a URL for content type, audio-ness and live-ness.

    Magic bytes win over headers: IPTV servers lie about Content-Type
    (e.g. video/mp4 for raw MPEG-TS). Reads 193 bytes so both 188-byte TS
    and 192-byte M2TS sync patterns are visible.
    """
    result = {"url": url, "mime": guess_mime(url), "is_audio": None,
              "is_live": False}
    if not url.lower().startswith(("http://", "https://")):
        # Local file: decide from extension + magic bytes directly.
        path = url
        mt, _ = mimetypes.guess_type(path)
        if os.path.splitext(path)[1].lower() == ".wav":
            mt = "audio/wav"
        mime = mt or "application/octet-stream"
        result["mime"] = mime
        result["is_audio"] = mime.startswith("audio/")
        result["is_live"] = False
        try:
            with open(path, "rb") as f:
                head = f.read(PROBE_BYTES)
            # One sync byte proves nothing: 0x47 is also ASCII "G", so a
            # local file that merely begins with that letter was being
            # sent down the live-remux path. Confirm the packet stride,
            # exactly as the HTTP branch does.
            if _looks_like_mpegts(head):
                result["mime"], result["is_audio"], result["is_live"] = \
                    "video/mp2t", False, False
        except OSError:
            pass
        return result
    req = urllib.request.Request(url, headers={"User-Agent": "caster/1.0",
                                               "Range": f"bytes=0-{PROBE_BYTES - 1}"})
    # One sample decides whether this is treated as a live channel, and that
    # is too much weight for a single reply from a load-balanced CDN. One
    # provider answers the same URL from several nodes, and some of them
    # return HTTP 200 with a zero-byte body or a 503: measured 2026-09-08,
    # three of six requests were unusable. An empty body has no magic bytes,
    # so the lying Content-Type wins, is_live goes False, and the channel
    # loses the piped reader, the replay dedupe and the under-feed rotation
    # in one go -- an encoder restarting 26 times in 70 seconds. Ask again
    # instead of believing an answer that told us nothing.
    ct = ""
    head = b""
    headers = {}
    deadline = time.monotonic() + PROBE_TOTAL_TIMEOUT
    for attempt in range(5):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with urllib.request.urlopen(
                    req, timeout=min(PROBE_ATTEMPT_TIMEOUT, remaining)) as r:
                body = r.read(PROBE_BYTES)
                body_ct = (r.headers.get("Content-Type")
                           or "").split(";")[0].strip().lower()
                body_headers = {k.lower(): v for k, v in r.headers.items()}
        except Exception:
            body, body_ct, body_headers = b"", "", {}
        if len(body) > len(head):
            head, ct, headers = body, body_ct, body_headers
        # Enough bytes to prove a packet stride is enough to decide on, and
        # a URL that really is not MPEG-TS answers in full first time, so
        # this costs one request for everything that is working.
        # A playlist is complete however short it is: retrying a 200-byte
        # one spent 4.5 s of sleeps before every such cast.
        if len(head) >= 3 * 188 + 1 or b"#EXTM3U" in head[:16]:
            break
        if attempt < 4:
            # 503s arrive in clusters, but a retry has no value once the
            # bounded probe budget is exhausted.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.3 * 2 ** attempt, remaining))
    if (ct in ("application/vnd.apple.mpegurl", "application/x-mpegurl")
            or (b"#EXTM3U" in head[:16] and b"#EXT-X-" in head)):
        # The body counts too: plenty of servers call HLS audio/x-mpegurl.
        result["mime"] = "application/vnd.apple.mpegurl"
        result["is_audio"] = False
        # A finished video called live was reloaded by the watchdog each time
        # it ended: it looped on RB Room until Stop.
        result["is_live"] = _hls_is_live(url)
        return result
    is_audio = None
    if _looks_like_mpegts(head):
        # MPEG-TS sync bytes: live IPTV channel, whatever the header claims
        is_audio, mime = False, "video/mp2t"
    elif head.startswith(b"ID3") or head.startswith(b"\xff\xfb") or head.startswith(b"\xff\xf3"):
        is_audio, mime = True, "audio/mpeg"
    elif head.startswith(b"OggS"):
        is_audio, mime = True, "audio/ogg"
    elif head.startswith(b"fLaC"):
        is_audio, mime = True, "audio/flac"
    elif head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        is_audio, mime = True, "audio/wav"
    elif head[4:8] == b"ftyp":
        # An .m4a is an MP4 with no picture; an amplifier refuses video/mp4.
        is_audio = (head[8:12] in (b"M4A ", b"M4B ")
                    or ct in ("audio/mp4", "audio/x-m4a"))
        mime = "audio/mp4" if is_audio else "video/mp4"
    elif ct in _CT_AUDIO:
        is_audio, mime = True, ct
    elif ct in _CT_VIDEO:
        is_audio, mime = False, ct
    else:
        mime = result["mime"]
        is_audio = mime.startswith("audio/")

    result["mime"] = mime
    result["is_audio"] = is_audio
    # MPEG-TS over HTTP is a live channel (segmented streams aside);
    # true VOD responses report Content-Length.
    result["is_live"] = mime == "video/mp2t"
    if is_audio and head:
        # Internet radio: Icecast and SHOUTcast send icy- headers, and a live
        # stream has no length to give, while a file answers the Range request
        # with Content-Range or at least Content-Length. Radio read as a file
        # ended as "Finished." at its first server drop on AirPlay and was
        # never covered by Chromecast's live recovery.
        result["is_live"] = (any(k.startswith("icy-") for k in headers)
                             or not (headers.get("content-range")
                                     or headers.get("content-length")))
    if not head and not ct:
        # Every attempt failed, so nothing above was measured -- `mime` is
        # guess_mime()'s reading of the URL, and for an extensionless portal
        # URL that guess is audio/mpeg out of thin air. Calling a stream VOD
        # on no evidence is the expensive mistake: it drops the piped reader,
        # the replay dedupe and the under-feed rotation, and the plain path
        # then restarted an encoder 26 times in 70 seconds. Treating it as
        # live only turns those protections on. The cost of being wrong the
        # other way is a finite asset getting reconnect handling it does not
        # need, which is survivable; this is not.
        result["is_live"] = True
    return result


def _no_window_kwargs() -> dict:
    """kwargs that keep any spawned subprocess fully windowless on Windows
    (no console flash, no taskbar entry, non-interactive)."""
    import sys
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        return {
            "startupinfo": si,
            "creationflags": _no_window_creationflags(),
        }
    return {"env": caster_linux.child_env()} if caster_linux.IS_LINUX else {}


def _find_ffmpeg() -> str:
    """Locate ffmpeg: bundled (frozen exe) first, PATH, then winget."""
    import shutil
    import sys
    if getattr(sys, "frozen", False):
        bundled = os.path.join(os.path.dirname(sys.executable), "ffmpeg.exe")
        if os.path.exists(bundled):
            return bundled
    found = shutil.which("ffmpeg")
    if found:
        return found
    import glob
    for pattern in (
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*FFmpeg*\**\bin\ffmpeg.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*ffmpeg*\**\bin\ffmpeg.exe"),
    ):
        for hit in glob.glob(pattern, recursive=True):
            return hit
    raise FileNotFoundError("ffmpeg.exe not found next to the app, on PATH, or in winget packages")


_ENC_CANDIDATES = ("h264_qsv", "h264_amf", "h264_nvenc", "h264_mf", "libx264")
_encoder_cache: Optional[str] = None
_encoder_lock = threading.Lock()
ENCODER_PROBE_TIMEOUT = 2.5
ENCODER_PROBE_BUDGET = 8.0


def pick_h264_encoder() -> str:
    """Pick the fastest working H.264 encoder by timing a 2s 720p encode.
    Chain order alone lies (nvenc beats mf in toy tests but crawls on some
    boxes); and a tiny test lies the other way (libx264 wins toy tests but
    cannot sustain live). Real-size timing + realtime requirement does not.
    Result is cached."""
    global _encoder_cache
    if _encoder_cache:
        return _encoder_cache
    # A capture warms this while the receiver launches, and the stream's own
    # connection may ask at the same moment: one probe, not two.
    with _encoder_lock:
        if _encoder_cache:
            return _encoder_cache
        return _pick_h264_encoder_locked()


def _pick_h264_encoder_locked() -> str:
    global _encoder_cache
    ff = _find_ffmpeg()
    results = {}
    deadline = time.monotonic() + ENCODER_PROBE_BUDGET
    for enc in _ENC_CANDIDATES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        args = [
            ff, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i",
            "testsrc2=duration=2:size=1280x720:rate=30",
            "-c:v", enc, "-f", "null", "-",
        ]
        try:
            t0 = time.monotonic()
            p = subprocess.run(args, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               timeout=min(ENCODER_PROBE_TIMEOUT, remaining),
                               **_no_window_kwargs())
            dt = time.monotonic() - t0
            if p.returncode == 0:
                results[enc] = dt
        except Exception:
            pass
    if not results:
        _encoder_cache = "libx264"
        return _encoder_cache
    best = min(results, key=lambda e: results[e])
    _encoder_cache = best
    return best


def _ffmpeg_banner(url: str, timeout: float = 8.0) -> str:
    """What `ffmpeg -i` says about a source; empty on failure.

    Bounded twice over, because this runs in the connect path. ffmpeg is told
    how little of the stream to inspect -- the defaults spend five seconds
    analysing an MPEG-TS before saying a word -- and it is killed outright if
    it stops talking. A server that accepts the connection and then goes
    quiet would otherwise block this read with no timeout at all.
    """
    import subprocess as _sp
    args = [_find_ffmpeg(), "-hide_banner",
            "-analyzeduration", "2000000", "-probesize", "2000000",
            "-i", url]
    try:
        done = _sp.run(args, stdout=_sp.DEVNULL, stderr=_sp.PIPE,
                       stdin=_sp.DEVNULL, timeout=timeout,
                       **_no_window_kwargs())
        raw = done.stderr
    except _sp.TimeoutExpired as exc:
        raw = exc.stderr or b""     # whatever it managed before the kill
    except OSError:
        return ""
    return raw.decode("utf-8", "replace") if raw else ""


def _probe_duration(url: str) -> float:
    """Length of a finite source in seconds, 0.0 when it does not say."""
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", _ffmpeg_banner(url))
    return (int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])) if m else 0.0


def _probe_codecs(url: str, timeout: float = 8.0) -> list:
    """Return codec names for the URL's streams (video first). Empty list on
    failure."""
    banner = _ffmpeg_banner(url, timeout)
    codecs = []
    for m in re.finditer(
            r"Stream #0:\d+\S*\[?[^:]*\]?: (Video|Audio): (\w+)", banner):
        c = m.group(2).lower()
        if c not in codecs:
            codecs.append(c)
    return codecs


class _Sink:
    """The encoder's stdin, swappable while something else is writing to it.

    TsSource outlives any one ffmpeg: if the encoder is ever replaced, the
    reader must not notice, and must never write into a closed pipe.
    """

    def __init__(self) -> None:
        self._file = None
        self._lock = threading.Lock()

    def attach(self, file) -> None:
        with self._lock:
            previous, self._file = self._file, file
        if previous is not None and previous is not file:
            # Dispose of the replaced pipe here rather than leaving it to the
            # garbage collector. Its encoder has already been killed, so the
            # buffered flush that finalisation attempts fails -- and it fails
            # outside every handler that could deal with it, surfacing as an
            # unraisable "OSError: [Errno 22] Invalid argument" during
            # interpreter shutdown. write() swallows the same error; this is
            # the one path that could not.
            try:
                previous.close()
            except (OSError, ValueError):
                pass

    def write(self, data: bytes) -> None:
        with self._lock:
            file = self._file
        if file is None:
            return
        try:
            file.write(data)
            file.flush()
        except (OSError, ValueError):
            pass    # encoder gone; _supervise brings up the next one


class TsSource(threading.Thread):
    """A live MPEG-TS URL presented to ffmpeg as one unbroken byte stream.

    These IPTV servers close the connection every few seconds, and the next
    one does not resume where the last stopped: it starts from the server's
    own buffer, several seconds behind. Measured on 2026-09-07: connections
    lasting 3-9 seconds, each replaying 4.3 seconds already delivered. Handed
    straight to ffmpeg -- either as its own reconnect or as a fresh process --
    that made roughly half of everything the receiver played a repeat, which
    is what "it keeps jumping backwards" was.

    The replayed bytes are byte-for-byte identical to the ones already sent,
    so the overlap can simply be found and dropped. Reconnecting here rather
    than in ffmpeg means the encoder sees one continuous stream, never exits,
    and never has to be restarted -- so there is no seam to paper over with a
    discontinuity and no priming pause on the receiver.
    """

    #: Bytes of already-forwarded stream kept to recognise a replay in. Must
    #: comfortably exceed the server's buffer depth. A missed match is not a
    #: dropped frame but the "it keeps jumping backwards" bug, so the window
    #: is sized for the worst replay seen and then some: rotating for
    #: throughput reconnects far more often than the server's own drops did,
    #: and the replay grows with the reconnect rate. Measured 2026-09-08 at a
    #: ~10s rotation cadence, replays reached 5.7 MB against a 3.58 Mb/s
    #: channel -- 1.4x margin on the old 8 MB. 16 MB is ~36s at that
    #: bitrate. It is a bounded window, not a recording.
    OVERLAP_KEEP = 16 << 20
    #: How much of a new connection to match. Long enough that a coincidental
    #: match is impossible, short enough to decide within one read.
    PROBE = 32 << 10
    CHUNK = 64 << 10
    RECONNECT_DELAY = 0.2
    #: Ceiling for connections that deliver nothing. At a flat 0.2 s a server
    #: answering 403 was asked again five times a second, indefinitely.
    RECONNECT_DELAY_MAX = 5.0
    OPEN_TIMEOUT = 15

    def __init__(self, url: str, sink: _Sink) -> None:
        super().__init__(daemon=True, name="caster-ts-source")
        self.url = url
        self.sink = sink
        self._stop_event = threading.Event()
        self._tail = b""
        #: Held across forward-and-remember, so attach_with_replay() can hand
        #: a new encoder the tail and then the live stream with no byte
        #: missing or doubled at the join.
        self._forward_lock = threading.Lock()
        self._response = None
        self._received = False
        self.reconnects = 0     # diagnostics
        self.deduped = 0        # bytes of replay dropped (diagnostics)

    def stop(self) -> None:
        self._stop_event.set()
        self.rotate()

    def rotate(self) -> None:
        """Drop the current connection; run() opens the next one.

        This is what an under-fed relay needs. Killing the encoder used to be
        the way to get a fresh connection, and on the piped path it no longer
        is: ffmpeg is not the thing holding the socket any more.
        """
        response, self._response = self._response, None
        if response is None:
            return
        try:
            # Not close(): that waits for the read in progress on the reader
            # thread. Stop froze the window for 13.5 s on a quiet server.
            response.fp.raw._sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            try:
                response.close()
            except Exception:
                pass

    def run(self) -> None:
        delay = self.RECONNECT_DELAY
        while not self._stop_event.is_set():
            self._received = False
            try:
                self._one_connection()
            except Exception as exc:
                trace("ts.error", type(exc).__name__)
            if self._stop_event.is_set():
                break
            self.reconnects += 1
            delay = (self.RECONNECT_DELAY if self._received
                     else min(delay * 2, self.RECONNECT_DELAY_MAX))
            self._stop_event.wait(delay)

    def _one_connection(self) -> None:
        request = urllib.request.Request(
            self.url, headers={"User-Agent": "Lavf/62.0.102"})
        with urllib.request.urlopen(request,
                                    timeout=self.OPEN_TIMEOUT) as response:
            self._response = response
            first = b""
            while len(first) < self.PROBE and not self._stop_event.is_set():
                chunk = response.read(self.CHUNK)
                if not chunk:
                    break
                first += chunk
            self._received = bool(first)
            skip = self._overlap(first)
            if skip:
                self.deduped += skip
                trace("ts.dedupe", f"dropped {skip} replayed bytes")
            while not self._stop_event.is_set():
                if skip >= len(first):
                    skip -= len(first)
                else:
                    self._forward(first[skip:])
                    skip = 0
                first = response.read(self.CHUNK)
                if not first:
                    return

    def _overlap(self, first: bytes) -> int:
        """Bytes at the head of a new connection already sent from the last.

        Zero when nothing matches: either the server picked up where it left
        off, or it jumped so far back that the window no longer holds the
        join. Forwarding is the safe answer in both cases -- a duplicate is
        survivable, a hole in an MPEG-TS is not.
        """
        if not self._tail or len(first) < 1024:
            return 0
        # rfind, never find: a run of MPEG-TS null packets is identical
        # wherever it appears, so an early match would claim an overlap
        # bigger than the real one and cut a hole in the stream. The latest
        # match is the smallest claim, and a small duplicate is survivable.
        index = self._tail.rfind(first[:self.PROBE])
        if index < 0:
            return 0
        return len(self._tail) - index

    def _forward(self, data: bytes) -> None:
        with self._forward_lock:
            self.sink.write(data)
            self._tail = (self._tail + data)[-self.OVERLAP_KEEP:]

    def attach_with_replay(self, file, limit: int) -> None:
        """Point the sink at a new encoder, starting it on recent history.

        Only for an encoder that replaces one whose output was thrown away
        before anything was served. Its media then arrives at network speed
        from memory instead of real time from the provider: re-priming
        after the keyframe switch waited ~24s for media this reader had
        already received. Replaying into an encoder whose predecessor's
        segments were served would play them twice.
        """
        with self._forward_lock:
            self.sink.attach(file)
            if self._tail:
                self.sink.write(self._tail[-limit:])


class HlsRelay:
    """Remux/transcode an MPEG-TS stream to HLS and serve it on a local port
    so a network receiver can play it.

    ffmpeg is killed and the server closed by stop(); nothing runs when idle.
    """

    # History the receiver is shown. The playlist keeps its newest entries;
    # it does NOT hide the live edge. startup_seconds and an explicit Cast
    # start position provide the initial playback cushion. Longer history
    # lets a lagging receiver recover without losing the segment it needs.
    TRAIL_KEEP = 6
    #: The same cushion as a floor in seconds. A segment count is the wrong
    #: unit when the source cuts on its own keyframes: measured on one live
    #: channel, eight segments was anywhere from 25 to 40 seconds while the
    #: input arrived in bursts up to 13 seconds apart. Whichever of the two
    #: is deeper wins.
    TRAIL_SECONDS = 45.0

    #: Sustained under-feed detection. Some IPTV CDNs cap a connection's
    #: throughput by age: it opens at full rate and decays (measured at 0.44x
    #: sustained on one live provider, 2026-09-05). A slow encoder does not drop --
    #: it just produces slower than real time, the relay's trail drains, and
    #: the receiver stalls with nothing on this side noticing. The cure is a
    #: fresh connection, which opens hot again: kill the starved encoder and
    #: let the supervisor's restart path bring one up in place (same dir,
    #: continuing numbering, monotonic playlist). Conservative by design: two
    #: Sustained under-feed rotation applies only to caller-certified live
    #: HTTP sources, after a short startup grace period and no more than once
    #: per 90 seconds.
    # A receiver consumes one media-second per wall-second.  Waiting for the
    # old 0.55x threshold meant an 18-second Cast cushion had already drained
    # before a throttled source was rotated.  Detect ordinary under-feed while
    # there is still room to reconnect; rotate a truly starved feed at once.
    ROTATE_RATIO = 0.85      # sustained media-seconds per wall-second
    ROTATE_HARD_RATIO = 0.60 # one window: cushion would otherwise run out
    #: The piped path's sustained threshold. A socket swap costs no seam, so
    #: it can afford to act on a connection that is only slightly slow.
    #: Measured 2026-09-15 on the Big Bang channel to RB Room: the provider
    #: held ONE connection for minutes (0 reconnects) while it decayed to
    #: 0.87-0.93x. Every window cleared 0.85, so nothing rotated, and a
    #: receiver consuming 1.0x reached the live edge every minute or two --
    #: freezes of 14s and 42s. Below real time is below real time: any
    #: sustained shortfall drains the cushion, only the rate differs.
    ROTATE_RATIO_PIPED = 0.95
    #: The measurement window. It cannot be shortened to chase a faster
    #: rotation cadence: a source that delivers in bursts is idle between
    #: them, and a window shorter than its burst period can land entirely
    #: inside one gap and read 0x on a perfectly healthy stream. One
    #: provider (2026-09-08) bursts at up to 131 Mb/s with gaps to 10.6s
    #: between them while tracking real time exactly; a 10s window rotated
    #: it twice in three minutes for no reason, a 15s window not once in
    #: four. `3 * longest segment` covers a long GOP; this covers bursty
    #: delivery, which the segment length says nothing about.
    ROTATE_EVAL = 15.0
    ROTATE_STREAK = 2        # ordinary under-feed needs confirmation
    #: Rotation costs what the path costs. Killing the encoder buys a fresh
    #: connection at the price of a restart, a discontinuity and a priming
    #: pause, so it stays rare. On the piped path (TsSource) it is a socket
    #: swap: ffmpeg never notices, there is no seam, and the only cost is the
    #: ~2s connect and whatever replay the dedupe cannot drop. The old single
    #: 90s floor priced both the same and throttled the cheap one to match
    #: the expensive one.
    #:
    #: Measured against one provider (2026-09-08), unique deduplicated feed
    #: against a 3.58 Mb/s channel, by how long each connection was held:
    #: 8s -> 2.27x, 15s -> 1.20x, 30s -> 0.89x, never -> 0.57x. The server
    #: opens hot and decays within ~10 seconds, and the cap is per
    #: connection, not per account: two simultaneous connections each ran at
    #: the full opening rate. Holding one for 90s therefore guaranteed a
    #: 0.57x feed -- the cushion drained about once every 90s, which is what
    #: "it buffers once in a while" was. ROTATE_EVAL bounds how often the
    #: verdict can arrive, so the real cadence is ~15s and the feed it buys
    #: is 1.20x: less than a 8s cadence would give, and the most that can be
    #: taken without misjudging a bursty source.
    ROTATE_MIN_AGE = 30.0    # let a fresh connection settle before judging it
    ROTATE_MIN_GAP = 90.0    # floor between forced rotations
    ROTATE_MIN_AGE_PIPED = 12.0  # a socket swap needs no settling time
    ROTATE_MIN_GAP_PIPED = 10.0  # match a provider that decays in ~10s
    #: Longest completed segment a stream copy may produce before the video
    #: is re-encoded with forced keyframes. With -c copy a segment can only
    #: end on a keyframe, so segment length IS the source GOP, and a channel
    #: that emits one every 8s forces 8s segments -- the receiver then waits
    #: that long at the live edge, heard as a stall of exactly that length.
    #: Measured on one channel: keyframes 1.0s to 7.7s apart, 27% over 4s,
    #: served segments up to 8.9s, reported as 3-7 second buffering. A clean
    #: channel sits at hls_time (2s here) and never trips this; the two other
    #: providers measured ran 2.0-2.6s median with a 4.1s worst case, so the
    #: limit is set above them: only a source a copy cannot serve is
    #: re-encoded.
    GOP_COPY_LIMIT = 5.0
    #: Live URLs whose GOP needed keyframes placed, for this session.
    _keyframe_urls: set = set()
    #: Recent source bytes handed to an encoder that replaces a discarded
    #: prime. 8 MiB is ~18s at the 3.58 Mb/s channel measured here; ffmpeg
    #: resyncs on the packet boundary and waits for the first keyframe.
    PRIME_REPLAY_BYTES = 8 << 20
    #: Lines of ffmpeg diagnostics kept for the last exit. A stuck encoder
    #: can print one warning per frame, so this is a ring, not a log.
    STDERR_KEEP = 40

    def __init__(self, url: str, hls_time: int = 2, prime_segments: int = 3,
                 trail_keep: int = TRAIL_KEEP, codecs: Optional[list] = None,
                 live: Optional[bool] = None,
                 trail_seconds: float = TRAIL_SECONDS,
                 startup_seconds: float = 0.0) -> None:
        self.url = url
        #: Segment length. Shorter means the receiver can start sooner, since
        #: everything below is counted in segments, not seconds.
        self.hls_time = max(1, int(hls_time))
        #: Segments to accumulate before the URL is handed over. Three is the
        #: floor, not a preference: it is what clears 3x TARGETDURATION.
        self.prime_segments = max(3, int(prime_segments))
        self.trail_keep = max(3, int(trail_keep))
        self.trail_seconds = max(0.0, float(trail_seconds))
        self.startup_seconds = max(0.0, float(startup_seconds))
        self.play_url = None
        #: Stream codecs, when the caller has already paid to find them out.
        #: Probing costs a whole extra connection to the source, and IPTV
        #: servers are slow to accept one and slower to authorise it.
        self.codecs = codecs
        self.proc = None
        self.httpd = None
        self.port = 0
        self.root = None
        self.video_transcoded = False  # True: source video not H.264
        #: True: re-encode H.264 video purely to place keyframes, because the
        #: source's own are too far apart to cut regular segments on. A live
        #: channel already found to need it this session starts that way:
        #: finding out again costs a copy prime that is thrown away.
        self.force_keyframes = bool(live) and url in HlsRelay._keyframe_urls
        self._trail_drop = None   # segments hidden from the served playlist
        self._last_good = None    # last known-good playlist bytes
        #: Highest EXT-X-MEDIA-SEQUENCE ever served. An HLS client treats a
        #: sequence that goes backwards as an instruction to replay, so this
        #: is a ratchet: whatever ffmpeg's own numbering does across a
        #: restart, what leaves here never decreases.
        self._served_seq = None
        #: Highest EXT-X-TARGETDURATION ever served, for the same reason: the
        #: spec forbids it changing, and ffmpeg varies it on an irregular GOP.
        self._served_target = None
        self._restarted = 0       # upstream-drop restarts (diagnostics)
        #: True only when the caller certifies the source is live. Under-feed
        #: rotation restarts a connection from the live edge, which for a VOD
        #: or local file would restart the media from the beginning.
        self.live = live
        self._rotated = 0        # forced under-feed rotations (diagnostics)
        self._last_rotate = 0.0
        self._fail_streak = 0
        self._eval_t0 = None     # (monotonic, newest-seg) window start
        self._proc_born = 0.0
        #: Segment numbers where a restarted encoder began. Each is served
        #: with an #EXT-X-DISCONTINUITY tag: a fresh upstream connection
        #: continues the channel but not its timestamp clock, and a receiver
        #: told to treat the two timelines as one splices them into a replay
        #: of the last few seconds followed by a decode failure.
        self._discont_segs: set = set()
        self._playlist_lock = threading.Lock()
        #: ffmpeg's own last words, kept so an exit can be explained. Every
        #: encoder death so far has been silent: stderr went to DEVNULL, so
        #: "why did the stream skip" had no answer beyond an exit code.
        self._stderr_tail: collections.deque = collections.deque(
            maxlen=self.STDERR_KEEP)
        #: Set when this relay reads the source itself and pipes it in. See
        #: TsSource: it exists to hide a provider that reconnects constantly
        #: and replays what it already sent.
        self.ts_source = None
        self._sink = None

    def piped_source(self) -> bool:
        """Whether to read the source here and pipe it into ffmpeg.

        Only for a live raw stream over HTTP. A playlist source (.m3u8) is a
        series of separate requests that ffmpeg has to make itself, and a
        local file never drops, so neither has anything to gain.
        """
        if not self.live:
            return False
        url = self.url.lower().split("?")[0]
        if not url.startswith(("http://", "https://")):
            return False
        return not url.endswith((".m3u8", ".m3u"))

    def start(self, prime_segments: int = 0) -> str:
        import tempfile
        want = max(3, int(prime_segments or self.prime_segments))
        self.root = tempfile.mkdtemp(prefix="caster_hls_")
        try:
            handler = functools.partial(HlsFileHandler, directory=self.root)
            # ThreadingHTTPServer + HTTP/1.1 keep-alive: the receiver reuses
            # one connection for playlist polls and segment fetches instead of
            # a new TCP handshake per request (visible as mid-playback stalls).
            self.httpd = ce.http_server(handler)
            self.httpd.relay = self
            self.port = self.httpd.server_address[1]
            threading.Thread(target=self.httpd.serve_forever, daemon=True,
                             name="caster-hls").start()

            m3u8 = os.path.join(self.root, "live.m3u8")
            self._spawn_ffmpeg()
            long_copy_gop = self._prime(m3u8, want)
            # Priming has just measured the source's GOP for free: with
            # -c copy a segment can only end on a keyframe, so the segments
            # sitting on disk ARE the keyframe spacing. If they are too long
            # to serve, re-encode with keyframes we place ourselves.
            #
            # Decide HERE, before the receiver has the URL. The same switch
            # made later is a mid-stream discontinuity and a rebuffer; made
            # now it is invisible, and the only cost is priming twice. The
            # source connection is not one of the things thrown away: on the
            # piped path TsSource outlives the encoder.
            if (not self.force_keyframes
                    and (long_copy_gop or self._copy_gop_too_long())):
                longest = max(self._completed_segments().values())
                trace("relay.keyframes",
                      f"source segments reach {longest:.1f}s (limit "
                      f"{self.GOP_COPY_LIMIT:.0f}s); re-encoding video to "
                      f"place keyframes every {self.hls_time}s")
                self.force_keyframes = True
                if self.live:
                    HlsRelay._keyframe_urls.add(self.url)
                self._discard_primed_segments()
                # Nothing primed has been served, so the new encoder may
                # start on what the source already delivered.
                self._spawn_ffmpeg(replay=True)
                self._prime(m3u8, want)
        except BaseException:
            # Every exit from here leaks a server, its thread, an ffmpeg and
            # a temp directory if it does not tear them down itself.
            self.stop()
            raise
        # IPTV sources drop connections mid-stream (server reset, idle-timeout,
        # route flap). ffmpeg's reconnect flags cover reconnectable HTTP errors
        # but ffmpeg EXITS on a dead read; a supervisor restarts it in place so
        # the playlist keeps advancing and the receiver never notices.
        threading.Thread(target=self._supervise, daemon=True,
                         name="caster-relay-supervisor").start()
        self.play_url = f"http://{self._lan_ip()}:{self.port}/live.m3u8"
        return self.play_url

    def _live_target(self) -> int:
        """The EXT-X-TARGETDURATION a live relay advertises, at the least.

        A Cast receiver does not play a live playlist from where it is told
        to: it holds about three target durations behind the newest segment.
        Measured 2026-09-15 on RB Room with 2s segments and current_time=0,
        it jumped past the startup cushion and sat 0.1-6s behind the edge,
        so a feed a little under real time froze it every minute or two
        while the relay held 46s of history it never used.

        Advertising a third of the startup cushion puts that cushion where
        the receiver actually plays. Segments stay hls_time long -- EXTINF
        only has to be no longer than the target -- so keyframes, rotation
        and the retained window are untouched. A finite asset is not played
        at a live edge and keeps the encoder's own value.
        """
        if not self.live or not self.startup_seconds:
            return 0
        return max(self.hls_time, math.ceil(self.startup_seconds / 3))

    def _prime(self, m3u8: str, want: int) -> bool:
        """Wait until enough media exists for a receiver to accept the URL.

        Accumulate the HLS minimum and the chosen live startup cushion before
        handing out the URL. A longer history alone does not move Cast back
        from the live edge; the load also selects an explicit start position.
        The cushion is measured in seconds, not a count of source GOPs.
        A completed segment beyond
        GOP_COPY_LIMIT is enough evidence to restart with forced keyframes:
        waiting for two more long segments before making that decision was
        the direct cause of 30--60 second starts. Returns True only for that
        early-promotion case, otherwise False when the receiver's media
        requirement is met.
        """
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if os.path.exists(m3u8):
                completed = self._completed_segments()
                # A stream copy can cut only at the source's keyframes. One
                # completed over-limit segment therefore proves copying
                # cannot give the receiver prompt HLS segments. Re-encode
                # now, then prime three short segments, instead of collecting
                # three long ones merely to reach the same conclusion.
                if self._copy_gop_too_long():
                    return True
                # Three files are not necessarily three TARGETDURATIONs:
                # variable GOPs can yield (10s, 1s, 1s). Count only
                # published media and prime by duration as well.
                # HLS rounds EXTINF to the nearest integer, not upwards.
                # A normal 23.976/29.97fps segment is 2.002s: ceil made
                # three such segments wait for five (10s instead of 6s).
                target = max(1, int(max(completed.values(), default=0) + 0.5),
                             self._live_target())
                try:
                    with open(m3u8, encoding="utf-8") as playlist:
                        for line in playlist:
                            if line.startswith("#EXT-X-TARGETDURATION:"):
                                target = max(target, int(line.split(":", 1)[1]))
                                break
                except (OSError, ValueError):
                    pass
                if (len(completed) >= want
                        and sum(completed.values()) >= max(
                            3 * target, self.startup_seconds if self.live else 0)):
                    return False
            if self.proc is None:
                raise RuntimeError("relay stopped while starting")
            if self.proc.poll() is not None:
                if (not self.live and self.proc.returncode == 0
                        and self._completed_segments()):
                    return False    # a short file finished while priming
                raise RuntimeError(
                    "ffmpeg exited early while starting relay")
            # The supervisor starts AFTER priming. A throttled connection
            # used to wait out this entire 60s deadline with recovery off.
            # On the piped path recovery only swaps the upstream socket;
            # the encoder and the completed startup media survive it.
            if self.ts_source is not None:
                self._check_underfeed(time.monotonic())
            time.sleep(0.1)
        raise RuntimeError("relay produced no HLS playlist in time")

    def _copy_gop_too_long(self) -> bool:
        """Whether a stream copy cannot cut segments short enough to serve.

        Only meaningful about a copy: when the video is already being
        re-encoded the keyframes are ours to place, so there is nothing to
        detect and nothing to fix.
        """
        if self.video_transcoded or self.force_keyframes:
            return False
        completed = self._completed_segments()
        if not completed:
            return False
        return max(completed.values()) > self.GOP_COPY_LIMIT

    def _discard_primed_segments(self) -> None:
        """Throw away everything primed so far and start the numbering over.

        Only safe before the URL has been handed out. Re-encoded video does
        not continue the copied video's decoder configuration, so the two
        must not share a playlist; nothing has been served yet, so the
        cheapest correct answer is an empty directory rather than a seam.
        """
        prev = self.proc
        self.proc = None
        if prev is not None and prev.poll() is None:
            prev.kill()
            try:
                prev.wait(timeout=5)
            except Exception:
                prev.kill()
        try:
            for name in os.listdir(self.root):
                # `.tmp` too: hls_flags temp_file writes a segment beside its
                # final name and renames on completion, so a killed encoder
                # leaves one behind that the seg%05d.ts pattern does not see.
                if (re.fullmatch(r"seg(\d+)\.ts(\.tmp)?", name)
                        or name in ("live.m3u8", "live.m3u8.tmp")):
                    try:
                        os.remove(os.path.join(self.root, name))
                    except OSError:
                        pass
        except OSError:
            pass
        self._last_good = None
        self._trail_drop = None
        self._discont_segs.clear()

    def _newest_seg_number(self) -> int:
        """Highest segNNNNN.ts on disk, or -1 before the first one."""
        highest = -1
        try:
            for name in os.listdir(self.root):
                match = re.fullmatch(r"seg(\d+)\.ts", name)
                if match:
                    highest = max(highest, int(match.group(1)))
        except OSError:
            pass
        return highest

    def _next_segment_number(self) -> int:
        """The number a restarted encoder must resume from.

        Without this a restart begins again at seg00000, and the receiver --
        which has already played that name and may still be holding it -- is
        handed a file it believes it knows. What comes out of the speakers is
        audio from the start of the stream: playback jumps backwards.
        """
        return self._newest_seg_number() + 1

    def _spawn_ffmpeg(self, replay: bool = False) -> None:
        """(Re)start the ffmpeg encoder process for this relay.

        `replay` starts a piped encoder on the source's recent bytes; see
        TsSource.attach_with_replay for when that is safe.

        Kills any still-running previous encoder FIRST, so there is always
        exactly one ffmpeg per relay. Without this, _supervise's two-step
        read-self.proc-then-kill-proc races _spawn_ffmpeg's self.proc swap:
        the kill lands on the new process and the old one keeps running as a
        zombie -- the dual-ffmpeg state seen live on 2026-09-05.
        """
        if self.root is None:
            return          # stop() already tore down the temp directory
        # One encoder per relay, always.
        prev = self.proc
        self.proc = None
        if prev is not None and prev.poll() is None:
            prev.kill()
            try:
                prev.wait(timeout=5)
            except Exception:
                prev.kill()
        m3u8 = os.path.join(self.root, "live.m3u8")
        start = self._next_segment_number()
        # append_list marks the actual first new segment. Do not guess its
        # name from files on disk: an unfinished segment can be there too.
        cmd = self._ffmpeg_cmd(m3u8, start)
        # Keep stderr. ffmpeg says exactly why it is leaving -- a 456 from the
        # provider, a timed-out read, a codec it stopped being able to parse --
        # and DEVNULL threw that away, leaving only an exit code to reason
        # from. The pipe MUST be drained or a chatty encoder blocks on a full
        # buffer and stops producing segments, so the reader is not optional.
        tail: collections.deque = collections.deque(maxlen=self.STDERR_KEEP)
        self._stderr_tail = tail
        piped = self.piped_source()
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if piped else subprocess.DEVNULL,
            **_no_window_kwargs())
        threading.Thread(target=self._drain_stderr, args=(self.proc, tail),
                         daemon=True, name="caster-ffmpeg-stderr").start()
        if piped:
            # The reader outlives the encoder: it holds the tail that
            # recognises a replay, and losing it would replay one connection's
            # worth of the channel every time ffmpeg was replaced.
            if self._sink is None:
                self._sink = _Sink()
            if replay and self.ts_source is not None:
                self.ts_source.attach_with_replay(self.proc.stdin,
                                                  self.PRIME_REPLAY_BYTES)
            else:
                self._sink.attach(self.proc.stdin)
            if self.ts_source is None:
                self.ts_source = TsSource(self.url, self._sink)
                self.ts_source.start()
        # A (re)started encoder gets the benefit of the doubt: rotation is
        # judged only after it has had a chance to prove its cadence.
        self._proc_born = time.monotonic()
        self._fail_streak = 0
        self._eval_t0 = None

    @staticmethod
    def _drain_stderr(proc, tail) -> None:
        """Collect an encoder's diagnostics into its own bounded ring.

        The ring belongs to one process: a reader outliving its encoder must
        never append to the next one's tail and explain the wrong death.
        """
        stream = proc.stderr
        if stream is None:
            return
        try:
            for raw in stream:
                line = raw.decode("utf-8", "replace").strip()[:400]
                if line:
                    tail.append(_redact_urls(line))
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def encoder_last_words(self) -> str:
        """The tail of the last encoder's diagnostics, as one short line.

        ffmpeg repeats itself while a connection dies, so the useful part is
        the distinct ending, not the count.
        """
        seen = []
        for line in self._stderr_tail:
            if line not in seen:
                seen.append(line)
        return " | ".join(seen[-3:]) if seen else "no diagnostics"

    def _supervise(self) -> None:
        """Restart ffmpeg if it dies while the relay is up.

        A dead encoder freezes the playlist and the receiver eventually gives
        up ("stream disconnected"). Restarting in the same directory but continuing the
        segment numbering keeps the HLS continuity: names are never reused,
        the playlist is appended to rather than started over, and its
        MEDIA-SEQUENCE stays monotonic via trailing_playlist. The receiver
        just sees the stream continue.
        """
        while self.httpd is not None:
            time.sleep(2)
            if self.httpd is None:
                break   # stopped while sleeping
            now = time.monotonic()
            proc = self.proc
            if proc is not None and proc.poll() is not None:
                # ffmpeg exited on its own: upstream dropped and reconnect
                # flags gave up. Restart it unless we are shutting down.
                if self.httpd is None:
                    break
                if not self.live and proc.returncode == 0:
                    # A finite source simply ended. Restarting it replayed a
                    # local .m2ts from the start every two seconds, and the
                    # receiver sat in BUFFERING instead of finishing.
                    trace("relay.finished", "source ended; playlist closed")
                    break
                self._restarted += 1
                trace("relay.restart",
                      f"encoder exited with code {proc.returncode}: "
                      f"{self.encoder_last_words()}")
                try:
                    self._spawn_ffmpeg()
                except Exception:
                    pass
                continue
            if proc is not None:
                try:
                    self._check_gop()
                except Exception:
                    pass
                if self.proc is not proc:
                    continue    # _check_gop replaced the encoder
                try:
                    self._check_underfeed(now)
                except Exception:
                    pass

    def _check_gop(self) -> None:
        """Promote a copy to forced keyframes when the source stretches.

        start() already measures the GOP once, during priming, and re-encodes
        when a copy cannot cut segments short enough. That measurement is
        cheap and invisible, but it only ever sees the first few seconds of
        the channel -- and a source's keyframe spacing is not a constant.

        Measured on the Big Bang channel, 2026-09-09, casting to a real
        receiver: priming saw segments of 1.001s, 1.043s and 0.959s, so the
        copy was kept; a hundred seconds later the same encoder was writing
        3.003s, then 9.509s, and the Chromecast froze at a current_time that
        never moved again while the relay ran on healthily -- 0 restarts, 0
        upstream reconnects, every advertised segment present on disk. With
        -c copy a segment can only end on a keyframe, so a 9.5s segment IS a
        9.5s wait at the live edge. No playlist tuning shortens it, and the
        under-feed rotation cannot see it because the feed is not slow.

        So the same verdict start() reaches once is reached continuously.
        The switch costs an encoder restart, which on the piped path keeps
        the upstream connection (the sink is re-attached, no new socket to a
        provider that counts them) and is marked with a discontinuity the
        receiver already knows how to cross. One seam, once, against a stall
        every time the source's GOP stretches.
        """
        if self.video_transcoded or self.force_keyframes:
            return              # already placing our own keyframes
        if not self.live:
            return              # a finite asset is not worth re-encoding
        if not self._copy_gop_too_long():
            return
        longest = max(self._completed_segments().values())
        trace("relay.keyframes.promote",
              f"source segment reached {longest:.1f}s mid-stream (limit "
              f"{self.GOP_COPY_LIMIT:.0f}s); re-encoding to place keyframes "
              f"every {self.hls_time}s")
        self.force_keyframes = True
        HlsRelay._keyframe_urls.add(self.url)
        self._spawn_ffmpeg()    # picks the new flag up from _ffmpeg_cmd

    def _check_underfeed(self, now: float) -> None:
        """Rotate the source connection when a live encoder under-produces.

        ffmpeg does not drop on a throttled source: it keeps the connection
        and simply delivers packets slower than real time, so the relay's
        trail drains and the receiver stalls -- on a Chromecast a starved
        live HLS stream just sits there reporting PLAYING, which the app's
        reconnect watchdog never sees. Some IPTV CDNs cap throughput by
        connection age (hot at open, decaying after), so the cure is a fresh
        connection: kill this encoder and the supervisor's restart path
        brings one up in the same directory with continuing numbering.
        """
        if not self.live:
            return
        if not self.url.lower().startswith(("http://", "https://")):
            return
        # A socket swap is cheap and an encoder kill is not, so the two
        # paths do not get to rotate at the same cadence.
        piped = self.ts_source is not None
        min_age = self.ROTATE_MIN_AGE_PIPED if piped else self.ROTATE_MIN_AGE
        min_gap = self.ROTATE_MIN_GAP_PIPED if piped else self.ROTATE_MIN_GAP
        if now - self._proc_born < min_age:
            return
        if now - self._last_rotate < min_gap:
            return
        segments = self._completed_segments()
        if not segments:
            return
        newest = max(segments)
        if self._eval_t0 is None:
            # Open a cadence window: count segments from here for EVAL secs.
            self._eval_t0 = (now, newest)
            return
        t0, n0 = self._eval_t0
        span = now - t0
        # Segment publication is bursty: with stream-copy a long GOP can
        # leave a healthy encoder apparently idle between keyframes.
        if span < max(self.ROTATE_EVAL, 3 * max(segments.values())):
            return
        # Close the window and open the next one.
        self._eval_t0 = (now, newest)
        if min(segments) > n0 + 1:
            # The raw playlist rolled past this window. Its missing media
            # cannot be counted as zero (fast/short-GOP streams do this).
            self._fail_streak = 0
            return
        media = sum(duration for number, duration in segments.items()
                    if number > n0)
        # Media produced per wall-second.  Sum the actual EXTINF durations of
        # newly written segments rather than multiplying by the latest one:
        # source GOPs vary, and a long final segment otherwise makes a slow
        # connection look healthy (or a healthy one look starved).
        ratio = media / span
        if ratio >= (self.ROTATE_RATIO_PIPED if piped else self.ROTATE_RATIO):
            self._fail_streak = 0
            return
        self._fail_streak += 1
        if (ratio >= self.ROTATE_HARD_RATIO
                and self._fail_streak < self.ROTATE_STREAK):
            return
        # Sustained under-feed: rotate to a connection that opens hot.
        failed_windows = self._fail_streak
        self._last_rotate = now
        self._fail_streak = 0
        self._eval_t0 = None
        self._rotated += 1
        source = self.ts_source
        trace("relay.rotate",
              f"{ratio:.2f}x media for {failed_windows} consecutive "
              f"windows ({span:.1f}s last window); dropping the "
              f"{'source connection' if source else 'encoder'}")
        if source is not None:
            # On the piped path ffmpeg is not holding the socket, so killing
            # it would cost a restart and change nothing upstream. Drop the
            # connection itself; the reader opens the next one and the
            # encoder never notices.
            source.rotate()
            return
        try:
            self.proc.kill()
        except Exception:
            pass   # already gone; nothing to kill

    def _completed_segments(self) -> dict[int, float]:
        """Read completed segments from one atomic encoder playlist snapshot.

        Never use the newest file on disk as the cadence baseline: ffmpeg
        creates that file BEFORE finishing it. Doing so omits its eventual
        duration from every window and can rotate a healthy live connection.
        """
        if self.root is None:
            return {}
        try:
            with open(os.path.join(self.root, "live.m3u8"), "r",
                       encoding="utf-8", errors="replace") as f:
                dur = None
                segments = {}
                for line in f:
                    if line.startswith("#EXTINF:"):
                        try:
                            dur = float(line.split(":", 1)[1]
                                         .split(",", 1)[0])
                        except (ValueError, IndexError):
                            dur = None
                        continue
                    if not line.strip() or line.startswith("#"):
                        continue
                    name = re.fullmatch(r"seg(\d+)\.ts", line.strip())
                    if name and dur is not None and math.isfinite(dur) and dur > 0:
                        segments[int(name.group(1))] = dur
                    dur = None
                return segments
        except OSError:
            return {}

    def _ffmpeg_cmd(self, m3u8: str, start_number: int = 0) -> list:
        """ffmpeg command producing HLS for this relay's source."""
        append = start_number > 0
        if append:
            # append_list adds the old entry count to start_number. Passing
            # the next filename shifts the sequence of EVERY retained URI.
            # Continue from the existing playlist's base instead.
            try:
                with open(m3u8, encoding="utf-8") as playlist:
                    for line in playlist:
                        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                            start_number = int(line.split(":", 1)[1])
                            break
            except (OSError, ValueError):
                pass
        cmd = [_find_ffmpeg(), "-hide_banner", "-loglevel", "error"]
        piped = self.piped_source()
        if piped:
            # TsSource is doing the reading. Give the demuxer the format it
            # will get -- a pipe cannot be probed by seeking -- and set no
            # timeout of any kind: a quiet pipe is TsSource reconnecting, and
            # ffmpeg exiting through that would undo the whole point.
            #
            # thread_queue_size is the queue between the thread reading this
            # pipe and the muxer, and its default of 8 packets is sized for a
            # source that arrives evenly. These do not: one provider was
            # measured bursting to 131 Mb/s with gaps of up to 10.6s between
            # bursts while tracking real time exactly (see ROTATE_EVAL). A
            # burst that outruns an 8-packet queue is dropped input, which is
            # a hole in the TS rather than a delay. Raising it costs memory
            # and nothing else. It does NOT fix a starved CPU -- the copy
            # path has no such problem -- it fixes exactly the bursty
            # delivery this source is known for.
            cmd += ["-thread_queue_size", "4096", "-f", "mpegts"]
        elif self.url.lower().startswith(("http://", "https://")):
            # Survive IPTV sources dropping/jittering instead of stalling.
            # These belong to the HTTP protocol handler and nothing else:
            # handed a local path, ffmpeg refuses the whole command with
            # "Option reconnect not found" and opens no input at all.
            cmd += [
                # A live stream has no byte positions to come back to. Left
                # to itself ffmpeg reconnects with "Range: bytes=<offset>"
                # after every drop -- and this server drops every ten to
                # twenty seconds. -seekable 0 used to stop the Range request
                # and measured 0.89x here (2026-09-03); the server changed
                # (2026-09-05): it now IGNORES the unseekable declaration,
                # serves its own buffer from an earlier point, and ffmpeg
                # splices that in as though it followed on. Measured 5.2x
                # media per wall-second -- most of the channel arriving
                # twice, heard and seen as constant skip-backs.
                #
                # So: no reconnect flags at all. A drop makes ffmpeg EXIT,
                # and _supervise restarts it at the live edge in the same
                # directory -- the playlist stays monotonic, the receiver
                # rides through with a short freeze instead of a rewind.
                #
                # This branch is now only for playlist sources, which ffmpeg
                # has to fetch itself. A raw live stream goes down the piped
                # path instead (see TsSource), where the replay is removed
                # rather than ridden through.
                "-seekable", "0",
                "-rw_timeout", "5000000",   # 5s read timeout on the source
            ]
        # Inspect as little of the source as it takes to identify it. The
        # defaults spend five seconds on an MPEG-TS before writing anything,
        # and that is five seconds of nothing at the start of every channel.
        cmd += ["-analyzeduration", "1000000", "-probesize", "1000000"]
        cmd += [
            # An input flag: it fills in timestamps the source omits, so it
            # has to be set on the demuxer, before -i. After -i it lands on
            # the muxer, where it means nothing.
            "-fflags", "+genpts",         # smooth over source timestamp jumps
            "-i", "pipe:0" if piped else self.url,
        ]
        # Cast receivers play H.264-in-TS but reject anything else (HEVC,
        # AV1...). H.264 sources stay bit-exact; anything else gets the
        # video transcoded with the fastest hardware encoder available
        # while audio is copied untouched.
        codecs = self.codecs
        if codecs is None:
            codecs = _probe_codecs(self.url)
        bad_video = {"hevc", "h265", "av1", "mpeg2video", "mpeg4", "vp9",
                     "vp8", "theora", "wmv1", "wmv2", "wmv3", "vc1",
                     "msmpeg4v2", "msmpeg4v3", "mjpeg"}
        self.video_transcoded = any(c in bad_video for c in codecs)
        # Audio the receiver will not decode from a TS, or that MPEG-TS cannot
        # carry at all. Copied, it fails the whole relay; a local file's
        # sound can be anything a container allows.
        bad_audio = {"opus", "vorbis", "flac", "alac", "wmav1", "wmav2",
                     "wmapro", "pcm_s16le", "pcm_s24le", "dts", "truehd"}
        audio = (["-c:a", "aac", "-b:a", "192k"]
                 if any(c in bad_audio for c in codecs) else ["-c:a", "copy"])
        # Re-encoding buys the right to place keyframes. Whether we are here
        # because the codec is unplayable or because the source's keyframes
        # are too sparse to cut on, put one at every segment boundary: it
        # costs nothing extra once the encoder is already running, and an
        # HLS muxer left waiting for the encoder's own GOP writes nothing.
        transcode = self.video_transcoded or self.force_keyframes
        if transcode:
            cmd += ["-c:v", pick_h264_encoder(), *audio,
                    "-force_key_frames",
                    f"expr:gte(t,n_forced*{self.hls_time})"]
        elif audio[1] != "copy":
            cmd += ["-c:v", "copy", *audio]
        else:
            cmd += ["-c", "copy"]   # remux only: bit-exact, no quality loss
        # Put the H.264 parameter sets in front of every keyframe. An HLS
        # segment has to be decodable on its own -- a receiver may join at any
        # one of them -- and a live TS carries those sets only occasionally,
        # so without this the first segment of a channel can arrive describing
        # frames with nothing to describe them by. Costs a few bytes a
        # keyframe and nothing else.
        if not transcode:
            cmd += ["-bsf:v", "dump_extra=freq=keyframe"]
        cmd += [
            "-f", "hls",
            "-hls_time", str(self.hls_time),
            # Retained media is a DURATION, and counting segments hid that.
            # delete_segments removes anything older than this many entries,
            # so the window it keeps is list_size * segment length -- and the
            # segment length is not ours to assume. At a source's own 5-9s
            # GOP, 24 entries retained 120-216s behind a 45s cushion. Forcing
            # keyframes cut segments to hls_time (2s), and the same 24
            # entries retained 48s behind that same 45s cushion: the receiver
            # starts at the oldest segment it is shown, one hiccup puts the
            # file it needs next behind the delete, and a 404 there is a
            # permanent BUFFERING with the position frozen while the playlist
            # runs away from it -- observed on a receiver stuck at 41.8s
            # while the relay advanced to sequence 172.
            #
            # Keep at least twice the cushion, plus a margin, so falling
            # behind costs a rebuffer and not the stream.
            "-hls_list_size", str(self._list_size()),
            # Leaving the playlist and leaving the disk are two different
            # moments, and the default collapses them: hls_delete_threshold
            # is 1, so a segment file is unlinked one segment after its URI
            # stops being advertised. The receiver starts at the OLDEST
            # segment it is shown, which puts it one slip away from asking
            # for a file that no longer exists -- and a 404 there is not a
            # rebuffer but the permanent freeze recorded in AGENTS.md, the
            # receiver stuck at 41.8s while the playlist ran to sequence 172.
            #
            # RFC 8216 6.2.2 asks for exactly this margin: a removed segment
            # SHOULD stay fetchable for its own duration plus the duration of
            # the longest playlist served, so retention wants to be about
            # twice the advertised window. hls_list_size buys that by
            # ADVERTISING more, which also moves where a receiver starts and
            # how it reads the live edge; this buys it on disk alone, where
            # it costs nothing a receiver can see. One cushion's worth of
            # already-dropped segments, floored so a short window still gets
            # a usable grace.
            "-hls_delete_threshold", str(self._delete_threshold()),
            # append_list continues the existing playlist across a restart
            # instead of truncating it, which would strip the segments the
            # receiver is still working through.
            #
            # temp_file writes each segment and each playlist rewrite to a
            # neighbouring .tmp and renames it into place, so nothing served
            # over the HTTP hop is ever half-written. _completed_segments
            # already notes that ffmpeg creates a segment file before it
            # finishes it; this makes the file appear only once it is whole.
            #
            # NO program_date_time, and the reason is the whole design here.
            # Google's Web Receiver docs say a refreshed live manifest is
            # merged on #EXT-X-PROGRAM-DATE-TIME when present and only falls
            # back to #EXT-X-MEDIA-SEQUENCE otherwise, which reads like an
            # argument for adding it: the sequence number is the fragile half
            # of that pair, which is why _served_seq has to ratchet it.
            #
            # The argument against is that the ratchet is not a workaround
            # for a weak anchor, it IS the anchor: _trailing_playlist rewrites
            # the sequence so that whatever a restarted encoder does to its
            # own numbering, what leaves here never goes backwards. PDT is
            # passed through from ffmpeg untouched, so adding it would hand
            # the receiver a second timeline that the rewrite does not govern
            # -- and by Google's own description the receiver would prefer
            # that one over the rewritten sequence.
            #
            # That is reasoning, not a measurement. It was tried against a
            # real receiver on 2026-09-09 and the attempt produced no usable
            # verdict: over four 360s casts of one channel to RB Room the
            # SAME code scored 145/180 samples PLAYING on one run and 2/180
            # on another, because the upstream channel degraded across the
            # session (by the end it was being served at 0.41x with segments
            # up to 10.4s). Run-to-run variance swamped the change, in both
            # directions, so nothing was learned about PDT either way.
            #
            # It stays out on the burden of proof: it is an unproven addition
            # to the one part of the playlist this class rewrites most
            # carefully. Anyone revisiting it needs a source that holds still
            # long enough to measure, not this one.
            "-hls_flags",
            ("delete_segments+temp_file+append_list"
             if append else
             "delete_segments+temp_file"),
            "-start_number", str(start_number),
            "-hls_segment_filename", os.path.join(self.root, "seg%05d.ts"),
            m3u8,
        ]
        return cmd

    def _list_size(self) -> int:
        """How many segments ffmpeg retains, sized by the media they hold.

        The floor is the cushion the receiver is deliberately held behind,
        doubled and then padded: it has to survive falling behind, not merely
        start correctly.
        """
        cushion = max(self.trail_seconds, 3 * self.hls_time,
                      self.trail_keep * self.hls_time)
        wanted = math.ceil((cushion * 2 + 30) / max(1, self.hls_time))
        return max(24, self.trail_keep * 3, wanted)

    def _delete_threshold(self) -> int:
        """Segments kept on disk after their URI leaves the playlist.

        The grace a receiver gets to finish fetching something it was shown
        a moment ago. ffmpeg's default is 1 segment, which is no grace at
        all for a receiver sitting at the oldest advertised URI.

        Sized in seconds like everything else here, because a count is
        meaningless while the segment length belongs to the source's GOP: one
        cushion's worth, so a receiver may fall a whole cushion behind the
        oldest thing it was offered and still be served. Floored at 15 so a
        short cushion still leaves a usable margin, and it costs only disk --
        at 2s segments and a 45s cushion this is ~23 files that no longer
        appear in any playlist.
        """
        seconds = max(self.trail_seconds, self.trail_keep * self.hls_time,
                      3 * self.hls_time)
        return max(15, math.ceil(seconds / max(1, self.hls_time)))

    def trailing_playlist(self):
        # Concurrent HTTP polls must see a consistent timeline.
        with self._playlist_lock:
            return self._trailing_playlist()

    def _trailing_playlist(self):
        """A sliding history window, with duration and sequence safeguards.

        Keeping history alone does not select the receiver's play position.
        Returns None before a usable playlist exists.
        """
        if not self.root:
            return None   # relay already stopped; straggler request
        p = os.path.join(self.root, "live.m3u8")
        try:
            with open(p, "rb") as f:
                raw = f.read()
            if len(raw) < 20 or not raw.startswith(b"#EXTM3U"):
                raise OSError("partial playlist")
            self._last_good = raw
        except OSError:
            raw = self._last_good
            if raw is None:
                return None
        lines = raw.decode("utf-8", "replace").splitlines()
        try:
            seq_idx = next(i for i, l in enumerate(lines)
                           if l.startswith("#EXT-X-MEDIA-SEQUENCE:"))
            base_seq = int(lines[seq_idx].split(":", 1)[1])
        except (StopIteration, ValueError):
            return None
        segs = [i for i, l in enumerate(lines) if l and not l.startswith("#")]
        if not segs:
            return None
        drop = max(0, len(segs) - self.trail_keep)
        # Keep enough actual media, in seconds. Two floors apply: the cast
        # receiver refuses to start below 3x TARGETDURATION, and this source
        # delivers in bursts, so the cushion has to outlast the longest quiet
        # spell between them or the receiver reaches the end and rebuffers.
        try:
            target = max(self._served_target or 0, self._live_target(), float(next(
                l.split(":", 1)[1] for l in lines
                if l.startswith("#EXT-X-TARGETDURATION:"))))
            durations = [float(l.split(":", 1)[1].rstrip(",")) for l in lines
                         if l.startswith("#EXTINF:")]
            if len(durations) == len(segs):
                want = max(3 * target, self.trail_seconds)
                total = sum(durations[drop:])
                while drop > 0 and total < want:
                    drop -= 1
                    total += durations[drop]
        except (ValueError, StopIteration):
            pass
        # A larger cushion must grow forwards; never resurrect segments the
        # receiver has already scrolled past. A relative-drop high-water mark
        # would prevent that growth even while the raw base advances.
        if self._served_seq is not None:
            drop = max(drop, self._served_seq - base_seq)
        drop = min(drop, len(segs) - 1)
        self._trail_drop = drop

        def block_start(uri_idx: int) -> int:
            # Index of the first comment line belonging to this segment's
            # block (typically its EXTINF), stopping at the previous URI.
            j = uri_idx
            while j - 1 > seq_idx and lines[j - 1].startswith("#"):
                j -= 1
            return j

        header_end = block_start(segs[0])   # comments after MEDIA-SEQUENCE
        # append_list already marks restart seams. Record before trimming.
        for uri_idx in segs:
            num = re.fullmatch(r"seg(\d+)\.ts", lines[uri_idx].strip())
            if num and "#EXT-X-DISCONTINUITY" in lines[block_start(uri_idx):uri_idx]:
                self._discont_segs.add(int(num.group(1)))
        # The ratchet. A restarted encoder numbers from wherever it likes, and
        # handing the receiver a sequence lower than one it has already seen
        # tells it to play those segments again -- heard as the stream jumping
        # backwards. Serving a short playlist raw did exactly that, which is
        # why this rewrite now happens for every playlist, not only long ones.
        seq = base_seq + drop
        if self._served_seq is not None and seq < self._served_seq:
            seq = self._served_seq
        self._served_seq = seq

        # Restart seams. A segment written by a NEW encoder connection does
        # not continue the previous one's timestamp clock, so it is preceded
        # by a DISCONTINUITY tag -- the receiver then re-initialises its
        # decoder at the seam instead of splicing the two timelines, which
        # played the last few seconds twice and then failed.
        # RFC 8216 4.3.3.1: EXT-X-TARGETDURATION must not change between
        # reloads of a live playlist. ffmpeg recomputes it from whatever is
        # in its own window, so a source with an irregular GOP makes it
        # oscillate: measured 10 -> 6 -> 10 on one channel whose keyframes
        # ran 1.0s to 7.7s apart, 27% of them over 4s. A player sizes its
        # buffer and its live-edge start distance from this number, and
        # handing it a smaller one than it has already acted on invites the
        # rebuffer it is meant to prevent. Ratchet it: never decrease. It
        # must still be free to GROW, because an EXTINF longer than
        # TARGETDURATION is a violation in the other direction.
        #
        # ffmpeg writes it ahead of MEDIA-SEQUENCE, so it arrives in the
        # prefix below rather than the header slice further down; apply the
        # ratchet to both so the layout is not load-bearing.
        def target_ratchet(line: str) -> str:
            if not line.startswith("#EXT-X-TARGETDURATION:"):
                return line
            try:
                value = int(float(line.split(":", 1)[1]))
            except ValueError:
                return line
            value = max(value, self._live_target())
            if self._served_target is not None:
                value = max(value, self._served_target)
            self._served_target = value
            return f"#EXT-X-TARGETDURATION:{value}"

        out = [target_ratchet(line) for line in lines[:seq_idx]
               if not line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:")]
        out.append(f"#EXT-X-MEDIA-SEQUENCE:{seq}")
        first = re.fullmatch(r"seg(\d+)\.ts", lines[segs[drop]].strip())
        if first and self._discont_segs:
            # Preserve timeline IDs when a restart seam leaves the window.
            count = sum(n < int(first.group(1)) for n in self._discont_segs)
            out.append(f"#EXT-X-DISCONTINUITY-SEQUENCE:{count}")
        out.extend(target_ratchet(line)
                   for line in lines[seq_idx + 1:header_end])
        for uri_idx in segs[drop:]:
            num = re.fullmatch(r"seg(\d+)\.ts", lines[uri_idx].strip())
            if num and int(num.group(1)) in self._discont_segs:
                out.append("#EXT-X-DISCONTINUITY")
            out.extend(line for line in lines[block_start(uri_idx):uri_idx + 1]
                       if line != "#EXT-X-DISCONTINUITY")
        # ffmpeg closes a finished source with ENDLIST after the last URI,
        # outside every block copied above. Dropped, a receiver never learns
        # the file ended and waits at the edge for a segment that never comes.
        if "#EXT-X-ENDLIST" in lines[segs[-1]:]:
            out.append("#EXT-X-ENDLIST")
        return ("\n".join(out) + "\n").encode("utf-8")

    @staticmethod
    def _lan_ip() -> str:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()

    def stop(self) -> None:
        # Tear the supervisor's loop condition down FIRST: httpd=None makes
        # _supervise exit, so it never restarts a relay being torn down.
        httpd, self.httpd = self.httpd, None
        # Stop reading the source before killing the encoder it feeds, or the
        # reader spends its next write on a pipe that has just gone.
        source, self.ts_source = self.ts_source, None
        if source is not None:
            source.stop()
        if self._sink is not None:
            self._sink.attach(None)
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        if httpd:
            # Without these the port stays bound and the serving thread stays
            # alive for the life of the app, once per relay. shutdown() waits
            # for serve_forever to notice, and stop() is called from the UI
            # thread, so it goes on a thread of its own.
            threading.Thread(target=httpd.shutdown, daemon=True).start()
            httpd.server_close()
        if self.root:
            shutil.rmtree(self.root, ignore_errors=True)
        self.root = None
        self.play_url = None


class SeekablePipeReader(io.BufferedIOBase):
    """A forward-only byte stream that pyatv can open.

    pyatv 0.17 with miniaudio 1.61 cannot decode a stream it cannot seek.
    Measured offline, the same WAV bytes decode from a BytesIO in 0.03 s and
    fail with DecodeError -17 (MA_AT_END) from a non-seekable reader or an
    asyncio.StreamReader. That was every AirPlay path except a local file:
    the ffmpeg pipe for video and IPTV, audio URLs, YouTube and system audio.

    So the start of the stream, which the decoder and pyatv's metadata parse
    both rewind to, is kept for good, along with a window behind the read
    position. A seek past what has arrived stops at what has arrived: pulling
    a live source forward to answer a probe for its end would never return.

    The source is read directly, never through the event loop. The old reader
    bounced each read through run_coroutine_threadsafe, and pyatv parses
    metadata ON the loop thread, so that read waited on itself for its whole
    30 s timeout and the receiver never switched input.
    """

    HEAD = 256 << 10        # kept for the life of the stream
    BEHIND = 1 << 20        # kept behind the read position
    CHUNK = 64 << 10

    def __init__(self, read, close=None) -> None:
        super().__init__()
        self._source_read = read      # blocking (n) -> bytes, b"" at the end
        self._source_close = close
        self._head = bytearray()
        self._buf = bytearray()
        self._base = 0                # absolute offset of _buf[0]
        self._pos = 0
        self._eof = False

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def _available(self) -> int:
        return self._base + len(self._buf)

    def _fill(self, upto: int) -> None:
        while not self._eof and self._available() < upto:
            chunk = self._source_read(self.CHUNK)
            if not chunk:
                self._eof = True
                break
            if len(self._head) < self.HEAD:
                self._head += chunk[:self.HEAD - len(self._head)]
            self._buf += chunk

    def prefill(self, size: int = CHUNK) -> None:
        """Pull the start of the stream in now, off the event loop."""
        self._fill(size)

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = self.CHUNK
        if self._pos > self._available() + self.BEHIND:
            return b""                # parked by a far seek; see seek()
        if self._pos < self._base:
            if self._pos < len(self._head):
                end = min(len(self._head), self._pos + size)
                data = bytes(self._head[self._pos:end])
                self._pos = end
                return data
            self._pos = self._base    # that span is gone; resume at what is kept
        self._fill(self._pos + size)
        start = self._pos - self._base
        data = bytes(self._buf[start:start + size])
        self._pos += len(data)
        drop = self._pos - self._base - self.BEHIND
        if drop > 0:
            del self._buf[:drop]
            self._base += drop
        return data

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._available()
        else:
            target = offset
        if target - self._available() > self.BEHIND:
            # Far past anything that has arrived. ffmpeg writes a pipe WAV's
            # sizes as 0xFFFFFFFF, so pyatv's metadata parse skips the data
            # chunk by that, then reads samples as chunk sizes and seeks by
            # them. Clamping each seek and reading on walked the whole stream
            # -- forever on a live one, on the event loop -- and the trimmed
            # window then cost all but 1.31 MB of a 4.4 MB file. Park there
            # without pulling; a read from here returns nothing, ending the
            # walk, and the parse seeks back to where it began.
            self._pos = target
            return self._pos
        if 0 < target - self._available() <= self.BEHIND:
            self._fill(target)        # a short skip ahead, e.g. past a chunk
        target = max(0, min(target, self._available()))
        if len(self._head) <= target < self._base:
            target = self._base
        self._pos = target
        return self._pos

    def close(self) -> None:
        closer, self._source_close = self._source_close, None
        if closer is not None:
            try:
                closer()
            except Exception:
                pass
        super().close()


class HlsFileHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive: fewer TCP handshakes

    #: Diagnostic record of recent fetches. Bounded: a long IPTV cast fetches
    #: a segment every couple of seconds for hours, and an unbounded list of
    #: them is a slow leak for something only ever read while debugging.
    relay_requests = collections.deque(maxlen=200)

    _TYPES = {
        ".m3u8": "application/vnd.apple.mpegurl",
        ".ts": "video/mp2t",
        ".m4s": "video/iso.segment",
        ".mp4": "video/mp4",
    }

    def guess_type(self, path):
        # Windows' mimetypes registry maps .ts to TypeScript and .m3u8 to
        # random things; receivers reject those, so force the right types.
        import os as _os
        return self._TYPES.get(_os.path.splitext(path)[1].lower(),
                               "application/octet-stream")

    def end_headers(self):
        # Some cast receivers (esp. FFM-based TVs) refuse HLS without CORS
        # headers, even though the fetch is native. Send permissive ones.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _serve_playlist(self, send_body: bool) -> bool:
        """Serve the relay's current playlist for GET or HEAD.

        Chromecast's media stack can probe a playlist with HEAD before it
        starts its normal GET/poll loop.  A HEAD response has to carry the
        same headers as GET but *no body*: writing playlist bytes there puts
        unexpected bytes into the persistent HTTP/1.1 connection, so the
        next parser can mistake them for the beginning of another response.
        """
        path_only = self.path.split("?")[0]
        if not path_only.rstrip("/").endswith("live.m3u8") or self.server is None:
            return False
        relay = getattr(self.server, "relay", None)
        if relay is None:
            return False
        data = relay.trailing_playlist()
        if data is None:
            return False
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if send_body:
            self.wfile.write(data)
        return True

    def do_GET(self):
        HlsFileHandler.relay_requests.append(
            (time.strftime("%H:%M:%S"), self.path, self.client_address[0]))
        # Playlist requests get the trailing-edge view (see HlsRelay).
        # Strip query string: a receiver appending ?_=N must still match.
        if self._serve_playlist(send_body=True):
            return
        return super().do_GET()

    def do_HEAD(self):
        # HEAD has the same representation headers as GET, but RFC 9110
        # forbids a response body.  In particular, do not delegate to
        # do_GET(): this handler deliberately uses persistent connections.
        if self._serve_playlist(send_body=False):
            return
        return super().do_HEAD()

    def log_message(self, format, *args):
        pass  # keep console quiet


def airplay_hosts(zc) -> list:
    """The IPv4 addresses of everything that offers AirPlay."""
    kinds = ["_raop._tcp.local.", "_airplay._tcp.local."]
    names: set = set()

    def seen(zeroconf, service_type, name, state_change):
        names.add((service_type, name))

    def resolve(service):
        try:
            return zc.get_service_info(*service, 2000)
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        known = [pool.submit(caster_linux.avahi_services, kind, DISCOVER_SECONDS)
                 for kind in kinds]
        browser = zeroconf.ServiceBrowser(zc, kinds, handlers=[seen])
        time.sleep(DISCOVER_SECONDS)
        browser.cancel()
        infos = [info for found in known for info in found.result()]
        infos += pool.map(resolve, list(names))
    hosts = {mdns_host(info) for info in infos if info}
    return sorted(host for host in hosts if host and ":" not in host)


class LoopThread(threading.Thread):
    """Daemon thread owning the asyncio loop for pyatv."""

    def __init__(self) -> None:
        super().__init__(daemon=True, name="caster-asyncio")
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()

    def run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.ready.set()
        self.loop.run_forever()

    def submit(self, coro) -> concurrent.futures.Future:
        """Run a coroutine on the loop and hand back its future.

        Returning it matters: the caller cancels through it on stop and waits
        on it while closing. Dropping it made both no-ops -- the AirPlay
        runner was never cancelled and never waited for, so the app exited
        without letting the receiver tear the session down.
        """
        return asyncio.run_coroutine_threadsafe(coro, self.loop)


#: How each receiver kind is shown in the device list.
KIND_LABELS = {
    "chromecast": "Cast",
    "airplay": "AirPlay",
    "upnp": "UPnP",
    "sonos": "Sonos",
    "roku": "Roku",
    "kodi": "Kodi",
    "musiccast": "MusicCast zone",
}

#: Receivers that can show a picture. Sonos is speakers, and AirPlay here is
#: RAOP, which carries audio only -- pyatv cannot mirror a screen.
VIDEO_KINDS = {"chromecast", "upnp", "roku", "kodi"}


class Device:
    def __init__(self, kind: str, name: str, key: Any,
                 sinks: frozenset = frozenset()) -> None:
        self.kind = kind          # a key of KIND_LABELS
        self.name = name
        self.key = key
        #: Content types the receiver said it accepts, empty when it did not
        #: say. See Device.supports_video.
        self.sinks = sinks
        #: {"host", "zone"} when this device also answers MusicCast, which is
        #: a control channel rather than a transport -- see caster_devices.
        self.musiccast: Optional[dict] = None

    @property
    def host(self) -> str:
        """The device's address, however its protocol happens to record it."""
        key = self.key
        if isinstance(key, dict):
            if key.get("host"):
                return str(key["host"])
            if key.get("ip"):
                return str(key["ip"])
            for field in ("control_url", "base"):
                if key.get(field):
                    return upnp_host(str(key[field]))
            return ""
        return str(getattr(key, "address", "") or "")

    @property
    def supports_video(self) -> bool:
        """Whether sending this device a picture is worth doing.

        A renderer that published its accepted content types has answered
        this outright, and is believed: "UPnP renderer" covers televisions
        and stereo amplifiers alike, and encoding H.264 for an amplifier
        costs a whole encoder to produce something it will refuse. Silence
        falls back to the kind, because plenty of renderers answer
        GetProtocolInfo badly or not at all.
        """
        if self.sinks:
            return any(m.startswith("video/") for m in self.sinks)
        return self.kind in VIDEO_KINDS

    @property
    def label(self) -> str:
        return f"{self.name} ({KIND_LABELS.get(self.kind, self.kind)})"

    def __repr__(self) -> str:
        return f"Device({self.kind}, {self.name!r})"


def _format_time(seconds: float) -> str:
    """Format a playback timestamp as MM:SS or H:MM:SS."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class _FileDropTarget(wx.FileDropTarget):
    """Drop a local media file onto the window to cast it immediately."""

    def __init__(self, on_drop) -> None:
        super().__init__()
        self._on_drop = on_drop

    def OnDropFiles(self, x: int, y: int, filenames: list[str]) -> bool:
        if not filenames:
            return False
        wx.CallAfter(self._on_drop, filenames[0])
        return True


class MainFrame(wx.Frame):
    def __init__(self, show: bool = True) -> None:
        super().__init__(None, title=APP_TITLE, size=(700, 640))
        self.loop_thread = LoopThread()
        self.loop_thread.start()
        self.loop_thread.ready.wait()

        self.devices: dict[str, Device] = {}
        self.current: Optional[Device] = None
        self.cast: Optional[pychromecast.Chromecast] = None
        #: One Zeroconf for every cast connection this session, closed on
        #: exit. See _cast_zeroconf().
        self._cast_zc = None
        self.yt: Optional[YouTubeController] = None
        self.atv = None  # pyatv AppleTV
        #: Per-device tracking for multi-room: stop() needs every connection.
        self._casts: dict[str, pychromecast.Chromecast] = {}
        self._cast_live_loads = {}
        self._cast_recovering = set()
        self._cast_progress = {}
        self._cast_retry_at = {}
        self._sonos_retry_at = {}
        self._atvs: dict[str, object] = {}
        #: Each AirPlay runner's resume/seek event, by device label. One
        #: shared attribute reached only the last room, and a replaced
        #: runner's teardown cleared the new runner's event.
        self._air_wakes: dict[str, asyncio.Event] = {}
        self.stream_task: Optional[asyncio.Task] = None
        self._runner_fut: Optional[concurrent.futures.Future] = None
        #: One runner per selected AirPlay receiver.  ``_runner_fut`` remains
        #: the primary transport-control runner, but Stop must cancel every
        #: RAOP session in a multi-room selection.
        self._air_runner_futs: list[concurrent.futures.Future] = []
        self._stop_flag = True
        self._ffmpeg_proc = None
        self._air_ffmpeg_procs: dict[str, object] = {}
        #: Relays currently running. There is more than one whenever a TS
        #: url goes to more than one receiver, and every one owns an ffmpeg
        #: and an HTTP server that has to be stopped.
        self._relays: list = []
        self._relay_lock = threading.Lock()
        self._relay = None            # the most recent, for transport control
        self._file_server = None
        #: Live captures. Usually one; a selection spanning receivers that
        #: need different wire formats gets one per format.
        self._sources: list = []
        self._targets: list = []     # every device currently being cast to
        self._updating_slider = False
        self._discovering = False
        self._muted = False
        self._pre_mute_volume = 100
        self._cast_started = 0.0
        #: {(host, zone): input} to put back when the cast ends, and the hosts
        #: currently linked into one MusicCast group.
        self._mc_restore: dict = {}
        self._mc_grouped: list = []
        #: Bumped per cast so a restore from an earlier one can tell it is
        #: stale and stand down. See _musiccast_prepare.
        self._mc_epoch = 0
        self._tray = None
        self._cast_dialog = None
        self.instance = None            # what a second start talks to
        #: The thread telling receivers to stop; the next cast waits for it,
        #: or a late stop would end the new playback.
        self._stopping: Optional[threading.Thread] = None
        #: Everything exit has to let finish. See _teardown.
        self._teardown_threads: list = []

        self.settings = Settings()
        self._install_grabber_cache()
        self.speaker = NvdaSpeaker()
        self._last_spoken = ""

        self._build_ui()
        self._bind_events()
        self.status_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_status_timer, self.status_timer)
        self.status_timer.Start(1500)
        # Sleep timer and reconnect share one slow tick; neither needs to be
        # prompt, and a second timer would just be more to shut down.
        self.watchdog_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_watchdog, self.watchdog_timer)
        self.watchdog_timer.Start(15000)

        self.hotkeys = HotkeyManager(self, self._on_hotkey_action)
        if self.settings["global_hotkeys"] and sys.platform == "win32":
            self._report_lost_hotkeys(self.hotkeys.register_all())

        self.vol_slider.SetValue(int(self.settings["volume"]))
        self._update_volume_label(int(self.settings["volume"]))
        self._update_selection_summary()
        self._update_playback_controls()
        self.Layout()
        self.Centre()
        if show:
            self.Show()
            # wxMSW needs an explicit size/layout pass after Show() when a
            # frame hosts nested panels, otherwise controls stay piled at (0,0)
            # until the user manually resizes the window.
            self.SendSizeEvent()
            wx.CallAfter(self.Layout)
        if show and self.settings["discover_on_launch"]:
            self.discover()

    # ---------- UI ----------

    @staticmethod
    def _ui_palette() -> dict[str, wx.Colour]:
        """Adaptive light/dark palette built from the OS theme."""
        try:
            dark = wx.SystemSettings.GetAppearance().IsDark()
        except Exception:
            dark = False
        if dark:
            return {
                "bg": wx.Colour(28, 30, 34),
                "card": wx.Colour(38, 41, 47),
                "border": wx.Colour(62, 67, 77),
                "header": wx.Colour(33, 37, 45),
                "accent": wx.Colour(96, 165, 250),
                "muted": wx.Colour(168, 176, 189),
                "fg": wx.Colour(240, 242, 245),
                "badge_idle": wx.Colour(55, 60, 70),
                "badge_active": wx.Colour(29, 78, 216),
                "badge_fg": wx.Colour(245, 247, 250),
            }
        return {
            "bg": wx.Colour(243, 245, 248),
            "card": wx.Colour(255, 255, 255),
            "border": wx.Colour(216, 222, 232),
            "header": wx.Colour(255, 255, 255),
            "accent": wx.Colour(37, 99, 235),
            "muted": wx.Colour(95, 107, 124),
            "fg": wx.Colour(24, 30, 40),
            "badge_idle": wx.Colour(232, 237, 245),
            "badge_active": wx.Colour(37, 99, 235),
            "badge_fg": wx.Colour(255, 255, 255),
        }

    def _make_card(self, parent: wx.Window, palette: dict[str, wx.Colour]):
        """A subtly bordered card panel with double-buffering on Windows."""
        border = wx.Panel(parent)
        border.SetBackgroundColour(palette["border"])
        inner = wx.Panel(border)
        inner.SetBackgroundColour(palette["card"])
        if wx.Platform == "__WXMSW__":
            border.SetDoubleBuffered(True)
            inner.SetDoubleBuffered(True)
        b_sizer = wx.BoxSizer(wx.VERTICAL)
        b_sizer.Add(inner, 1, wx.EXPAND | wx.ALL, 1)
        border.SetSizer(b_sizer)
        inner_sizer = wx.BoxSizer(wx.VERTICAL)
        inner.SetSizer(inner_sizer)
        return border, inner, inner_sizer

    def _build_ui(self) -> None:
        self._make_menu()
        palette = self._ui_palette()
        self._palette = palette

        root = wx.Panel(self)
        root.SetBackgroundColour(palette["bg"])
        if wx.Platform == "__WXMSW__":
            root.SetDoubleBuffered(True)
        root.SetDropTarget(_FileDropTarget(self._on_file_dropped))
        self._root_panel = root

        vbox = wx.BoxSizer(wx.VERTICAL)

        # ---- Header bar ----
        header = wx.Panel(root)
        header.SetBackgroundColour(palette["header"])
        if wx.Platform == "__WXMSW__":
            header.SetDoubleBuffered(True)
        hdr_sizer = wx.BoxSizer(wx.HORIZONTAL)
        title_lbl = wx.StaticText(header, label=APP_TITLE)
        title_font = title_lbl.GetFont()
        title_font.SetPointSize(title_font.GetPointSize() + 4)
        title_font.MakeBold()
        title_lbl.SetFont(title_font)
        title_lbl.SetForegroundColour(palette["fg"])

        self.lbl_state_badge = wx.StaticText(header, label="Ready")
        badge_font = self.lbl_state_badge.GetFont()
        badge_font.MakeBold()
        self.lbl_state_badge.SetFont(badge_font)
        self.lbl_state_badge.SetForegroundColour(palette["muted"])

        self.btn_settings = wx.Button(header, label="Settin&gs")

        hdr_sizer.Add(title_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 14)
        hdr_sizer.Add(self.lbl_state_badge, 1,
                      wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 12)
        hdr_sizer.Add(self.btn_settings, 0,
                      wx.ALIGN_CENTER_VERTICAL | wx.RIGHT | wx.TOP | wx.BOTTOM, 8)
        header.SetSizer(hdr_sizer)
        vbox.Add(header, 0, wx.EXPAND)
        vbox.Add(wx.StaticLine(root), 0, wx.EXPAND)

        content = wx.BoxSizer(wx.VERTICAL)

        # ---- Card 1: Devices (Where to cast) ----
        dev_border, dev_card, dev_box = self._make_card(root, palette)
        # A checkable list rather than a multi-selection one: arrowing
        # through a wxLB_MULTIPLE list toggles every device it passes over,
        # which makes picking one of ten a fight. Here the arrows move,
        # space ticks, and a screen reader announces the tick state.
        self.device_list = labelled(
            dev_card, dev_box, "&Devices:",
            lambda p: wx.CheckListBox(p, choices=[], size=(-1, 125)),
            proportion=1, border=10)
        self.device_list.SetMinSize((-1, 110))

        dev_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_scan = wx.Button(dev_card, label="&Refresh")
        self.btn_select_all = wx.Button(dev_card, label="Select a&ll")
        self.btn_clear_ticks = wx.Button(dev_card, label="Clear tic&ks")
        self.lbl_selection = wx.StaticText(dev_card, label="No devices found yet.")
        self.lbl_selection.SetForegroundColour(palette["muted"])
        dev_row.Add(self.btn_scan, 0, wx.RIGHT, 6)
        dev_row.Add(self.btn_select_all, 0, wx.RIGHT, 6)
        dev_row.Add(self.btn_clear_ticks, 0, wx.RIGHT, 10)
        dev_row.Add(self.lbl_selection, 1, wx.ALIGN_CENTER_VERTICAL)
        dev_box.Add(dev_row, 0, wx.ALL | wx.EXPAND, 10)
        content.Add(dev_border, 1, wx.EXPAND | wx.BOTTOM, 10)

        # ---- Card 2: Source (What to cast) ----
        src_border, src_card, src_box = self._make_card(root, palette)
        # A combo box, so previously cast URLs are reachable with the arrow
        # keys instead of being retyped.
        self.url_box = labelled(
            src_card, src_box, "&URL or file:",
            lambda p: wx.ComboBox(p, style=wx.TE_PROCESS_ENTER), border=10)
        try:
            self.url_box.SetHint(
                "Paste a URL (YouTube, radio, stream) or drop a local file here...")
        except Exception:
            pass

        src_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_cast = wx.Button(src_card, label="&Play")
        self.btn_cast.SetDefault()
        self.btn_open_file = wx.Button(src_card, label="&Open file...")
        self.btn_screen = wx.Button(src_card, label="Cast scr&een")
        self.btn_window = wx.Button(src_card, label="Cast w&indow")
        self.btn_audio = wx.Button(src_card, label="System &audio")
        if not CAN_CAPTURE:
            for b in (self.btn_screen, self.btn_window, self.btn_audio):
                b.Enable(False)
                b.SetToolTip(CAPTURE_UNSUPPORTED)
        for idx, b in enumerate((self.btn_cast, self.btn_open_file,
                                 self.btn_screen, self.btn_window,
                                 self.btn_audio)):
            src_row.Add(b, 1, wx.RIGHT if idx < 4 else 0, 6)
        src_box.Add(src_row, 0, wx.ALL | wx.EXPAND, 10)
        content.Add(src_border, 0, wx.EXPAND | wx.BOTTOM, 10)

        # ---- Card 3: Playback & Volume ----
        play_border, play_card, play_box = self._make_card(root, palette)

        now_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lbl_now_playing = wx.StaticText(play_card, label="Not playing.")
        self.lbl_now_playing.SetFont(self.lbl_now_playing.GetFont().Bold())
        self.lbl_now_playing.SetForegroundColour(palette["fg"])
        self.lbl_time = wx.StaticText(play_card, label="00:00 / 00:00")
        self.lbl_time.SetForegroundColour(palette["muted"])
        now_row.Add(self.lbl_now_playing, 1, wx.ALIGN_CENTER_VERTICAL)
        now_row.Add(self.lbl_time, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 10)
        play_box.Add(now_row, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 10)

        # Clean sliders without wx.SL_LABELS: wxMSW's SL_LABELS clips "100"
        # and the value text and injects extra statics between label and slider.
        self.pos_slider = labelled(
            play_card, play_box, "Positio&n:",
            lambda p: wx.Slider(p, value=0, minValue=0, maxValue=100,
                                style=wx.SL_HORIZONTAL),
            border=10)

        row = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_back = wx.Button(play_card, label="&Back 10s")
        self.btn_playpause = wx.Button(play_card, label="Pau&se")
        self.btn_stop = wx.Button(play_card, label="S&top")
        self.btn_fwd = wx.Button(play_card, label="For&ward 10s")
        for idx, b in enumerate((self.btn_back, self.btn_playpause,
                                 self.btn_stop, self.btn_fwd)):
            row.Add(b, 1, wx.RIGHT if idx < 3 else 0, 6)
        play_box.Add(row, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 10)

        play_box.Add(wx.StaticLine(play_card), 0,
                     wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 10)

        self.vol_slider = labelled(
            play_card, play_box, "&Volume:",
            lambda p: wx.Slider(p, value=100, minValue=0, maxValue=100,
                                style=wx.SL_HORIZONTAL),
            border=10)

        vol_row = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_mute = wx.Button(play_card, label="&Mute")
        self.lbl_vol_value = wx.StaticText(play_card, label="100%")
        self.lbl_vol_value.SetForegroundColour(palette["muted"])
        vol_row.Add(self.btn_mute, 0, wx.RIGHT, 10)
        vol_row.Add(self.lbl_vol_value, 0, wx.ALIGN_CENTER_VERTICAL)
        play_box.Add(vol_row, 0, wx.ALL | wx.EXPAND, 10)

        content.Add(play_border, 0, wx.EXPAND)
        vbox.Add(content, 1, wx.ALL | wx.EXPAND, 12)
        root.SetSizer(vbox)

        # Frame-level sizer guarantees `root` fills the client area on launch.
        frame_sizer = wx.BoxSizer(wx.VERTICAL)
        frame_sizer.Add(root, 1, wx.EXPAND)
        self.SetSizer(frame_sizer)

        self.status_bar = wx.StatusBar(self)
        self.SetStatusBar(self.status_bar)
        self.status_bar.SetStatusText("Ready.")

        self.Fit()
        best = self.GetSize()
        min_w = max(best.width, self.FromDIP(640))
        min_h = max(best.height, self.FromDIP(580))
        self.SetMinSize((min_w, min_h))
        self.SetSize((max(min_w, self.FromDIP(700)), max(min_h, self.FromDIP(640))))

        self._acc_url_id = wx.NewIdRef()
        self.SetAcceleratorTable(wx.AcceleratorTable([
            (wx.ACCEL_CTRL, ord("D"), self.btn_discover.GetId()),
            (wx.ACCEL_CTRL, ord("U"), self._acc_url_id),
            (wx.ACCEL_CTRL, ord("O"), self.mi_file_id),
        ]))
        self._refresh_recent()
        self.Bind(wx.EVT_MENU, lambda e: self.url_box.SetFocus(),
                  id=self._acc_url_id)
        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _make_menu(self) -> None:
        mb = wx.MenuBar()
        # Device menu
        m = wx.Menu()
        self.btn_discover = m.Append(wx.ID_ANY, "&Discover\tCtrl+D",
                                     "Scan for devices")
        self.btn_discover_id = self.btn_discover.GetId()
        m.AppendSeparator()
        mi_screen = m.Append(wx.ID_ANY, "Cast &screen\tCtrl+S",
                             "Screen plus system audio")
        self.mi_screen_id = mi_screen.GetId()
        mi_window = m.Append(wx.ID_ANY, "Cast &window\tCtrl+W",
                             "One app window plus its audio")
        self.mi_window_id = mi_window.GetId()
        mi_audio = m.Append(
            wx.ID_ANY, "Cast system &audio\tCtrl+Shift+A",
            "System sound only, lowest delay")
        self.mi_audio_id = mi_audio.GetId()
        if not CAN_CAPTURE:
            for item in (mi_screen, mi_window, mi_audio):
                item.Enable(False)
                item.SetHelp(CAPTURE_UNSUPPORTED)
        m.AppendSeparator()
        mi_file = m.Append(wx.ID_ANY, "&Open file...\tCtrl+O",
                           "Cast a local file")
        self.mi_file_id = mi_file.GetId()
        m.AppendSeparator()
        mi_copy = m.Append(wx.ID_ANY, "&Copy stream address\tCtrl+Shift+C",
                           "Copy the stream address")
        self.mi_copy_id = mi_copy.GetId()
        mi_mute = m.Append(wx.ID_ANY, "&Mute\tCtrl+M",
                           "Silence the receiver, keep casting")
        self._mi_mute = mi_mute
        self.mi_mute_id = mi_mute.GetId()
        m.AppendSeparator()
        mi_settings = m.Append(wx.ID_PREFERENCES, "&Settings...\tCtrl+,",
                               "Quality, audio source, hotkeys")
        self.mi_settings_id = mi_settings.GetId()
        mi_quit = m.Append(wx.ID_EXIT, "E&xit\tAlt+F4")
        self.Bind(wx.EVT_MENU, lambda e: self.Close(), mi_quit)
        self._menu_device = m

        # Favourites
        self._menu_favourites = wx.Menu()
        mi_add_fav = self._menu_favourites.Append(
            wx.ID_ANY, "&Add current URL...\tCtrl+B",
            "Save the current URL")
        self.mi_add_fav_id = mi_add_fav.GetId()
        mi_del_fav = self._menu_favourites.Append(
            wx.ID_ANY, "&Remove...", "Delete a saved favourite")
        self.mi_del_fav_id = mi_del_fav.GetId()
        self._menu_favourites.AppendSeparator()
        self._fav_item_ids: dict = {}
        # Help menu
        h = wx.Menu()
        mi_keys = h.Append(wx.ID_ANY, "&Keyboard shortcuts")
        self.Bind(wx.EVT_MENU, lambda e: self._show_shortcuts(), mi_keys)
        mi_update = h.Append(wx.ID_ANY, "Check for &updates...",
                             "Check GitHub Releases for a newer Caster")
        self.mi_update_id = mi_update.GetId()
        mi_report = h.Append(wx.ID_ANY, "Report an &issue on GitHub...",
                             "Describe a problem or an idea, then send it as a GitHub issue")
        self.Bind(wx.EVT_MENU,
                  lambda e: report_issue(self, "serrebidev/Caster", f"{APP_TITLE} {APP_VERSION}"),
                  mi_report)
        mi_about = h.Append(wx.ID_ABOUT, "&About")
        self.Bind(wx.EVT_MENU,
                  lambda e: show_about(
                      self, f"About {APP_TITLE}", f"{APP_TITLE} {APP_VERSION}",
                      "Casts URLs, files, the screen or an app window to "
                      "Chromecast, Sonos, Roku, Kodi, UPnP/DLNA and "
                      "AirPlay.\n\n"
                      "Shortcuts: Help, Keyboard shortcuts.\n\n"
                      "Author: serrebidev.",
                      serrebi_links("serrebidev/Caster", "serrebi/Caster", branch="master")),
                  mi_about)
        mb.Append(m, "&Cast")
        mb.Append(self._menu_favourites, "&Favourites")
        mb.Append(h, "&Help")
        self.SetMenuBar(mb)
        self._rebuild_favourites()

    def _bind_events(self) -> None:
        self.Bind(wx.EVT_MENU, lambda e: self.discover(),
                  id=self.btn_discover_id)
        self.Bind(wx.EVT_MENU, lambda e: self.cast_screen(),
                  id=self.mi_screen_id)
        self.Bind(wx.EVT_MENU, lambda e: self.cast_window(),
                  id=self.mi_window_id)
        self.Bind(wx.EVT_MENU, lambda e: self.cast_audio(),
                  id=self.mi_audio_id)
        self.Bind(wx.EVT_MENU, lambda e: self.copy_stream_url(),
                  id=self.mi_copy_id)
        self.Bind(wx.EVT_MENU, lambda e: self.toggle_mute(),
                  id=self.mi_mute_id)
        self.Bind(wx.EVT_MENU, lambda e: self.show_settings(),
                  id=self.mi_settings_id)
        self.Bind(wx.EVT_MENU, lambda e: self.add_favourite(),
                  id=self.mi_add_fav_id)
        self.Bind(wx.EVT_MENU, lambda e: self.remove_favourite(),
                  id=self.mi_del_fav_id)
        self.Bind(wx.EVT_MENU, lambda e: self.check_for_updates(),
                  id=self.mi_update_id)
        self.url_box.Bind(wx.EVT_TEXT_ENTER, lambda e: self.play())
        self.Bind(wx.EVT_MENU, lambda e: self.open_file(),
                  id=self.mi_file_id)
        self.btn_settings.Bind(wx.EVT_BUTTON, lambda e: self.show_settings())
        self.btn_scan.Bind(wx.EVT_BUTTON, lambda e: self.discover())
        self.btn_select_all.Bind(wx.EVT_BUTTON, lambda e: self._check_all_devices(True))
        self.btn_clear_ticks.Bind(wx.EVT_BUTTON, lambda e: self._check_all_devices(False))
        self.btn_cast.Bind(wx.EVT_BUTTON, lambda e: self.play())
        self.btn_open_file.Bind(wx.EVT_BUTTON, lambda e: self.open_file())
        self.btn_screen.Bind(wx.EVT_BUTTON, lambda e: self.cast_screen())
        self.btn_window.Bind(wx.EVT_BUTTON, lambda e: self.cast_window())
        self.btn_audio.Bind(wx.EVT_BUTTON, lambda e: self.cast_audio())
        self.btn_playpause.Bind(wx.EVT_BUTTON, lambda e: self.toggle_pause())
        self.btn_stop.Bind(wx.EVT_BUTTON, lambda e: self.stop())
        self.btn_back.Bind(wx.EVT_BUTTON, lambda e: self.seek_relative(-10))
        self.btn_fwd.Bind(wx.EVT_BUTTON, lambda e: self.seek_relative(10))
        self.btn_mute.Bind(wx.EVT_BUTTON, lambda e: self.toggle_mute())
        self.device_list.Bind(wx.EVT_LISTBOX,
                              lambda e: self._on_device_selected())
        self.device_list.Bind(wx.EVT_CHECKLISTBOX,
                              lambda e: self._on_device_selected())
        self.vol_slider.Bind(wx.EVT_SLIDER, self._on_volume)
        self.pos_slider.Bind(wx.EVT_SCROLL_CHANGED, self._on_seek_release)
        if sys.platform != "win32":
            # Windows sends CHANGED for keys and mouse alike; binding these
            # as well there sent every seek twice.
            self.pos_slider.Bind(wx.EVT_SCROLL_THUMBRELEASE,
                                 self._on_seek_release)
            self.pos_slider.Bind(wx.EVT_KEY_UP, self._on_seek_key)

    # ---------- helpers ----------

    def set_status(self, text: str, speak: bool = True) -> None:
        self.status_bar.SetStatusText(text)
        # A status bar is read on request, not when it changes, so without
        # this the outcome of a cast is silent. Repeats are dropped: the
        # position tick rewrites this every 1.5 seconds.
        if speak and text != self._last_spoken and self.settings["speak_status"]:
            self._last_spoken = text
            self.speaker.speak(text)

    def _ensure_tray(self) -> bool:
        if self._tray is not None:
            return True
        try:
            self._tray = TrayIcon(self, [
                ("&Show Caster", lambda: self._tray.restore()),
                ("-", None),
                ("Cast system &audio", self.cast_audio),
                ("Cast &screen", self.cast_screen),
                ("&Stop casting", self.stop),
                ("-", None),
                ("&Quit", self._quit_from_tray),
            ])
            return True
        except Exception:
            self._tray = None
            return False

    def _quit_from_tray(self) -> None:
        # A forced close cannot be vetoed, so it exits instead of hiding
        # again. Switching the setting off to get past the veto meant one
        # Quit permanently disabled closing to the notification area.
        wx.CallAfter(self.Close, True)

    def _show_shortcuts(self) -> None:
        wx.MessageBox(
            "In the window:\n"
            "Ctrl+D scan for devices\n"
            "Ctrl+U jump to the URL box\n"
            "Ctrl+S cast the screen\n"
            "Ctrl+W cast an app window\n"
            "Ctrl+Shift+A cast system audio only\n"
            "Ctrl+O cast a local file\n"
            "Ctrl+B save the URL as a favourite\n"
            "Ctrl+Shift+C copy the stream address\n"
            "Ctrl+M mute\n"
            "Space ticks a device for multi-room"
            + ("\n\nAnywhere in Windows:\n" + HotkeyManager.describe()
               if sys.platform == "win32" else ""),
            "Keyboard shortcuts", wx.ICON_INFORMATION)

    def check_for_updates(self) -> None:
        """Check GitHub Releases without holding the wx event loop."""
        if caster_update.store_app_id():
            self.set_status("The Microsoft Store updates this copy. Opening it.")
            os.startfile(caster_update.STORE_UPDATES_URL)
            return
        self.set_status("Checking for updates...", speak=False)

        def worker() -> None:
            try:
                update = caster_update.latest_update(APP_VERSION)
            except Exception as exc:
                self._ui(self.set_status, f"Update check failed: {exc}")
                return
            if update is None:
                self._ui(self.set_status, "No newer release found.")
                return
            self._ui(self._offer_update, update)

        threading.Thread(target=worker, daemon=True,
                         name="caster-update-check").start()

    def _offer_update(self, update) -> None:
        version = ".".join(map(str, update.version))
        if sys.platform != "win32":
            # The in-place installer is Windows-only; send people to the page.
            if wx.MessageBox(
                    f"Caster {version} is available. Open the download page?",
                    "Caster update",
                    wx.YES_NO | wx.YES_DEFAULT | wx.ICON_INFORMATION,
                    self) == wx.YES:
                wx.LaunchDefaultBrowser(
                    "https://github.com/serrebidev/Caster/releases/latest")
            return
        answer = wx.MessageBox(
            f"Caster {version} is available. Download and install it?\n\n"
            "Caster will close only after the download completes.",
            "Caster update", wx.YES_NO | wx.YES_DEFAULT | wx.ICON_INFORMATION,
            self)
        if answer != wx.YES:
            self.set_status("Update not downloaded.", speak=False)
            return
        self.set_status(f"Downloading Caster {version}...", speak=False)

        def worker() -> None:
            try:
                archive = caster_update.download(update)
            except Exception as exc:
                self._ui(self.set_status, f"Update download failed: {exc}")
                return
            self._ui(self._install_update, update, archive)

        threading.Thread(target=worker, daemon=True,
                         name="caster-update-download").start()

    def _install_update(self, update, archive: str) -> None:
        version = ".".join(map(str, update.version))
        answer = wx.MessageBox(
            f"Caster {version} is downloaded and ready to install.\n\n"
            "Install now? All running copies of Caster will close, ending "
            "any active casts. Caster will update invisibly and reopen.",
            "Caster update", wx.YES_NO | wx.YES_DEFAULT | wx.ICON_INFORMATION,
            self)
        if answer != wx.YES:
            caster_update.discard(archive)
            self.set_status("Update cancelled.", speak=False)
            return
        try:
            caster_update.launch_installer(archive)
        except Exception as exc:
            caster_update.discard(archive)
            self.set_status(f"Update install failed: {exc}")
            return
        self.set_status(f"Installing Caster {version}.")
        # The detached helper waits for this process to release Caster.exe.
        # Forced, so "close to the notification area" cannot veto it: a hidden
        # window was force-killed by the helper with every cast still running.
        self.Close(force=True)

    def selected_devices(self) -> list:
        """Every ticked device, or just the highlighted one if none is ticked.

        Ticking is for multi-room. Casting to a single device should not
        require ticking it first, so the cursor position stands in when
        nothing is ticked.
        """
        indices = list(self.device_list.GetCheckedItems())
        if not indices:
            current = self.device_list.GetSelection()
            if current == wx.NOT_FOUND:
                return []
            indices = [current]
        return [dev for dev in
                (self.devices.get(self.device_list.GetString(i))
                 for i in indices)
                if dev is not None]

    def selected_device(self) -> Optional[Device]:
        """The primary device: the first selection.

        Transport controls act on this one. Volume and stop act on every
        selected device, because those are the ones that make sense to apply
        to a whole room at once.
        """
        chosen = self.selected_devices()
        return chosen[0] if chosen else None

    def _report_lost_hotkeys(self, failed: list) -> None:
        """Say which system-wide hotkeys another program already owns.

        Silently losing one is worse than it sounds: the hotkey still does
        something, just in whichever program claimed it first, so the only
        symptom is Caster appearing to ignore a key it documents.
        """
        if not failed:
            return
        names = ", ".join(sorted(failed))
        self.set_status(f"Hotkeys already used by another program: {names}.",
                        speak=False)

    def _ui(self, fn, *args, **kwargs) -> None:
        # Keywords forwarded too: set_status(speak=False) is the common case,
        # and dropping them here turned a status line into a TypeError that
        # surfaced as "Cast error" with the real failure nowhere in sight.
        wx.CallAfter(fn, *args, **kwargs)

    def _is_current(self, session: list) -> bool:
        """Whether `session` (a cast's _targets list) is still the live cast.

        _stop_flag alone cannot say: the next cast clears it again, and a
        worker left over from the previous one then carried on.
        """
        return not self._stop_flag and self._targets is session

    def _if_current(self, session: list, fn, *args) -> None:
        if self._is_current(session):
            fn(*args)

    def _teardown(self, target, name: str) -> threading.Thread:
        """Run cleanup off the UI thread, and let exit wait for it: a daemon
        thread dies with the process, so its work was lost on Quit."""
        thread = threading.Thread(target=target, daemon=True, name=name)
        self._teardown_threads = [
            t for t in self._teardown_threads if t.is_alive()] + [thread]
        thread.start()
        return thread

    def _wait_stopping(self) -> None:
        if self._stopping is not None:
            self._stopping.join()

    def _on_file_dropped(self, path: str) -> None:
        if os.path.isfile(path):
            self.url_box.SetValue(path)
            self.cast_file(path)

    def _check_all_devices(self, checked: bool) -> None:
        count = self.device_list.GetCount()
        for i in range(count):
            self.device_list.Check(i, checked)
        self._update_selection_summary()
        if count:
            self.set_status(
                f"All {count} devices ticked." if checked
                else "Cleared device ticks.")

    def _update_selection_summary(self) -> None:
        lbl = getattr(self, "lbl_selection", None)
        dev_list = getattr(self, "device_list", None)
        if lbl is None or dev_list is None:
            return
        count = dev_list.GetCount()
        checked = list(dev_list.GetCheckedItems())
        sel = dev_list.GetSelection()
        if getattr(self, "btn_select_all", None) is not None:
            self.btn_select_all.Enable(count > 0)
        if getattr(self, "btn_clear_ticks", None) is not None:
            self.btn_clear_ticks.Enable(len(checked) > 0)
        if count == 0:
            lbl.SetLabel("No devices found yet.")
        elif len(checked) > 1:
            lbl.SetLabel(f"{len(checked)} devices ticked (multi-room).")
        elif len(checked) == 1:
            lbl.SetLabel(f"1 device ticked: {dev_list.GetString(checked[0])}")
        elif sel != wx.NOT_FOUND:
            lbl.SetLabel(f"Selected: {dev_list.GetString(sel)}")
        else:
            lbl.SetLabel(f"{count} device(s) available.")

    def _set_now_playing(self, text: str) -> None:
        lbl = getattr(self, "lbl_now_playing", None)
        if lbl is not None:
            lbl.SetLabel(text)
            lbl.GetParent().Layout()

    def _set_time_label(self, text: str) -> None:
        lbl = getattr(self, "lbl_time", None)
        if lbl is not None:
            lbl.SetLabel(text)
            lbl.GetParent().Layout()

    def _set_state_badge(self, text: str, active: bool = False) -> None:
        badge = getattr(self, "lbl_state_badge", None)
        if badge is None:
            return
        badge.SetLabel(text)
        palette = getattr(self, "_palette", None)
        if palette:
            badge.SetForegroundColour(
                palette["accent"] if active else palette["muted"])
        badge.GetParent().Layout()

    def _update_volume_label(self, level: int) -> None:
        lbl = getattr(self, "lbl_vol_value", None)
        if lbl is not None:
            lbl.SetLabel("Muted" if self._muted else f"{int(level)}%")
            lbl.GetParent().Layout()

    def _update_playback_controls(self, seekable: Optional[bool] = None) -> None:
        active = bool(self._targets) and not self._stop_flag
        btn_stop = getattr(self, "btn_stop", None)
        if btn_stop is not None:
            btn_stop.Enable(active)
        primary = self.current if active else None
        can_pause = active and (
            self.cast is not None
            or self.atv is not None
            or (primary is not None and primary.kind in ("kodi", "roku")))
        if getattr(self, "btn_playpause", None) is not None and hasattr(
                self.btn_playpause, "Enable"):
            self.btn_playpause.Enable(can_pause)
        if seekable is None:
            can_seek = active and (
                (self.cast is not None
                 and not self._cast_live_loads
                 and not self._sources)
                or (self.atv is not None and self._air_seekable()))
        else:
            can_seek = active and seekable
        for name in ("btn_back", "btn_fwd", "pos_slider"):
            ctrl = getattr(self, name, None)
            if ctrl is not None and hasattr(ctrl, "Enable"):
                ctrl.Enable(can_seek)
        if not active:
            self._set_now_playing("Not playing.")
            self._set_time_label("00:00 / 00:00")
            self._set_state_badge("Ready", active=False)
        else:
            self._set_state_badge("Casting", active=True)

    def _sync_mute_ui(self) -> None:
        btn = getattr(self, "btn_mute", None)
        if btn is not None:
            btn.SetLabel("Un&mute" if self._muted else "&Mute")
        mi = getattr(self, "_mi_mute", None)
        if mi is not None:
            mi.SetItemLabel("Un&mute\tCtrl+M" if self._muted else "&Mute\tCtrl+M")
        if hasattr(self, "vol_slider"):
            self._update_volume_label(self.vol_slider.GetValue())

    # ---------- discovery ----------

    def discover(self) -> None:
        if getattr(self, "_discovering", False):
            self.set_status("Already scanning...", speak=False)
            return
        self._discovering = True
        btn_scan = getattr(self, "btn_scan", None)
        if btn_scan is not None:
            btn_scan.Enable(False)
            btn_scan.SetLabel("Scanning...")
        self._set_state_badge("Scanning...", active=True)
        self.set_status("Scanning...")
        threading.Thread(target=self._discover_sync, daemon=True).start()

    def _scan_chromecast(self, zc) -> dict:
        """Cast devices, by browsing _googlecast._tcp directly.

        pychromecast's own browser misses some Cast devices (e.g. the FFM
        smart TVs here), so read the TXT records ourselves. Each service is
        resolved the moment it is announced instead of after the browse
        window closes: resolving them one at a time, several seconds
        apiece, was most of what made a scan feel slow.
        """
        if zc is None:
            return {}

        found: dict[str, Device] = {}
        seen: set[str] = set()
        lock = threading.Lock()
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="cast-resolve")

        done: set[str] = set()

        def resolve(type_: str, name: str, info=None) -> None:
            try:
                info = info or zc.get_service_info(type_, name, 3000)
            except Exception:
                return
            if not info or not info.addresses:
                return
            props = {}
            for k, v in info.properties.items():
                kd = k.decode() if isinstance(k, bytes) else k
                vd = (
                    v.decode(errors="replace")
                    if isinstance(v, bytes)
                    else (v or "")
                )
                props[kd] = vd
            host = mdns_host(info)
            if not host:
                return
            fn = props.get("fn") or name.split(".")[0]
            with lock:
                if name in done:
                    return
                done.add(name)
                # Two Cast devices sharing a friendly name collapse into one.
                # Disambiguate by appending the IP so both appear in the list.
                key = fn
                if key in found:
                    key = f"{fn} ({host})"
                # The list is keyed by label, so the name has to differ too.
                found[key] = Device("chromecast", key, {
                    "host": host,
                    "port": info.port or 8009,
                    "uuid": props.get("id") or uuidlib.uuid4().hex,
                    "model": props.get("md") or "Chromecast",
                })

        class _Listener:
            def add_service(self, zc_, type_, name):
                with lock:
                    if name in seen:
                        return
                    seen.add(name)
                pool.submit(resolve, type_, name)

            def update_service(self, zc_, type_, name):
                pass

            def remove_service(self, zc_, type_, name):
                pass

        def ask_avahi() -> None:
            kind = "_googlecast._tcp.local."
            for info in caster_linux.avahi_services(kind, DISCOVER_SECONDS):
                resolve(kind, info.name, info)

        pool.submit(ask_avahi)
        browser = None
        try:
            browser = zeroconf.ServiceBrowser(
                zc, "_googlecast._tcp.local.", _Listener())
            time.sleep(DISCOVER_SECONDS)
        finally:
            if browser is not None:
                try:
                    browser.cancel()
                except Exception:
                    pass
            # Waits for the resolves already in flight; they were started
            # while the browse window was still open, so this is a tail of
            # a fraction of a second rather than another full round.
            pool.shutdown(wait=True)
        return found

    def _scan_airplay(self, zc=None) -> dict:
        found: dict[str, Device] = {}
        # pyatv has devices answer to a port of its own, where a Linux
        # firewall drops the replies. So find the addresses first, then ask
        # each device directly.
        hosts = None
        if caster_linux.IS_LINUX and zc is not None:
            hosts = airplay_hosts(zc)
            if not hosts:
                return found
        futs = asyncio.run_coroutine_threadsafe(
            pyatv.scan(self.loop_thread.loop, timeout=DISCOVER_SECONDS,
                       protocol={Protocol.RAOP, Protocol.AirPlay}, hosts=hosts),
            self.loop_thread.loop,
        )
        for cfg in futs.result(DISCOVER_SECONDS + 15):
            if not cfg.name:
                continue
            # This app sends audio through RAOP. An AirPlay-only
            # advertisement, or one that only takes its owner's own Apple
            # devices, cannot receive anything Caster can send. Showing it
            # anyway produces an inevitable, unexplained connection failure.
            # One that wants a code first is paired on its first cast.
            raop = next((service for service in cfg.services
                         if service.protocol == Protocol.RAOP), None)
            if (raop is None
                    or raop.pairing not in (PairingRequirement.NotNeeded,
                                            PairingRequirement.Mandatory)):
                continue
            # Sonos advertises AirPlay 2, and streaming to it that way
            # fails: it demands MFi hardware authentication no Python
            # client can perform, and refuses the audio port. Its own
            # protocol is discovered separately and works.
            if looks_like_sonos(cfg.name, str(
                    getattr(cfg, "device_info", ""))):
                continue
            found.setdefault(cfg.name, Device("airplay", cfg.name, cfg))
        return found

    # ---- MusicCast ----
    #
    # MusicCast is a control channel, not a transport: a Yamaha receiver takes
    # its audio over AirPlay or DLNA like anything else, and answers YXC on
    # port 80 alongside. So it is attached to whichever device entry won
    # discovery rather than being a device kind of its own -- the alternative
    # is a second entry for the same box that plays nothing.

    def _attach_musiccast(self, found: dict) -> None:
        """Attach MusicCast control to any discovered device that speaks it,
        and add an entry for each extra zone the unit has."""
        by_host: dict = {}
        for device in found.values():
            host = device.host
            if host:
                by_host.setdefault(host, device)
        if not by_host:
            return
        try:
            units = musiccast_discover_at(list(by_host))
        except Exception:
            traceback.print_exc()
            return
        for host, info in units.items():
            device = by_host[host]
            device.musiccast = {"host": host, "zone": "main",
                                "model": info.get("model", "")}
            # Extra zones are separate amplifiers fed by the same stream, so
            # they are worth offering as their own targets: ticking one wakes
            # it and puts it on the same input. It is not a separate cast --
            # the audio still arrives once, by whatever protocol the unit's
            # main entry uses.
            for zone in info.get("zones", [])[1:]:
                label = f"{device.name} {zone.replace('zone', 'Zone ')}"
                if label in found:
                    continue
                extra = Device("musiccast", label,
                               {"host": host, "zone": zone,
                                "follows": device.name})
                extra.musiccast = {"host": host, "zone": zone,
                                   "model": info.get("model", "")}
                found[label] = extra

    def _musiccast_targets(self) -> list:
        """(host, zone) for every selected device that speaks MusicCast."""
        seen, out = set(), []
        for device in (self._targets or []):
            mc = device.musiccast
            if not mc:
                continue
            pair = (mc["host"], mc["zone"])
            if pair not in seen:
                seen.add(pair)
                out.append(pair)
        return out

    def _musiccast_prepare(self, devices: list) -> None:
        """Wake and aim every MusicCast zone about to be cast to.

        A receiver in network standby accepts a stream and plays it into a
        powered-down amplifier, which is indistinguishable from a cast that
        failed; and the network input has to be selected before the push, or
        a MusicCast unit ignores it and says nothing. Both are done here,
        before a byte is sent, and neither is allowed to fail the cast.
        """
        # Every cast gets a number. A restore belonging to an older cast
        # must never run: it would switch the receiver off the stream that is
        # playing right now. Casting, stopping, and casting again within a few
        # seconds is ordinary use, and that is exactly when it happened --
        # the previous cast's restore landed in the middle of the next one and
        # put the amplifier back on the television, silently.
        self._mc_epoch += 1
        wanted = {}
        for device in devices:
            mc = device.musiccast
            if not mc:
                continue
            want = "server"
            if device.kind == "airplay":
                # RAOP makes the receiver select its own AirPlay input as the
                # session opens. Setting it here as well is at best redundant
                # and at worst a fight with the receiver over which input it
                # should be on while the stream is starting.
                want = ""
            elif device.kind == "musiccast":
                # A follower zone plays whatever the main zone is fed.
                want = ""
            wanted[(mc["host"], mc["zone"])] = want
        for (host, zone), want in wanted.items():
            try:
                previous = yxc_status(host, zone)
                if previous.get("input") and (host, zone) not in self._mc_restore:
                    self._mc_restore[(host, zone)] = previous["input"]
                if self.settings["musiccast_power_on"]:
                    yxc_set_power(host, True, zone)
                # The receiver's own volume is the authority, and the slider
                # follows it. The reverse -- pushing a remembered percentage
                # onto the amplifier as a cast begins -- turns a slider left
                # at 100 into 161 of 161 on an AV receiver, which is a room
                # at full output with no warning. Never do that implicitly.
                current = yxc_get_volume(host, zone)
                if current >= 0 and zone == "main":
                    self._ui(self._sync_volume_slider, current)
                if want:
                    yxc_set_input(host, want, zone)
                control = self.settings["musiccast_link_control"]
                delay = self.settings["musiccast_link_audio_delay"]
                if control:
                    yxc_set_link_control(host, control, zone)
                # Documented as ignored while Link Control is on Stability
                # Boost, so it is not even attempted there.
                if delay and control != "stability":
                    yxc_set_link_audio_delay(host, delay, zone)
            except Exception:
                traceback.print_exc()

    def _musiccast_restore(self) -> None:
        """Put every MusicCast zone back on the input it was showing.

        Without this a cast leaves the receiver parked on its network input
        with nothing playing, and the television it was on before is silent
        until someone finds the remote.
        """
        restore, self._mc_restore = dict(self._mc_restore), {}
        if not restore or not self.settings["musiccast_restore_input"]:
            return
        epoch = self._mc_epoch

        def worker() -> None:
            # The transport is still tearing down when stop() returns: an
            # AirPlay session that has not finished closing puts the receiver
            # back on its own input a moment later, undoing a restore sent too
            # early. So this waits for the stream to let go, then checks that
            # the input actually stuck.
            for _ in range(4):
                time.sleep(0.5)
                if self._mc_epoch != epoch:
                    return          # a new cast started; it owns the input now
            for (host, zone), previous in restore.items():
                for _ in range(3):
                    if self._mc_epoch != epoch or self._targets:
                        return
                    try:
                        if yxc_current_input(host, zone) == previous:
                            break
                        yxc_set_input(host, previous, zone)
                    except Exception:
                        pass
                    time.sleep(1.5)
        self._teardown(worker, "musiccast-restore")

    def _group_musiccast(self, devices: list) -> list:
        """Link several MusicCast units so one stream feeds them all in sync.

        Same reasoning as _group_sonos: sending each unit its own copy leaves
        them audibly out of step, and the receiver can do the syncing itself.
        With a single MusicCast unit selected -- the ordinary case -- this
        does nothing at all.
        """
        hosts, mains = [], []
        for device in devices:
            mc = device.musiccast
            if mc and mc["zone"] == "main" and device.kind != "musiccast":
                hosts.append(mc["host"])
                mains.append(device)
        if len(hosts) < 2:
            return devices
        try:
            server = musiccast_group(hosts)
        except Exception as exc:
            self._ui(self.set_status, f"MusicCast grouping failed: {exc}")
            return devices
        self._mc_grouped = list(hosts)
        keep = [d for d in mains if d.musiccast["host"] == server] or mains[:1]
        return [d for d in devices if d not in mains] + keep

    def _scan_upnp(self) -> dict:
        found: dict[str, Device] = {}
        for name, url, maker, sinks in upnp_discover(
                timeout=DISCOVER_SECONDS):
            # A Sonos answers UPnP too, but wants its own transport
            # handling and its own grouping; it is discovered natively
            # by _scan_sonos. Listing it twice would just offer the
            # worse path.
            if looks_like_sonos(name, maker):
                continue
            found.setdefault(
                name, Device("upnp", name,
                             {"control_url": url.replace("&amp;", "&")},
                             sinks=sinks))
        return found

    def _scan_sonos(self) -> dict:
        return {
            name: Device("sonos", name, {"ip": ip})
            for name, ip in sonos_discover(
                timeout=DISCOVER_SECONDS,
                seed_ips=self.settings["sonos_seed_ips"])
        }

    def _scan_roku(self) -> dict:
        return {name: Device("roku", name, {"base": base})
                for name, base in roku_discover(timeout=DISCOVER_SECONDS)}

    def _scan_kodi(self, zc) -> dict:
        return {name: Device("kodi", name, {"base": base})
                for name, base in kodi_discover(
                    timeout=DISCOVER_SECONDS, zc=zc)}

    def _discover_sync(self) -> None:
        """Scan every protocol at once.

        Each of these waits out a fixed listen window -- SSDP, mDNS and
        pyatv all collect replies over several seconds rather than
        answering at once -- so run one after another the scan cost the
        sum of six windows, well over half a minute. Run together it
        costs the longest single window instead.
        """
        try:
            # One Zeroconf for both mDNS scans. A second instance would
            # bind port 5353 again and send the same queries twice for
            # nothing; the two browsers on it are independent.
            zc = zeroconf.Zeroconf()
        except Exception:
            traceback.print_exc()
            zc = None

        scans = [
            ("chromecast", lambda: self._scan_chromecast(zc)),
            ("airplay", lambda: self._scan_airplay(zc)),
            ("upnp", self._scan_upnp),
            ("sonos", self._scan_sonos),
            ("roku", self._scan_roku),
            ("kodi", lambda: self._scan_kodi(zc)),
        ]

        def run(scan) -> dict:
            try:
                return scan() or {}
            except Exception:
                # One missing protocol should cost its own devices and
                # nothing else, so a failure here is never raised out.
                traceback.print_exc()
                return {}

        results: dict[str, dict] = {}
        try:
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=len(scans),
                    thread_name_prefix="discover") as pool:
                futures = {pool.submit(run, scan): key for key, scan in scans}
                for done, fut in enumerate(
                        concurrent.futures.as_completed(futures), start=1):
                    results[futures[fut]] = fut.result()
                    # Deliberately not spoken: six progress lines in a row
                    # would talk over the result that actually matters.
                    self._ui(self.set_status,
                             f"Scanning... {done} of {len(scans)} done.",
                             False)
        finally:
            if zc is not None:
                try:
                    zc.close()
                except Exception:
                    pass

        # Merged in a fixed order rather than in the order the scans
        # happened to finish, so which protocol answered first cannot
        # change what ends up in the list. Sonos is applied last and wins
        # outright: it answers AirPlay and UPnP as well, and only its own
        # protocol actually plays.
        found: dict[str, Device] = {}
        for key in ("chromecast", "airplay", "upnp", "roku", "kodi"):
            for name, device in results.get(key, {}).items():
                seen = found.get(name)
                if seen is None:
                    found[name] = device
                elif (device.sinks and device.supports_video
                        and not seen.supports_video):
                    # One box answering two protocols under one name: keep the
                    # answer that can do more. A television advertises AirPlay
                    # and DLNA both, and AirPlay here is RAOP -- audio only --
                    # so first-come would silently cost it its picture. Order
                    # still decides every tie, so an amplifier (no video on
                    # either) keeps the AirPlay path, which is the better one.
                    # Only a published sink list counts as proof: a renderer
                    # that answered nothing must not displace a working entry
                    # on the strength of what its kind usually implies.
                    found[name] = device
        found.update(results.get("sonos", {}))
        self._attach_musiccast(found)

        self._ui(self._apply_devices, found)

    def _apply_devices(self, found: dict[str, Device]) -> None:
        self._discovering = False
        btn_scan = getattr(self, "btn_scan", None)
        if btn_scan is not None:
            btn_scan.Enable(True)
            btn_scan.SetLabel("&Refresh")
        # Preserve checked multi-room devices and cursor selection across rescans.
        prev_checked = {self.device_list.GetString(i)
                        for i in self.device_list.GetCheckedItems()}
        prev_sel_idx = self.device_list.GetSelection()
        prev_sel = (self.device_list.GetString(prev_sel_idx)
                    if prev_sel_idx != wx.NOT_FOUND else "")
        # Keyed by display label only: the list box hands back a label, and
        # keeping bare names in here too meant two entries per device.
        self.devices = {dev.label: dev for dev in found.values()}
        labels = sorted(self.devices)
        self.device_list.Clear()
        for label in labels:
            self.device_list.Append(label)
        for pos, label in enumerate(labels):
            if label in prev_checked:
                self.device_list.Check(pos, True)
        restored = False
        if prev_sel and prev_sel in self.devices:
            idx = self.device_list.FindString(prev_sel)
            if idx != wx.NOT_FOUND:
                self.device_list.SetSelection(idx)
                restored = True
        if self._cast_dialog:
            self._cast_dialog.fill()
        self.set_status(f"{len(self.devices)} device(s).")
        if not restored and self.settings["reselect_last_device"]:
            self._reselect_last_device()
        self._update_selection_summary()
        if not (bool(self._targets) and not self._stop_flag):
            self._set_state_badge(f"{len(self.devices)} device(s)", active=False)

    def _reselect_last_device(self) -> None:
        """Select the most recently used device that is on the network.

        Without this every launch starts with nothing selected, and the
        first action is always the same hunt through the list.
        """
        for label in self.settings["last_devices"]:
            index = self.device_list.FindString(label)
            if index != wx.NOT_FOUND:
                self.device_list.SetSelection(index)
                try:
                    self.device_list.EnsureVisible(index)
                except Exception:
                    pass
                self._on_device_selected()
                self.set_status(f"{len(self.devices)} device(s). "
                                f"{label} selected.")
                return

    def _refresh_recent(self) -> None:
        """Reload the URL box's drop-down without disturbing what is typed."""
        typed = self.url_box.GetValue()
        self.url_box.Set(self.settings["recent_urls"])
        self.url_box.SetValue(typed)

    def _rebuild_favourites(self) -> None:
        for item_id in list(self._fav_item_ids):
            item = self._menu_favourites.FindItemById(item_id)
            if item:
                self._menu_favourites.Delete(item)
        self._fav_item_ids.clear()
        for fav in self.settings["favourites"]:
            item = self._menu_favourites.Append(
                wx.ID_ANY, fav["name"], fav["url"])
            self._fav_item_ids[item.GetId()] = fav["url"]
            self.Bind(wx.EVT_MENU,
                      lambda e, u=fav["url"]: self._play_favourite(u), item)

    def _play_favourite(self, url: str) -> None:
        self.url_box.SetValue(url)
        self.play()

    def add_favourite(self) -> None:
        url = self.url_box.GetValue().strip()
        if not url:
            self.set_status("Enter a URL first.")
            self.url_box.SetFocus()
            return
        dlg = wx.TextEntryDialog(self, "Name for this favourite:",
                                 "Add favourite")
        if dlg.ShowModal() == wx.ID_OK and dlg.GetValue().strip():
            name = dlg.GetValue().strip()
            self.settings.add_favourite(name, url)
            self._rebuild_favourites()
            self.set_status(f"Saved {name}.")
        dlg.Destroy()

    def remove_favourite(self) -> None:
        names = [f["name"] for f in self.settings["favourites"]]
        if not names:
            self.set_status("No favourites saved.")
            return
        dlg = wx.SingleChoiceDialog(self, "Remove which favourite?",
                                    "Remove favourite", names)
        if dlg.ShowModal() == wx.ID_OK:
            name = names[dlg.GetSelection()]
            self.settings.remove_favourite(name)
            self._rebuild_favourites()
            self.set_status(f"Removed {name}.")
        dlg.Destroy()

    def copy_stream_url(self) -> None:
        """Put the live stream's address on the clipboard.

        Anything that plays HTTP -- VLC, a browser, a phone, a receiver this
        app has no protocol for -- can then open it. It is the catch-all for
        every device not in the list.
        """
        if not self._sources:
            self.set_status("Nothing is being captured.")
            return
        urls = [src.url for src in self._sources if src.url]
        if not urls:
            self.set_status("This capture has no address to copy.")
            return
        if wx.TheClipboard.Open():
            wx.TheClipboard.SetData(wx.TextDataObject("\n".join(urls)))
            wx.TheClipboard.Close()
            self.set_status(f"Copied {urls[0]}")
        else:
            self.set_status("Could not open the clipboard.")

    def show_settings(self) -> None:
        dlg = SettingsDialog(self, self.settings,
                             list_output_devices(), list_input_devices())
        if dlg.ShowModal() == wx.ID_OK:
            dlg.apply()
            if self.settings["global_hotkeys"]:
                self.hotkeys.unregister_all()
                self._report_lost_hotkeys(self.hotkeys.register_all())
            else:
                self.hotkeys.unregister_all()
            self.set_status("Settings saved.")
        dlg.Destroy()

    def _on_hotkey_action(self, action: str) -> None:
        {"cast_audio": self.cast_audio,
         "cast_screen": self.cast_screen,
         "stop": self.stop,
         "mute": self.toggle_mute,
         "volume_up": lambda: self.nudge_volume(5),
         "volume_down": lambda: self.nudge_volume(-5)}.get(
            action, lambda: None)()

    def _on_device_selected(self) -> None:
        self._update_selection_summary()

    # ---------- playback ----------

    def play(self) -> None:
        devices = self.selected_devices()
        url = self.url_box.GetValue().strip()
        if not devices:
            self.set_status("Pick a device first.")
            return
        if not url:
            self.set_status("Enter a URL or choose a file.")
            self.url_box.SetFocus()
            return
        # If the user pasted or dropped a local file path, serve it directly
        # instead of sending a filesystem path to a network receiver.
        candidate = url.strip('"')
        if os.path.isfile(candidate):
            self.cast_file(candidate)
            return
        self.stop_silent()
        self.current = devices[0]
        self._targets = list(devices)
        self._runner_fut = None
        self._stop_flag = False
        self.settings.add_recent_url(url)
        self.settings.note_device(devices[0].label)
        self._refresh_recent()
        self._cast_started = time.monotonic()
        self._set_now_playing(
            f"Connecting to {', '.join(d.name for d in devices)}...")
        self._update_playback_controls()

        trace("play", str([d.label for d in devices]))
        radio_session = self._targets

        def start() -> None:
            # Waking a receiver and aiming its input is several HTTP round
            # trips and can include a settle sleep. Off the UI thread, or the
            # window stops answering -- and a window that stops answering is a
            # screen reader that has gone quiet at the exact moment the user
            # is waiting to hear what happened. Dispatch goes back to the UI
            # thread, where the protocol handlers expect to be called.
            self._wait_stopping()
            if not self._is_current(radio_session):
                return
            grouped = self._group_musiccast(self._group_sonos(devices))
            radio_session[:] = grouped
            self._musiccast_prepare(grouped)

            def dispatch() -> None:
                if not self._is_current(radio_session):
                    return
                for dev in grouped:
                    self._dispatch(dev, url, radio_session=radio_session)

            self._ui(dispatch)
        threading.Thread(target=start, daemon=True, name="play").start()

    def _group_sonos(self, devices: list) -> list:
        """Collapse several Sonos speakers into one grouped coordinator.

        Sending the same stream to each speaker independently leaves them
        audibly out of step. Grouping them means Sonos itself keeps them in
        sync, and only the coordinator is told to play.
        """
        sonos = [d for d in devices if d.kind == "sonos"]
        if len(sonos) < 2:
            return devices
        try:
            coordinator_ip = sonos_group([d.key["ip"] for d in sonos])
        except Exception as exc:
            self._ui(self.set_status, f"Sonos grouping failed: {exc}")
            return devices
        keep = [d for d in sonos if d.key["ip"] == coordinator_ip] or sonos[:1]
        return [d for d in devices if d.kind != "sonos"] + keep

    def _dispatch(self, dev: Device, url: str, mime: str = "",
                  is_live: Optional[bool] = None,
                  title: str = APP_TITLE,
                  radio_session=None) -> None:
        """Send `url` to one device by whatever protocol it speaks."""
        if dev.kind == "chromecast":
            self._play_chromecast(dev, url, mime, is_live)
        elif dev.kind == "upnp":
            self._play_upnp(dev, url, mime, title)
        elif dev.kind == "sonos":
            if radio_session is None:
                self._play_sonos(dev, url, mime, title)
            else:
                self._play_sonos(dev, url, mime, title,
                                 radio_session=radio_session)
        elif dev.kind == "roku":
            self._play_roku(dev, url, mime, title)
        elif dev.kind == "kodi":
            self._play_kodi(dev, url)
        elif dev.kind == "musiccast":
            # Control-only target: _musiccast_prepare has already woken it and
            # put it on the input its main zone is playing.
            self._ui(self.set_status, f"{dev.name} following.", speak=False)
        else:
            self._play_airplay(dev, url)

    # ---- Sonos ----

    def _play_sonos(self, dev: Device, url: str, mime: str = "",
                    title: str = APP_TITLE, track: TrackMetadata | None = None,
                    *, radio_session=None) -> None:
        def worker() -> None:
            try:
                station = None
                if radio_session is not None and radio_candidate(url):
                    probed = []
                    complete = threading.Event()

                    def probe() -> None:
                        try:
                            probed.append(read_station_metadata(url))
                        except Exception:
                            # Metadata is optional; probe failures must not
                            # prevent the ordinary Sonos URL cast.
                            probed.append(None)
                        finally:
                            complete.set()

                    threading.Thread(target=probe, daemon=True,
                                     name="sonos-station-metadata").start()
                    if complete.wait(2.0) and probed:
                        station = probed[0]
                # Do not let a delayed lookup replace a newer selection.
                if (radio_session is not None and
                        (self._stop_flag or self._targets is not radio_session)):
                    return
                # A URL cast has no mime; tagging an MP3 or radio stream as
                # WAV in its DIDL misdescribes it to the speaker.
                if station:
                    sonos_play(dev.key["ip"], url,
                               title, mime or station.mime, station=station,
                               track=track)
                elif track is None:
                    sonos_play(dev.key["ip"], url,
                               title, mime or guess_mime(url))
                else:
                    sonos_play(dev.key["ip"], url,
                               title, mime or guess_mime(url), track=track)
                self._ui(self.set_status, f"Playing on {dev.name}.")
            except Exception as exc:
                message = f"Sonos error: {exc}"
                self._ui(self.set_status, message)
        threading.Thread(target=worker, daemon=True, name="sonos-play").start()
        self.set_status(f"Connecting to {dev.name}...")

    # ---- Roku ----

    def _play_roku(self, dev: Device, url: str, mime: str = "",
                   title: str = APP_TITLE) -> None:
        def worker() -> None:
            try:
                roku_play(dev.key["base"], url, mime or roku_mime(url), title)
                self._ui(self.set_status, f"Playing on {dev.name}.")
            except Exception as exc:
                message = f"Roku error: {exc}"
                self._ui(self.set_status, message)
        threading.Thread(target=worker, daemon=True, name="roku-play").start()
        self.set_status(f"Connecting to {dev.name}...")

    # ---- Kodi ----

    def _kodi_auth(self) -> tuple:
        return (self.settings["kodi_username"], self.settings["kodi_password"])

    def _play_kodi(self, dev: Device, url: str) -> None:
        def worker() -> None:
            try:
                kodi_play(dev.key["base"], url, self._kodi_auth())
                self._ui(self.set_status, f"Playing on {dev.name}.")
            except urllib.error.HTTPError as exc:
                message = ("Kodi refused the request; set a username and "
                           "password in settings."
                           if exc.code == 401 else f"Kodi error: {exc}")
                self._ui(self.set_status, message)
            except Exception as exc:
                message = f"Kodi error: {exc}"
                self._ui(self.set_status, message)
        threading.Thread(target=worker, daemon=True, name="kodi-play").start()
        self.set_status(f"Connecting to {dev.name}...")

    # ---- UPnP/DLNA ----

    def _play_upnp(self, dev: Device, url: str, mime: str = "",
                   title: str = APP_TITLE,
                   is_live: Optional[bool] = None,
                   track: TrackMetadata | None = None) -> None:
        """Serve the URL through the local HLS relay when needed, then push
        it to the renderer via AVTransport.

        `mime` short-circuits probing for streams this app is generating
        itself; probing a live capture would spawn a second encoder just to
        read the first few bytes and then throw it away.
        """
        session = self._targets

        def worker() -> None:
            relay = None
            try:
                if mime:
                    self._upnp_push(dev, url, mime, title, track)
                    return
                probe = probe_media(url)
                if is_live is not None:
                    probe["is_live"] = is_live
                if not self._is_current(session):
                    return
                if probe["mime"] == "video/mp2t":
                    relay = self._make_relay(url,
                                             live=bool(probe["is_live"]))
                    self._keep_relay(relay)
                    play_url = relay.start()
                else:
                    # UPnP renderers can usually fetch plain URLs; but local
                    # files need serving, so relay everything except http(s).
                    if url.lower().startswith(("http://", "https://")):
                        play_url = url
                    else:
                        relay = self._make_relay(url)  # may fail: not media
                        self._keep_relay(relay)
                        play_url = relay.start()
                if not self._is_current(session):
                    self._stop_relay(relay)     # stopped during the prime
                    return
                # The relay republishes the source as HLS, so what the
                # renderer is being handed is a playlist, not the probed type.
                self._upnp_push(
                    dev, play_url,
                    probe["mime"] if play_url == url
                    else "application/vnd.apple.mpegurl",
                    title, track)
            except Exception as exc:
                if self._is_current(session):
                    self._ui(self.set_status, f"UPnP error: {exc}")
                if relay is not None:
                    self._stop_relay(relay)
        threading.Thread(target=worker, daemon=True).start()
        self.set_status(f"Connecting to {dev.name}...")

    def _upnp_push(self, dev: Device, play_url: str, mime: str,
                   title: str, track: TrackMetadata | None = None) -> None:
        """SetAVTransportURI + Play, with the DIDL metadata the renderer
        needs to accept the stream."""
        control_url = dev.key["control_url"]
        # MusicCast receivers ignore a pushed URL unless the input is already
        # switched to the network source, and give no error when they do.
        host = upnp_host(control_url)
        # _musiccast_prepare already did this for a device discovered as
        # MusicCast; this covers a renderer reached by URL or by a path that
        # never went through discovery.
        if host and not any(h == host for h, _ in self._musiccast_targets()) \
                and yxc_available(host):
            yxc_set_input(host, "server")
        upnp_play(control_url, play_url, title, mime,
                  "object.item.audioItem.musicTrack"
                  if mime.startswith("audio/") else "object.item.videoItem",
                  track=track)
        self._ui(self.set_status, f"Playing on {dev.name}.")

    # ---- Chromecast ----

    #: Cast receiver app id (Default Media Receiver).
    CAST_APP_ID = "CC1AD845"

    def _cast_zeroconf(self):
        """The one Zeroconf the cast client uses, made on demand.

        A fresh instance per connect binds port 5353 again and is never
        closed, so a session of channel-hopping leaks one per play.
        """
        if self._cast_zc is None:
            self._cast_zc = zeroconf.Zeroconf()
        return self._cast_zc

    def _ensure_receiver(self, cast, timeout: float = 8.0) -> None:
        """Make sure the media receiver app is running, and no more than that.

        Relaunching an app that is already up costs a full teardown and launch
        -- on a TV, seconds of it -- for no gain, so the launch is forced only
        when something else holds the screen. What replaces the old flat sleep
        afterwards is watching for the app to actually report itself: a fast
        receiver is then waited on for as long as it needs and no longer.
        """
        try:
            app_id = cast.app_id
            if app_id is None:
                # Connected, but the receiver's status has not arrived yet --
                # traced right after cast.wait() as app=None. Unknown is not
                # "something else", and force-launching on it would tear down
                # a media app that is already up.
                deadline = time.monotonic() + 1.5
                while app_id is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                    app_id = cast.app_id
            if app_id == self.CAST_APP_ID:
                return
            # Still unknown: pychromecast asks for the status itself and
            # launches only if another app is showing.
            cast.start_app(self.CAST_APP_ID, force_launch=app_id is not None)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if cast.app_id == self.CAST_APP_ID:
                    # The app id lands a moment before the receiver will take
                    # media; this is the settle, and it is a tenth of what the
                    # old unconditional wait cost.
                    time.sleep(0.25)
                    return
                time.sleep(0.05)
        except Exception:
            pass        # play_media reports the real failure a moment later

    #: How long to give a load before calling it rejected, and how often to
    #: look. The poll interval is the floor on how soon "Playing" can be
    #: spoken, so it is short: a blind user hears this as the app hanging.
    LOAD_TIMEOUT = 12.0
    LOAD_POLL = 0.15

    #: Idle reasons that describe the END of a previous playback rather than
    #: a rejection of the new one. INTERRUPTED in particular is what the
    #: receiver says when a session is replaced -- which is exactly what
    #: loading something else does -- so treating it as a failure meant
    #: reporting the old stream's death as the new stream's.
    STALE_IDLE_REASONS = ("INTERRUPTED", "CANCELLED")

    def _await_playing(self, mc, previous_session=None) -> bool:
        """True once the receiver is playing; False if it rejected the load.

        The status object keeps reporting the previous session until the
        receiver sends one for the new one, so anything still carrying the old
        session id is ignored outright. Without that, a load issued moments
        after a stop reads the old session's dying status and is declared
        failed while it is in fact starting normally.
        """
        deadline = time.monotonic() + self.LOAD_TIMEOUT
        seen = ""
        state = None
        while time.monotonic() < deadline:
            status = mc.status
            if status is not None:
                session = getattr(status, "media_session_id", None)
                stale = (previous_session is not None
                         and session == previous_session)
                state = status.player_state
                if f"{state}{stale}" != seen:
                    seen = f"{state}{stale}"
                    trace("cast.state", f"{state} {status.idle_reason or ''}"
                                        f"{' (stale session)' if stale else ''}")
                if stale:
                    state = None
                else:
                    if state == "PLAYING":
                        return True
                    if (state == "IDLE" and status.idle_reason
                            and status.idle_reason
                            not in self.STALE_IDLE_REASONS):
                        return False
            time.sleep(self.LOAD_POLL)
        # A rejected load ends IDLE with a reason. Still buffering its own new
        # session means it was accepted on a slow source; reloading it with
        # the other stream type would throw that buffer away.
        return state == "BUFFERING"

    def _make_relay(self, url: str, codecs: Optional[list] = None,
                    live: Optional[bool] = None) -> HlsRelay:
        """An HLS relay tuned to the chosen quality preset.

        Segment length and how far behind the live edge to sit are the whole
        delay/robustness trade, so they follow the same setting the user
        already picked for capture rather than being fixed here.
        """
        chosen = preset(self.settings["capture_quality"])
        if codecs is None:
            codecs = _probe_codecs(url)
        return HlsRelay(url,
                        hls_time=chosen["hls_time"],
                        prime_segments=chosen["hls_prime"],
                        trail_keep=chosen["hls_trail"],
                        trail_seconds=chosen["hls_trail_seconds"],
                        startup_seconds=chosen["hls_start_seconds"],
                        codecs=codecs, live=live)

    def _cast_load_options(self, url: str,
                           track: TrackMetadata | None = None) -> dict:
        """Use the buffered start of our live relay; Cast clamps to its window.

        With no currentTime, the receiver chooses the live edge and ignores
        most of the retained history. Only apply this to a relay we own, so
        external playlists and finite media retain their normal behaviour.
        """
        options = {}
        if track:
            metadata = {"metadataType": METADATA_TYPE_MUSICTRACK,
                        "title": track.title}
            if track.artist:
                metadata["artist"] = track.artist
            if track.album:
                metadata["albumName"] = track.album
            if track.artwork_url:
                metadata["images"] = [{"url": track.artwork_url}]
            options["metadata"] = metadata
        for relay in getattr(self, "_relays", ()):
            if getattr(relay, "play_url", None) == url and relay.live:
                options["current_time"] = 0
                break
        return options

    #: How close to a screen capture a Chromecast is brought, in seconds, and
    #: how far it may drift before that is done again. Measured on RB Room
    #: 2026-12-22: at 1.8 s it plays without a pause; on the way to 1.5 s it
    #: ran dry twice.
    CAPTURE_LAG = 2.0
    CAPTURE_LAG_DRIFT = 0.5
    CATCH_UP_RATE = 1.2
    CATCH_UP_LIMIT = 60.0

    def _keep_close(self, cast, mc, src, host: str, session: list) -> None:
        """Keep a Chromecast near the live end of a screen capture.

        What the receiver gathers before it starts stays between the screen
        and the picture for the whole cast, because it plays at the speed the
        capture arrives. So it plays a little faster until that is used up.
        A receiver that runs dry on the way gets more room the next time.
        """
        lag_wanted = self.CAPTURE_LAG
        fast_since = 0.0
        while self._is_current(session) and src in self._sources:
            time.sleep(0.5 if fast_since else 2.0)
            try:
                # Asking for the status starts the Cast app again when someone
                # left it on the TV. And what plays may be someone else's.
                if cast.app_id != self.CAST_APP_ID:
                    continue
                mc.update_status()
                status = mc.status
                if status.content_id != src.url:
                    fast_since = 0.0
                    continue
                position = status.adjusted_current_time
                joined = src.joined.get(host)
                if status.player_state == "BUFFERING" and fast_since:
                    lag_wanted += 0.7
                    lag = 0.0
                elif (status.player_state != "PLAYING" or position is None
                        or joined is None):
                    continue
                else:
                    lag = time.monotonic() - joined - position
                if fast_since and lag <= lag_wanted:
                    mc.set_playback_rate(1.0)
                    fast_since = 0.0
                    trace("cast.capture.lag", f"{lag:.2f}s")
                elif (fast_since
                        and time.monotonic() - fast_since > self.CATCH_UP_LIMIT):
                    # The receiver ignores the rate, or paused for minutes.
                    mc.set_playback_rate(1.0)
                    return
                elif not fast_since and lag > lag_wanted + self.CAPTURE_LAG_DRIFT:
                    if not (status.supported_media_commands or 0) & 8192:
                        return              # cannot change its speed
                    mc.set_playback_rate(self.CATCH_UP_RATE)
                    fast_since = time.monotonic()
            except Exception as exc:
                # A late or lost answer: the next round asks again.
                trace("cast.capture.lag_failed", type(exc).__name__)

    def _play_chromecast(self, dev: Device, url: str, mime: str = "",
                         is_live: Optional[bool] = None,
                         track: TrackMetadata | None = None) -> None:
        """Load `url` on a Chromecast.

        `mime` and `is_live` short-circuit probing for streams this app is
        generating itself: probing a live capture would spawn a second
        encoder just to read its first bytes and then throw it away.
        """
        session = self._targets

        def worker() -> None:
            relay = None
            try:
                host = dev.key["host"]
                port = dev.key.get("port", 8009)
                ci = CastInfo(
                    uuid=uuidlib.UUID(dev.key["uuid"]),
                    host=host,
                    port=port,
                    cast_type=CAST_TYPE_CHROMECAST,
                    manufacturer="",
                    model_name=dev.key.get("model") or "Chromecast",
                    friendly_name=dev.name,
                    # A HostServiceInfo entry is mandatory; with an empty set
                    # the socket client never even attempts to connect.
                    services={HostServiceInfo(host, port)},
                )
                cast = pychromecast.Chromecast(
                    ci, zconf=self._cast_zeroconf(), tries=3, timeout=15,
                )
                try:
                    cast.wait(20)
                except Exception:
                    # Left alone, its socket thread connects later and stays.
                    try:
                        cast.disconnect(timeout=0)
                    except Exception:
                        pass
                    raise
                trace("cast.connected", f"{dev.name} app={cast.app_id}")
                if not self._is_current(session):
                    # Stop was pressed while this was connecting. Publishing
                    # the connection now would put a live cast back on the
                    # frame that stop_silent has already cleared: nothing
                    # would ever tear it down, and the next play would read
                    # its stale PLAYING status as its own.
                    try:
                        cast.disconnect(timeout=2)
                    except Exception:
                        pass
                    return
                previous = self._casts.get(dev.label)
                self.cast = cast
                self._casts[dev.label] = cast
                if previous is not None and previous is not cast:
                    # The watchdog re-dispatches to a receiver that dropped.
                    # Overwriting its entry without closing it left the old
                    # socket client thread running, once per reconnect.
                    try:
                        previous.disconnect(timeout=0)
                    except Exception:
                        pass

                def abandoned() -> bool:
                    # Stop, or a newer cast to this receiver, replaced this one.
                    return (not self._is_current(session)
                            or self._casts.get(dev.label) is not cast)

                vid = youtube_id(url)
                if vid:
                    yt = YouTubeController()
                    cast.register_handler(yt)
                    self.yt = yt
                    yt.play_video(vid)
                    self._ui(self.set_status, f"YouTube {vid} on {dev.name}.")
                else:
                    mc = cast.media_controller
                    # Get the receiver app coming up NOW, on its own thread.
                    # A TV takes seconds to launch one, and every one of those
                    # seconds is otherwise spent after the probe and the relay
                    # have finished rather than alongside them.
                    warm = threading.Thread(
                        target=self._ensure_receiver, args=(cast,),
                        daemon=True, name="cast-warm")
                    warm.start()
                    # The relay needs the codecs and they cost a connection of
                    # their own (~4.6s on an IPTV source). Ask alongside the
                    # probe, not after it; a URL that turns out not to need
                    # the relay simply never reads the answer.
                    codecs_box: list = []
                    codecs_thread = None
                    if (not mime and url.lower().startswith(("http://", "https://"))
                            and not url.lower().split("?")[0].endswith(".m3u8")):
                        codecs_thread = threading.Thread(
                            target=lambda: codecs_box.append(_probe_codecs(url)),
                            daemon=True, name="cast-codecs")
                        codecs_thread.start()

                    def codecs() -> Optional[list]:
                        if codecs_thread is None:
                            return None
                        codecs_thread.join()
                        return codecs_box[0] if codecs_box else None

                    if mime:
                        probe = {"mime": mime, "is_live": bool(is_live)}
                    else:
                        self._ui(self.set_status, "Probing...", speak=False)
                        _t = time.monotonic()
                        probe = probe_media(url)
                        if is_live is not None:
                            # The caller knows better than a probe of the URL:
                            # any MPEG-TS over HTTP reads as a live channel.
                            probe["is_live"] = is_live
                        trace("cast.probe",
                              f"{time.monotonic()-_t:.2f}s {probe['mime']} "
                              f"live={probe['is_live']}")
                    load_mime = probe["mime"]
                    native_url = (_native_hls_url(url)
                                  if probe["mime"] == "video/mp2t" and probe["is_live"]
                                  else None)
                    if native_url:
                        play_url = native_url
                        load_mime = "application/vnd.apple.mpegurl"
                        trace("cast.native_hls", "validated live playlist")
                    elif probe["mime"] == "video/mp2t" and not url.lower().split("?")[0].endswith(".m3u8"):
                        # Cast receivers reject raw MPEG-TS; remux via the
                        # local relay (runs only while playing).
                        self._ui(self.set_status, "Relay starting...",
                                 speak=False)
                        relay = self._make_relay(
                            url, codecs=codecs(), live=bool(probe["is_live"]))
                        HlsFileHandler.relay_requests.clear()
                        self._keep_relay(relay)
                        trace("cast.relay.start",
                              f"hls_time={relay.hls_time} "
                              f"prime={relay.prime_segments} "
                              f"trail={relay.trail_keep}")
                        _t = time.monotonic()
                        play_url = relay.start()
                        trace("cast.relay.ready",
                              f"{time.monotonic()-_t:.2f}s "
                              f"transcoded={relay.video_transcoded}")
                        load_mime = "application/vnd.apple.mpegurl"
                    else:
                        play_url = url
                    # Live channels must be LIVE; VOD must be BUFFERED or
                    # the receiver rejects/fails the load.
                    stream_type = "LIVE" if probe["is_live"] else "BUFFERED"
                    # The receiver app must be running or play_media silently
                    # no-ops (LOADING -> IDLE/FINISHED).
                    warm.join(timeout=10)
                    self._ensure_receiver(cast)
                    trace("cast.receiver.ready", f"app={cast.app_id}")
                    if abandoned():
                        # Stop came during the probe or the relay prime.
                        # Loading now puts a dead relay URL on the receiver
                        # and announces a failure after "Stopped."
                        self._stop_relay(relay)
                        return
                    # Whatever session is showing now belongs to the last
                    # thing played; the new one has to be told apart from it.
                    before = getattr(mc.status, "media_session_id", None)
                    mc.play_media(play_url, load_mime,
                                  stream_type=stream_type,
                                  **self._cast_load_options(play_url, track))
                    trace("cast.load", f"{load_mime} {stream_type} "
                                       f"prev_session={before}")
                    settled = self._await_playing(mc, before)
                    trace("cast.settled", str(settled))
                    if not settled and native_url and not abandoned():
                        # A valid provider playlist can still be incompatible
                        # with this receiver. Retain the original TS route.
                        trace("cast.native_hls.fallback", "receiver did not start")
                        relay = self._make_relay(url, codecs=codecs(), live=True)
                        self._keep_relay(relay)
                        play_url = relay.start()
                        if abandoned():
                            self._stop_relay(relay)
                            return
                        before = getattr(mc.status, "media_session_id", None)
                        mc.play_media(play_url, load_mime, stream_type=stream_type,
                                      **self._cast_load_options(play_url, track))
                        settled = self._await_playing(mc, before)
                    if not settled and not abandoned():
                        # Load rejected; flip stream type and retry once.
                        stream_type = ("BUFFERED" if stream_type == "LIVE"
                                       else "LIVE")
                        before = getattr(mc.status, "media_session_id", None)
                        mc.play_media(play_url, load_mime,
                                      stream_type=stream_type,
                                      **self._cast_load_options(play_url, track))
                        trace("cast.retry", stream_type)
                        settled = self._await_playing(mc, before)
                    if (not settled and relay is None and play_url == url
                            and not probe["is_live"] and not abandoned()):
                        # The receiver cannot play this container or codec:
                        # an AVI with MPEG-4 video was refused in 0.6 s. The
                        # relay re-encodes whatever ffmpeg reads into H.264
                        # HLS, so the file plays instead of failing.
                        trace("cast.relay.fallback", load_mime)
                        self._ui(self.set_status, "Converting for this receiver...",
                                 speak=False)
                        relay = self._make_relay(url, live=False)
                        self._keep_relay(relay)
                        play_url = relay.start()
                        if abandoned():
                            self._stop_relay(relay)
                            return
                        load_mime = "application/vnd.apple.mpegurl"
                        stream_type = "BUFFERED"
                        before = getattr(mc.status, "media_session_id", None)
                        mc.play_media(
                            play_url, load_mime, stream_type=stream_type,
                            **self._cast_load_options(play_url, track))
                        settled = self._await_playing(mc, before)
                    if abandoned():
                        if relay is not None:
                            self._stop_relay(relay)
                        return
                    if settled:
                        if probe["is_live"]:
                            self._cast_live_loads[dev.label] = (
                                cast, play_url, load_mime, stream_type)
                        capture = next(
                            (s for s in self._sources if s.url == play_url), None)
                        if capture is not None and not capture.audio_only:
                            threading.Thread(
                                target=self._keep_close,
                                args=(cast, mc, capture, host, session),
                                daemon=True, name="cast-keep-close").start()
                        kind = "live" if stream_type == "LIVE" else "file"
                        self._ui(self.set_status,
                                 f"Playing {kind} on {dev.name}.")
                    else:
                        reason = getattr(mc.status, "idle_reason", None)
                        self._ui(self.set_status, f"Load failed ({reason}).")
                        self._stop_relay(relay)
                vol = getattr(cast.status, "volume_level", None)
                ok = bool(vid) or settled
                live = False if vid else bool(probe["is_live"])

                def _after_cast_load(v=vol, name=dev.name, ok=ok, live=live) -> None:
                    if v is not None and hasattr(self, "vol_slider"):
                        self._sync_volume_slider(round(v * 100))
                    self.btn_playpause.SetLabel("Pau&se")
                    if ok:
                        self._set_now_playing(f"Playing on {name}.")
                        self._update_playback_controls(seekable=not live)
                    else:
                        self._set_now_playing("Not playing.")
                        self._update_playback_controls(seekable=False)

                self._ui(_after_cast_load)
            except Exception as exc:
                # A relay torn down by Stop raises here; that is not an error
                # to announce over "Stopped."
                if self._is_current(session):
                    self._ui(self.set_status,
                             f"Cast error: {str(exc) or type(exc).__name__}")
                # Playback never started; don't leave the relay running.
                if relay is not None:
                    self._stop_relay(relay)

        threading.Thread(target=worker, daemon=True, name="cast-play").start()
        self.set_status(f"Connecting to {dev.name}...")

    # ---- AirPlay ----

    async def _airplay_storage(self, dev: Device):
        """pyatv's settings for this device, paired with it if it asks for that.

        The ports are ones a Linux firewall can allow, because receivers send
        their timing requests to them. Elsewhere they are 0, any free port.
        """
        loop = asyncio.get_running_loop()
        storage = FileStorage(os.path.join(
            os.path.dirname(self.settings.path), "airplay.json"), loop)
        await storage.load()
        raop = (await storage.get_settings(dev.key)).protocols.raop
        service = dev.key.get_service(Protocol.RAOP)
        if (service.pairing == PairingRequirement.Mandatory
                and not raop.credentials):
            pairing = await pyatv.pair(dev.key, Protocol.RAOP, loop,
                                       storage=storage)
            try:
                await pairing.begin()
                answer = loop.create_future()
                self._ui(self._ask_airplay_code, dev.name, loop, answer)
                code = await answer
                if not code:
                    raise RuntimeError("pairing was cancelled")
                pairing.pin(code)
                await pairing.finish()
                if not pairing.has_paired:
                    raise RuntimeError("the code was not accepted")
                await storage.save()
            finally:
                await pairing.close()
        raop.control_port = caster_linux.airplay_port()
        raop.timing_port = caster_linux.airplay_port()
        return storage

    def _ask_airplay_code(self, name: str, loop, answer) -> None:
        dialog = wx.TextEntryDialog(
            self if self.IsShown() else None,
            f"{name} shows a 4-digit code. Type it here:", "Pair with AirPlay")
        wx.CallLater(200, caster_linux.focus_own_window, "Pair with AirPlay")
        code = dialog.GetValue() if dialog.ShowModal() == wx.ID_OK else ""
        dialog.Destroy()
        loop.call_soon_threadsafe(
            lambda: answer.done() or answer.set_result(code.strip()))

    def _play_airplay(self, dev: Device, url: str, source=None,
                      is_live: Optional[bool] = None) -> None:
        """Stream `url` to an AirPlay receiver over RAOP.

        `source` is a live ScreenSource instead of a URL. RAOP carries audio
        only -- pyatv cannot mirror a screen -- so a live source contributes
        its system audio, as raw sound: see LivePcm.
        """
        # AirPlay state shared with the transport handlers on the UI thread.
        self._air_kind = None          # "audio" | "video" | "youtube"
        self._air_is_live = False
        self._air_duration = 0.0
        self._air_pos = 0.0            # position at last play/seek/pause
        self._air_play_t0 = None       # monotonic clock at (re)start
        self._air_state = "stopped"    # "stopped" | "playing" | "paused"

        async def runner() -> None:
            cancelled = False
            atv = None
            stream_task = None
            probe_job = None
            duration_job = None     # held so it is not collected mid-run
            wake = asyncio.Event()
            shutdown = asyncio.Event()
            self._air_wakes[dev.label] = wake
            reopen = False
            quick_ends = 0      # live streams in a row that ended at once
            try:
                if source is not None:
                    vid = None
                    self._air_kind = "live"
                    self._air_is_live = True
                else:
                    vid = youtube_id(url)
                    if vid:
                        # yt-dlp resolves YouTube itself. Probing a watch
                        # page first is needless work and can be slow.
                        self._air_kind = "youtube"
                    else:
                        # RAOP's RTSP setup and this small format probe do
                        # not depend on each other. Overlap them so a portal
                        # delay is not serialized with receiver connection.
                        probe_job = asyncio.get_running_loop().run_in_executor(
                            None, probe_media, url)

                self._ui(self.set_status, f"Connecting to {dev.name}...")
                storage = await self._airplay_storage(dev)
                atv = await pyatv.connect(dev.key, self.loop_thread.loop,
                                          protocol=Protocol.RAOP,
                                          storage=storage)
                self.atv = atv
                self._atvs[dev.label] = atv
                if shutdown.is_set():
                    raise asyncio.CancelledError()

                if probe_job is not None:
                    probe = await probe_job
                    if is_live is not None:
                        probe["is_live"] = is_live
                    self._air_kind = ("audio" if probe["is_audio"]
                                      else "video")
                    # Radio is live too: it must reopen at the edge when the
                    # server drops it, not end as "Finished.".
                    self._air_is_live = bool(probe["is_live"])
                    if not self._air_is_live:
                        # For the position slider, which otherwise stopped at
                        # 100 s. Alongside the stream, never before it.
                        async def duration() -> None:
                            found = await asyncio.to_thread(
                                _probe_duration, url)
                            if self._air_wakes.get(dev.label) is wake:
                                self._air_duration = found
                        duration_job = asyncio.create_task(duration())

                # Stream/restart loop: pause cancels the stream task and waits
                # on `wake` while KEEPING the RAOP session alive; resume/seek
                # sets `wake` and the loop reopens the source (with seek).
                while not shutdown.is_set():
                    # Resume and seek reopen where the listener is, which
                    # _air_pos holds; resume used to start a file over.
                    start = (self._air_pos
                             if reopen and self._air_seekable() else 0.0)
                    if source is not None:
                        stream = self._airplay_capture(source.url, dev.label)
                    else:
                        stream = await self._raop_source(
                            url, vid, dev.label, start)
                    if self._air_play_t0 is None:
                        self._air_play_t0 = time.monotonic()
                    self._air_state = "playing"
                    wake.clear()
                    started = time.monotonic()
                    trace("air.stream.start", dev.name)
                    self._ui(self.set_status, f"Streaming to {dev.name}...")
                    self._ui(self._set_now_playing, f"Streaming to {dev.name}.")
                    self._ui(self._update_playback_controls,
                             self._air_seekable())
                    _airplay_hold.set(AIRPLAY_LIVE_HOLD if source is not None
                                      else 0.0)
                    stream_task = asyncio.create_task(
                        atv.stream.stream_file(stream)
                    )
                    # Transport controls address the current primary session;
                    # each runner keeps its own task so another AirPlay room
                    # cannot cancel or await the wrong stream.
                    if self.atv is atv:
                        self.stream_task = stream_task
                    stop_wait = asyncio.create_task(shutdown.wait())
                    wake_wait = asyncio.create_task(wake.wait())
                    try:
                        done, pending = await asyncio.wait(
                            [stream_task, stop_wait, wake_wait],
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        # Stop the stream task unless it already finished.
                        stream_error = None
                        if not stream_task.done():
                            stream_task.cancel()
                        try:
                            await stream_task
                        except asyncio.CancelledError:
                            pass
                        except Exception as exc:
                            stream_error = exc
                        if self.stream_task is stream_task:
                            self.stream_task = None
                        stream_task = None
                        if shutdown.is_set():
                            break
                        if wake.is_set():
                            wake.clear()
                            reopen = True
                            continue   # resume or seek: reopen the source
                        if self._air_state == "paused":
                            # Pause killed the source; wait for resume/seek
                            # to set wake, then reopen on the same session.
                            await wake.wait()
                            wake.clear()
                            reopen = True
                            continue
                        if self._stop_flag or shutdown.is_set():
                            break       # stop() already said "Stopped."
                        quick_ends = (quick_ends + 1
                                      if time.monotonic() - started < 5 else 0)
                        if self._air_is_live and quick_ends < 5:
                            # Live ffmpeg pipe: the source dropped (they do,
                            # every ten to twenty seconds) and ffmpeg exited
                            # -- there are no reconnect flags any more
                            # because the byte-offset resume spliced
                            # already-heard media in as skip-backs. Reopen
                            # at the live edge on the same RAOP session.
                            trace("air.stream.restart", "live pipe ended")
                            # A source that fails at once would otherwise
                            # respawn ffmpeg in a tight loop.
                            await asyncio.sleep(1)
                            continue
                        if self._air_is_live and stream_error is None:
                            # Five reopens that each ended within seconds is
                            # a source or receiver that fails, not a drop;
                            # looping on it every second said nothing.
                            stream_error = RuntimeError(
                                "the live stream keeps ending")
                        pipe = self._air_ffmpeg_procs.get(dev.label)
                        # stdout closes a moment before ffmpeg exits, so a
                        # bare poll() read a failure as None: "Finished.".
                        exit_code = (await asyncio.to_thread(_exit_code, pipe)
                                     if pipe is not None else None)
                        if stream_error is None and exit_code not in (None, 0):
                            stream_error = RuntimeError(
                                "ffmpeg could not read the source "
                                f"(exit code {exit_code})")
                        if stream_error is not None:
                            # A source pyatv or ffmpeg could not open ends at
                            # once. Announcing that as "Finished." hid every
                            # AirPlay failure measured on R&B Room.
                            trace("air.stream.error",
                                  type(stream_error).__name__)
                            self._ui(self.set_status,
                                     f"AirPlay error: {stream_error}")
                            break
                        # Stream ended naturally.
                        self._ui(lambda: self.set_status("Finished."))
                        break
                    finally:
                        stop_wait.cancel()
                        wake_wait.cancel()
                        self._kill_ffmpeg(dev.label)
            except asyncio.CancelledError:
                cancelled = True
            except Exception as exc:
                message = f"AirPlay error: {exc}"
                self._ui(self.set_status, message)
            finally:
                st, stream_task = stream_task, None
                if st and not st.done():
                    st.cancel()
                    try:
                        await st
                    except (asyncio.CancelledError, Exception):
                        pass
                if self.stream_task is st:
                    self.stream_task = None
                self._kill_ffmpeg(dev.label)
                if atv:
                    try:
                        await asyncio.gather(*atv.close())
                    except Exception:
                        pass
                if self._atvs.get(dev.label) is atv:
                    self._atvs.pop(dev.label, None)
                if self._air_wakes.get(dev.label) is wake:
                    self._air_wakes.pop(dev.label, None)
                if self.atv is atv:
                    # Another room, or the runner that replaced this one,
                    # keeps the transport controls.
                    self.atv = next(iter(self._atvs.values()), None)
                    if self.atv is None:
                        self._air_state = "stopped"
                if duration_job is not None:
                    duration_job.cancel()
                if probe_job is not None:
                    if not probe_job.done():
                        probe_job.cancel()
                    else:
                        try:
                            probe_job.result()
                        except (asyncio.CancelledError, Exception):
                            pass
                if cancelled and self._stop_flag:
                    # Replaced by a new play, not stopped: saying "Stopped."
                    # would talk over the new stream starting.
                    self._ui(lambda: self.set_status("Stopped."))

        self._air_runner_futs = [fut for fut in self._air_runner_futs
                                 if not fut.done()]
        self._runner_fut = self.loop_thread.submit(runner())
        self._air_runner_futs.append(self._runner_fut)
        self.set_status(f"Starting to {dev.name}...")

    def _airplay_capture(self, url: str, owner: str) -> LivePcm:
        """This computer's sound from `url`, as AirPlay sends it: big-endian
        44.1 kHz stereo, with nothing on the way that holds it back."""
        proc = subprocess.Popen(
            [_find_ffmpeg(), "-hide_banner", "-loglevel", "error",
             "-analyzeduration", "0", "-probesize", "4096",
             "-fflags", "+nobuffer", "-flags", "+low_delay",
             "-seekable", "0", "-i", url,
             "-af", "aresample=44100:async=1000:first_pts=0", "-ac", "2",
             "-f", "s16be", "-flush_packets", "1", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, **_no_window_kwargs())
        self._air_ffmpeg_procs[owner] = proc
        return LivePcm(proc.stdout.read1)

    async def _raop_source(self, url: str, vid: Optional[str],
                           owner: Optional[str] = None, start: float = 0.0):
        """Open an audio source for RAOP, `start` seconds in.

        Audio URLs stream directly (RAOP decodes them). Everything else
        (YouTube, IPTV TS, provider VOD, screen/app capture) is piped
        through ffmpeg, which extracts the audio track as lossless FLAC;
        pyatv decodes it and resamples to the negotiated format.
        """
        loop = asyncio.get_running_loop()
        if vid:
            if yt_dlp is None:
                raise RuntimeError("yt-dlp required for YouTube on AirPlay")

            def extract():
                opts = {
                    "quiet": True,
                    "noplaylist": True,
                    # Prefer m4a over HTTPS: progressive URLs work with plain
                    # range requests, while separate DASH streams can hang.
                    "format": "bestaudio[ext=m4a][protocol^=https]/"
                              "bestaudio[protocol^=https]/bestaudio",
                }
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                return info

            info = await loop.run_in_executor(None, extract)
            if info is None or not info.get("url"):
                raise RuntimeError("yt-dlp could not resolve the video")
            # A resolved CDN URL is valid briefly; fetch it fresh at open time
            # and use its real duration for the position slider.
            self._air_duration = float(info.get("duration") or 0.0)
            url = info["url"]

        # Everything goes through ffmpeg, audio URLs and YouTube included.
        # Handed a URL, pyatv decodes it with miniaudio, which knows only WAV,
        # FLAC, MP3 and Vorbis, and on this pyatv/miniaudio pair fails to open
        # any HTTP source at all (DecodeError -17 on a plain WAV from
        # FileServer, announced as "Finished." after 3.8 s).
        # Not spoken: a live source reopens every ten to twenty seconds.
        self._ui(self.set_status, "Extracting audio...", speak=False)
        trace("air.ffmpeg.spawn")
        ffmpeg = _find_ffmpeg()
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error"]
        # These are HTTP protocol options. ffmpeg rejects -rw_timeout for a
        # local path before opening it, so a local movie's audio could never
        # reach an AirPlay speaker while this option was unconditional.
        if url.lower().startswith(("http://", "https://")):
            if self._air_is_live:
                # A live stream has no byte positions to come back to, and
                # this source now IGNORES -seekable 0: on a drop it serves its
                # buffer from an earlier point and ffmpeg splices that in --
                # the overlap is heard as the stream jumping back (measured
                # 5.2x media per wall-second, 2026-09-05). So no reconnect
                # flags at all: a drop ends the pipe and the RAOP runner's
                # restart loop reopens at the live edge.
                #
                # Live only. A finite MP4 or MOV whose index sits at the end
                # needs seeking to open at all: with this flag a .mov served
                # to R&B Room ended as "Finished." after 2.1 s, silent.
                cmd += ["-seekable", "0"]
            cmd += ["-rw_timeout", "5000000"]
        # Look at as little of the stream as it takes to find the audio.
        # The defaults inspect five seconds before emitting a byte, and
        # every one of those is silence at the start of a channel.
        cmd += [
            "-analyzeduration", "1000000",
            "-probesize", "1000000",
        ]
        if start:
            # Input seeking: fast, lands on a keyframe close to the target.
            cmd += ["-ss", str(max(start - 2.0, 0.0))]
        cmd += [
            # +nobuffer and low_delay stop the demuxer holding packets back;
            # +genpts fills in timestamps the source omits.
            "-fflags", "+genpts+nobuffer",
            "-flags", "+low_delay",
            "-i", url,
            "-vn", "-map", "a:0?",          # audio track only
            # The receiver plays at its own crystal's pace and the channel
            # arrives at the source's; the two drift apart all day. async is
            # the budget for correcting that, in samples per second, and it
            # was 1 -- so the error grew until ffmpeg gave up and jumped,
            # which is heard as the stream skipping. 1000 lets it be
            # stretched away continuously instead, inaudibly. first_pts=0
            # pins the start so the first packet's timestamp, whatever the
            # channel says it is, does not lurch the stream on its way in.
            "-af", "aresample=44100:async=1000:first_pts=0",
            # RAOP negotiates 44.1 kHz stereo; hand it exactly that.
            "-ac", "2",
            # miniaudio probes an unknown-length WAV to its end before
            # rewinding. A live pipe never ends; a finite one loses trimmed
            # audio. FLAC streams losslessly without that seek-and-scan.
            "-f", "flac", "-c:a", "flac",
            "-flush_packets", "1",
            "-",                             # pipe to stdout
        ]
        # A plain pipe, read directly: see SeekablePipeReader for why the
        # event loop must not sit between pyatv and this process.
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, **_no_window_kwargs())
        if owner is None:
            self._ffmpeg_proc = proc
        else:
            self._air_ffmpeg_procs[owner] = proc
        reader = SeekablePipeReader(proc.stdout.read1, proc.stdout.close)
        # pyatv parses the header on the event loop thread; have it waiting
        # in memory so that parse never blocks the loop on ffmpeg.
        await loop.run_in_executor(None, reader.prefill)
        return reader

    async def _resolve_for_raop(self, url: str) -> tuple[Any, str]:
        """Compatibility shim retained for tests; the runner calls
        _raop_source directly."""
        return await self._raop_source(url, youtube_id(url))

    # ---- screen / app-window / system-audio casting ----

    def _capture_supported(self) -> bool:
        """Screen, window and PC-sound capture exist for Windows and Linux.
        Every entry point (menu, tray, global hotkey) checks here, so macOS
        says so instead."""
        if CAN_CAPTURE:
            return True
        self.set_status(CAPTURE_UNSUPPORTED)
        return False

    def choose_and_cast(self, request: str) -> None:
        """Do what `caster --cast-screen` or `--cast-window` asked for.

        The request is "screen", "window" and the id of the window that was
        active, or "show" from a second start without either.
        """
        action, _, current = request.partition(" ")
        if self._cast_dialog:
            self._cast_dialog.Raise()
            caster_linux.focus_own_window(self._cast_dialog.GetTitle())
            return
        if action not in ("screen", "window"):
            self.Show()
            self.Restore()
            self.Raise()
            caster_linux.focus_own_window(self.GetTitle())
            return
        if not self._capture_supported():
            return
        windows = list_windows() if action == "window" else None
        if windows == []:
            self.set_status("No windows found.")
            answer = wx.ID_CANCEL
        else:
            if not self.devices:
                self.discover()
            dialog = self._cast_dialog = CastDialog(
                self, windows, int(current or 0))
            answer = dialog.ShowModal()
            self._cast_dialog = None
            devices = dialog.devices()
            label, hwnd = "Screen", 0
            if windows:
                hwnd, label = dialog.window()
            dialog.Destroy()
        if answer == wx.ID_OK and devices:
            self._ensure_tray()
            self._cast_capture(label, hwnd=hwnd, devices=devices,
                               capture_pid=window_pid(hwnd))
            return
        if answer == wx.ID_STOP:
            self.stop()
        # Opened only for this, and nothing is left to do.
        if not self.IsShown() and (self._stop_flag or not self._targets):
            self.Close(True)

    def cast_screen(self) -> None:
        """Cast the whole desktop plus system audio to the selected device."""
        if not self._capture_supported():
            return
        self._cast_capture("Screen")

    def cast_audio(self) -> None:
        """Cast this PC's sound with nothing else in the path.

        No screen capture and no video encoder means the delay is a capture
        period plus the receiver's own buffer, which is as close to realtime
        as this gets.
        """
        if not self._capture_supported():
            return
        self._cast_capture("System audio", audio_only=True)

    def cast_window(self) -> None:
        """Pick a visible top-level window and cast just that app's audio.

        The sound is the selected window's own process (and its children),
        not the whole PC's output, so casting one app does not broadcast
        every notification and other app playing at the same time.
        """
        if not self._capture_supported():
            return
        picks = list_windows()
        if not picks:
            self.set_status("No windows found.")
            return
        dlg = wx.SingleChoiceDialog(self, "Window:", "Cast app",
                                    [t for _, t in picks], wx.CHOICEDLG_STYLE)
        if dlg.ShowModal() != wx.ID_OK:
            dlg.Destroy()
            return
        hwnd, title = picks[dlg.GetSelection()]
        dlg.Destroy()
        self._cast_capture(title, hwnd=hwnd, capture_pid=window_pid(hwnd))

    def _offer_audio_fallback(self, label: str, hwnd: int, reason: str,
                              devices: Optional[list] = None) -> None:
        """Ask whether to cast the whole PC's sound after per-app capture fails.

        Runs on the UI thread. Some apps render their audio through a process
        Caster cannot single out (a few browsers, anything played by a shared
        audio host), and older Windows lacks the API entirely. Rather than
        silently broadcasting everything, the choice is put to the person.
        """
        answer = wx.MessageBox(
            f"Could not capture audio from {label!r}:\n{reason}\n\n"
            "Cast this PC's full system audio instead?",
            APP_TITLE, wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self)
        if answer != wx.YES:
            self.set_status("Cast cancelled.")
            return
        # Same window (its picture, if the receiver takes video), but the
        # whole output for sound.
        self._cast_capture(label, hwnd=hwnd, capture_pid=0, devices=devices)

    def _install_grabber_cache(self) -> None:
        """Let the screen-grabber probe remember its answer between launches.

        The probe hangs for its whole timeout on any box where ddagrab does
        not work, and a box where it does not work never starts working, so
        paying that once per install beats paying it once per launch. The
        answer is filed against the machine and session type, because that is
        what it actually depends on -- the same PC over RDP is a different
        answer.
        """
        settings = self.settings

        def load() -> str:
            if settings["screen_grabber_key"] != ce.grabber_machine_key():
                return ""
            return settings["screen_grabber"]

        def store(value: str) -> None:
            settings.update(screen_grabber=value,
                            screen_grabber_key=ce.grabber_machine_key())

        ce.grabber_cache_load = load
        ce.grabber_cache_store = store
        # Settle it now, off any connect path. Nothing waits on this.
        ce.prewarm_screen_grabber()

    def _capture_container(self, dev: Device, audio_only: bool) -> str:
        """The wire format `dev` can actually play.

        A receiver that cannot show a picture gets sound whatever was asked
        for -- Sonos is speakers, and AirPlay here is RAOP, which carries no
        video at all.
        """
        if audio_only or not dev.supports_video:
            return "wav"
        if dev.kind == "chromecast":
            return "mp4"        # progressive fragmented MP4
        if dev.kind == "roku":
            # Roku's media player handles MP4 and HLS but has no MPEG-TS.
            return "mp4"
        return "mpegts"         # DLNA renderers, TVs and Kodi

    def _capture_source(self, container: str, hwnd: int,
                        capture_pid: int = 0) -> ScreenSource:
        """A capture configured from the saved quality and audio settings.

        With ``capture_pid`` the audio is taken from that one process tree
        instead of the whole output; ``capture_audio_device`` is then unused,
        as a chosen output endpoint has no bearing on a per-app capture.
        """
        chosen = preset(self.settings["capture_quality"])
        return ScreenSource(
            hwnd=hwnd, container=container,
            fps=chosen["fps"], bitrate=chosen["bitrate"],
            max_width=chosen["max_width"], max_height=chosen["max_height"],
            keyframe_seconds=chosen["keyframe_seconds"],
            audio_device=self.settings["capture_audio_device"],
            mic_device=self.settings["capture_mic_device"],
            av_offset_ms=int(self.settings["av_offset_ms"]),
            capture_pid=capture_pid)

    def _cast_capture(self, label: str, hwnd: int = 0,
                      audio_only: bool = False, capture_pid: int = 0,
                      devices: Optional[list] = None) -> None:
        """Start a live capture and hand it to `devices`, or else to every
        selected device.

        With ``capture_pid`` the audio is only that process tree's, not the
        whole PC's output; a failure to open it is offered as a fallback to
        whole-system audio rather than either aborting or silently widening
        the capture.

        Receivers disagree about wire formats, so a selection spanning a
        Chromecast and a DLNA amplifier needs two encodes of the same
        capture. They are grouped by format and one source is started per
        format -- the ordinary single-device case is unchanged, and the
        mixed case costs an extra encoder rather than silently sending one
        of them something it cannot play.

        Starting a capture verifies the whole chain, which takes a few
        seconds, so this runs off the UI thread and its failures are
        reported rather than leaving a device that quietly plays nothing.
        """
        devices = devices or self.selected_devices()
        if not devices:
            self.set_status("Pick a device first.")
            return
        self.stop_silent()
        self.current = devices[0]
        session = self._targets = list(devices)
        self._stop_flag = False

        def by_format(devices: list) -> dict:
            groups: dict = {}
            for dev in devices:
                # A follower zone is fed by the unit's main zone, already
                # woken and aimed by _musiccast_prepare. It needs no stream
                # of its own.
                if dev.kind in ("airplay", "musiccast"):
                    continue
                groups.setdefault(
                    self._capture_container(dev, audio_only), []).append(dev)
            # AirPlay reads the plain sound: in an MP4 it comes in bursts, too
            # far apart for the little that LivePcm keeps.
            if any(d.kind == "airplay" for d in devices):
                groups.setdefault("wav", [])
            return groups

        by_container = by_format(devices)
        formats = ", ".join(sorted(by_container)) or "audio"
        names = ", ".join(d.name for d in devices)
        self.set_status(f"Starting {label.lower()} capture "
                        f"({formats}) for {names}...")
        self._set_now_playing(f"Casting {label.lower()} to {names}...")
        self._update_playback_controls(seekable=False)

        # Published before anything starts, and appended to as sources come
        # up: stop() pressed midway must always find a handle to every capture
        # already running, including one started in the gap.
        started: list = []
        self._sources = started

        if any(container != "wav" for container in by_container):
            # The encoder is chosen by timing real encodes (0.76 s here), and
            # otherwise only once the receiver connects -- after its app has
            # launched. Choosing it now overlaps that launch instead.
            threading.Thread(target=pick_h264_encoder, daemon=True,
                             name="caster-encoder-warm").start()

        def worker() -> None:
            # Same reason as play(): this talks to the receiver over HTTP, so
            # it belongs on the worker and not on the UI thread.
            self._wait_stopping()
            if not self._is_current(session):
                return
            grouped = self._group_musiccast(self._group_sonos(devices))
            session[:] = grouped
            self._musiccast_prepare(grouped)
            watched = []
            for container, group in by_format(grouped).items():
                try:
                    src = self._capture_source(container, hwnd, capture_pid)
                    # Nothing will connect to a source that only exists to
                    # feed AirPlay, so there is nothing to verify.
                    src.start(verify=bool(group))
                except ProcessAudioError as exc:
                    # Per-app audio could not be opened. Do not quietly cast
                    # the whole PC's sound instead: stop, and let the user
                    # choose to widen it.
                    for done in started:
                        done.stop()
                    self._ui(self._if_current, session,
                             self._offer_audio_fallback, label, hwnd, str(exc),
                             devices)
                    return
                except Exception as exc:
                    for done in started:
                        done.stop()
                    self._ui(self._if_current, session, self.set_status,
                             f"Capture failed: {exc}")
                    return
                started.append(src)
                if not self._is_current(session):
                    # Nothing else holds this source any more. Left running,
                    # it kept capturing and serving this PC's sound with Stop
                    # unable to reach it.
                    for done in started:
                        done.stop()
                    return
                for dev in group:
                    self._ui(self._if_current, session, self._dispatch,
                             dev, src.url, src.mime, True,
                             f"{APP_TITLE}: {label}")
                if group:
                    watched.append(src)
            self._cast_started = time.monotonic()
            for dev in grouped:
                if dev.kind == "airplay":
                    self._ui(self._if_current, session,
                             self._play_airplay, dev, "",
                             next(s for s in started if s.container == "wav"))
            for dev in grouped:
                self.settings.note_device(dev.label)
            # The receiver's own connection is what proves the chain works.
            # Waiting on it here rather than before dispatch means the check
            # overlaps the receiver connecting instead of delaying it -- and
            # costs no second encoder to perform.
            for src in watched:
                try:
                    src.wait_for_media()
                except Exception as exc:
                    if self._stop_flag or src not in self._sources:
                        return       # stopped while waiting; not a failure
                    self._ui(self.set_status, f"Capture failed: {exc}")
                    return

        threading.Thread(target=worker, daemon=True,
                         name="caster-capture").start()

    # ---- local file casting ----

    def open_file(self) -> None:
        """Pick a local media file and cast it to the selected device."""
        dlg = wx.FileDialog(
            self, "Open media",
            wildcard=("Media files|*.mp3;*.m4a;*.aac;*.flac;*.wav;*.ogg;"
                      "*.mp4;*.mkv;*.avi;*.ts;*.m2ts;*.mov;*.webm"
                      "|All files|*.*"),
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST)
        if dlg.ShowModal() != wx.ID_OK:
            dlg.Destroy()
            return
        path = dlg.GetPath()
        dlg.Destroy()
        self.cast_file(path)

    def cast_file(self, path: str) -> None:
        dev = self.selected_device()
        if not dev:
            self.set_status("Pick a device first.")
            return
        self.stop_silent()
        if dev.kind == "musiccast":
            # MusicCast zones are control-only followers, not transports.
            self.set_status(
                "Select a playback device; a MusicCast zone follows it.")
            return
        self.current = dev
        try:
            server = FileServer(path)
            url = server.start()
        except Exception as exc:
            self.set_status(f"File error: {exc}")
            return
        self._file_server = server
        # Without a target, volume changes reached nothing but a Cast or
        # AirPlay session, and MusicCast input/volume handling never ran.
        session = self._targets = [dev]
        self._stop_flag = False
        self._cast_started = time.monotonic()
        name = os.path.basename(path)
        self.set_status(f"Serving {name}...")
        self._set_now_playing(f"Serving {name} to {dev.name}...")
        self._update_playback_controls()

        # A local file is finite, and saying so matters: probed over HTTP any
        # MPEG-TS reads as a live channel, and the live reader then fetched a
        # 2.8 MB .m2ts, reconnected every 0.2 s, discarded each full copy as
        # a replay, and the Cast never started.
        def route(track: TrackMetadata | None = None) -> None:
            if not self._is_current(session):
                return
            if track and track.artwork:
                server.artwork = (track.artwork_mime, track.artwork)
                track = replace(track, artwork_url=urllib.parse.urljoin(
                    url, "/artwork/cover"))
            title = track.title if track else name
            if dev.kind == "chromecast":
                self._play_chromecast(dev, url, is_live=False, track=track)
            elif dev.kind == "upnp":
                self._play_upnp(dev, url, title=title, is_live=False,
                                track=track)
            elif dev.kind == "sonos":
                self._play_sonos(dev, url, server.mime, title, track)
            elif dev.kind == "roku":
                if track and track.artist:
                    title = f"{track.artist} — {title}"
                self._play_roku(dev, url, server.mime, title)
            elif dev.kind == "kodi":
                self._play_kodi(dev, url)
            else:
                # ffmpeg reads the audio for RAOP on this machine, so it gets
                # the file itself: seekable, and no HTTP hop to the server.
                self._play_airplay(dev, path, is_live=False)

        read_tags = (server.mime.startswith("audio/")
                     and dev.kind in {"chromecast", "upnp", "sonos", "roku"})
        stopping = self._stopping is not None and self._stopping.is_alive()
        if read_tags or dev.musiccast or stopping:
            # Read optional tags and prepare MusicCast away from the UI thread.
            def prepare() -> None:
                self._wait_stopping()
                track = read_local_track(path) if read_tags else None
                if dev.musiccast:
                    self._musiccast_prepare([dev])
                self._ui(route, track)
            threading.Thread(target=prepare, daemon=True, name="play").start()
        else:
            route()

    # ---- teardown ----

    def stop_silent(self) -> None:
        trace("stop", "")
        self._stop_flag = True
        task = self.stream_task
        if task and not task.done():
            self.loop_thread.submit(self._cancel_stream(task))
        for rf in self._air_runner_futs:
            if not rf.done():
                # A runner may still be connecting.  Cancel every selected
                # receiver, not only the last one whose future was recorded.
                rf.cancel()
        self._kill_ffmpeg()
        self._stop_relay()
        for src in self._sources:
            try:
                src.stop()
            except Exception:
                pass
        self._sources = []
        self._cast_started = 0.0
        # Every device that was being cast to, not just the primary one:
        # otherwise a multi-room cast leaves the other speakers running with
        # nothing left to feed them.
        stops = []
        for dev in (self._targets or ([self.current] if self.current else [])):
            if dev.kind == "upnp":
                stops.append((upnp_stop, dev.key["control_url"]))
            elif dev.kind == "sonos":
                stops.append((sonos_stop, dev.key["ip"]))
            elif dev.kind == "roku":
                stops.append((roku_stop, dev.key["base"]))
            elif dev.kind == "kodi":
                stops.append((kodi_stop, dev.key["base"], self._kodi_auth()))
        if stops:
            # Up to ten seconds for each receiver that has gone away, during
            # which the window, and the screen reader on it, froze.
            earlier = self._stopping

            def stop_receivers() -> None:
                if earlier is not None:
                    earlier.join()
                for fn, *args in stops:
                    try:
                        fn(*args)
                    except Exception:
                        pass
            self._stopping = self._teardown(stop_receivers, "receiver-stop")
        grouped, self._mc_grouped = list(self._mc_grouped), []
        if grouped:
            self._teardown(lambda: musiccast_ungroup(grouped),
                           "musiccast-ungroup")
        self._musiccast_restore()
        self._targets = []
        # Disconnect every Chromecast, not just the most recent one.
        # Multi-room casts create several, and self.cast only holds one.
        casts, self._casts = dict(self._casts), {}
        self._cast_live_loads = {}
        self._cast_progress = {}
        self._cast_retry_at = {}
        self._sonos_retry_at = {}
        for cast in casts.values():
            self._release_cast(cast)
        # Also handle self.cast for code that still writes to it directly.
        cast, self.cast = self.cast, None
        if cast and cast not in list(casts.values()):
            self._release_cast(cast)
        self._atvs.clear()
        # Paused, then stopped or replaced: the button kept saying Resume.
        self.btn_playpause.SetLabel("Pau&se")
        self._update_playback_controls()

    def _release_cast(self, cast) -> None:
        """Stop the receiver's media and close the connection, off the UI thread.

        pychromecast 14 has neither Chromecast.stop_app() nor
        disconnect(blocking=...). Both raised inside a bare except, so Stop
        never reached the receiver and every connection's socket thread
        stayed alive, once per device cast to.

        The media session is stopped, not the app. Quitting the Default Media
        Receiver makes the next cast launch it again, measured at 9.7 s on RB
        Room -- most of a 15 s start budget spent before a byte is loaded.
        Both calls wait for the receiver's reply, so they run on a thread.
        """
        def release() -> None:
            try:
                mc = cast.media_controller
                status = mc.status
                if status is not None and status.media_session_id is not None:
                    mc.stop(timeout=3)
            except Exception:
                pass
            try:
                cast.disconnect(timeout=3)
            except Exception:
                pass
        self._teardown(release, "cast-release")

    async def _cancel_stream(self, task: asyncio.Task) -> None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    def _kill_ffmpeg(self, owner: Optional[str] = None) -> None:
        if owner is None:
            proc = self._ffmpeg_proc
            self._ffmpeg_proc = None
        else:
            proc = self._air_ffmpeg_procs.pop(owner, None)
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass

    def _keep_relay(self, relay) -> None:
        """Hold a relay for teardown, stopping any it displaces.

        There is one attribute and there can be several receivers: casting one
        TS url to two UPnP renderers built two relays, and the second quietly
        replaced the first -- leaving an ffmpeg and an HTTP server running
        with nothing able to stop them.
        """
        with self._relay_lock:
            self._relays.append(relay)
            self._relay = relay

    def _stop_relay(self, only=None) -> None:
        """Stop relays.  With *only*, remove and stop a single relay; without
        it, tear everything down (called by stop_silent)."""
        with self._relay_lock:
            if only is not None:
                if only in self._relays:
                    self._relays.remove(only)
                    if self._relay is only:
                        self._relay = self._relays[-1] if self._relays else None
                relay = only
            else:
                relays, self._relays = list(self._relays), []
                self._relay = None
                fs = self._file_server
                self._file_server = None
                for relay in relays:
                    try:
                        relay.stop()
                    except Exception:
                        pass
                if fs:
                    fs.stop()
                return
        if relay:
            try:
                relay.stop()
            except Exception:
                pass

    def stop(self) -> None:
        self.stop_silent()
        self.set_status("Stopped.")
        self._reset_sliders()

    def _all_casts(self) -> list:
        """Every connected Chromecast: self.cast holds only the last one."""
        casts = list(self._casts.values())
        if self.cast is not None and self.cast not in casts:
            casts.append(self.cast)
        return casts

    def _cast_command(self, command, done: str) -> None:
        """Run a media command on every Chromecast, off the UI thread.

        pychromecast's pause, play and seek wait up to ten seconds for the
        receiver's reply. On the UI thread that froze the window, and the
        screen reader with it, whenever a TV was slow to answer.
        """
        casts = self._all_casts()

        def worker() -> None:
            error = None
            for cast in casts:
                try:
                    command(cast.media_controller)
                except Exception as exc:
                    error = exc
            self._ui(self.set_status, f"Error: {error}" if error else done)
        threading.Thread(target=worker, daemon=True,
                         name="cast-command").start()

    def toggle_pause(self) -> None:
        if self.cast:
            status = self.cast.media_controller.status
            if status is not None and status.player_state in ("PLAYING",
                                                              "BUFFERING"):
                self._cast_command(lambda mc: mc.pause(), "Paused.")
                self.btn_playpause.SetLabel("Resu&me")
            else:
                self._cast_command(lambda mc: mc.play(), "Playing.")
                self.btn_playpause.SetLabel("Pau&se")
            return
        if self.atv:
            self._airplay_pause()
            return
        primary = self.current
        if primary and primary.kind in ("kodi", "roku"):
            name = KIND_LABELS[primary.kind]

            def send() -> None:
                try:
                    if primary.kind == "kodi":
                        kodi_pause(primary.key["base"], self._kodi_auth())
                    else:
                        roku_key(primary.key["base"], "Play")
                    message = f"Play or pause sent to {name}."
                except Exception as exc:
                    message = f"{name} error: {exc}"
                self._ui(self.set_status, message)
            threading.Thread(target=send, daemon=True, name="pause").start()
            return
        if primary and primary.kind in ("upnp", "sonos"):
            # A live capture has nothing to pause into: there is no buffer
            # to resume from, so stopping is the honest action.
            self.set_status("This device has no pause; use Stop.")
            return
        self.set_status("Nothing playing.")

    def _airplay_pause(self) -> None:
        """AirPlay pause: stop feeding (session stays open); resume restarts
        the stream task on the same connection."""
        if self._air_state == "playing":
            self._air_state = "paused"
            if self._air_play_t0 is not None:
                self._air_pos += time.monotonic() - self._air_play_t0
                self._air_play_t0 = None
            self._kill_ffmpeg()
            # Every room's pipe: each runner then waits on its own event.
            for owner in list(self._air_ffmpeg_procs):
                self._kill_ffmpeg(owner)
            # Cancel the stream task so that direct-audio URLs and live
            # capture sources (which have no ffmpeg to kill) also stop.
            task = self.stream_task
            if task and not task.done():
                self.loop_thread.submit(self._cancel_stream(task))
            self.btn_playpause.SetLabel("Resu&me")
            self.set_status("Paused.")
        elif self._air_state == "paused" and self._air_wakes:
            self._air_state = "playing"
            self._air_play_t0 = time.monotonic()
            self._air_wake_all()
            self.btn_playpause.SetLabel("Pau&se")
            self.set_status("Playing.")

    def _air_wake_all(self) -> None:
        """Wake every AirPlay runner to reopen its source at _air_pos."""
        for wake in list(self._air_wakes.values()):
            self.loop_thread.submit(self._set_event(wake))

    def _air_seekable(self) -> bool:
        # Every AirPlay source goes through ffmpeg, so any finite one seeks.
        return (not self._air_is_live
                and self._air_kind in ("video", "youtube", "audio"))

    @staticmethod
    def _cast_position(status) -> Optional[float]:
        """Where a Chromecast is now.

        It reports its position on state changes, not while playing steadily,
        so current_time stayed at 0 for a whole file and "Forward 10s" went
        back to 10. pychromecast adds the time since the report.
        """
        position = getattr(status, "adjusted_current_time", None)
        if position is None:
            position = getattr(status, "current_time", None)
        duration = getattr(status, "duration", None)
        return min(position, duration) if position and duration else position

    def seek_relative(self, seconds: int) -> None:
        if self.cast:
            status = self.cast.media_controller.status
            cur = self._cast_position(status)
            if cur is None:
                self.set_status("Stream not seekable.")
                return
            dur = status.duration or 0
            target = max(0, min(cur + seconds, dur - 1 if dur else cur + seconds))
            self._cast_command(lambda mc: mc.seek(target), f"{int(target)}s.")
            return
        if self.atv and self._air_is_live:
            self.set_status("Live: no seek.")
            return
        if self.atv and self._air_seekable():
            cur = self._air_current_position()
            target = max(0.0, cur + seconds)
            if self._air_duration:
                target = min(target, max(self._air_duration - 1, 0))
            self._air_seek(target)
            return
        if self.atv:
            self.set_status("No seek for this stream.")
            return
        self.set_status("Nothing playing.")

    def _air_seek(self, target: float) -> None:
        self._air_pos = target
        self._air_play_t0 = time.monotonic()
        self._air_state = "playing"
        self.btn_playpause.SetLabel("Pau&se")
        # Wake the runners: each cancels its stream and reopens the source
        # at the new position on the same RAOP session.
        self._air_wake_all()
        self.set_status(f"{int(target)}s.")

    @staticmethod
    async def _set_event(ev: asyncio.Event) -> None:
        ev.set()

    def _air_current_position(self) -> float:
        pos = self._air_pos
        if self._air_state == "playing" and self._air_play_t0 is not None:
            pos += time.monotonic() - self._air_play_t0
        return pos

    def _sync_volume_slider(self, level: int) -> None:
        """Show the receiver's real volume without sending it back."""
        self._updating_slider = True
        try:
            clamped = max(0, min(100, int(level)))
            self.vol_slider.SetValue(clamped)
            self._update_volume_label(clamped)
            self.settings.set("volume", clamped)
        finally:
            self._updating_slider = False

    def _on_volume(self, event) -> None:
        if self._updating_slider:
            return          # we moved it to match the device, not the user
        val = self.vol_slider.GetValue()
        self._update_volume_label(val)
        self.apply_volume(val, user=True)

    def apply_volume(self, level: int, remember: bool = True,
                     user: bool = False) -> None:
        """Set the volume on every device being cast to.

        Each protocol has its own way of being told, and a room is only
        usefully quieter if all of it gets quieter.

        `user` marks a change the person actually asked for. Only those reach
        a MusicCast receiver: its scale is its own (161 steps here, not 100),
        so a remembered slider position replayed at it is not "the volume they
        had" but a fraction of a completely different range -- and 100 means
        maximum output on an amplifier wired to real speakers.
        """
        level = max(0, min(100, int(level)))
        if remember:
            self.settings.set("volume", level)
        # Every connected receiver, not only the last one to connect: self.cast
        # and self.atv hold one each, so a multi-room cast changed one room.
        casts = self._all_casts()
        atvs = list(self._atvs.values())
        if self.atv is not None and self.atv not in atvs:
            atvs.append(self.atv)
        for atv in atvs:
            try:
                self.loop_thread.submit(_set_atv_volume(atv, float(level)))
            except Exception:
                pass

        def worker() -> None:
            for cast in casts:
                try:
                    # Blocks until the receiver acknowledges (up to ten
                    # seconds), so never on the UI thread a slider drives.
                    cast.set_volume(level / 100.0)
                except Exception:
                    pass
            for dev in list(self._targets):
                try:
                    # MusicCast first: it is the receiver's own volume, on the
                    # receiver's own scale (161 steps here, not 100), so it
                    # lands on a real step and matches the front panel. It is
                    # also the only way to reach a zone that has no transport
                    # of its own, and the only volume an AirPlay target has
                    # that survives the stream ending.
                    if dev.musiccast:
                        if not user:
                            continue    # never impose a level nobody chose
                        mc = dev.musiccast
                        if yxc_set_volume(mc["host"], level, mc["zone"]):
                            continue
                    if dev.kind == "sonos":
                        sonos_set_volume(dev.key["ip"], level)
                    elif dev.kind == "kodi":
                        kodi_set_volume(dev.key["base"], level,
                                        self._kodi_auth())
                    elif dev.kind == "upnp":
                        upnp_set_volume(dev.key["control_url"], level)
                except Exception:
                    pass
        threading.Thread(target=worker, daemon=True, name="volume").start()

    def speak_volume(self) -> str:
        """The volume as the receiver itself shows it, when it can say.

        A percentage is a guess at someone else's scale; "-35.5 dB" is the
        number on the front panel and on the remote.
        """
        for dev in (self._targets or []):
            if dev.musiccast:
                shown = yxc_volume_db(dev.musiccast["host"],
                                      dev.musiccast["zone"])
                if shown:
                    return shown
        return ""

    def nudge_volume(self, delta: int) -> None:
        level = max(0, min(100, self.vol_slider.GetValue() + delta))
        self.vol_slider.SetValue(level)
        self._update_volume_label(level)
        self.apply_volume(level, user=True)
        self.set_status(f"Volume {level} percent.")

        def announce() -> None:
            # Read back rather than compute: the receiver rounds to its own
            # step, so the number it shows is not the one that was sent.
            shown = self.speak_volume()
            if shown:
                self._ui(self.set_status, f"Volume {level} percent, {shown}.")
        if self._musiccast_targets():
            threading.Thread(target=announce, daemon=True,
                             name="volume-readback").start()

    def _musiccast_mute(self, muted: bool) -> None:
        """Mute every MusicCast zone, off the UI thread.

        Mute is on a global hotkey, and every one of these is an HTTP round
        trip to a receiver that may be asleep or off the network. Done inline
        that is a window that stops answering the moment the key is pressed.
        """
        targets = self._musiccast_targets()
        if not targets:
            return

        def worker() -> None:
            for host, zone in targets:
                try:
                    yxc_set_mute(host, muted, zone)
                except Exception:
                    pass
        threading.Thread(target=worker, daemon=True,
                         name="musiccast-mute").start()

    def toggle_mute(self) -> None:
        """Silence the receivers without ending the cast.

        Restoring the previous level rather than a fixed one matters: coming
        back from mute to full volume in a quiet house is unpleasant.
        """
        if self._muted:
            self._muted = False
            self.vol_slider.SetValue(self._pre_mute_volume)
            self._musiccast_mute(False)
            # A MusicCast receiver has a real mute, already released above, so
            # its level was never touched and must not be rewritten here.
            self.apply_volume(self._pre_mute_volume,
                              user=not self._musiccast_targets())
            self.set_status(f"Unmuted, volume {self._pre_mute_volume} percent.")
        else:
            self._muted = True
            self._pre_mute_volume = self.vol_slider.GetValue()
            self.vol_slider.SetValue(0)
            # A receiver that has a real mute gets it: winding the volume to
            # zero and back walks the amplifier through every step in between,
            # and on a MusicCast unit that is audible.
            self._musiccast_mute(True)
            self.apply_volume(0, remember=False,
                              user=not self._musiccast_targets())
            self.set_status("Muted.")
        self._sync_mute_ui()
        # Roku has no volume API, only the remote's own keys.
        for dev in list(self._targets):
            if dev.kind == "roku":
                def send(base=dev.key["base"]) -> None:
                    try:
                        roku_key(base, "VolumeMute")
                    except Exception:
                        pass
                threading.Thread(target=send, daemon=True,
                                 name="roku-mute").start()

    def _on_seek_release(self, event) -> None:
        if self._updating_slider:
            return
        self._seek_slider(self.pos_slider.GetValue())

    def _on_seek_key(self, event) -> None:
        key = event.GetKeyCode()
        if key in (wx.WXK_LEFT, wx.WXK_RIGHT, wx.WXK_UP, wx.WXK_DOWN,
                   wx.WXK_PAGEUP, wx.WXK_PAGEDOWN, wx.WXK_HOME, wx.WXK_END):
            wx.CallAfter(self._seek_slider, self.pos_slider.GetValue())
        event.Skip()

    def _seek_slider(self, value: int) -> None:
        if self.cast:
            self._cast_command(lambda mc: mc.seek(float(value)), f"{value}s.")
            return
        if self.atv and self._air_seekable():
            self._air_seek(float(value))

    # ---------- status polling ----------

    def _on_status_timer(self, event) -> None:
        if self.atv and self._air_state != "stopped":
            # AirPlay: local position tracking, ffmpeg-driven sources only.
            if self._air_seekable():
                cur = max(0, int(self._air_current_position()))
                dur = int(self._air_duration) if self._air_duration else 0
                self._updating_slider = True
                if dur:
                    self.pos_slider.SetRange(0, dur)
                self.pos_slider.SetValue(min(cur, self.pos_slider.Max))
                self._updating_slider = False
                state = "Playing" if self._air_state == "playing" else "Paused"
                clock = (f"{_format_time(cur)} / {_format_time(dur)}" if dur
                         else _format_time(cur))
                self._set_now_playing(f"{state}")
                self._set_time_label(clock)
                # Never spoken: the position changes every tick, so the
                # repeat filter in set_status cannot catch it and NVDA would
                # read the clock aloud every 1.5 seconds.
                self.set_status(f"{state} — {clock}.", speak=False)
            return
        if not self.cast:
            return
        try:
            mc = self.cast.media_controller
            st = mc.status
            state = st.player_state or "idle"
            if state == "PAUSED":
                self.btn_playpause.SetLabel("Resu&me")
            elif state in ("PLAYING", "BUFFERING"):
                self.btn_playpause.SetLabel("Pau&se")
            dur = int(st.duration) if st.duration else 0
            cur = max(0, int(self._cast_position(st) or 0))
            if dur:
                clamped = min(cur, dur)
                self._updating_slider = True
                self.pos_slider.SetRange(0, dur)
                self.pos_slider.SetValue(clamped)
                self._updating_slider = False
                clock = f"{_format_time(clamped)} / {_format_time(dur)}"
                label = state.capitalize()
                self._set_now_playing(f"{label}")
                self._set_time_label(clock)
                self.set_status(f"{label} — {clock}.", speak=False)
            else:
                label = state.capitalize()
                self._set_now_playing(f"{label}.")
                self._set_time_label("Live")
                self.set_status(f"{label}.", speak=False)
        except Exception:
            pass

    def _on_watchdog(self, event) -> None:
        """Slow housekeeping: the sleep timer, and keeping a cast alive."""
        self._check_sleep_timer()
        if self.settings["auto_reconnect"]:
            self._check_reconnect()

    def _check_sleep_timer(self) -> None:
        minutes = int(self.settings["sleep_timer_minutes"])
        if not minutes or not self._cast_started:
            return
        if time.monotonic() - self._cast_started >= minutes * 60:
            self.stop_silent()
            self.set_status(f"Stopped after {minutes} minutes.")

    def _check_reconnect(self) -> None:
        """Put a cast back that ended without being asked to.

        Only the two cases that can actually be detected are handled. A
        Chromecast reports going idle, and a Sonos reports its transport
        state; everything else pulls the stream over HTTP, where a device
        that goes away simply closes the connection and there is nothing
        left to ask.
        """
        if self._stop_flag:
            return
        self._recover_live_casts()
        if not self._sources or not self._targets:
            return
        source = self._sources[0]
        for dev in list(self._targets):
            # The receiver that dropped, not the first one selected: with a
            # speaker first, the speaker was restarted and the TV was not.
            cast = self._casts.get(dev.label)
            if cast is None or dev.label in self._cast_live_loads:
                continue
            try:
                if cast.media_controller.status.player_state == "IDLE":
                    self.set_status("Receiver dropped; reconnecting...")
                    src = next((s for s in self._sources if s.container
                                == self._capture_container(dev, False)), source)
                    self._dispatch(dev, src.url, src.mime, True)
            except Exception:
                pass
        self._check_sonos_reconnect(source)
        self._check_sonos_resync(source)

    def _check_sonos_reconnect(self, source) -> None:
        """Re-dispatch a live cast a Sonos has stopped on its own.

        A Sonos that gives up on the stream -- its buffer drained during
        a long pause or a slow track change, a network hiccup -- reports
        STOPPED and stays there: it will not resume by itself, and until
        now the only way back was casting again by hand (issue #5). A
        speaker the user paused reports PAUSED_PLAYBACK instead, and a
        deliberate pause must never be resumed, so only STOPPED is
        recovered. The query is several HTTP round trips, so it runs off
        the UI thread, and retries are spaced by CAST_RECOVERY_INTERVAL
        so a speaker that keeps refusing is not hammered every tick.
        """
        sonos = [d for d in self._targets if d.kind == "sonos"]
        if not sonos:
            return
        now = time.monotonic()
        due = [d for d in sonos
               if now >= self._sonos_retry_at.get(d.label, 0.0)]
        if not due:
            return
        for dev in due:
            self._sonos_retry_at[dev.label] = now + self.CAST_RECOVERY_INTERVAL

        def worker() -> None:
            for dev in due:
                if self._stop_flag or dev not in self._targets:
                    return
                if sonos_transport_state(dev.key["ip"]) != "STOPPED":
                    continue
                self._ui(self.set_status,
                         f"{dev.name} stopped; reconnecting...")
                self._play_sonos(dev, source.url, source.mime,
                                 f"{APP_TITLE}: system audio")

        threading.Thread(target=worker, daemon=True,
                         name="sonos-reconnect").start()

    CAST_STALL_TIMEOUT = 20.0
    CAST_RECOVERY_INTERVAL = 30.0

    def _recover_live_casts(self) -> None:
        """Recover ended or frozen live playback on the receiver itself."""
        now = time.monotonic()
        for label, load in list(self._cast_live_loads.items()):
            cast, url, mime, stream_type = load
            if label in self._cast_recovering:
                continue
            try:
                status = cast.media_controller.status
                if status is None:
                    continue
                state = status.player_state
                if state in ("PLAYING", "BUFFERING"):
                    # The receiver does not push its position while playing
                    # steadily, so current_time is only as new as the last
                    # report. Unrefreshed, it reads as frozen after twenty
                    # seconds of perfectly good playback and the reload below
                    # empties the receiver's buffer: measured 2026-09-17, a
                    # healthy cast reloaded 95 s in. Ask for a fresh report
                    # every tick; the reply lands before the next one.
                    try:
                        cast.media_controller.update_status()
                    except Exception:
                        pass
                    position = getattr(status, "current_time", None)
                    session = getattr(status, "media_session_id", None)
                    updated = getattr(status, "last_updated", None)
                    if position is None:
                        continue
                    previous = self._cast_progress.get(label)
                    if (previous is None or previous[0] is not load
                            or previous[1:3] != (session, position)):
                        self._cast_progress[label] = (
                            load, session, position, now, updated)
                        continue
                    if updated is None or updated == previous[4]:
                        # No report since the position was recorded. That is
                        # silence, not a stall; only a newer report of the
                        # same position proves the receiver is stuck.
                        continue
                    if now - previous[3] < self.CAST_STALL_TIMEOUT:
                        continue
                elif state != "IDLE":
                    # A deliberate pause must never be resumed by the watchdog.
                    self._cast_progress.pop(label, None)
                    continue
                retry = self._cast_retry_at.get(label)
                if retry and retry[0] is load and now < retry[1]:
                    continue
            except Exception as exc:
                # Status arrives asynchronously.  A socket that is briefly
                # unavailable must not let this wx timer callback escape --
                # the next watchdog tick can still recover the same load.
                trace("cast.recover.status_failed", type(exc).__name__)
                continue
            self._cast_recovering.add(label)
            self._cast_retry_at[label] = (load, now + self.CAST_RECOVERY_INTERVAL)

            def recover(label=label, load=load):
                cast, url, mime, stream_type = load
                try:
                    self._ensure_receiver(cast)
                    if (self._stop_flag
                            or self._cast_live_loads.get(label) is not load):
                        return
                    mc = cast.media_controller
                    before = getattr(mc.status, "media_session_id", None)
                    trace("cast.recover", label)
                    mc.play_media(url, mime, stream_type=stream_type,
                                  **self._cast_load_options(url))
                    if (self._await_playing(mc, before)
                            and not self._stop_flag
                            and self._cast_live_loads.get(label) is load):
                        self._ui(self.set_status, f"Reconnected to {label}.")
                except Exception as exc:
                    trace("cast.recover.failed", type(exc).__name__)
                finally:
                    self._cast_recovering.discard(label)

            threading.Thread(target=recover, daemon=True,
                             name="cast-recover").start()

    def _check_sonos_resync(self, source) -> None:
        """Periodically hand Sonos a fresh connection.

        A Sonos connection left open for hours drifts: the delay between
        this machine and the speaker creeps upward with nothing on this side
        causing it, and only a new connection resets it. Reconnecting on a
        schedule buys that reset for a brief re-buffering gap instead of
        requiring the app to be restarted.
        """
        hours = int(self.settings["sonos_resync_hours"])
        if not hours or not self._cast_started:
            return
        if time.monotonic() - self._cast_started < hours * 3600:
            return
        sonos = [d for d in self._targets if d.kind == "sonos"]
        if not sonos:
            return
        self._cast_started = time.monotonic()
        for dev in sonos:
            self._play_sonos(dev, source.url, source.mime,
                             f"{APP_TITLE}: system audio")
        self.set_status("Refreshed the Sonos connection.")

    def _reset_sliders(self) -> None:
        self._updating_slider = True
        self.pos_slider.SetValue(0)
        self._updating_slider = False

    # ---------- shutdown ----------

    def _on_close(self, event) -> None:
        # Closing to the tray keeps the hotkeys live, which is the point of
        # having them: casting the PC's sound should not need this window.
        if (self.settings["minimise_to_tray"] and event.CanVeto()
                and self._ensure_tray()):
            self.Hide()
            event.Veto()
            return
        if self.instance:
            caster_linux.release_instance(self.instance)
        try:
            self.settings.set("volume", self._pre_mute_volume if self._muted
                              else self.vol_slider.GetValue())
            self.hotkeys.unregister_all()
            self.status_timer.Stop()
            self.watchdog_timer.Stop()
            if self._tray:
                self._tray.dispose()
                self._tray = None
        except Exception:
            pass
        try:
            self.Hide()         # the cleanup below can take a few seconds
            self.stop_silent()
            for fut in self._air_runner_futs:
                if fut and not fut.done():
                    try:
                        # Wait for every runner to cancel its stream and
                        # close its own receiver before the loop stops.
                        fut.result(timeout=8)
                    except Exception:
                        pass
            deadline = time.monotonic() + 8
            for thread in self._teardown_threads:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        finally:
            zc, self._cast_zc = self._cast_zc, None
            if zc:
                try:
                    zc.close()
                except Exception:
                    pass
            self.loop_thread.loop.call_soon_threadsafe(self.loop_thread.loop.stop)
            event.Skip()


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


async def _close_atv(atv) -> None:
    try:
        await asyncio.gather(*atv.close())
    except Exception:
        pass


def _exit_code(proc, timeout: float = 2.0) -> Optional[int]:
    """The process's exit code, waiting briefly for it; None if still running."""
    try:
        return proc.wait(timeout)
    except subprocess.TimeoutExpired:
        return None


async def _set_atv_volume(atv, level: float) -> None:
    try:
        await atv.audio.set_volume(level)
    except Exception:
        pass


def main() -> None:
    request = {"--cast-screen": "screen", "--cast-window": "window"}.get(
        (sys.argv[1:] or [""])[0], "show")
    server = None
    if caster_linux.IS_LINUX:
        if request == "window":     # the one to offer, before ours opens
            request += f" {caster_linux.active_window()}"
        if caster_linux.hand_over(request):
            return
        server = caster_linux.claim_instance()
    app = wx.App(False)
    frame = MainFrame(show=request == "show")
    if server:
        frame.instance = server
        caster_linux.serve_requests(
            server, lambda text: wx.CallAfter(frame.choose_and_cast, text))
    if request != "show":
        wx.CallAfter(frame.choose_and_cast, request)
    elif not frame.settings["discover_on_launch"]:
        frame.set_status("Ready. Ctrl+D to scan.")
    app.MainLoop()


if __name__ == "__main__":
    main()
