# Copyright (c) serrebidev and contributors
# This file is part of Caster
# SPDX-License-Identifier: MIT
"""Linux capture and desktop integration: PipeWire sound, X11 windows, speech
and the one running instance that keyboard shortcuts talk to.

Needs an X11 session, ffmpeg with x11grab, and PipeWire with its command line
tools (pw-dump, pw-link, pw-record, parec, pactl). caster_extras.py calls in
here where Windows uses gdigrab and WASAPI.
"""

from __future__ import annotations

import ctypes
import itertools
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time

IS_LINUX = sys.platform.startswith("linux")

#: Receivers connect back to this computer, for the stream itself and with
#: their answers to a search, and most Linux firewalls refuse that. Fixed
#: ports are what makes one firewall rule possible: 45100 to 45131, TCP and UDP.
PORTS = range(45100, 45132) if IS_LINUX else range(0)
_airplay_ports = itertools.cycle(PORTS[16:])


def child_env() -> dict:
    """The environment for system programs. PyInstaller points LD_LIBRARY_PATH
    at our own libraries, which system programs must not load."""
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        env.pop("LD_LIBRARY_PATH", None)
        if original:
            env["LD_LIBRARY_PATH"] = original
    return env


def _output(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=10,
                          check=True, env=child_env()).stdout


# ---------------------------------------------------------------------------
# Ports
# ---------------------------------------------------------------------------

def bind_udp(sock: socket.socket, host: str) -> None:
    """Bind to a port the firewall rule covers, or to any when all are taken."""
    for port in (*PORTS[:16], 0):
        try:
            sock.bind((host, port))
            return
        except OSError:
            if not port:
                raise


def airplay_port() -> int:
    """A free UDP port for one AirPlay session, 0 (any) when none is."""
    for _ in PORTS[16:]:
        port = next(_airplay_ports)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    return 0


# ---------------------------------------------------------------------------
# Finding devices
# ---------------------------------------------------------------------------

def _unescape(text: str) -> bytes:
    """Undo Avahi's \\DDD (one byte, decimal) and \\x."""
    return re.sub(rb"\\(?:(\d{3})|(.))",
                  lambda m: bytes([int(m[1]) & 255]) if m[1] else m[2],
                  text.encode("utf-8", "surrogateescape"))


def parse_avahi(output: str, kind: str) -> list:
    """The IPv4 services in what `avahi-browse -rp` printed, as ServiceInfo."""
    from zeroconf import ServiceInfo
    found = []
    for line in output.splitlines():
        fields = line.split(";", 9)
        if len(fields) < 10 or fields[0] != "=" or fields[2] != "IPv4":
            continue
        properties = {}
        for item in re.findall(r'"((?:\\.|[^"\\])*)"', fields[9]):
            key, _, value = _unescape(item).partition(b"=")
            properties[key] = value
        try:
            found.append(ServiceInfo(
                kind, f"{_unescape(fields[3]).decode('utf-8', 'replace')}.{kind}",
                addresses=[socket.inet_aton(fields[7])], port=int(fields[8]),
                properties=properties))
        except (OSError, ValueError):
            continue
    return found


def avahi_services(kind: str, seconds: int) -> list:
    """Services of a kind such as "_raop._tcp.local.", from the system's own
    search. It remembers devices, where a search of ours misses those whose
    one answer Wi-Fi loses. Empty without Avahi."""
    if not IS_LINUX:
        return []
    try:
        output = subprocess.run(
            ["timeout", str(seconds), "avahi-browse", "-rp",
             kind.removesuffix(".local.")],
            capture_output=True, encoding="utf-8", errors="surrogateescape",
            timeout=seconds + 5, env=child_env()).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_avahi(output, kind)


# ---------------------------------------------------------------------------
# Sound
# ---------------------------------------------------------------------------

def _pulse_devices(kind: str) -> list:
    """[(description, name), ...] of the "sinks" or "sources"."""
    try:
        found = json.loads(_output("pactl", "-f", "json", "list", kind))
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return [(d.get("description") or d["name"], d["name"]) for d in found
            if not d["name"].endswith(".monitor")]


def output_devices() -> list:
    return [("Default output", ""), *_pulse_devices("sinks")]


def input_devices() -> list:
    return [("No microphone", ""), *_pulse_devices("sources")]


def _pump(tap, cmd: list) -> None:
    """Publish what a recording program writes, 20 ms at a time."""
    tap.rate, tap.channels = 48000, 2
    proc = tap.proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=child_env())
    size = int(tap.rate * tap.PERIOD) * tap.channels * 2
    try:
        while not tap._stop.is_set():
            data = proc.stdout.read(size)
            if len(data) < size:
                if tap._stop.is_set():
                    return
                error = proc.stderr.read().decode("utf-8", "replace").strip()
                raise RuntimeError(error or f"{cmd[0]} stopped")
            tap._ready.set()
            tap._publish(data)
    finally:
        proc.terminate()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def record_output(tap) -> None:
    """Everything this computer plays, for AudioTap."""
    monitor = (tap.device_name + ".monitor" if tap.device_name in
               [name for _, name in _pulse_devices("sinks")]
               else "@DEFAULT_MONITOR@")
    tap.device_label = tap.device_name or "Default output"
    _pump(tap, ["parec", "--format=s16le", "--rate=48000", "--channels=2",
                "--latency-msec=20", f"--device={monitor}"])


def process_tree(pid: int) -> dict:
    """{pid: name} of a process and everything it started."""
    parents, names = {}, {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8",
                      errors="replace") as handle:
                stat = handle.read()
        except OSError:
            continue
        # The name can contain spaces and brackets; the parent comes after it.
        head, _, tail = stat.rpartition(")")
        names[int(entry)] = head.partition("(")[2]
        parents[int(entry)] = int(tail.split()[1])
    tree, grown = {pid}, True
    while grown:
        more = {p for p, parent in parents.items() if parent in tree} - tree
        tree |= more
        grown = bool(more)
    return {p: names[p] for p in tree if p in names}


def _inner_pids(pids) -> dict:
    """{pid inside its Flatpak sandbox: name}, which is the only pid a
    sandboxed program can tell the sound server."""
    inner = {}
    for pid, name in pids.items():
        try:
            with open(f"/proc/{pid}/status", encoding="utf-8",
                      errors="replace") as handle:
                line = next(x for x in handle if x.startswith("NSpid:"))
        except (OSError, StopIteration):
            continue
        ids = line.split()[1:]
        if len(ids) > 1:
            inner[int(ids[-1])] = name
    return inner


def missing_links(objects: list, tree: dict, inner: dict, recorder: str) -> list:
    """The (output port, input port) pairs still needed for `recorder` to hear
    every sound stream of the processes in `tree`."""
    def props(obj):
        return (obj.get("info") or {}).get("props") or {}

    clients, nodes, ports, links = {}, {}, [], set()
    for obj in objects:
        kind = obj["type"].rpartition(":")[2]
        if kind == "Client":
            clients[obj["id"]] = props(obj)
        elif kind == "Node":
            nodes[obj["id"]] = props(obj)
        elif kind == "Port":
            ports.append((obj["id"], props(obj), obj["info"]["direction"]))
        elif kind == "Link":
            links.add((obj["info"]["output-port-id"],
                       obj["info"]["input-port-id"]))

    def wanted(node):
        if node.get("media.class") != "Stream/Output/Audio":
            return False
        source = {**clients.get(node.get("client.id"), {}), **node}
        try:
            pid = int(source.get("application.process.id") or 0)
        except ValueError:
            return False
        # The kernel keeps 15 characters of a process name.
        name = str(source.get("application.process.binary") or "")[:15]
        return pid in tree or inner.get(pid) == name

    inputs = {p.get("audio.channel"): port for port, p, way in ports
              if way == "input"
              and nodes.get(p.get("node.id"), {}).get("node.name") == recorder}
    needed = []
    for port, p, way in ports:
        if (way != "output" or p.get("port.monitor")
                or not wanted(nodes.get(p.get("node.id"), {}))):
            continue
        channel = p.get("audio.channel")
        # A mono stream goes to both sides.
        sides = [inputs[channel]] if channel in inputs else (
            list(inputs.values()) if channel == "MONO" else [])
        needed += [(port, side) for side in sides if (port, side) not in links]
    return needed


def record_window(tap) -> None:
    """Only the sound of one process and what it started.

    The recorder starts unconnected, and each of the program's streams is
    linked to it as it appears. The links are additional, so the program keeps
    playing here too, and PipeWire removes them with the recorder.
    """
    name = f"caster-window-{os.getpid()}-{id(tap)}"
    settings = json.dumps({
        "node.name": name, "node.autoconnect": False,
        # Silence instead of nothing while the program is quiet.
        "node.always-process": True})

    def connect() -> None:
        while not tap._stop.wait(1 if tap._ready.is_set() else 0.1):
            try:
                tree = process_tree(tap.pid)
                for pair in missing_links(json.loads(_output("pw-dump")), tree,
                                          _inner_pids(tree), name):
                    subprocess.run(["pw-link", *map(str, pair)], timeout=5,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env=child_env())
            except (OSError, ValueError, subprocess.SubprocessError):
                continue            # a stream that ended meanwhile, or a busy moment

    threading.Thread(target=connect, daemon=True,
                     name="caster-window-links").start()
    _pump(tap, ["pw-record", "--raw", "--rate", "48000", "--channels", "2",
                "--format", "s16", "--latency", "20ms", "-P", settings, "-"])


# ---------------------------------------------------------------------------
# X11 windows
# ---------------------------------------------------------------------------

class _X:
    """A short-lived X connection. Xlib's must not be shared by threads."""

    def __enter__(self):
        from Xlib import X, display
        self.X, self.display = X, display.Display()
        self.root = self.display.screen().root
        return self

    def __exit__(self, *_):
        self.display.close()

    def get(self, window, name: str) -> list:
        prop = window.get_full_property(self.display.intern_atom(name),
                                        self.X.AnyPropertyType)
        return prop.value if prop else []

    def window(self, xid: int):
        return self.display.create_resource_object("window", xid)

    def title(self, window) -> str:
        value = self.get(window, "_NET_WM_NAME") or self.get(window, "WM_NAME")
        return (value.decode("utf-8", "replace")
                if isinstance(value, bytes) else str(value or "")).strip()

    def pid(self, xid: int) -> int:
        # The X server knows the real one. A program in a sandbox, such as a
        # Flatpak, can only publish the number it has inside.
        from Xlib.ext import res
        try:
            answer = self.display.res_query_client_ids(
                [{"client": xid, "mask": res.LocalClientPIDMask}])
            for entry in answer.ids:
                if entry.value:
                    return int(entry.value[0])
        except Exception:
            pass
        value = self.get(self.window(xid), "_NET_WM_PID")
        return int(value[0]) if value else 0

    def activate(self, xid: int) -> None:
        from Xlib.protocol import event
        # 2: asked for by the user, which window managers do not refuse.
        self.root.send_event(event.ClientMessage(
            window=self.window(xid),
            client_type=self.display.intern_atom("_NET_ACTIVE_WINDOW"),
            data=(32, [2, self.X.CurrentTime, 0, 0, 0])),
            event_mask=self.X.SubstructureRedirectMask
            | self.X.SubstructureNotifyMask)
        self.display.sync()


def list_windows() -> list:
    """The programs' windows: [(window id, title), ...]."""
    found = []
    with _X() as x:
        skip = {x.display.intern_atom("_NET_WM_WINDOW_TYPE_" + kind)
                for kind in ("DESKTOP", "DOCK")}
        for xid in x.get(x.root, "_NET_CLIENT_LIST"):
            try:
                window = x.window(xid)
                title = x.title(window)
                if (title and not skip & set(x.get(window, "_NET_WM_WINDOW_TYPE"))
                        and x.pid(xid) != os.getpid()):
                    found.append((int(xid), title))
            except Exception:
                continue            # closed meanwhile
    return found


def active_window() -> int:
    try:
        with _X() as x:
            return int((list(x.get(x.root, "_NET_ACTIVE_WINDOW")) or [0])[0])
    except Exception:
        return 0


def window_pid(xid: int) -> int:
    with _X() as x:
        return x.pid(xid)


def show_window(xid: int) -> None:
    """Bring back a window that is minimized or on another workspace: X keeps
    no picture of one."""
    with _X() as x:
        window = x.window(xid)
        for attempt in range(20):
            if window.get_attributes().map_state == x.X.IsViewable:
                return
            if not attempt:
                x.activate(xid)
            time.sleep(0.1)
    raise RuntimeError("the window is minimized")


def name_control(control, name: str) -> None:
    """Give the part of a control that takes the focus its accessible name.

    wx puts a list inside a scrolled window and names neither, so a screen
    reader said "table" and not which one.
    """
    if not IS_LINUX:
        return
    try:
        gtk = ctypes.CDLL("libgtk-3.so.0")
        atk = ctypes.CDLL("libatk-1.0.so.0")
        gobject = ctypes.CDLL("libgobject-2.0.so.0")
        gobject.g_type_check_instance_is_a.argtypes = (
            ctypes.c_void_p, ctypes.c_size_t)
        gtk.gtk_scrolled_window_get_type.restype = ctypes.c_size_t
        for call in (gtk.gtk_bin_get_child, gtk.gtk_widget_get_accessible):
            call.argtypes, call.restype = (ctypes.c_void_p,), ctypes.c_void_p
        atk.atk_object_set_name.argtypes = (ctypes.c_void_p, ctypes.c_char_p)
        widget = int(control.GetGtkWidget())
        if gobject.g_type_check_instance_is_a(
                widget, gtk.gtk_scrolled_window_get_type()):
            widget = gtk.gtk_bin_get_child(widget)
        atk.atk_object_set_name(gtk.gtk_widget_get_accessible(widget),
                                name.encode())
    except (OSError, AttributeError, TypeError, ValueError):
        pass        # the visible label still stands before it


def focus_own_window(title: str) -> None:
    """Give our window the keyboard. A shortcut starts us without the time of
    its key press, and window managers then leave the new window behind."""
    try:
        with _X() as x:
            for xid in x.get(x.root, "_NET_CLIENT_LIST"):
                if x.pid(xid) == os.getpid() and x.title(x.window(xid)) == title:
                    x.activate(xid)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Speech
# ---------------------------------------------------------------------------

def speak(text: str) -> None:
    """Say it, but only while a screen reader runs. Both Orca and Linda answer
    to this name."""
    def work() -> None:
        try:
            if "true" in _output(
                    "gdbus", "call", "--session", "-d", "org.freedesktop.DBus",
                    "-o", "/org/freedesktop/DBus", "-m",
                    "org.freedesktop.DBus.NameHasOwner",
                    "org.gnome.Orca.Service"):
                _output("spd-say", "--", text)
        except (OSError, subprocess.SubprocessError):
            pass
    threading.Thread(target=work, daemon=True, name="caster-speak").start()


# ---------------------------------------------------------------------------
# One running instance
# ---------------------------------------------------------------------------

def _socket_path() -> str:
    folder = os.environ.get("XDG_RUNTIME_DIR", "")
    return os.path.join(folder, "caster.sock") if folder else ""


def hand_over(request: str) -> bool:
    """Give the request to the Caster that is already running, if one is."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(3)
            sock.connect(_socket_path())
            sock.sendall(request.encode())
            return True
    except OSError:
        return False


def claim_instance():
    """The listening socket that makes this the running Caster, or None."""
    path = _socket_path()
    if not path:
        return None
    try:
        os.unlink(path)             # left by one that crashed: nobody answered
    except OSError:
        pass
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(path)
        server.listen()
        return server
    except OSError:
        server.close()
        return None


def release_instance(server) -> None:
    """Take no more requests: a closing Caster would lose them."""
    try:
        # close() alone leaves it open while serve_requests waits in accept().
        server.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    server.close()


def serve_requests(server, handle) -> None:
    def work() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            with client:
                try:
                    client.settimeout(3)
                    handle(client.recv(200).decode("utf-8", "replace"))
                except OSError:
                    continue
    threading.Thread(target=work, daemon=True, name="caster-requests").start()
