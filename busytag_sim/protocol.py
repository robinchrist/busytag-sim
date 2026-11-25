"""AT protocol of a BusyTag, firmware v3.0 (see docs/protocol.md).

Reply formats follow BusyTag.Lib's parsers and a static analysis of the firmware.
One rule matters for timing: the library stops reading after the first chunk unless
it already contains "OK", "ERROR:" or ">", so each reply is written in one piece.
"""
from __future__ import annotations

import errno
import fcntl
import logging
import os
import select
import termios
import threading
import time
import tty
from dataclasses import dataclass, field
from typing import Callable

from .device import Device, PatternLine, parse_hex
from .presets import PRESETS

log = logging.getLogger("busytag_sim.protocol")

OK = "OK\r\n"
RX_TIMEOUT = 10.0           # upload / pattern receive inactivity -> ERROR:13
MAX_PATTERN_LINES = 39
MAX_UPLOAD = 0xFFFFF        # 1 MiB; firmware .bin files may be 2 MiB
MAX_UPLOAD_BIN = 0x1FFFFF

# Error codes (firmware v3.0)
E_REFUSED, E_ARGS, E_OPEN, E_LIMIT, E_STORAGE, E_SPACE, E_TIMEOUT = 0, 2, 3, 4, 5, 7, 13
E_UNKNOWN = 1               # unknown command: code not confirmed


def err(code: int) -> str:
    return f"ERROR:{code}\r\n"


class BadArgs(ValueError):
    pass


@dataclass
class Upload:
    name: str
    size: int
    data: bytearray = field(default_factory=bytearray)
    refused: bool = False
    start: float = field(default_factory=time.monotonic)
    last_rx: float = field(default_factory=time.monotonic)


@dataclass
class PatternRx:
    count: int
    lines: list[PatternLine] = field(default_factory=list)
    last_rx: float = field(default_factory=time.monotonic)


class Protocol:
    def __init__(self, device: Device, port: str, flash_speed: float = 100 * 1024,
                 wis_events: bool = False):
        self.dev = device
        self.port = port
        self.flash_speed = flash_speed  # bytes per second
        self.wis_events = wis_events
        self.fd: int | None = None
        self.wlock = threading.Lock()
        self.buf = bytearray()
        self.upload: Upload | None = None
        self.pattern_rx: PatternRx | None = None
        device.on_event = self.event
        d = self.dev
        self.handlers: dict[str, Callable[[str | None], str | None]] = {
            "GDN": lambda a: f"+DN:{d.name}\r\n" + OK,
            "GMN": lambda a: "+MN:SIA BUSY TAG\r\n" + OK,
            "GID": lambda a: "+ID:51D0A1B2C3D4\r\n" + OK,
            "GFV": lambda a: f"+FV:{d.firmware}\r\n" + OK,
            "GHV": lambda a: "+HV:2.0\r\n" + OK,
            "GESPCT": lambda a: "+ESPCT:Jul  7 2026 12:00:00\r\n" + OK,
            "GTEMP": lambda a: "+TEMP:34.5\r\n" + OK,
            "GTSS": lambda a: f"+TSS:{d.free_space() + sum(s for _, s in d.list_files())}\r\n" + OK,
            "GFSS": lambda a: f"+FSS:{d.free_space()}\r\n" + OK,
            "GFL": self.cmd_gfl,
            "GF": self.cmd_gf,
            "DF": self.cmd_df,
            "UF": self.cmd_uf,
            "FD": self.cmd_fd,
            "SP": self.cmd_sp,
            "DC": self.cmd_dc,
            "QR": self.cmd_qr,
            "SC": self.cmd_sc,
            "DB": self.int_setting("DB", "brightness", 0, 100),
            "DD": self.int_setting("DD", "auto_dim", 0, 1, bool, echo=True),
            "DDC": self.cmd_ddc,
            "PS": self.int_setting("PS", "power_save", 0, 1, bool, echo=True),
            "CP": self.cmd_cp,
            "CPD": self.cmd_cpd,
            "PP": self.cmd_pp,
            "DP": self.cmd_dp,
            "GDPL": lambda a: "".join(f"+DPL:{i},{n}\r\n" for i, (n, _) in enumerate(PRESETS)) + OK,
            "DPR": self.cmd_dpr,
            "TB": self.int_setting("TB", "toolbar", 0, 1, bool),
            "SM": self.int_setting("SM", "status_messages", 0, 1, bool),
            "TBR": self.int_setting("TBR", "toolbar_rssi", 0, 1, bool),
            "BO": self.int_setting("BO", "bar_opacity", 0, 100),
            "WM": self.int_setting("WM", "wifi_mode", 0, 3),
            "TBI": self.cmd_tbi,
            "TZ": self.cmd_tz,
            "STA": lambda a: "+STA:DISABLED\r\n" + OK if a is None else OK,
            "GIP": lambda a: "+IP:0.0.0.0\r\n" + OK,
            "WSCAN": lambda a: "+WSCAN:0\r\n" + OK if a is None else OK,
        }
        for name in ("UMSA", "SAD", "AASS", "AFSS", "RST", "FR", "DSTA"):
            self.handlers[name] = lambda a: OK

    # -- I/O -------------------------------------------------------------------

    def lock(self) -> None:
        """Claim the port for this process for its whole lifetime (across reopens).

        Two simulators on one port each read part of the host's commands, which
        corrupts every exchange; fail at startup instead.
        """
        self._lock_fd = os.open(self.port, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._lock_fd)
            raise RuntimeError(f"{self.port} is in use by another simulator") from None

    def open(self) -> None:
        fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(fd)  # no echo, no line discipline: bytes in, bytes out
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        self.fd = fd

    def send(self, data: str | bytes, timeout: float = 2.0) -> None:
        if isinstance(data, str):
            data = data.encode()
        with self.wlock:
            fd = self.fd
            if fd is None:
                return
            view = memoryview(data)
            deadline = time.monotonic() + timeout
            while view:
                try:
                    n = os.write(fd, view)
                    view = view[n:]
                except BlockingIOError:
                    # Nobody reading on the host side: drop rather than block forever.
                    left = deadline - time.monotonic()
                    if left <= 0 or not select.select([], [fd], [], left)[1]:
                        log.warning("host not reading, dropped %d bytes", len(view))
                        return
                except OSError as e:
                    if e.errno in (errno.EIO, errno.ENODEV):
                        return
                    raise
        if len(data) < 200:
            log.debug("TX %r", data)

    def event(self, line: str) -> None:
        self.send(line + "\r\n")

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if self.fd is None:
                try:
                    self.open()
                    log.info("opened %s", self.port)
                except OSError as e:
                    log.warning("cannot open %s: %s (retrying)", self.port, e)
                    stop.wait(1.0)
                    continue
            fd = self.fd
            assert fd is not None
            self.check_timeouts()
            if not select.select([fd], [], [], 0.2)[0]:
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            except OSError as e:
                # EIO: gadget unbound ("unplugged"); reopen once it is back.
                log.info("%s: %s, reopening", self.port, e)
                with self.wlock:
                    os.close(fd)
                    self.fd = None
                self.upload = self.pattern_rx = None
                self.dev.receiving = None
                stop.wait(0.5)
                continue
            if not chunk:
                stop.wait(0.05)
                continue
            self.dev.input_activity()
            self.feed(chunk)

    def check_timeouts(self) -> None:
        now = time.monotonic()
        if self.upload and now - self.upload.last_rx > RX_TIMEOUT:
            log.info("upload of %s timed out", self.upload.name)
            self.upload = None
            self.dev.receiving = None
            self.send(err(E_TIMEOUT))
        if self.pattern_rx and now - self.pattern_rx.last_rx > RX_TIMEOUT:
            log.info("pattern receive timed out")
            self.pattern_rx = None
            self.send(err(E_TIMEOUT))

    # -- parsing ---------------------------------------------------------------

    def feed(self, chunk: bytes) -> None:
        self.buf += chunk
        while self.buf:
            if self.upload is not None:
                self.upload_data()
                continue
            nl = self.buf.find(b"\n")
            if nl < 0:
                return
            line = self.buf[:nl].decode("utf-8", "replace").strip()
            del self.buf[:nl + 1]
            if line:
                log.debug("RX %s", line)
                reply = self.handle_line(line)
                if reply:
                    self.send(reply)

    def handle_line(self, line: str) -> str | None:
        if self.pattern_rx is not None and line.startswith("+CP:"):
            return self.pattern_line(line)
        if line == "AT":
            return OK
        if not line.startswith("AT+"):
            return err(E_UNKNOWN)
        body = line[3:]
        if "=" in body:
            cmd, arg = body.split("=", 1)
        elif body.endswith("?"):
            cmd, arg = body[:-1], None
        else:
            cmd, arg = body, ""
        handler = self.handlers.get(cmd)
        if handler is None:
            log.info("unknown command %s", line)
            return err(E_UNKNOWN)
        try:
            return handler(arg)
        except (ValueError, IndexError, AttributeError) as e:
            log.info("bad arguments %r: %s", line, e)
            return err(E_ARGS)

    # -- generic -----------------------------------------------------------------

    def int_setting(self, prefix: str, attr: str, lo: int, hi: int, conv=int, echo=False):
        """Integer setting with "<cmd>?" query; echo: the set reply also carries "+<cmd>:"."""
        def handler(arg: str | None) -> str:
            if arg is None:
                with self.dev.lock:
                    return f"+{prefix}:{int(getattr(self.dev.settings, attr))}\r\n" + OK
            value = int(arg)
            if not lo <= value <= hi:
                raise BadArgs(f"{value} out of {lo}..{hi}")
            with self.dev.lock:
                setattr(self.dev.settings, attr, conv(value))
            self.dev.save()
            return (f"+{prefix}:{value}\r\n" if echo else "") + OK
        return handler

    # -- files -----------------------------------------------------------------

    def cmd_gfl(self, arg):
        def ext(name: str) -> str:
            return name.rsplit(".", 1)[1].lower()[:4] if "." in name else "bin"
        return "".join(f"+FL:{n},{ext(n)},{s}\r\n" for n, s in self.dev.list_files()) + OK

    def cmd_gf(self, name):
        path = self.dev.file_path(name or "")
        if path is None or not path.is_file():
            return err(E_OPEN)
        data = path.read_bytes()
        self.send(f"+GF:{name},{len(data)}\r\n\r\n".encode() + data, timeout=30)
        return None

    def cmd_df(self, name):
        code = self.dev.delete_file(name or "")
        return f"+DF:{name}\r\n" + OK if not code else err(int(code))

    def cmd_fd(self, arg):
        self.dev.format()
        return OK

    def cmd_uf(self, arg):
        name, size_s = arg.rsplit(",", 1)
        size = int(size_s)
        path = self.dev.file_path(name)
        if path is None or size <= 0:
            raise BadArgs("name or size")
        if size > (MAX_UPLOAD_BIN if name.lower().endswith(".bin") else MAX_UPLOAD):
            return err(E_LIMIT)
        existing = path.stat().st_size if path.is_file() else 0
        if size > self.dev.free_space() + existing:
            return err(E_SPACE)
        self.upload = Upload(name, size)
        return ">"

    def upload_data(self) -> None:
        up = self.upload
        assert up is not None
        take = min(up.size - len(up.data), len(self.buf))
        first = not up.data
        up.data += self.buf[:take]
        del self.buf[:take]
        up.last_rx = time.monotonic()
        if first and self.dev.is_displayed(up.name):
            # fopen(..., "w") on the first chunk fails while the image decoder holds
            # the displayed file open. The remaining bytes are discarded (assumption).
            up.refused = True
            self.send(err(E_OPEN))
        if not up.refused:
            self.dev.receiving = (up.name, len(up.data) * 100 // up.size)
            # The firmware writes to flash as data arrives; reading no faster than the
            # flash write speed back-pressures the host through USB flow control.
            ahead = up.start + len(up.data) / self.flash_speed - time.monotonic()
            if ahead > 0:
                time.sleep(ahead)
        if len(up.data) < up.size:
            return
        self.upload = None
        self.dev.receiving = None
        if up.refused:
            return
        self.dev.write_file(up.name, bytes(up.data))
        log.info("received %s (%d bytes) in %.2f s", up.name, up.size,
                 time.monotonic() - up.start)
        if self.wis_events:
            # Behaviour BusyTag.Lib expects from some firmware builds (not v3.0).
            self.send("+evn:WIS,1\r\n" + OK)
            self.event("+evn:WIS,0")
        else:
            self.send("\r\n" + OK)

    # -- display -----------------------------------------------------------------

    def cmd_sp(self, name):
        if name is None:
            with self.dev.lock:
                return f"+SP:{self.dev.settings.image}\r\n" + OK
        if not self.dev.show(name):
            return err(E_OPEN)
        return f"+evn:SP,{name}\r\n" + OK

    def cmd_dc(self, arg):
        if arg is None:
            with self.dev.lock:
                return "+DC:%02X%02X%02X\r\n" % self.dev.fill_color + OK
        self.dev.fill(parse_hex(arg))
        return OK

    def cmd_qr(self, arg):
        if arg is None:
            with self.dev.lock:
                return f"+QR:{int(self.dev.display_mode == 'qr')}\r\n" + OK
        if arg not in ("0", "1"):
            raise BadArgs(arg)
        self.dev.show_qr(arg == "1")
        return f"+QR:{arg}\r\n" + OK

    def cmd_ddc(self, arg):
        if arg is None:
            with self.dev.lock:
                s = self.dev.settings
                return f"+DDC:{s.dim_after},{s.dim_level}\r\n" + OK
        sec, lvl = (int(x) for x in arg.split(","))
        if not (1 <= sec <= 120 and 0 <= lvl <= 20):
            raise BadArgs(arg)
        with self.dev.lock:
            self.dev.settings.dim_after, self.dev.settings.dim_level = sec, lvl
        self.dev.save()
        return f"+DDC:{sec},{lvl}\r\n" + OK

    # -- LEDs ------------------------------------------------------------------

    def cmd_sc(self, arg):
        if arg is None:
            with self.dev.lock:
                s = self.dev.settings
                return f"+SC:{s.solid_bits},{s.solid_color}\r\n" + OK
        bits, color = arg.split(",")
        self.dev.set_solid(int(bits), color)
        return OK

    @staticmethod
    def parse_pattern_line(line: str) -> PatternLine:
        if not line.startswith("+CP:"):
            raise BadArgs(line)
        bits, color, speed, delay = line[4:].split(",")
        parse_hex(color)
        return PatternLine(int(bits), color.strip().upper(), int(speed), int(delay))

    def cmd_cp(self, arg):
        if arg is None:
            with self.dev.lock:
                lines = list(self.dev.settings.pattern)
            return "".join(f"+CP:{p.led_bits},{p.color},{p.speed},{p.delay}\r\n"
                           for p in lines) + OK
        count = int(arg)
        if count >= MAX_PATTERN_LINES + 1:
            return err(E_LIMIT)
        if count <= 0:
            raise BadArgs(arg)
        self.pattern_rx = PatternRx(count)
        return ">"

    def pattern_line(self, line: str) -> str | None:
        rx = self.pattern_rx
        assert rx is not None
        rx.last_rx = time.monotonic()
        try:
            rx.lines.append(self.parse_pattern_line(line))
        except ValueError:
            self.pattern_rx = None
            return err(E_ARGS)
        if len(rx.lines) < rx.count:
            return None
        self.pattern_rx = None
        self.dev.set_pattern(rx.lines)
        return OK

    def cmd_cpd(self, arg):
        """Whole pattern in one command; lines separated by CR or a literal "\\r"."""
        text = (arg or "").replace("\\r\\n", "\r").replace("\\r", "\r")
        lines = [self.parse_pattern_line(x.strip()) for x in text.split("\r") if x.strip()]
        if not lines:
            raise BadArgs("no lines")
        self.dev.set_pattern(lines)
        return OK

    def cmd_dp(self, arg):
        idx = int(arg)
        if not 0 <= idx < len(PRESETS):
            raise BadArgs(arg)
        name, lines = PRESETS[idx]
        log.info("default pattern %d: %s", idx, name)
        self.dev.set_pattern(lines)
        return OK

    def cmd_dpr(self, arg):
        if arg is None:
            return f"+DPR:{int(self.dev.download_progress)}\r\n" + OK
        self.dev.download_progress = int(arg) != 0
        return f"+DPR:{int(self.dev.download_progress)}\r\n" + OK

    def cmd_pp(self, arg):
        if arg is None:
            with self.dev.lock:
                e = self.dev.engine
                return f"+PP:{int(e.playing)},{e.repeat}\r\n"  # no OK, as BusyTag.Lib notes
        allow, repeat = (int(x) for x in arg.split(","))
        if allow not in (0, 1) or not 0 <= repeat <= 255:
            raise BadArgs(arg)
        with self.dev.lock:
            if allow and not self.dev.settings.pattern:
                return err(E_LIMIT)
        self.send(OK)
        self.dev.play(allow == 1, repeat)
        return None

    # -- toolbar / misc ------------------------------------------------------------

    def cmd_tbi(self, arg):
        if arg is None:
            with self.dev.lock:
                items = sorted(self.dev.settings.toolbar_items.items())
            return "".join(f"+TBI:{i},{int(e)},{side}\r\n" for i, (e, side) in items) + OK
        i, enabled, side = (int(x) for x in arg.split(","))
        with self.dev.lock:
            self.dev.settings.toolbar_items[i] = (enabled != 0, 0 if side == 0 else 1)
        self.dev.save()
        return OK

    def cmd_tz(self, arg):
        if arg is None:
            with self.dev.lock:
                return f"+TZ:{self.dev.settings.timezone}\r\n" + OK
        with self.dev.lock:
            self.dev.settings.timezone = arg
        self.dev.save()
        return OK
