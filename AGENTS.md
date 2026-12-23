# Caster — agent notes

Repo dir YamahaAmp. App name Caster. Windows, Linux, macOS. Python 3.14.7. wxPython GUI.

## What app do

Send URL, local file, whole screen, one app window, or PC sound to network box.
Six protocols: Chromecast, AirPlay (RAOP, audio only), UPnP/DLNA, Sonos, Roku, Kodi.
Tick many boxes = multi-room.

## Run and build

```
py caster.py                 # run
py release.py patch          # bump, tag, PyInstaller, zip. needs clean tree
py release.py --no-bump      # rebuild, no commit, no tag
py -m PyInstaller caster.spec --noconfirm
```

`release.py` pushes the version commit and tag and creates a GitHub Release
with `Caster-portable.zip`; the in-app updater reads that asset. Do not call
PowerShell interactively or visibly: its detached updater helper uses
`-NoProfile -NonInteractive -WindowStyle Hidden` and `CREATE_NO_WINDOW`.

Updater paths must be data: decode base64 UTF-8 JSON with ConvertFrom-Json in
PowerShell. JSON-quoted paths are not PowerShell literals (backslashes,
Unicode escapes, dollar signs and backticks behave differently). Copy explicit
files with -LiteralPath into matching relative destinations, retry transient
locks, and retain backups until restart succeeds. Failures go to
%LOCALAPPDATA%\Caster\updates\install.log. Run the real Windows PowerShell
integration tests, including failed-restart rollback, before releasing changes.
The updater must stop ALL Caster.exe instances before file replacement, not
only the requesting PID. A second portable instance caused the v0.5.10 update
to fail with a locked executable. Allow bounded graceful shutdown, then force
termination and verify exit. Tests substitute unique process names and must
never terminate a user's running Caster processes.

Recovery only: a local `py release.py patch` does every platform. Windows builds locally; then `tools/release_other_platforms.py` dispatches `.github/workflows/macos-release.yml` (macOS on a GitHub runner), builds Linux over `ssh wsl-build` (local WSL Ubuntu, Docker) with `tools/build_linux_remote.sh` (throwaway ubuntu:24.04 container, launch check; `LINUX_BUILD_HOST` overrides), uploads it and waits for the macOS asset. If that half fails after publishing, rerun `python tools/release_other_platforms.py vX.Y.Z`. Never use cloud-release.yml from this host.
Publish every release with `.github/workflows/cloud-release.yml`, from any machine. It builds every platform on
GitHub runners. Windows runs the same `release.py` (bump input: patch/minor/major;
pinned BtbN GPL static ffmpeg.exe, sha256-checked, put first on PATH; choco/gyan.dev dropped 2026-12-11 after gyan 503s to GitHub runners). macOS
(`Caster-macos.zip`) and Linux (`Caster-linux-x86_64.tar.gz`) then build the tag with
`build.sh` and attach. `gh workflow run cloud-release.yml -f dry_run=true` builds all
three as artifacts, publishes nothing; `-f dry_run=false -f bump=patch` is real.
Watch: `gh run watch <id> --exit-status`. Never run it while a local release runs.
Linux captures too (`caster_linux.py`: x11grab, parec, pw-record + pw-link, X11
only); macOS has no capture (`_capture_supported` guards menu, tray and hotkeys).
Linux servers and searches use ports 45100-45131 so one firewall rule covers
them; SerrebiOS opens exactly those. Its devices also come from `avahi-browse`,
because Wi-Fi loses the single mDNS answer a fresh search gets. System programs
must start with `child_env()`, or they load PyInstaller's libraries. macOS/Linux:
updater opens the release page; ffmpeg comes from the system. wx.Accessible is
MSAA/Windows-only: `labelled()` attaches it only on `__WXMSW__` (GTK raised
NotImplementedError at startup). Test Linux over `ssh wsl-build`
(Debian 13, distro `python3-wxgtk4.0` in a `--system-site-packages` venv, xvfb-run).

release.py refuses dirty tree. Deps in requirements.txt. soco optional — without it every
other protocol still works, Sonos just never appears.

Build output `dist/Caster/`. ffmpeg.exe copied beside exe with `ffmpeg-LICENSE.txt`, 172 MB (BtbN static, was 111 MB gyan; shared exe+DLLs would be 196 MB). Windows CI smokes it before packaging: capture devices/filters, the h264 probe chain, real libx264+AAC HLS and FLAC encodes.

## Files

- `caster.py` — GUI, MainFrame, discovery, per-protocol play, HlsRelay, LoopThread
- `caster_extras.py` — UPnP SOAP, FileServer, AudioTap, ScreenSource, ffmpeg
- `caster_devices.py` - Sonos, Roku, Kodi, MusicCast. No caster imports. Keep it that way, no cycle
- `caster_ui.py` — NvdaSpeaker, labelled(), HotkeyManager, TrayIcon, SettingsDialog
- `caster_config.py` — Settings JSON at `%APPDATA%\Caster\settings.json`, QUALITY_PRESETS
- `caster_update.py` — opt-in GitHub Release update check/download and hidden
  post-exit portable installer

## Accessibility rules — hard

User blind. NVDA. Break these = app unusable.

- Build wx.StaticText FIRST, then control. `labelled(parent, sizer, text, build_callable)`
  takes a builder, not a ready control, for this reason. Windows names a control from the
  nearest static made before it. Control-first = every control wears previous one's name:
  URL box announced "Devices:" and answered to Alt+D.
- Reordering windows after build does NOT fix it. wxSpinCtrl = buddy edit + up-down, only
  the up-down can move, focused part keeps wrong name. Creation order is the only fix.
- wxSL_LABELS injects its own min/max/value statics between label and slider. Slider needs
  `_NamedAccessible` to pin the name outright. Else volume slider announces "0".
- Dialog buttons parent on the dialog, not the panel.
- `set_status(text)` speaks through NVDA. Pass `speak=False` for chatter. Six progress
  lines in a row talk over the answer that matters.
- Device list = CheckListBox, not LB_MULTIPLE. Arrowing a multi-select list toggles every
  device passed over.
- No ASCII art or box tables in any user-facing string.

## Discovery

All six protocols run parallel in a ThreadPoolExecutor. `DISCOVER_SECONDS = 5` in
caster.py. Serial was 35.1 s. Parallel 5.1 s, same devices found.

Merge order fixed, not completion order: chromecast, airplay, upnp, roku, kodi by
setdefault, then sonos `update()` last. Sonos wins — it answers AirPlay and UPnP too and
both of those paths are broken for it.

One Zeroconf shared by the Cast browser and `kodi_discover(zc=...)`. Two instances = port
5353 bound twice, same queries sent twice.

Never fetch HTTP inside an SSDP recv loop. One stalled renderer eats the whole window and
every reply arriving meanwhile is lost. Collect locations, close socket, fetch in parallel.

Resolve mDNS services as announced, not after the browse window. Serial resolve at 3-4 s
each was most of the old cost.

Measured 2026-09-07 on this LAN: the full six-protocol discovery takes 5.31 s
(Cast 5.00, AirPlay 5.01, Kodi 5.00, Roku 5.07, Sonos 5.10, UPnP 5.31).
That is the five-second listen window plus 0.31 s for parallel UPnP capability
reads. Do not shorten the window or remove repeated SSDP sends to make this
number smaller; the result would be faster but unreliable.

## Protocol traps

- Sonos answers SSDP as ZonePlayer, not MediaRenderer. Needs own discovery via soco.
- Sonos AirPlay 2 = trap. Wants MFi hardware auth, Python cannot do it, speaker refuses
  the audio port. Filter with `looks_like_sonos()`.
- Caster uses RAOP and has no pairing flow. Discovery must show only a
  `Protocol.RAOP` service whose pairing requirement is `NotNeeded`; an
  AirPlay-only service or one requiring pairing is guaranteed to fail.
- Multi-room AirPlay owns one runner, RAOP connection and (if needed) ffmpeg
  process per device label. Never use a shared cleanup handle: when one room
  ends it must not close another room or kill its audio pipe; Stop cancels all
  runners and close waits for all of them.
- Sonos transport commands only to the group coordinator. Members reject them.
- SoCo default REQUEST_TIMEOUT 20 s. Set to 4.0. One asleep speaker stalls everything.
- Don't use SoCo `play_uri` — tags the stream as TuneIn radio, Sonos then hides its tone
  controls. Build own DIDL, class `object.item.audioItem.musicTrack`.
- Roku has no play-URL API. Launch channel `2213` (Roku Media Player) with `u=` param.
  No MPEG-TS support — must be MP4 or HLS. No stop in ECP, send `keypress/Home`.
- Kodi plays anything ffmpeg does, MPEG-TS included. Most forgiving target here.
- Cast rejects raw MPEG-TS. Remux to HLS through HlsRelay.
- Cast needs the receiver app launched first: `start_app("CC1AD845", force_launch=True)`
  then sleep 2.5. Else play_media silently no-ops, LOADING -> IDLE.
- Cast LIVE vs BUFFERED wrong = load rejected. Code retries the other one once.
- HLS needs >= 3x TARGETDURATION buffered or Cast refuses to start. TRAIL_KEEP = 6.
- MusicCast (YXC) ignores a pushed URL unless input is already on the network source, and
  gives no error. Call `yxc_set_input(host)` before push.
- Windows mimetypes maps `.ts` to TypeScript and `.m3u8` to junk. Force the right types in
  `HlsFileHandler._TYPES`.
- FFM smart TVs refuse HLS without CORS headers even though the fetch is native.
- pychromecast's own browser misses some Cast devices (the FFM TVs here). Browse
  `_googlecast._tcp` directly and read TXT records.

## Live capture delay (measured 2026-12-22, RB Room and R&B Room)

- Chromecast starts on BYTES held, not seconds. Blank screen = 5 KB/s, so it
  started 20 s late and stayed 20 s behind; a normal desktop 4.3 s. `Mp4Padder`
  adds `free` boxes up to the set bitrate: starts in 2 s, 2.6 to 3.3 s behind.
  It counts only time waiting for the encoder. Wall-clock time (v0.6.1) also
  counted blocked writes, so a link slower than the bitrate fell 49 s behind.
- `update_status()` relaunches the Cast app when it is not on the TV. Check
  `cast.app_id` first.
- Encoder filler is no substitute: the MP4 muxer strips what h264_qsv writes
  (MPEG-TS keeps it).
- `_keep_close` then plays at 1.2x down to `CAPTURE_LAG` (2.0; settles at 1.8).
  1.5 ran dry on RB Room. Do not lower it without a run on a real TV.
- AirPlay live capture skips `_raop_source`: FLAC through pyatv's byte-sized
  buffers held seconds of quiet sound. `LivePcm` sends s16be, trims anything
  over 0.25 s, and `AIRPLAY_LIVE_HOLD` replaces pyatv's fixed 1.5 s. On R&B
  Room: 0.06 s waiting + 0.3 s hold, 1 gap in 2454 packets.
- On Linux wx `GetHandle()` is the X window id. The widget is `GetGtkWidget()`.

## Connect latency - where it went, and what must not come back

Was 20-30 s to first picture. Six fixed waits in series, not one slow thing.
Measured on this box, not guessed.

- `pick_screen_grabber()` probed ddagrab for a hard 10 s EVERY launch, because
  ddagrab hangs here and the cache was a module global. Now cached to
  `settings.json` under `screen_grabber` + `screen_grabber_key`
  (COMPUTERNAME|SESSIONNAME - RDP is a different answer), probe cut to 2.5 s,
  and `prewarm_screen_grabber()` pays it in the background at startup.
  caster.py wires the load/store hooks in `_install_grabber_cache()`; without
  them caster_extras still works and simply re-probes. Do not import the
  settings into caster_extras to "simplify" this - the hooks are what keep
  that module standalone.
- `ScreenSource._verify()` opened the app's OWN url and read 32 KB. ffmpeg is
  spawned per connection, so that ran a whole encoder, killed it, and left the
  receiver to wait through a second cold start. Gone. `start(verify=True)` now
  only settles the gdigrab window spec (one frame, `-frames:v 1`), and
  `wait_for_media()` reports failure from the receiver's own connection AFTER
  the url is dispatched. Never reintroduce a self-connect check.
- Cast `start_app(force_launch=True)` + `time.sleep(2.5)` relaunched a receiver
  that was usually already up. `_ensure_receiver()` launches only when
  `cast.app_id` is something else, then polls for it. It also runs on a warm
  thread started before probing, so a TV's launch overlaps the probe and the
  relay prime instead of following them.
- The settle loop slept 1.5 s BEFORE its first look, up to 8 times. Even an
  instant cast could not be announced for 1.5 s, which a blind user hears as
  the app hanging. `_await_playing()` polls at 0.15 s. Keep it short.
- `_probe_codecs` had NO timeout: `p.stderr.read(65536)` on a server that goes
  quiet blocked forever. Now `subprocess.run(timeout=8)` with
  `-analyzeduration 2000000 -probesize 2000000` (the defaults spend 5 s on a TS
  before saying anything). `HlsRelay(codecs=...)` takes the answer when the
  caller already has it, so the source is not opened a third time.
- Relay primed 4 segments at `hls_time 2` = a guaranteed 8 s wait on a live
  source, then sat 12 s behind live at `TRAIL_KEEP = 6`. Both now come from
  QUALITY_PRESETS (`hls_time`, `hls_prime`, `hls_trail`) via `_make_relay()`.
  The `hls_prime` floor of 3 is not a preference: it is what clears the cast
  receiver's 3x TARGETDURATION rule. `hls_trail` is the jitter cushion AND the
  delay, second for second - deep for stuttering IPTV, shallow for clean
  sources.

Roughly 15 s off both paths. What is left is the receiver's own startup.

## Capture

`CONTAINERS`: mp4 -> Chromecast and Roku, mpegts -> DLNA/TV/Kodi, wav -> audio boxes.
Capture sources for Sonos and AirPlay expose audio-only WAV. AirPlay's
RAOP input is converted to lossless streaming FLAC before pyatv decodes it.
miniaudio 1.71 scans unknown-length WAV to EOF before opening: this blocks
live capture and drops buffered audio on finite pipes. Keep the real FLAC
decoder test checking full PCM output and opening before source EOF.

wav + `pcm_is_directly_usable()` = no ffmpeg in the path at all. Lowest latency route.
AudioTap = one WASAPI loopback, many subscribers, bounded queue, drop oldest chunk. Never
let a queue build a backlog — backlog is heard as lag.

Cast Window (Ctrl+W) captures only the selected window's process tree, not the whole
endpoint: `window_pid(hwnd)` -> `ScreenSource(capture_pid=...)` -> `ProcessLoopbackTap`, a
drop-in for AudioTap. It drives the Windows Process Loopback API
(`ActivateAudioInterfaceAsync` on `VAD\Process_Loopback`, needs build 20348+) by hand in
ctypes — no pyaudiowpatch/PortAudio path exists for it, and the completion handler is a
vtable built by hand, so keep every trampoline referenced or the callback dangles. Silence
is synthesised in real time when the app is quiet, exactly as endpoint loopback delivers
silence, to keep the receiver's clock running. A failure raises `ProcessAudioError`, which
`_cast_capture` turns into a yes/no fallback to whole-system audio — never silently widen
the capture. Include the process TREE (mode 0): browsers, Electron and games render audio
from child processes and are otherwise silent.

`cast_file()` must route each receiver explicitly. Chromecast and UPnP probe
the FileServer URL; Sonos and Roku need the served MIME and title; Kodi gets
its own play call; only an AirPlay device uses `_play_airplay`. Do not let all
other kinds fall through to AirPlay. A standalone MusicCast zone is a
control-only follower, so explain that a transport device must be selected.

Mixed selection (Cast + DLNA) = one ScreenSource per container, two encoders.

`_no_window_kwargs()` on every subprocess or a console flashes on screen.
`_find_ffmpeg()` order: beside frozen exe, PATH, winget glob.

## Known bugs

Fixed before the 0.5.0 release, listed so they are not reintroduced:

- `HlsRelay.stop()` never closed the server. Port and thread stayed alive for
  the life of the app, once per relay. Now shuts down and closes like
  `FileServer` does.
- `HlsRelay.start()` raised without calling `self.stop()`, leaking the server,
  its thread and `%TEMP%\caster_hls_*`. The body is now wrapped in
  `except BaseException: self.stop(); raise`.
- `HlsRelay._ffmpeg_cmd` passed `-reconnect`/`-rw_timeout` for EVERY input.
  Those are HTTP-protocol options: handed a local path, ffmpeg refused the
  whole command with "Option reconnect not found" and opened no input at all,
  so relaying a local file - which `_play_upnp` does for anything not http(s)
  - could never have worked. Now applied only to http(s) urls. `-fflags
  +genpts` also moved BEFORE `-i`; after `-i` it landed on the muxer, where it
  does nothing.
- `HlsFileHandler.relay_requests` unbounded. Now `deque(maxlen=200)`.
- A fresh `zeroconf.Zeroconf()` per Chromecast connect, never closed, and
  `stop_silent()` dropped `self.cast` without `disconnect()`. Now one
  `_cast_zeroconf()` for the session, closed in `_on_close`, and `stop_silent`
  disconnects.
- `_cast_capture` set `self._sources` AFTER the last `_stop_flag` check, so
  Stop pressed in that gap left a capture running with no handle to it. The
  list is published before the worker starts and appended to as sources come
  up.
- `_play_chromecast` and `_play_upnp` set `self._relay` only after
  `relay.start()` returned, so Stop during the prime could not find it.
  Assigned before starting.

Also fixed, and worth not reintroducing:

- `LoopThread.submit()` returned None, so `self._runner_fut` was always None and both the
  cancel on stop and the eight-second wait on close were dead code -- the app exited
  without letting AirPlay tear the session down. It returns the future.
- One `self._relay` for any number of receivers: a TS url sent to two UPnP renderers built
  two relays and the second replaced the first, orphaning an ffmpeg and an HTTP server.
  `_keep_relay()` tracks them all and `_stop_relay()` stops them all.
- Stop during AirPlay fell into the "stream ended naturally" branch and announced
  "Finished." after stop() had already said "Stopped." -- the wrong word, spoken last.
- `AudioTap.start()` left `self._thread` set after a failed start, so a retry returned at
  once and the caller believed capture was live. Note: an unknown device name does NOT
  fail - `_pick_loopback_device` falls back to the default on purpose.
- `HotkeyManager.register_all()`'s return was ignored, so a hotkey another app owned was
  lost silently; worse, wx logged the failure to a MODAL DIALOG behind the main window,
  which blocked the UI thread and took the screen reader down with it. `wx.LogNull` around
  registration, and the lost keys are reported in the status line.
- `Settings.save()` wrote its temp file into `config_dir()` rather than beside the target,
  so `path=` only half worked and a cross-volume replace would have failed silently.
- `load()` accepted a JSON `true` for an int setting, because in Python a bool IS an int:
  `"volume": true` loaded as 1, i.e. near-silence. `_same_type()` keeps them apart.
- `probe_media` treated any file starting with 0x47 as MPEG-TS, but that byte is ASCII "G"
  -- a text file, subtitle or GIF went down the live-remux path. Both branches confirm the
  packet stride now, and too few bytes to check it means "no", not "probably".

## MusicCast (Yamaha)

YXC is a control channel, not a transport. The receiver still takes audio over
AirPlay or DLNA; YXC on port 80 adds power, input, real volume, zones and
grouping. So it is ATTACHED to whichever device entry won discovery
(`_attach_musiccast`), never a device kind that plays anything. Kind
`musiccast` exists only for extra zones, which are followers: they are woken
and aimed, and `_cast_capture` skips them so no second encoder is started.

- The unit publishes what it can do. Everything optional is gated on
  `yxc_can(host, func, zone)` reading `func_list` from getFeatures, never on a
  model name. On the RX-V4A here, main has link_control and sound_program and
  zone2 has neither, and that is the unit talking, not a guess.
- Volume is NOT 0-100. `range_step` says 0-161 step 1, and `actual_volume` is
  real dB. `yxc_set_volume` maps the slider onto whatever the zone reports;
  treating it as a percentage lands between steps and throws away resolution.
- `prepareInputChange` before `setInput` is required whenever the unit lists
  `prepare_input_change`, and MusicCast's own controller does it. `yxc_set_input`
  now does both.
- getFeatures is big and static. Cached per host in `_yxc_features_cache`;
  measured 0.03 s cold, 0 s after.
- Link Audio Delay is documented as ignored while Link Control is on Stability
  Boost, so it is not attempted there. Whether Link Control affects a direct
  DLNA/AirPlay push at all is NOT documented either way -- it is a MusicCast
  link setting, so treat any improvement as unproven until measured.
- `musiccast_group()` mirrors `sonos_group()` and no-ops below two units. There
  is only one MusicCast unit on this LAN, so the multi-unit path is written
  from the spec and has never been run.

## SSDP is lossy and one search is not enough

A single M-SEARCH missed the Yamaha in roughly one scan out of two -- it is on
Wi-Fi, and multicast replies that collide are simply gone. Both
`upnp_discover` and `_ssdp_search` now repeat the search three times across the
window (`SSDP_SEARCHES`) and deduplicate by LOCATION. Measured after: 4 scans
out of 4. Do not "simplify" this back to one send.

Consequence to remember: the socket timeout is now short (0.5 s) and the loop
`continue`s on timeout instead of breaking, because breaking on the first quiet
half-second would end the scan before the later searches ever go out.

## Renderers publish what they accept

`upnp_discover` returns 4-tuples now: `(name, control_url, maker, sink_mimes)`,
where sink_mimes comes from ConnectionManager `GetProtocolInfo`.
`Device.supports_video` believes that list when it is non-empty and falls back
to `VIDEO_KINDS` when the renderer said nothing -- plenty answer badly, and
refusing to send them anything would be worse than guessing.

This matters: "UPnP renderer" spans televisions and stereo amplifiers. The
RX-V4A's sink list is 49 content types and every one is `audio/*`. Before this,
a screen cast to it built an H.264 MPEG-TS and pushed `video/mpeg` to a device
that accepts no video at all -- a whole encoder's work for something it must
refuse.

## Live sources: never let ffmpeg resume at a byte offset

This is the one that took a whole session to find, so it is written down.

IPTV servers close the connection every ten to twenty seconds. With
`-reconnect_streamed 1`, ffmpeg reconnects -- and it reconnects by asking for
`Range: bytes=<offset>`:

    Stream ends prematurely at 918900, should be 18446744073709551615
    Will reconnect at 918900 in 0 second(s), error=I/O error.
    Packet corrupt (stream = 0, dts = 3864180449).

A live stream has no such position. The server hands back its current live
edge, ffmpeg splices it in as though it followed on, and the overlap is media
the listener has already heard. It is heard as the stream jumping backwards a
few seconds, over and over. `-seekable 0` before `-i` stops the Range request.
Set on BOTH the relay and the RAOP pipe, and only for http(s).

Measured on a live IPTV source over 90s:

- as shipped: 1.88x of real time produced, 8 byte-offset resumes, 7 corrupt
  packets
- `-seekable 0`: 0.89x, 0 resumes, 0 corrupt

THE METRIC THAT MATTERS: media-seconds produced per wall-second. A live source
cannot produce more than 1.0x. Anything above is material arriving twice. Read
that ratio first; it identifies duplication instantly. Reading it as "the
source is fast" wasted hours, and so did chasing rw_timeout (raising it to 30s
made reconnects WORSE: 9 vs 1), the playlist sequence (never went backwards,
`restarts 0`), and segment filenames.

Things that look clean while this is happening, so prove nothing: the
supervisor's restart count, EXT-X-MEDIA-SEQUENCE monotonicity, segment names,
and hashing PCM blocks for repeats (a repeat offset by one sample hashes
differently -- that test is useless).

## Measure the receiver, not just the relay

A healthy relay proves nothing. A receiver was stuck BUFFERING with its
position frozen at 41.8s while the relay it was reading advanced past
sequence 172, and three releases were verified against relay output while
the stall lived entirely on the consumer side. Connect to the Cast device
and read `media_controller.status`: `player_state` and a `current_time` that
does not advance say in seconds what upstream measurements cannot.

## Retained media is a duration, and hls_list_size counts entries

`delete_segments` drops everything older than `-hls_list_size` entries, so
the retained window is that count times the SEGMENT LENGTH -- which is not
ours to assume. At a source's own 5-9s GOP, 24 entries held 120-216s behind
a 45s cushion. Forcing keyframes cut segments to `hls_time` (2s) and the same
24 entries held 48s behind that same 45s cushion. The receiver starts at the
oldest segment it is shown, so one slip put the file it needed next behind
the delete, and a 404 there is not a rebuffer but a permanent freeze.
`_list_size()` sizes it by duration: at least twice the cushion plus margin.
Any change to segment length has to be checked against the window holding it.

## MPEG-TS detection must tolerate a mid-packet start

A live server does not owe anyone a packet boundary. Requiring 0x47 at byte 0
misread one provider's live channels about a third of the time, and a live
channel read as VOD loses the piped reader, the replay dedupe and the
under-feed rotation together -- an encoder restarting 26 times in 70 seconds.
`_looks_like_mpegts` keeps the cheap aligned check (all a short local file can
offer) and adds a scan for any offset whose stride repeats four times; four
hits is out of reach for text or an MP3 frame, where two would be a
coincidence roughly one time in 340.

## A probe that learned nothing must not assert VOD

One portal load-balances across CDN nodes and some answer with HTTP 503 in
clusters, or HTTP 200 and a zero-byte body. `probe_media` retries with
backoff until it has enough bytes to prove a packet stride, keeping the
longest reply seen. When every attempt fails it must NOT fall through to
`guess_mime`, which reads an extensionless portal URL as audio/mpeg out of
thin air: that verdict is what switched the live protections off. No evidence
now means live, because the cost of that being wrong is reconnect handling a
finite asset does not need, while the cost the other way is a restart storm.

## Check which path a channel actually takes before measuring anything

`_native_hls_url` hands Chromecast the portal's own sibling `.m3u8` and the
relay never starts. It fires for any numeric channel URL whose sibling
returns a live playlist, which on one portal was every channel tried. Two
releases of relay work were verified against a relay that was not in the
user's playback path at all; the relay measured beautifully and the user kept
buffering. Before attributing a fix to anything, call `_native_hls_url` on the
actual URL and see which branch at `MainFrame._cast_url` runs.

That preference was added to dodge a TS server replaying its buffer on
reconnect. `TsSource` later solved that properly, so the reason it existed is
gone while its cost stayed: measured 2026-09-08, three channels' native
playlists ran 9.9-16.7s per segment behind a 6-segment window, one advertising
TARGETDURATION 17 then 12, and the whole window's tokenised URLs rotated
inside a single poll. The relay served the same channel in steady 2.00s
segments with a 46s cushion. A receiver reaching the live edge waits out the
next segment, so those durations ARE the stall.

`NATIVE_HLS_SEGMENT_LIMIT` (8.0s) gates it: prefer the portal only while its
own playlist plays at least as well as the relay would. Judge the EXTINF
durations, never the advertised TARGETDURATION -- that tag has been seen both
understating the segments beneath it and changing between reloads. The limit
sits above the 6s convention so a normally built portal feed is still
preferred and costs no local encoder.

## An irregular source GOP is re-encoded, not endured

`GOP_COPY_LIMIT` (5.0s): when priming shows a completed segment longer than
this, the video is re-encoded with `-force_key_frames expr:gte(t,n_forced*N)`
so keyframes land on segment boundaries. With `-c copy` a segment can only end
on a keyframe, so segment length IS the source GOP and no playlist tuning can
shorten it -- the receiver simply waits at the live edge for the next keyframe,
heard as a stall of exactly that length. One channel measured keyframes 1.0s to
7.7s apart, 27% over 4s, serving segments up to 8.9s, reported as "buffering
between 3-7 seconds". Re-encoded, every segment is 2.00s.

Detection is free and needs no extra probe connection: priming already writes
segments, and with a copy their durations are the keyframe spacing. Decide
BEFORE the URL is handed over -- the same switch made later is a mid-stream
discontinuity, made during priming it is invisible and costs only a second
prime (measured 14s -> 22s on that channel). `_discard_primed_segments` wipes
the directory rather than leaving a seam, because re-encoded video does not
continue the copied video's decoder configuration and the two must not share a
playlist.

Set the limit above every healthy source, not just below the broken one: three
other providers measured 2.0-2.6s median with a 4.1s worst case, so 5.0s
re-encodes only what a copy genuinely cannot serve. A clean channel must stay
bit-exact -- verify that a known-good one still reports
`force_keyframes=False` after any change here.

## Priming sees the first few seconds, not the channel

`GOP_COPY_LIMIT` is checked twice: once in `start()` from the primed segments,
and then continuously in `_check_gop()` off the supervisor. The second one is
not redundant. A source's keyframe spacing is not a constant, and the priming
window is far too short to characterise it: measured 2026-09-09 casting to a
real Chromecast, priming saw 1.001s, 1.043s and 0.959s so the copy was kept,
and a hundred seconds later the same encoder wrote 3.003s and then 9.509s.
The receiver froze at a `current_time` that never moved again while the relay
reported 0 restarts, 0 rotations, 0 upstream reconnects and every advertised
segment present on disk. With `-c copy` a segment ends only on a keyframe, so
a 9.5s segment IS a 9.5s wait at the live edge, and under-feed rotation cannot
see it because the feed is not slow.

The promotion is one-way and live-only. On the piped path it costs no new
upstream connection -- `_spawn_ffmpeg` re-attaches the sink, so `TsSource`
keeps its socket -- and one discontinuity the receiver already knows how to
cross. A `_check_gop` that fires repeatedly would be a discontinuity every
couple of seconds, so it must stay one-way even though the long segments sit
in the playlist for a full window afterwards.

## Leaving the playlist and leaving the disk are different moments

`-hls_delete_threshold` (`_delete_threshold()`), because ffmpeg's default is 1:
a segment file is unlinked one segment after its URI stops being advertised.
`_trailing_playlist` trims from the NEWEST end, so the oldest URI the receiver
is shown is also ffmpeg's oldest -- the receiver starts its life one slip away
from a 404, and a 404 there is the permanent freeze, not a rebuffer.

RFC 8216 6.2.2 asks for a removed segment to stay fetchable for its own
duration plus the duration of the longest playlist served, so retention wants
to be about twice the advertised window. `hls_list_size` buys that by
ADVERTISING more, which also moves where a receiver starts and how it reads
the live edge. The threshold buys it on disk alone, where nothing a receiver
can see changes. Sized in seconds like everything else here (a count means
nothing while segment length belongs to the source's GOP): one cushion's
worth, floored at 15, which is ~23 files at the balanced preset.

## No EXT-X-PROGRAM-DATE-TIME, on the burden of proof

Google's Web Receiver docs say a refreshed live manifest is merged on
`#EXT-X-PROGRAM-DATE-TIME` when present and falls back to
`#EXT-X-MEDIA-SEQUENCE` otherwise, which reads like an argument for adding it.
The argument against is that the sequence ratchet in `_trailing_playlist` is
not a workaround for a weak anchor, it IS the anchor: PDT is passed through
from ffmpeg untouched, so adding it hands the receiver a second timeline the
rewrite does not govern -- and the receiver would prefer that one.

That is reasoning, not a measurement. The attempt to settle it on a real
receiver produced no verdict (see below). It stays out because it is an
unproven addition to the part of the playlist this class rewrites most
carefully, not because it was shown to be harmful.

## An IPTV source is not a fixed quantity, so A/B across a session is invalid

The most expensive lesson of 2026-09-09. Four 360s casts of one channel to one
Chromecast, alternating the build under test, produced 27/180 samples PLAYING,
then 145/180, then 18/180, then 2/180 -- and the 145 and the 2 were the SAME
code. The channel degraded across the hour: by the last run it was serving
0.41x with segments up to 10.4s. Every difference attributed to the code in
between was noise, and a conclusion had already been written into a comment
before the control run exposed it.

Repeated testing is part of the cause, not just a witness to it. Providers cap
throughput by connection age and count connections per account, so an hour of
relay restarts and forced rotations is itself a load test that makes the
source worse. Both providers measured healthy early and badly by the end.

So: run the control immediately before or after the variable, never an hour
apart; treat any single cast as one sample of a moving quantity; and give the
provider a rest before believing a result. `test_the_receiver_keeps_playing_a_live_channel`
encodes this -- it measures the relay's own output alongside the receiver and
SKIPS on an under-delivering source, because a red test there has to mean the
relay broke.

## Live device tests

`py -m pytest -m live` with the receivers named in the environment:

```
CASTER_TEST_STREAM      an http(s) live MPEG-TS URL
CASTER_TEST_CHROMECAST  friendly name of a Cast receiver
CASTER_TEST_AIRPLAY     name of an AirPlay (RAOP) receiver
CASTER_TEST_MUSICCAST   IP of a Yamaha MusicCast receiver
```

Anything unset skips. The AirPlay pair are regression guards only: that path
never touches `HlsRelay` (`_play_airplay` builds its own pipe in
`_raop_source`), so relay work cannot fix it and must not break it. ffmpeg
EXITING on that pipe is normal -- there are no reconnect flags, and the
runner reopens at the live edge.

`_Sink.attach` closes the pipe it replaces. Leaving it to the garbage
collector means finalisation flushes into a killed encoder's pipe, and that
failure lands outside every handler as an unraisable
`OSError: [Errno 22] Invalid argument` at interpreter shutdown.

## EXT-X-TARGETDURATION must not shrink

RFC 8216 4.3.3.1 forbids it changing between reloads of a live playlist, and
ffmpeg recomputes it from its own window -- so an irregular GOP made the served
value oscillate 10 -> 6 -> 10. A player sizes its buffer and live-edge start
distance from that number. `trailing_playlist` ratchets it: never decreasing,
still free to grow, since an EXTINF longer than TARGETDURATION violates the
spec in the other direction. ffmpeg writes the tag AHEAD of MEDIA-SEQUENCE, so
it arrives in the `lines[:seq_idx]` prefix, not the header slice whose comment
says "version/targetduration"; the ratchet is applied to both.

## HLS segment length is the source GOP, not hls_time

With `-c copy` ffmpeg can only cut at a keyframe, so `-hls_time 1` on a source
with a 7.5s GOP produces 7.5s segments. `hls_prime` is counted in SEGMENTS, so
asking for 6 of them there is a 45-second wait, not six seconds. A Cast
receiver refuses to start below 3x TARGETDURATION, which three segments
satisfy whatever their length -- so `hls_prime` is 3, and raising it only makes
a long-GOP channel look broken.

The 22-second start once measured on a long-GOP channel was NOT the GOP: it
was the byte-offset reconnects tearing the stream up so badly that segments
crawled out. With `-seekable 0` the same channel primes in 0.7s and another source
in 2.8s. Do not reintroduce a "long GOP means slow start" rule of thumb; it
was a symptom of the reconnect bug, not a property of the source.

Fragmented MP4 was evaluated as a way around the 3x rule and is NOT needed now
that priming is fast. Note if it is ever revisited: `-c copy` from TS into MP4
fails with "Malformed AAC bitstream detected" and needs `-bsf:a aac_adtstoasc`.

## Cast status is stale until the new session arrives

`mc.status` keeps reporting the PREVIOUS media session until the receiver
sends one for the new load, and `IDLE`/`INTERRUPTED` is what it says when a
session is replaced -- which is exactly what loading something else does. So a
load issued moments after a stop reads the old session's dying status and
looks rejected while it is in fact starting. `_await_playing` takes the
media_session_id from before `play_media` and ignores anything still carrying
it. Do not treat INTERRUPTED or CANCELLED as a rejection.

The Cast recovery watchdog runs from a wx timer. `media_controller.status` can
be absent or raise during a transient socket loss; treat that tick as
inconclusive and let the next one retry. Never let a status read escape the
timer callback, or recovery stops after the very disconnect it is meant to
handle.

## HLS restart continuity (2026-09-05)

With ffmpeg `append_list`, `-start_number` must be the existing playlist's
MEDIA-SEQUENCE, not the next segment filename: ffmpeg adds the retained
entry count itself. Passing the next filename renumbers retained segments
and can disconnect a Cast receiver. Verified with five consecutive real
ffmpeg runs and overlapping segment identity checks.

Use ffmpeg's actual DISCONTINUITY markers rather than guessing the restart
filename from disk (an unfinished segment may exist). Deduplicate markers
and retain EXT-X-DISCONTINUITY-SEQUENCE as seams leave the served window;
otherwise still-buffered segments change timeline IDs. Serialize playlist
rewrites because HTTP requests can overlap.

Chromecast may issue a `HEAD` playlist probe on the same HTTP/1.1 connection
it subsequently uses for `GET`. HEAD must return the same headers (including
Content-Length) but absolutely no body; leaking playlist bytes into that
connection corrupts the next response parser and can look like a random TV
stall.

## Diagnostics

## Live under-feed recovery (2026-09-07)

The served HLS window and startup prime must meet three TARGETDURATIONs in
actual EXTINF seconds, not simply three/eight filenames. Measured variable
GOP input served about 22 seconds with TARGETDURATION=10; fixed-count trimming
undercut the receiver's 30-second requirement. Keep a wider raw window and
grow the served window forwards without resurrecting previously dropped media.
The read-only scratchpad/observe_playback.py compares encoded video packet
hashes across local HLS segments. It confirmed hundreds of repeated video
packets immediately after encoder restarts while the Cast clock kept moving;
playlist sequence monotonicity alone does not prove unique content.

The receiver's cushion is a DURATION, not a segment count (`hls_trail_seconds`).
A count says nothing about time when the source cuts on its own keyframes:
measured on the live channel, segments ran 1.0s to 7.9s, so the eight-segment
cushion was 34s while input arrived in bursts up to 13s apart. The floor is
`max(3 * TARGETDURATION, trail_seconds)` -- the receiver's own minimum-buffer
rule still applies underneath. Set it from the quality preset: it is delay
traded against tolerance, which is the user's choice, not a constant. Serve
whatever exists before the cushion is deep enough, or every channel start
becomes a minute of silence.

## Live TS ingest (2026-09-07)

The IPTV source does not hold a connection. Measured: it closes every 3-9
seconds, and the next connection does not resume -- it starts from the
server's own buffer, replaying 4.3 seconds it already sent (byte-for-byte
identical). ffmpeg's own reconnect spliced that in silently; a fresh ffmpeg
process did the same behind a DISCONTINUITY. Either way roughly half of what
the receiver played was a repeat. That is what "it keeps jumping backwards"
was, and no amount of playlist or cadence tuning could reach it.

`TsSource` reads the source in Python instead and pipes it into ONE ffmpeg
that never exits. It keeps an 8 MiB window of what it has already forwarded
and, on each new connection, `rfind`s the new stream's first 32 KiB in that
window to locate the join. Use `rfind`, never `find`: a run of MPEG-TS null
packets is identical wherever it appears, and the earliest match would claim
an overlap bigger than the real one and cut a hole. Dropping too little is a
survivable duplicate; dropping too much is a hole, which MPEG-TS is not.

Rules for this path:
- Piped ingest is for a live raw HTTP stream only (`piped_source()`). A
  playlist source is a series of requests ffmpeg must make itself.
- Never set `-rw_timeout` or `-seekable` on the pipe. A quiet pipe is
  TsSource reconnecting; a timeout there defeats the entire mechanism.
  `-f mpegts` is required: a pipe cannot be probed by seeking.
- Under-feed rotation drops the source connection (`TsSource.rotate()`), not
  the encoder. ffmpeg no longer holds the socket, so killing it changes
  nothing upstream and costs a restart.
- TsSource outlives any one encoder: its tail is what recognises a replay,
  and losing it replays a connection's worth of the channel.

ffmpeg's stderr is kept in a bounded ring (`encoder_last_words()`), redacted
through `_redact_urls`. It went to DEVNULL before, so every encoder death was
unexplained; it is what identified "Stream ends prematurely" as a server
close rather than a timeout. ffmpeg names its input in most of its errors and
that input carries the subscription password -- never write a raw ffmpeg line
into a trace, a log or a status message.

Cadence baselines must come from completed entries in one raw playlist
snapshot, never `_newest_seg_number()`: ffmpeg creates the next file before
completing it, so using it as the baseline loses a segment's duration each
window and can force healthy connections to restart. Measure at least three
observed GOP durations; if the playlist has already rolled past the baseline,
discard the incomplete measurement rather than treating missing media as zero.
Unnecessary restarts can replay an IPTV server's initial content buffer.

The relay must rotate a capped live HTTP connection before the Cast cushion is
empty, not only after it has fallen to an extreme rate. `HlsRelay` now treats
under 0.85x media time as sustained under-feed (two 15-second measurements)
and under 0.60x as immediate starvation. The measurement sums the actual
`EXTINF` durations for newly written segments; never infer it by multiplying a
segment count by the last segment's duration, because a long GOP can conceal a
slow connection. Rotation remains live-HTTP-only.

Rotation is priced by what the path costs, because the two paths do not cost
the same. Killing the encoder buys a fresh connection at the price of a
restart, a discontinuity and a priming pause, so it keeps a 30-second startup
grace and a 90-second floor. On the piped path (`TsSource`) rotation is a
socket swap: ffmpeg never notices, there is no seam, and the only cost is the
reconnect plus whatever replay the dedupe cannot drop, so that path uses a
12-second grace and a 10-second floor (`ROTATE_MIN_AGE_PIPED`,
`ROTATE_MIN_GAP_PIPED`). A single 90-second floor for both throttled the cheap
path to the expensive path's cadence.

That mattered because these caps are per connection, not per account: two
simultaneous connections to one provider each ran at the full opening rate,
so a fresh socket really is a fresh allowance. Measured 2026-09-08 against a
3.58 Mb/s channel, unique deduplicated feed by how long each connection was
held: 8s gave 2.27x, 15s 1.20x, 30s 0.89x, and holding one indefinitely
0.57x. The old floor pinned a degraded connection to that last figure, and a
0.57x feed drains the cushion about once every 90 seconds -- the reported
"it buffers once in a while".

`ROTATE_EVAL` stays at 15s and must not be shortened to chase a faster
cadence. `3 * longest segment` stretches the window for a long GOP, but it
says nothing about how the bytes arrive, and a burst-delivery source is idle
between bursts. A second provider (2026-09-08) bursts at up to 131 Mb/s with
gaps of up to 10.6s while tracking real time exactly, at 720p60 with a 2.0s
GOP -- so `3 * segment` is only 6s there. A 10s window landed inside those
gaps and rotated a healthy connection twice in three minutes; a 15s window
did not rotate once in four. The cadence that buys is ~15s, worth 1.20x on
the throttled provider: less than an 8s cadence would give, and the most
that can be taken without misjudging a bursty one.

Beware when measuring this: the degradation is intermittent. A capture that
shows a healthy 1.2x on a long connection has not disproved the throttle, it
has missed it, so an end-to-end A/B on a live channel cannot be trusted to
discriminate between cadences. Prefer the deduplicated-throughput-versus-
connection-lifetime measurement above, which is reproducible within one run.

Widening the reconnect rate widens the replay: at a ~10s cadence, replays
reached 5.7 MB, only 1.4x margin on the old 8 MB `OVERLAP_KEEP`, and a single
rotation on the burst-delivery provider replayed 6.8 MB. A missed match is
not a dropped frame, it is the "keeps jumping backwards" bug, so the window
is now 16 MB (~36s at 3.58 Mb/s).

These two providers fail in opposite directions and a change here has to be
measured against both: one throttles a held connection and needs rotating,
the other delivers in bursts and must be left alone. Testing only the
channel that prompted the change will ship a regression to the other.

Never put real stream URLs or their credentials in source code, tests, or
agent notes. Use example.invalid fixtures and runtime arguments for live
checks. Diagnostic traces must not record stream URLs.

For numeric IPTV channel URLs, a verified sibling `.m3u8` can avoid the raw
TS server replaying its buffer after reconnection. `_native_hls_url` checks
the actual live playlist body, not its suffix or Content-Type. Chromecast
prefers this feed and falls back to the TS relay if loading it fails. Tested
on RB Room (Cast), now at 192.168.1.76, on 2026-09-05: one provider's native
HLS played for three minutes without a session restart after the user heard
a skip-back on the TS relay. A steadily advancing Cast playback clock does
NOT prove the content did not repeat. Another provider's tested `.m3u8` endpoints
returned binary media, not playlists; do not assume the same HLS path works
there just because changing the extension returns HTTP 200.

Live Chromecast URL recovery must not depend on `_sources`: that list is
populated for capture, not ordinary URL playback. `_cast_live_loads` retains
successful live loads per receiver so the watchdog can reload the existing
relay after IDLE, without starting another source connection. Clear those
loads on Stop, and check their identity after receiver launch before reloading.
The 2026-09-05 channel probe observed five encoder restarts in about 98 seconds;
relay survival alone does not establish uninterrupted receiver playback.

`trace(event, detail)` in caster.py writes a timestamped timeline to whatever
`CASTER_TRACE` names, and is a no-op otherwise. It is what found the two bugs
above; a status bar cannot show timing. `scratchpad/run_traced.py` launches the
app with it on, because a detached `Start-Process` does not reliably inherit
the environment and `nohup ... &` inside a tool call dies with its shell.

## What is actually on this LAN

Scanned 2026-09-04 with the app's own discovery, so no protocol guessing is needed:

- `192.168.1.65` **Yamaha RX-V4A**, network name "R&B Room", firmware 1.8, YXC
  api 2.17. Answers RAOP and AirPlay on 7000 with pairing NotNeeded and no
  password (so pyatv drives it directly), a DLNA renderer on 49154, MusicCast
  on 80, and Spotify Connect. Zones main and zone2. On WIRELESS (5 GHz ch 161),
  which is the real buffering variable for a live PCM stream.
  Its AirPlay and UPnP entries share the name "R&B Room", and the merge is
  chromecast, airplay, upnp by setdefault -- so the AirPlay entry wins and the
  UPnP one is dropped. That is the better path and it happens by luck of a name
  collision, not by design. If the names ever diverge, both appear.
- `192.168.1.73` Hisense TV. Chromecast built-in on 8008/8009 AND a DLNA
  renderer at `http://192.168.1.73:38400/upnp/control/mingusavtr`, named
  "RB Room". NOT a Roku TV: nothing on 8060, no answer to `ST: roku:ecp`, and
  VIDAA MQTT 36669 closed. 21 video sink types.
- `192.168.1.101` Samsung 6 Series TV, DLNA renderer on 9197.
- `192.168.1.67` a second Chromecast-built-in device.
- `192.168.1.70` AirPlay device with pairing **Mandatory**. Caster has no pyatv
  pairing flow, so it cannot be cast to and that is not a bug to chase.

## Buffered Cast starts and frozen receiver recovery (2026-09-11)

Correction to older notes above: `_trailing_playlist` retains the NEWEST
media, trimming old entries. It does not hide the live edge or force a
receiver to stay 45 seconds behind. Google's default live start is near the
edge, regardless of how much history the manifest contains.

`hls_start_seconds` now primes 12/16/20 actual media seconds for the
latency/balanced/quality presets, independently of the longer retained
history. `_cast_load_options` sends `current_time=0` only for an owned live
relay; the receiver clamps this to its available window. External manifests
and finite media keep their default start. Keep both parts: with a controlled
real-time H.264/AAC source, a real Cast receiver repeatedly buffered with six
seconds primed, including with an explicit start. With sixteen seconds and
the explicit start, every two-second sample over the next minute was PLAYING.
Both Media Foundation and libx264 reproduced the shallow-buffer failure, so
switching encoders is not the fix. Healthy source GOPs still use stream copy.

HLS's duration check rounds EXTINF to the nearest integer, not upwards.
Three 2.002-second segments meet a target of 2; do not turn that into a
target of 3 and an unnecessary five-segment wait. Respect the declared
target too, and use the served target ratchet when sizing the served window.
Piped under-feed recovery now runs while priming, before the supervisor
starts. Hardware encoder discovery has one eight-second budget and a
2.5-second per-driver limit, rather than a minute per failed candidate.

Live Cast recovery also observes the receiver's position and session ID.
PLAYING or BUFFERING without clock progress for twenty seconds reloads the
existing media URL, bounded to once per thirty seconds. A deliberate PAUSED
state is left alone. Stop clears the observations and load identity is
rechecked before recovery. A transient status read failure is inconclusive.
This does not open a second provider connection or restart the relay.

Validation on the two user-supplied links saw starts around 10 and 30 seconds,
but source throughput varied and buffering still occurred. On the latter
run, a persistent receiver freeze was automatically recovered and all samples
for the remaining 47 seconds were PLAYING. Do not describe this as proof of
buffer-free IPTV: the controlled source establishes the buffering fix, while
the provider run establishes that the recovery path actually executes.
Keep provider URLs and credentials out of committed diagnostics and tests.

## Audit findings (2026-09-14)

- pychromecast 14.0.10 has NO `Chromecast.stop_app()` and `disconnect()`
  takes only `timeout` (0 = do not block). Both old calls raised inside a
  bare except, so Stop never reached the TV and every socket thread leaked.
  `set_volume` IS there (an instance attribute set in `__init__`) but waits
  for the receiver's reply, so it runs off the UI thread. Check signatures
  with `inspect` before trusting a pychromecast call inside `except: pass`.
- Stop ends the media session, not the receiver app. Launching the Default
  Media Receiver on RB Room measured 9.7 s; a warm receiver starts a file in
  about 6 s. `cast.app_id` is None right after `cast.wait()` until the first
  status arrives: never force-launch on None.
- Updater: `Start-Process -WindowStyle Hidden` on Caster.exe becomes the
  app's first ShowWindow. Measured: wx frame IsWindowVisible=0. Hidden is for
  the PowerShell helper only. A failed update rolls back AND reopens the old
  Caster.
- `set_status` in the status timer must pass `speak=False`: the position
  changes each tick, so the repeat filter never caught it and NVDA read the
  clock every 1.5 s.
- Windows mimetypes on this box: .ts/.m2ts `video/vnd.dlna.mpeg-tts`, .m3u8
  `audio/x-mpegurl`, .m4a `audio/m4a`, .aac `audio/vnd.dlna.adts`.
  `FileServer._TYPES` overrides them.
- Over HTTP every MPEG-TS probes as live. A local .ts/.m2ts sent through
  FileServer then took the piped TsSource path: the whole file arrived in
  0.2 s, each reconnect was discarded as a full replay, and the Cast never
  started. `cast_file` passes `is_live=False` to every transport.
- AirPlay was broken for everything but a local file path. pyatv 0.17 with
  miniaudio 1.61 cannot play a stream it cannot seek. Measured offline on
  identical bytes: ffmpeg's WAV (LIST chunk before data) from a non-seekable
  reader or asyncio.StreamReader -> DecodeError -17 (MA_AT_END); a plain WAV
  header -> opens, decodes 0 bytes; the same bytes from a seekable reader ->
  plays. On R&B Room the ffmpeg pipe hung 45 s without switching input, and
  a FileServer WAV URL failed in 3.8 s and was announced "Finished.".
  `SeekablePipeReader` keeps the first 256 KB and 1 MB behind the read
  position; every AirPlay source (ffmpeg pipe, capture tap) goes through it.
  A seek far past what has arrived PARKS without pulling: ffmpeg writes a pipe
  WAV's RIFF and data sizes as 0xFFFFFFFF, pyatv's metadata parse skips by
  that and then seeks by sample values read as chunk sizes. Clamp-and-read
  walked the whole stream (endless on a live one, on the event loop), the
  window trimmed behind it, and a 25 s clip decoded 7.43 s offline and ended
  at 17 s on R&B Room. Parked, all clips decode in full (25.0 s).
- `-seekable 0` on the RAOP ffmpeg is for live only. A finite MOV/M4A/MP4
  without faststart needs seeking to open: with it, a .mov over HTTP decoded
  nothing and the app said "Finished." after 2.1 s. A local file cast to
  AirPlay hands ffmpeg the path, not the FileServer URL.
  The old `SyncStreamReader` also deadlocked: pyatv parses metadata ON the
  event loop thread, and each read went through run_coroutine_threadsafe to
  that same loop. Never route a pyatv source read through the loop.
- Every AirPlay URL goes through ffmpeg, audio and YouTube included: pyatv's
  URL source uses miniaudio, which knows WAV, FLAC, MP3 and Vorbis only.
- A stream_file that raises is an AirPlay error, not "Finished.".
- R&B Room is now at 192.168.1.67 (pyatv scan, YXC answers there), not .65.
  netusb/getPlayInfo reports "pause", play_time 0 through a whole AirPlay
  stream; the input switching to "airplay" is the usable signal. pyatv sends
  a volume SET_PARAMETER on every session start, which moves the amp.
- A finished non-live relay must not be restarted: the supervisor looped a
  local .m2ts forever, and `_trailing_playlist` dropped ffmpeg's ENDLIST.
- RB Room refuses AVI (MPEG-4) and WMV outright; the Cast path now falls back
  to the relay, which re-encodes video and converts audio a TS cannot carry
  (Opus, Vorbis, FLAC, WMA, PCM) to AAC.
- Screen cast to RB Room: 14.5 s to advancing from the TV's idle screen
  with an unsaved grabber probe (2.54 s) in the path; 5.3 s with the receiver
  app up and the saved grabber answer. The encoder choice (h264_mf, 0.76 s
  to probe) is now warmed when a capture starts, under `_encoder_lock`.
- Measured on RB Room, warm receiver, 25 s clips: MP4 (H.264 or HEVC), MKV,
  MOV, WebM (VP8, VP9), MP3, M4A, FLAC, WAV, OGG, Opus all PLAYING in under
  1 s and advancing by 3 s. TS through the relay started in 1.8-4.5 s.
- Quit from the tray used to switch `minimise_to_tray` off for good; it now
  uses `Close(force=True)`, as does installing an update.

## Cast plays 3x TARGETDURATION behind the live edge (2026-09-15)

Correction to "Buffered Cast starts" above: `current_time=0` does NOT hold
RB Room at the start of the window. Within seconds the receiver jumps to
about 3x EXT-X-TARGETDURATION behind the newest segment and stays there. With
2s segments that was 0.1-6s, so the 16s startup prime and 46s of history
were never used.

Big Bang to RB Room, back to back, same source rate (0.99x vs 1.00x mean):

- old: TARGETDURATION 2, 60% of samples PLAYING, freezes 8/14/42/48s, gap to
  edge 0-6s
- `_live_target()` = ceil(hls_start_seconds / 3) advertised (6 at balanced):
  100% PLAYING over 358s, no freeze, gap 12.5-20.7s

The target is advertised only. Segments stay hls_time long, EXTINF stays
under the target, keyframes and rotation are untouched. Priming waits for 3x
the advertised target, the served cushion and the ratchet use it too. Finite
relays keep ffmpeg's value. To move the receiver's delay, change the target,
not the history, prime or start position.

Same run: this provider held ONE connection for minutes (0 reconnects) while
it sagged to 0.87-0.93x, above the old 0.85 rotation line, so it was never
rotated. `ROTATE_RATIO_PIPED = 0.95` now applies to the socket-swap path;
the encoder-kill path keeps 0.85. That threshold did not fire in the 360s
verification run, so it is unit-tested only, and it has NOT been measured
against the burst-delivery provider described under Live TS ingest.

Encoder is not the limit on this channel: h264_mf re-encode used 0.13 of a
core. Big Bang's GOP reached 9.8s during priming, so it is always re-encoded.

## Editing traps

- Index is LF but the Windows working tree is CRLF (autocrlf on; `git ls-files --eol` says
  `i/lf w/crlf`). Patch scripts must pass `newline=""` on read AND write and match `\r\n`,
  or use the Edit tool.
- ffmpeg on this box: ddagrab hangs, qsv and amf are dead. gdigrab needs the `hwnd=` form
  for a window. Binary can be `ffmpeg.EXE` — match case-insensitively.
- Bash heredocs eat backslashes: `\n` inside one becomes a real newline. Use the Write tool
  or `chr(92)` for anything with backslashes.
Update this with new important information like what is in this file if you notice changes, or something new that should be added here.

## Cast position is not pushed while playing (2026-09-17)

A receiver sends media status on state changes, not on a clock. During
steady PLAYING, `mc.status.current_time` stays at the last report, so the
watchdog read healthy playback as frozen and reloaded it ~95 s in: heard
as "it buffers in the app". Test scripts never showed it because they call
`mc.update_status()` every loop. `_recover_live_casts` now asks for status
each tick and judges a stall only from a report newer than the recorded
position (`last_updated`). Silence is not a stall.

## Startup: re-prime from memory, not from the provider (2026-09-17)

A long-GOP channel primed twice: copy, detect GOP > 5s, discard, re-encode,
then wait real time again for the 16s cushion. Measured 31.3s to ready.
Now the replacement encoder is fed `TsSource`'s tail first
(`attach_with_replay`, `PRIME_REPLAY_BYTES`), under the same lock as
`_forward`, so no byte is lost or doubled at the join. Only for the discard
path in `start()`: replaying into an encoder whose segments were served
plays them twice. `HlsRelay._keyframe_urls` remembers such channels for the
session so the next cast starts re-encoding. `_probe_codecs` runs beside
`probe_media` in `_play_chromecast`. Measured same channel, alternating:
old 31.3s, new 12.4-16.4s to ready; codec wait 2.3s -> 0.6s.
What is left is the startup cushion itself (`hls_start_seconds`), which is
real time by nature: a live source cannot be buffered faster than it airs.

## Audit 2026-12-07: AirPlay and Cast transport

- srptools 2.0.0 (2026-10-26) made `SRPClientSession(private=...)` keyword-only;
  pyatv 0.18.0 passes it positionally, so EVERY AirPlay stream on a fresh install
  (all runner-built releases) died with "takes 2 positional arguments but 3 were
  given". This box had 1.0.1 and never saw it. `_srptools_compat()` wraps the
  client session until a pyatv release carries postlund/pyatv PR 2947. Check
  dependency breakage on a FRESH venv (the Mac), not this box's old site-packages.
- AirPlay resume re-opened a file at 0:00: nothing told ffmpeg where to start.
  Runners now reopen at `_air_pos` (`_raop_source(start=)`) after a wake.
- Each runner registers its wake in `_air_wakes[label]` and removes only its own.
  One shared `_air_wake` reached only the last room, and a replaced runner's
  teardown cleared the NEW runner's event, killing resume and seek after any
  stream change. A replaced runner no longer says "Stopped." over the new one.
- pychromecast pause/play/seek wait up to 10 s for the reply. `_cast_command`
  runs them on a thread, on every cast in `_casts`.
- `probe_media` calls audio live when it has icy- headers or no Content-Length
  and no Content-Range. Radio then restarts at the edge on AirPlay instead of
  "Finished." at the first drop, loads LIVE on Cast and gets live recovery.
  Five live reopens in a row that each end within 5 s are reported as an error.
- `_await_playing` accepts a load still BUFFERING its own new session at the
  deadline instead of reloading it with the other stream type.
- GUI test on the Mac (serrebi@100.65.126.126, ssh launch shows windows): venv
  `uv venv -p 3.14` + requirements, then a driver that clicks the real buttons
  against R&B Room (AirPlay) and RB Room (Cast). 19/19 on 2026-12-07.

## Audit 2026-12-22

- `bin/nvdaControllerClient.dll` (NV Access signed, x64, no bitness suffix since
  NVDA 2024.1) must ship through `caster.spec`. No release up to 0.5.38 had any
  copy, so `NvdaSpeaker` was silent and nothing reported it.
- Read a Cast position with `_cast_position()` (`adjusted_current_time`), never
  `current_time`: on RB Room it stayed 0 at 24 s and Forward 10s went to 10.
- `_stop_flag` cannot tell a worker its cast was replaced: the next cast clears
  it. Workers keep `session = self._targets` and ask `_is_current(session)`.
- Receiver stops and MusicCast restore run through `_teardown()`; exit waits up
  to 8 s for them. A plain daemon thread dies at Quit.
- `TsSource` drops a connection with `shutdown()`, not `close()`: close waits for
  the blocked read (13.5 s measured).
- An HLS playlist is live only without ENDLIST. A VOD marked live is looped by
  the watchdog.
- This PC sets `PYTHONUTF8=1`, which hides locale-decoding bugs in tests. The
  frozen app does not have it. Pass `encoding=` to subprocess calls.

## Agent skills

### Issue tracker

Issues are tracked in this repo's GitHub Issues, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
