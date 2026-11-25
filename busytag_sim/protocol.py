"""AT protocol of a BusyTag (firmware 3.x), as BusyTag.Lib speaks it.

Reply formats follow BusyTag.Lib's parsers (BusyTagDevice.cs). One rule matters for
timing: the library stops reading after the first chunk unless it already contains
"OK", "ERROR:" or ">", so each reply is written in one piece.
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
from typing import Callable

from .device import Device, PatternLine, parse_hex

log = logging.getLogger("busytag_sim.protocol")

OK = "OK\r\n"


def err(code: str) -> str:
    return f"ERROR:{code}\r\n"


class Protocol:
    def __init__(self, device: Device, port: str, flash_speed: float = 100 * 1024):
        self.dev = device
        self.port = port
        self.flash_speed = flash_speed  # bytes per second
        self.fd: int | None = None
        self.wlock = threading.Lock()
        self.buf = bytearray()
        # Upload: (file name, expected size, received bytes) while receiving AT+UF data.
        self.upload: tuple[str, int, bytearray] | None = None
        # Custom pattern: (expected lines, collected lines) while receiving AT+CP lines.
        self.pattern_rx: tuple[int, list[PatternLine]] | None = None
        device.on_event = self.event
        self.handlers: dict[str, Callable[[str | None], str | None]] = {
            "GDN": lambda a: f"+DN:{self.dev.name}\r\n" + OK,
            "GMN": lambda a: "+MN:SIA BUSY TAG\r\n" + OK,
            "GID": lambda a: "+ID:51D0A1B2C3D4\r\n" + OK,
            "GFV": lambda a: f"+FV:{self.dev.firmware}\r\n" + OK,
            "GHV": lambda a: "+HV:3.0\r\n" + OK,
            "GESPCT": lambda a: "+ESPCT:Nov 25 2026 12:00:00\r\n" + OK,
            "GTEMP": lambda a: "+TEMP:34.5\r\n" + OK,
            "GTSS": lambda a: f"+TSS:{8 * 1024 * 1024}\r\n" + OK,
            "GFSS": lambda a: f"+FSS:{self.dev.free_space()}\r\n" + OK,
            "GFL": self.cmd_gfl,
            "GF": self.cmd_gf,
            "DF": self.cmd_df,
            "UF": self.cmd_uf,
            "FD": self.cmd_fd,
            "SP": self.cmd_sp,
            "SC": self.cmd_sc,
            "DB": self.int_setting("DB", "brightness", 0, 100),
            "CP": self.cmd_cp,
            "PP": self.cmd_pp,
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
            assert fd is not None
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
                stop.wait(0.5)
                continue
            if not chunk:
                stop.wait(0.05)
                continue
            self.feed(chunk)

    # -- parsing ---------------------------------------------------------------

    def feed(self, chunk: bytes) -> None:
        self.buf += chunk
        while self.buf:
            if self.upload is not None:
                name, size, data = self.upload
                take = min(size - len(data), len(self.buf))
                data += self.buf[:take]
                del self.buf[:take]
                if len(data) < size:
                    return
                self.upload = None
                self.finish_upload(name, bytes(data))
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
            return self.pattern_line(line[4:])
        if line == "AT":
            return OK
        if not line.startswith("AT+"):
            return err("1")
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
            return err("1")
        try:
            return handler(arg)
        except (ValueError, IndexError) as e:
            log.info("bad arguments %r: %s", line, e)
            return err("1")

    # -- commands ----------------------------------------------------------------

    def int_setting(self, prefix: str, attr: str, lo: int, hi: int, conv=int):
        def handler(arg: str | None) -> str:
            if arg is None:
                with self.dev.lock:
                    return f"+{prefix}:{int(getattr(self.dev.settings, attr))}\r\n" + OK
            value = int(arg)
            if not lo <= value <= hi:
                return err("1")
            with self.dev.lock:
                setattr(self.dev.settings, attr, conv(value))
            self.dev.save()
            return OK
        return handler

    def cmd_gfl(self, arg):
        return "".join(f"+FL:{n},{s}\r\n" for n, s in self.dev.list_files()) + OK

    def cmd_gf(self, name):
        path = self.dev.file_path(name or "")
        if path is None or not path.is_file():
            return err("3")
        data = path.read_bytes()
        self.send(f"+GF:{name},{len(data)}\r\n\r\n".encode() + data, timeout=30)
        return None

    def cmd_df(self, name):
        code = self.dev.delete_file(name or "")
        return f"+DF:{name}\r\n" + OK if not code else err(code)

    def cmd_fd(self, arg):
        self.dev.format()
        return OK

    def cmd_uf(self, arg):
        name, size = arg.rsplit(",", 1)
        size = int(size)
        if self.dev.file_path(name) is None or size <= 0:
            return err("1")
        if size > self.dev.free_space():
            return err("2")
        if self.dev.is_displayed(name):
            # The firmware's image decoder holds the displayed file open, so opening it
            # for writing fails; BusyTag.Lib switches to another image first.
            return err("3")
        self.upload = (name, size, bytearray())
        return ">"

    def finish_upload(self, name: str, data: bytes) -> None:
        # Firmware 2.x+ acknowledges the data, then writes it to flash between WIS,1
        # and WIS,0. The device handles no commands during the write: anything sent
        # meanwhile is answered late (BusyTag.Lib notes AT+SP= times out while WIS=1).
        self.send("+evn:WIS,1\r\n" + OK)
        duration = len(data) / self.flash_speed
        log.info("received %s (%d bytes), flash write %.2f s", name, len(data), duration)
        time.sleep(duration)
        self.dev.write_file(name, data)
        self.event("+evn:WIS,0")

    def cmd_sp(self, name):
        if name is None:
            with self.dev.lock:
                return f"+SP:{self.dev.settings.image}\r\n" + OK
        if not self.dev.show(name):
            return err("3")
        return f"+evn:SP,{name}\r\n" + OK

    def cmd_sc(self, arg):
        if arg is None:
            with self.dev.lock:
                s = self.dev.settings
                return f"+SC:{s.solid_bits},{s.solid_color}\r\n" + OK
        bits, color = arg.split(",")
        self.dev.set_solid(int(bits), color)
        return OK

    def cmd_cp(self, arg):
        if arg is None:
            with self.dev.lock:
                lines = list(self.dev.settings.pattern)
            return "".join(f"+CP:{p.led_bits},{p.color},{p.speed},{p.delay}\r\n"
                           for p in lines) + OK
        count = int(arg)
        if not 0 < count <= 256:
            return err("1")
        self.pattern_rx = (count, [])
        return ">"

    def pattern_line(self, arg: str) -> str | None:
        assert self.pattern_rx is not None
        count, lines = self.pattern_rx
        bits, color, speed, delay = arg.split(",")
        parse_hex(color)
        lines.append(PatternLine(int(bits), color.upper(), int(speed), int(delay)))
        if len(lines) < count:
            return None
        self.pattern_rx = None
        with self.dev.lock:
            self.dev.settings.pattern = lines
        self.dev.save()
        return OK

    def cmd_pp(self, arg):
        if arg is None:
            with self.dev.lock:
                e = self.dev.engine
                return f"+PP:{int(e.playing)},{e.repeat}\r\n"  # no OK, as on the device
        allow, repeat = arg.split(",")
        self.send(OK)
        self.dev.play(allow.strip() == "1", int(repeat))
        return None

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
