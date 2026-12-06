"""Digital-twin device hub: talks to the NodeMCU washer twin over three paths.

  usb   - USB serial (COM port) on the machine running this server. Fastest, always works on stage.
  wifi  - direct HTTP to the board's local IP (only when this computer can reach it; a corporate VPN blocks it).
  cloud - the board (or the USB bridge on a laptop) polls this server over HTTPS. Works through any
          network that has internet, which is how real connected appliances work.

Every command gets an id. The board confirms it, and the hub records the measured
command-to-confirmation time. Emergency stop goes out on every live path at once.
"""
from __future__ import annotations

import collections
import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass, field

log = logging.getLogger("threadsafe.device")

try:
    import serial  # pyserial
except ImportError:  # pragma: no cover - USB is optional (e.g. in the cloud)
    serial = None

ONLINE_WINDOW_S = 4.0
WIFI_TIMEOUT_S = 1.2
WIFI_BACKOFF_S = 20.0
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never send LAN traffic to a proxy


@dataclass
class Command:
    id: int
    type: str                       # start | stop | power_off | power_on
    args: dict
    created: float = field(default_factory=time.time)
    sent_via: list = field(default_factory=list)
    acked_at: float | None = None
    acked_via: str = ""
    status: str = "pending"         # pending | sent | confirmed | failed

    def public(self) -> dict:
        rtt = round((self.acked_at - self.created) * 1000) if self.acked_at else None
        return {"id": self.id, "type": self.type, "args": self.args, "created": self.created,
                "sent_via": self.sent_via, "status": self.status, "acked_via": self.acked_via,
                "confirm_ms": rtt}


def serial_line(cmd: Command, legacy: bool) -> str:
    """Wire format for USB. Legacy = the original firmware (CYCLE:/STOP:), new = threadsafe_twin v2."""
    a = cmd.args
    if legacy:
        if cmd.type == "start":
            return f"CYCLE:{a['rpm']}:{1 if a.get('damage_prevented') else 0}:LED:{a.get('led', 'green')}"
        if cmd.type in ("stop", "power_off"):
            return f"STOP:LED:{'yellow' if cmd.type == 'stop' else 'off'}"
        return "STOP:LED:blue"
    if cmd.type == "start":
        return f"CMD {cmd.id} START {a['rpm']} {a.get('seconds', 20)} {a.get('led', 'green')} {1 if a.get('damage_prevented') else 0}"
    return f"CMD {cmd.id} {cmd.type.upper()}"


def cloud_payload(cmd: Command) -> dict:
    return {"id": cmd.id, "type": cmd.type, **cmd.args}


# ------------------------------------------------------------------ USB serial
class SerialLink:
    """Keeps one serial port open, reads telemetry lines, writes commands and heartbeats."""

    def __init__(self, port: str, baud: int, on_telemetry, on_ack, on_log) -> None:
        self.port_name, self.baud = port, baud
        self.on_telemetry, self.on_ack, self.on_log = on_telemetry, on_ack, on_log
        self._port = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.firmware = ""                # set when v2 telemetry is seen
        self.last_rx = 0.0
        self.error = ""
        self._pending_legacy: list[int] = []
        self._thread = threading.Thread(target=self._run, name="serial-link", daemon=True)

    @property
    def open(self) -> bool:
        return bool(self._port and self._port.is_open)

    @property
    def legacy(self) -> bool:
        return not self.firmware

    def start(self) -> None:
        if serial is None:
            self.error = "pyserial not installed"
            return
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            if self._port:
                try:
                    self._port.close()
                except Exception:
                    pass
            self._port = None

    def _open(self) -> None:
        port = serial.Serial(None, self.baud, timeout=0.2)
        port.port, port.dtr, port.rts = self.port_name, False, False   # avoid resetting the board where possible
        port.open()
        self._port = port
        self.error = ""
        self.on_log("usb", f"Opened {self.port_name}")

    def _run(self) -> None:
        last_hb = 0.0
        while not self._stop.is_set():
            if not self.open:
                try:
                    with self._lock:
                        self._open()
                except Exception as exc:
                    self.error = f"cannot open {self.port_name}: {exc}"
                    self._stop.wait(5)
                    continue
            try:
                raw = self._port.readline()
                if raw:
                    self._handle(raw.decode(errors="replace").strip())
                if self.firmware and time.time() - last_hb > 1.0:
                    self.write("HB")
                    last_hb = time.time()
            except Exception as exc:
                self.error = f"{self.port_name} lost: {exc}"
                self.on_log("usb", self.error)
                with self._lock:
                    try:
                        self._port.close()
                    except Exception:
                        pass
                    self._port = None
                self._stop.wait(2)

    def _handle(self, line: str) -> None:
        if not line:
            return
        self.last_rx = time.time()
        if line.startswith("TEL "):
            try:
                tel = json.loads(line[4:])
            except json.JSONDecodeError:
                return
            self.firmware = tel.get("fw", "v2")
            self.on_telemetry("usb", tel)
            return
        if line.startswith("ACK "):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                self.on_ack(int(parts[1]), "usb")
            return
        low = line.lower()
        if self.legacy and ("cycle started" in low or "emergency stop ->" in low) and self._pending_legacy:
            self.on_ack(self._pending_legacy.pop(0), "usb")
            state = "running" if "cycle started" in low else "stopped"
            self.on_telemetry("usb", {"fw": "legacy", "state": state, "link": "usb"})
        elif self.legacy and "cycle complete" in low:
            self.on_telemetry("usb", {"fw": "legacy", "state": "idle", "link": "usb"})
        self.on_log("board", line[:160])

    def write(self, text: str) -> bool:
        with self._lock:
            if not self.open:
                return False
            try:
                self._port.write((text + "\n").encode())
                return True
            except Exception as exc:
                self.error = f"write failed: {exc}"
                return False

    def send(self, cmd: Command) -> bool:
        line = serial_line(cmd, self.legacy)
        if self.legacy:
            self._pending_legacy.append(cmd.id)
        return self.write(line)


# --------------------------------------------------------------------- hub
class DeviceHub:
    def __init__(self, nodemcu_ip: str = "", serial_port: str = "", baud: int = 115200) -> None:
        self._lock = threading.RLock()
        self._seq = int(time.time()) % 100000 * 10
        self.commands: dict[int, Command] = {}
        self.events: collections.deque = collections.deque(maxlen=120)
        self.telemetry: dict = {}
        self.telemetry_at = 0.0
        self.seen = {"usb": 0.0, "wifi": 0.0, "cloud": 0.0}
        self.cloud_source = ""             # "board" or "bridge"
        self.cloud_queue: list[Command] = []
        self.version = 0
        self.nodemcu_ip = nodemcu_ip
        self.wifi_error = ""
        self._wifi_retry_at = 0.0
        self.usb: SerialLink | None = None
        if serial_port:
            self.attach_usb(serial_port, baud)
        self._stop = threading.Event()
        threading.Thread(target=self._wifi_poll, name="wifi-poll", daemon=True).start()

    # --------------------------------------------------------- bookkeeping
    def _bump(self) -> None:
        self.version += 1

    def log(self, kind: str, text: str, **extra) -> None:
        with self._lock:
            self.events.appendleft({"t": time.time(), "kind": kind, "text": text, **extra})
            self._bump()

    def _on_telemetry(self, path: str, tel: dict) -> None:
        with self._lock:
            prev = self.telemetry.get("state")
            self.telemetry = {**self.telemetry, **tel, "path": path}
            self.telemetry_at = time.time()
            self.seen[path] = time.time()
            if tel.get("state") and tel.get("state") != prev:
                self.log("state", f"Machine is now {tel['state']}", path=path)
            if tel.get("failsafe_reason") and tel.get("state") == "stopped" and prev == "running":
                self.log("safety", f"Board stopped itself: {tel['failsafe_reason']}", path=path)
            self._bump()

    def _on_ack(self, cmd_id: int, path: str) -> None:
        with self._lock:
            cmd = self.commands.get(cmd_id)
            if not cmd or cmd.acked_at:
                return
            cmd.acked_at, cmd.acked_via, cmd.status = time.time(), path, "confirmed"
            self.seen[path] = time.time()
            ms = round((cmd.acked_at - cmd.created) * 1000)
            self.log("ack", f"Board confirmed {cmd.type} #{cmd.id} via {path} in {ms} ms", path=path, ms=ms, cmd=cmd.id)

    def attach_usb(self, port: str, baud: int = 115200) -> None:
        if self.usb:
            self.usb.close()
        self.usb = SerialLink(port, baud, self._on_telemetry, self._on_ack, self.log)
        self.usb.start()

    # ---------------------------------------------------------------- paths
    def path_status(self) -> dict:
        now = time.time()
        usb_live = bool(self.usb and self.usb.open and now - self.usb.last_rx < ONLINE_WINDOW_S + 2)
        return {
            "usb": {"configured": bool(self.usb), "port": self.usb.port_name if self.usb else "",
                    "open": bool(self.usb and self.usb.open), "live": usb_live,
                    "firmware": (self.usb.firmware or "legacy") if self.usb and self.usb.open else "",
                    "error": self.usb.error if self.usb else ""},
            "wifi": {"configured": bool(self.nodemcu_ip), "ip": self.nodemcu_ip,
                     "live": now - self.seen["wifi"] < ONLINE_WINDOW_S, "error": self.wifi_error},
            "cloud": {"live": now - self.seen["cloud"] < ONLINE_WINDOW_S, "source": self.cloud_source,
                      "last_seen_s": round(now - self.seen["cloud"], 1) if self.seen["cloud"] else None},
        }

    def active_path(self) -> str | None:
        st = self.path_status()
        for p in ("usb", "wifi", "cloud"):
            if st[p]["live"]:
                return p
        if st["usb"]["open"]:
            return "usb"  # port open but board quiet (legacy firmware sends no telemetry)
        return None

    # ------------------------------------------------------------- commands
    def command(self, ctype: str, args: dict | None = None) -> dict:
        with self._lock:
            self._seq += 1
            cmd = Command(self._seq, ctype, args or {})
            self.commands[cmd.id] = cmd
            if len(self.commands) > 200:
                for old in sorted(self.commands)[:-200]:
                    self.commands.pop(old, None)
        if ctype == "stop":
            self._broadcast(cmd)
        else:
            path = self.active_path()
            if path is None:
                cmd.status = "failed"
                self.log("error", f"No path to the machine for {ctype}: connect USB, Wi-Fi or let the board reach the cloud")
                return cmd.public()
            self._send(cmd, path)
        self.log("cmd", f"Sent {ctype} #{cmd.id} via {', '.join(cmd.sent_via) or 'nothing'}", cmd=cmd.id)
        return cmd.public()

    def _broadcast(self, cmd: Command) -> None:
        st = self.path_status()
        for p in ("usb", "wifi", "cloud"):
            if p == "usb" and st["usb"]["open"]:
                self._send(cmd, "usb")
            elif p == "wifi" and st["wifi"]["configured"] and (st["wifi"]["live"] or time.time() >= self._wifi_retry_at):
                self._send(cmd, "wifi")
            elif p == "cloud":
                self._send(cmd, "cloud")       # queue it: the board picks it up on its next check-in
        if not cmd.sent_via:
            cmd.status = "failed"

    def _send(self, cmd: Command, path: str) -> None:
        ok = False
        if path == "usb" and self.usb:
            ok = self.usb.send(cmd)
        elif path == "wifi":
            ok = self._wifi_send(cmd)
        elif path == "cloud":
            with self._lock:
                if cmd.type == "stop":
                    self.cloud_queue = [c for c in self.cloud_queue if c.type != "start"]
                self.cloud_queue.append(cmd)
            ok = True
        if ok:
            cmd.sent_via.append(path)
            cmd.status = "sent" if cmd.status == "pending" else cmd.status

    def wait_confirm(self, cmd_id: int, timeout: float = 3.0) -> dict | None:
        end = time.time() + timeout
        while time.time() < end:
            cmd = self.commands.get(cmd_id)
            if cmd and cmd.acked_at:
                return cmd.public()
            time.sleep(0.05)
        cmd = self.commands.get(cmd_id)
        return cmd.public() if cmd else None

    # ---------------------------------------------------------------- cloud
    def cloud_sync(self, source: str, telemetry: dict, acks: list[int]) -> dict:
        """Called by the board or the USB bridge. Returns the next command, if any."""
        with self._lock:
            self.cloud_source = source
            self.seen["cloud"] = time.time()
            for a in acks or []:
                self._on_ack(int(a), "cloud")
            if telemetry:
                self._on_telemetry("cloud", telemetry)
            cmd = self.cloud_queue.pop(0) if self.cloud_queue else None
            self._bump()
        return {"cmd": cloud_payload(cmd) if cmd else None, "server_time": time.time(),
                "poll_ms": 400 if (cmd or (telemetry or {}).get("state") == "running") else 900}

    def cloud_take(self) -> dict | None:
        """Pop the next queued command (used while a long-poll request is waiting)."""
        with self._lock:
            if not self.cloud_queue:
                return None
            self.seen["cloud"] = time.time()
            self._bump()
            return cloud_payload(self.cloud_queue.pop(0))

    # ----------------------------------------------------------------- wifi
    def _wifi_send(self, cmd: Command) -> bool:
        if not self.nodemcu_ip:
            return False
        a = cmd.args
        if cmd.type == "start":
            path, body = "/cycle", {"id": cmd.id, "program": a.get("programme", ""), "rpm": a["rpm"], "temp": a.get("temp_c"),
                                    "seconds": a.get("seconds", 20), "damage_prevented": bool(a.get("damage_prevented")),
                                    "led_color": a.get("led", "green")}
        elif cmd.type == "stop":
            path, body = "/stop", {"id": cmd.id, "led_state": "yellow"}
        else:
            path, body = "/power", {"id": cmd.id, "state": "off" if cmd.type == "power_off" else "on"}
        req = urllib.request.Request(f"http://{self.nodemcu_ip}{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with NO_PROXY.open(req, timeout=WIFI_TIMEOUT_S) as resp:
                ok = resp.status < 400
                reply = json.loads(resp.read() or b"{}")
            self.seen["wifi"] = time.time()
            self.wifi_error = ""
            if ok:
                self._on_ack(cmd.id, "wifi")   # HTTP 200 from the board is its confirmation
                if reply.get("state"):
                    self._on_telemetry("wifi", reply)
            return ok
        except Exception as exc:
            self.wifi_error = f"{self.nodemcu_ip} unreachable ({type(exc).__name__})"
            self._wifi_retry_at = time.time() + WIFI_BACKOFF_S
            return False

    def _wifi_poll(self) -> None:
        while not self._stop.is_set():
            if self.nodemcu_ip and time.time() >= self._wifi_retry_at:
                try:
                    with NO_PROXY.open(f"http://{self.nodemcu_ip}/status", timeout=WIFI_TIMEOUT_S) as resp:
                        tel = json.loads(resp.read() or b"{}")
                    self.wifi_error = ""
                    self._on_telemetry("wifi", tel)
                except Exception as exc:
                    self.wifi_error = f"{self.nodemcu_ip} unreachable ({type(exc).__name__})"
                    self._wifi_retry_at = time.time() + WIFI_BACKOFF_S
            self._stop.wait(1.0)

    # ---------------------------------------------------------------- state
    def snapshot(self) -> dict:
        with self._lock:
            now = time.time()
            path = self.active_path()
            recent = sorted(self.commands.values(), key=lambda c: -c.id)[:8]
            confirm = [c.public()["confirm_ms"] for c in sorted(self.commands.values(), key=lambda c: c.id) if c.acked_at]
            return {
                "online": path is not None and (now - self.telemetry_at < ONLINE_WINDOW_S + 2 or path == "usb"),
                "path": path,
                "paths": self.path_status(),
                "telemetry": self.telemetry,
                "telemetry_age_s": round(now - self.telemetry_at, 1) if self.telemetry_at else None,
                "commands": [c.public() for c in recent],
                "confirm_ms": {"count": len(confirm),
                               "last": confirm[-1] if confirm else None,
                               "median": sorted(confirm)[len(confirm) // 2] if confirm else None},
                "events": list(self.events)[:40],
                "version": self.version,
            }

    def close(self) -> None:
        self._stop.set()
        if self.usb:
            self.usb.close()
