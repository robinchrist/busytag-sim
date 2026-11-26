"""AT protocol of a BusyTag, firmware v3.0 (see docs/protocol.md).

Ported from the firmware's command dispatcher (at_execute_command) and its 90-entry
command table: the command name is upper-cased up to the first '?' or '=', matched
against the table in order, and the handler's reply gets CR LF appended. Handlers
write their own intermediate lines (multi-line lists, +evn events) immediately, so
the order on the wire matches the firmware.

Reply shapes worth knowing:
- single-line queries reply with the "+TAG:..." line only, no OK
- setters reply "OK"; the '>' prompt of AT+UF= / AT+CP= is ">\\r\\n"
- data phases end with "\\r\\nOK\\r\\n" or "\\r\\nERROR:<n>\\r\\n"
"""
from __future__ import annotations

import errno
import fcntl
import logging
import os
import re
import secrets
import select
import string
import termios
import threading
import time
import tty
from dataclasses import dataclass, field
from typing import BinaryIO, Callable

from .device import BASE_PATH, Device, to_hex
from .led import PATTERN, SOLID, Step
from .presets import PRESETS

log = logging.getLogger("busytag_sim.protocol")

RX_TIMEOUT = 10.0           # upload / pattern receive inactivity -> ERROR:13
MAX_PATTERN_LINES = 39      # AT+CP=<n> needs n < 40
MAX_UPLOAD = 0xFFFFF        # 1 MiB; firmware .bin files may be 2 MiB
MAX_UPLOAD_BIN = 0x1FFFFF
RX_BUFFER = 0x10000        # file_rx_buffer
BUILD_DATE = "Jul  7 2026 13:46:34"
IDF_VERSION = "v5.5.1"

# at_error_t
(E_FAILED, E_UNKNOWN, E_ARGS, E_FILE, E_PATTERN, E_STORAGE, E_LIST, E_SPACE, E_NOMEM,
 E_SCAN, E_NOT_AVAILABLE, E_TEMP, E_DELETE, E_TIMEOUT) = range(14)


class AtError(Exception):
    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


_FMT_TOKEN = re.compile(r"%(\d*)([dX])|(\s+)|(.)", re.S)


def sscanf(text: str, fmt: str) -> list[int]:
    """The values sscanf(text, fmt) converts before the first mismatch.

    Supports %d, %X with an optional width, literal characters and whitespace (which
    matches any amount of whitespace). Like newlib, each conversion skips leading
    whitespace and reads digits sequentially, without backtracking.
    """
    out: list[int] = []
    pos = 0
    for m in _FMT_TOKEN.finditer(fmt):
        width, conv, space, literal = m.groups()
        if space:
            while pos < len(text) and text[pos].isspace():
                pos += 1
            continue
        if literal is not None:
            if pos < len(text) and text[pos] == literal:
                pos += 1
                continue
            break
        while pos < len(text) and text[pos].isspace():
            pos += 1
        limit = int(width) if width else len(text)
        start = pos
        digits = "0123456789" if conv == "d" else "0123456789abcdefABCDEF"
        if conv == "d" and pos < len(text) and text[pos] in "+-" and limit > 1:
            pos += 1
        while pos < len(text) and pos - start < limit and text[pos] in digits:
            pos += 1
        token = text[start:pos]
        if not token.lstrip("+-"):
            break
        out.append(int(token, 10 if conv == "d" else 16))
    return out


def scan_ints(text: str | None, count: int, sep: str = ",") -> list[int]:
    """sscanf("%d,%d,...") that must convert all `count` values; trailing text is ignored."""
    values = sscanf(text or "", sep.join(["%d"] * count))
    if text is None or len(values) != count:
        raise AtError(E_ARGS)
    return values


def parse_cp(line: str) -> Step | None:
    """sscanf(line, "+CP:%d,%02X%02X%02X,%d,%d") == 6"""
    v = sscanf(line, "+CP:%d,%02X%02X%02X,%d,%d")
    if len(v) != 6:
        return None
    mask, r, g, b, ticks, delay = v
    return Step(mask & 0xFF, (r, g, b), ticks & 0xFFFFFFFF, delay & 0xFFFFFFFF)


def atoi(text: str) -> int:
    v = sscanf(text, "%d")
    return v[0] if v else 0


def random_token(n: int) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def shorten(name: str, size: int = 0x24) -> str:
    """shorten_file_name"""
    name = name.rsplit("/", 1)[-1]
    return name if len(name) < size else name[:size - 4] + "..."


def signed32(v: int) -> int:
    return v - (1 << 32) if v & 0x80000000 else v


@dataclass
class Upload:
    name: str
    size: int
    received: int = 0
    file: BinaryIO | None = None
    pending: bytearray = field(default_factory=bytearray)   # unwritten part of the buffer
    start: float = field(default_factory=time.monotonic)
    last_rx: float = field(default_factory=time.monotonic)
    last_report: float = 0.0

    def close(self) -> None:
        """at_file_receive_reset: close the file; the unwritten buffer is lost."""
        if self.file is not None:
            try:
                self.file.close()
            except OSError:
                pass
            self.file = None
        self.pending.clear()


@dataclass
class Junk:
    """Bytes of a refused upload: the firmware parses each chunk as a command."""
    remaining: int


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
        self.junk: Junk | None = None
        self.pattern_rx: list[Step] | None = None
        self.pattern_rx_count = 0
        self.pattern_rx_last = 0.0
        device.on_event = self.event
        self.table = self._command_table()

    # -- command table -------------------------------------------------------------

    def _command_table(self) -> list[tuple[str, bool, Callable[[str | None], str]]]:
        d = self.dev
        h = self
        q = lambda fmt: (lambda a: fmt())  # noqa: E731  query without arguments
        return [
            ("AT+GDN", False, q(lambda: f"+DN:{d.name}")),
            ("AT+GMN", False, q(lambda: "+MN:SIA BUSY TAG")),
            ("AT+GID", False, q(lambda: f"+ID:{d.mac}")),
            ("AT+GFV", False, q(lambda: f"+FV:{d.firmware}")),
            ("AT+GHV", False, q(lambda: "+HV:2.0")),
            ("AT+GESPV", False, q(lambda: f"+ESPV:{IDF_VERSION}")),
            ("AT+GESPCT", False, q(lambda: f"+ESPCT:{BUILD_DATE}")),
            ("AT+GPL", False, h.cmd_gpl),
            ("AT+GFL", False, h.cmd_gfl),
            ("AT+GFSS", False, q(lambda: f"+FSS:{d.free_space()}")),
            ("AT+GTSS", False, q(lambda: f"+TSS:{TOTAL_SIZE(d)}")),
            ("AT+GLEC", False, q(lambda: f"+LEC:{d.last_error}")),
            ("AT+GLRR0", False, q(lambda: "+LRR0:1")),
            ("AT+GLRR1", False, q(lambda: "+LRR1:14")),
            ("AT+GCHI", False, q(lambda: "+CHI:ESP32-S3,2,2,WiFi,BLE,EmbFlash,ExtPSRAM")),
            ("AT+GUSBS", False, q(lambda: "+USBS:HOST,1,1")),
            ("AT+GBLV", False, q(lambda: f"+BLV:{IDF_VERSION}")),
            ("AT+GBLCD", False, q(lambda: f"+BLCD:{BUILD_DATE}")),
            ("AT+GBLIDF", False, q(lambda: f"+BLIDF:{IDF_VERSION}")),
            ("AT+SC?", False, q(lambda: "+SC:%d,%s" % (d.config.solid_mask, d.config.solid_color))),
            ("AT+CP?", False, h.cmd_gcp),
            ("AT+GDPL", False, h.cmd_gdpl),
            ("AT+DB?", False, q(lambda: f"+DB:{d.config.brightness}")),
            ("AT+WS?", False, q(lambda: f"+WS:0,{d.config.ws_url}")),
            ("AT+WSREG?", False, q(lambda: f"+WSREG:{d.config.registration_url}")),
            ("AT+SDLU?", False, q(lambda: f"+SDLU:{d.config.setup_url}")),
            ("AT+WS=", True, h.url_setter("ws_url", ("wss://", "ws://"))),
            ("AT+WSREG=", True, h.url_setter("registration_url", ("https://", "http://"))),
            ("AT+SDLU=", True, h.url_setter("setup_url", ("https://", "http://"))),
            ("AT+DPR=", True, h.cmd_sdpr),
            ("AT+WM?", False, q(lambda: f"+WM:{d.wifi_mode}")),
            ("AT+AP?", False, q(lambda: f"+AP:{d.config.ap_ssid},0" if d.wifi_mode in (2, 3)
                                else "+AP:DISABLED")),
            ("AT+STA?", False, q(lambda: f"+STA:0,{d.config.sta_ssid},0.0.0.0,0")),
            ("AT+GIP", False, q(lambda: "+IP:0.0.0.0")),
            ("AT+APST?", False, h.cmd_gapst),
            ("AT+WSCAN?", False, q(lambda: "+WSCAN:0\r\nOK")),
            ("AT+WM=", True, h.cmd_swm),
            ("AT+AP=", True, h.cmd_sap),
            ("AT+STA=", True, h.cmd_ssta),
            ("AT+DSTA", False, q(lambda: "OK")),
            ("AT+WSCAN=", True, lambda a: "OK"),
            ("AT+APKICK=", True, h.cmd_sapkick),
            ("AT+SP?", False, q(lambda: f"+SP:{d.config.image}")),
            ("AT+SC=", True, h.cmd_ssc),
            ("AT+CP=", True, h.cmd_scp),
            ("AT+CPD=", True, h.cmd_scpd),
            ("AT+PP?", False, q(lambda: f"+PP:{int(d.config.pattern_enabled)},{d.config.pattern_repeat}")),
            ("AT+PP=", True, h.cmd_spp),
            ("AT+DP=", True, h.cmd_sdp),
            ("AT+DB=", True, h.cmd_sdb),
            ("AT+SP=", True, h.cmd_ssp),
            ("AT+DC?", False, q(lambda: "+DC:" + to_hex(d.fill_color))),
            ("AT+DC=", True, h.cmd_sdc),
            ("AT+GF=", True, h.cmd_sgf),
            ("AT+UF=", True, h.cmd_suf),
            ("AT+DF=", True, h.cmd_sdf),
            ("AT+RST", False, h.cmd_rst),
            ("AT+FD", False, h.cmd_fd),
            ("AT+FR", False, h.cmd_fr),
            ("AT+AFSS", False, q(lambda: "OK")),
            ("AT+DL=", True, h.cmd_sdl),
            ("AT+UL=", True, h.cmd_sul),
            ("AT+DPR?", False, q(lambda: f"+DPR:{int(d.download_progress)}")),
            ("AT+LS?", False, h.cmd_gls),
            ("AT+LS=", True, h.cmd_sls),
            ("AT+QR?", False, q(lambda: f"+QR:{int(d.display.qr_displayed)}")),
            ("AT+QR=", True, h.cmd_sqr),
            ("AT+TB?", False, q(lambda: f"+TB:{int(d.config.toolbar)}")),
            ("AT+TB=", True, h.cmd_stb),
            ("AT+TBI?", False, h.cmd_gtbi),
            ("AT+TBI=", True, h.cmd_stbi),
            ("AT+BO?", False, q(lambda: f"+BO:{d.config.bar_opacity}")),
            ("AT+BO=", True, h.cmd_sbo),
            ("AT+TBR?", False, q(lambda: f"+TBR:{int(d.config.toolbar_rssi)}")),
            ("AT+TBR=", True, h.cmd_stbr),
            ("AT+LT?", False, h.cmd_glt),
            ("AT+LT", False, h.cmd_lt),
            ("AT+GCAK", False, h.not_available),
            ("AT+GTEMP", False, q(lambda: "+TEMP:%.1f" % d.temperature)),
            ("AT+TZ=", True, h.cmd_stz),
            ("AT+TZ?", False, q(lambda: f"+TZ:{d.config.timezone}")),
            ("AT+SM?", False, q(lambda: f"+SM:{int(d.config.status_messages)}")),
            ("AT+SM=", True, h.cmd_ssm),
            ("AT+PS?", False, q(lambda: f"+PS:{int(d.config.power_save)}")),
            ("AT+PS=", True, h.bool_setter("power_save")),
            ("AT+DD?", False, q(lambda: f"+DD:{int(d.config.dim_enabled)}")),
            ("AT+DD=", True, h.cmd_sdd),
            ("AT+DDC?", False, q(lambda: f"+DDC:{d.config.dim_timeout},{d.config.dim_duty}")),
            ("AT+DDC=", True, h.cmd_sddc),
            ("AT", False, q(lambda: "OK")),
        ]

    # -- I/O -----------------------------------------------------------------------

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

    def event(self, text: str) -> None:
        """usb_cdc_send_event"""
        self.send(f"+evn:{text}\r\n")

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
                chunk = os.read(fd, 16384)
            except BlockingIOError:
                continue
            except OSError as e:
                # EIO: gadget unbound ("unplugged"); like usb_cdc_cancel_transfers.
                log.info("%s: %s, reopening", self.port, e)
                with self.wlock:
                    os.close(fd)
                    self.fd = None
                self.cancel_transfers()
                stop.wait(0.5)
                continue
            if not chunk:
                stop.wait(0.05)
                continue
            self.dev.backlight.activity()
            try:
                self.feed(chunk)
            except Exception:  # a simulator bug must not end the serial thread
                log.exception("error handling input")
                self.buf.clear()

    def cancel_transfers(self) -> None:
        if self.upload is not None:
            self.upload.close()
            self.upload = None
            self.dev.display.gif_resume()
            self.send("\r\nERROR:0\r\n")
        if self.pattern_rx is not None:
            self.pattern_rx = None
            self.send("\r\nERROR:0\r\n")
        self.junk = None

    def check_timeouts(self) -> None:
        now = time.monotonic()
        if self.upload and now - self.upload.last_rx > RX_TIMEOUT:
            log.info("upload of %s timed out", self.upload.name)
            self.upload.close()
            self.upload = None
            self.dev.display.clear_status()
            self.dev.display.gif_resume()
            self.fail(E_TIMEOUT)
        if self.pattern_rx is not None and now - self.pattern_rx_last > RX_TIMEOUT:
            log.info("pattern receive timed out")
            with self.dev.lock:
                self.dev.config.set_steps(self.pattern_rx or None)  # lines received so far
            self.pattern_rx = None
            self.fail(E_TIMEOUT)

    def fail(self, code: int) -> None:
        """An error reply from a data phase or the main loop."""
        self.dev.last_error = code
        self.send(f"\r\nERROR:{code}\r\n")

    # -- input routing ---------------------------------------------------------------

    def feed(self, chunk: bytes) -> None:
        if self.junk is not None:
            # A refused upload: the firmware parses each chunk as a command line.
            take = min(len(chunk), self.junk.remaining)
            self.junk.remaining -= take
            if self.junk.remaining <= 0:
                self.junk = None
            self.reply(self.execute(chunk[:take].decode("latin-1")))
            chunk = chunk[take:]
            if not chunk:
                return
        self.buf += chunk
        while self.buf:
            if self.upload is not None:
                self.upload_data()
                continue
            if self.pattern_rx is not None:
                # Pattern data goes to the receiver at once, which splits it at CR (no
                # LF needed). Host writes merged by the tty are separated at LF again,
                # as the device would get them as separate blocks.
                nl = self.buf.find(b"\n")
                end = len(self.buf) if nl < 0 else nl + 1
                block = self.buf[:end].decode("utf-8", "replace")
                del self.buf[:end]
                self.pattern_data(block)
                continue
            nl = self.buf.find(b"\n")
            if nl < 0:
                return
            line = self.buf[:nl + 1].decode("utf-8", "replace")
            del self.buf[:nl + 1]
            log.debug("RX %r", line)
            self.reply(self.execute(line))

    def reply(self, text: str) -> None:
        if text:
            self.send(text + "\r\n")

    def execute(self, line: str) -> str:
        """at_execute_command: returns the reply without its CR LF."""
        line = line.rstrip("\r\n")
        cut = min([i for i in (line.find("?"), line.find("=")) if i >= 0], default=len(line))
        cmd = line[:cut + 1].upper() + line[cut + 1:] if cut < len(line) else line.upper()
        for name, takes_args, handler in self.table:
            if cmd.startswith(name):
                rest = cmd[len(name):]
                if rest == "" or takes_args:
                    try:
                        with self.dev.lock:
                            self.dev.leds_now()
                        return handler(rest if takes_args else None)
                    except AtError as e:
                        self.dev.last_error = e.code
                        return f"ERROR:{e.code}"
                    except Exception:  # a simulator bug must not kill the serial thread
                        log.exception("handler for %r failed", line)
                        self.dev.last_error = E_FAILED
                        return f"ERROR:{E_FAILED}"
        log.info("unknown command %r", line)
        self.dev.last_error = E_UNKNOWN
        return f"ERROR:{E_UNKNOWN}"

    # -- generic setters --------------------------------------------------------------

    def _set(self, attr: str, value) -> None:
        with self.dev.lock:
            setattr(self.dev.config, attr, value)
        self.dev.save()

    def int_setter(self, attr: str, lo: int, hi: int):
        def handler(arg):
            (v,) = scan_ints(arg, 1)
            if not lo <= v <= hi:
                raise AtError(E_ARGS)
            self._set(attr, v)
            return "OK"
        return handler

    def bool_setter(self, attr: str):
        def handler(arg):
            (v,) = scan_ints(arg, 1)
            if not 0 <= v <= 1:
                raise AtError(E_ARGS)
            self._set(attr, bool(v))
            return "OK"
        return handler

    def url_setter(self, attr: str, prefixes: tuple[str, ...]):
        def handler(arg):
            if not arg or not arg.startswith(prefixes) or len(arg) > 127:
                raise AtError(E_ARGS)
            self._set(attr, arg)
            return "OK"
        return handler

    def not_available(self, arg):
        raise AtError(E_NOT_AVAILABLE)

    # -- files -----------------------------------------------------------------------

    def cmd_gfl(self, arg):
        def ext(name: str) -> str:
            return name.rsplit(".", 1)[1].lower()[:4] if "." in name else "bin"
        for n, s in self.dev.list_files():
            self.send(f"+FL:{n},{ext(n)},{s}\r\n")
        return "OK"

    def cmd_gpl(self, arg):
        for n, s in self.dev.list_files():
            if n.lower().endswith((".png", ".gif")):
                self.send(f"+PL:{n},{s}\r\n")
        return "OK"

    def cmd_sgf(self, name):
        if not name:
            raise AtError(E_ARGS)
        d = self.dev
        path = d.file_path(name)
        if path is None or not path.is_file():
            raise AtError(E_FILE)
        restore = d.display.is_running() and name == d.config.image
        if restore:
            d.display.stop_decoder()
            time.sleep(0.2)
        data = path.read_bytes()
        d.display.set_status(0, f"Download ready: {shorten(name)}")
        # The main loop streams the file once the reply is out.
        self.reply(f"+GF:{name},{len(data)}\r\n")
        self.send(data, timeout=30)
        if restore:
            d.display.start(path)
        return ""

    def cmd_sdf(self, name):
        if not name:
            raise AtError(E_ARGS)
        d = self.dev
        path = d.file_path(name)
        if path is None or not path.is_file():
            raise AtError(E_FILE)
        display_name = shorten(name)
        current = d.display.current_path == str(path)
        d.display.set_status(0, f"Deleting: {display_name}")
        if current:
            d.display.stop_decoder()
            time.sleep(0.1)
        try:
            path.unlink()
        except OSError:
            d.display.set_status(1, f"Delete failed: {display_name}")
            d.display.clear_status()
            if current:
                d.display.start(path)
            raise AtError(E_DELETE) from None
        d.display.set_status(0, f"Deleted: {display_name}")
        time.sleep(0.1)
        d.display.clear_status()
        return "OK"

    def cmd_fd(self, arg):
        self.dev.format()
        return "OK"

    def cmd_fr(self, arg):
        """Factory reset: format storage, erase the settings, restart."""
        self.reply("OK")
        self.restart(factory_reset=True)
        return ""

    def cmd_rst(self, arg):
        self.reply("OK")
        self.restart()
        return ""

    def restart(self, factory_reset: bool = False) -> None:
        """The main loop restarts the device after the reply (PENDING_RESTART).

        The real device drops off USB and comes back; the simulator keeps the port open
        (use `gadget.sh unplug` / `plug` to simulate that) and reboots its state.
        """
        time.sleep(0.1)
        if self.upload is not None:
            self.upload.close()
        self.upload = self.pattern_rx = self.junk = None
        self.buf.clear()
        self.dev.reboot(factory_reset)

    def cmd_sdl(self, arg):
        if not arg:
            raise AtError(E_ARGS)
        raise AtError(E_FAILED)    # no network in the simulator

    def cmd_sul(self, arg):
        if not arg:
            raise AtError(E_ARGS)
        raise AtError(E_FAILED)

    def cmd_suf(self, arg):
        d = self.dev
        tokens = (arg or "").split(",")
        if len(tokens) != 2:
            raise AtError(E_ARGS)
        name, size_s = tokens
        try:
            size = int(size_s.strip(), 10)
        except ValueError:
            raise AtError(E_ARGS) from None
        if size < 1 or d.file_path(name) is None:
            raise AtError(E_ARGS)
        if size > (MAX_UPLOAD_BIN if name.lower().endswith(".bin") else MAX_UPLOAD):
            raise AtError(E_PATTERN)
        path = d.file_path(name)
        assert path is not None
        existing = path.stat().st_size if path.is_file() else 0
        if size > d.free_space() + existing:
            self.dev.last_error = E_SPACE
            self.send(f"+log:Storage full: {d.free_space()}/{TOTAL_SIZE(d)} bytes free\r\n")
            raise AtError(E_SPACE)
        d.display.set_status(0, f"Receive ready: {shorten(name)}")
        d.display.gif_pause()
        self.upload = Upload(name, size)
        return ">"

    def upload_data(self) -> None:
        """at_receive_file_data"""
        up = self.upload
        assert up is not None
        d = self.dev
        take = min(up.size - up.received, len(self.buf))
        chunk = bytes(self.buf[:take])
        del self.buf[:take]
        now = time.monotonic()
        up.last_rx = now
        if up.received == 0:
            up.start = up.last_report = now
            d.display.set_status(0, f"Receiving: {up.name} (0%)")
        if up.file is None:
            path = d.file_path(up.name)
            try:
                if path is None or d.is_displayed(up.name):
                    # fopen(..., "w") fails while the decoder holds the file open
                    # (BusyTag.Lib's observation, see docs).
                    raise OSError("file in use")
                up.file = open(path, "wb")      # fopen(path, "w"): truncates now
            except OSError as e:
                log.info("cannot open %s for writing: %s", up.name, e)
                # PENDING_FILE_RX is cleared: the rest of the data is parsed as commands.
                self.upload = None
                d.display.set_status(1, f"Receive error: {up.name}")
                d.display.clear_status()
                self.fail(E_FILE)
                d.display.gif_resume()
                if up.size > take:
                    self.junk = Junk(up.size - take)
                return
        # Data goes through a 64 KiB buffer that is written whenever it is full.
        up.pending += chunk
        up.received += take
        try:
            while len(up.pending) >= RX_BUFFER:
                up.file.write(up.pending[:RX_BUFFER])
                del up.pending[:RX_BUFFER]
            if up.received >= up.size:
                up.file.write(up.pending)
                up.pending.clear()
                up.file.close()
        except OSError as e:
            log.warning("write to %s failed: %s", up.name, e)
            self.upload = None
            up.close()
            path = d.file_path(up.name)
            if path is not None:
                try:
                    path.unlink()
                except OSError:
                    pass
            d.display.set_status(1, f"Receive write error: {up.name}")
            d.display.clear_status()
            self.fail(E_FAILED)
            d.display.gif_resume()
            return
        # The firmware writes to flash as data arrives; reading no faster than the flash
        # write speed back-pressures the host through USB flow control.
        ahead = up.start + up.received / self.flash_speed - time.monotonic()
        if ahead > 0:
            time.sleep(ahead)
        now = time.monotonic()
        if now - up.last_report >= 0.5:
            elapsed = now - up.start
            kbps = up.received / elapsed / 1024 if elapsed > 0 else 0.0
            pct = (up.received * 100 // up.size) & 0xFF
            d.display.set_status(0, "Receiving: %s (%d%%) %.1f KB/s" % (up.name, pct, kbps))
            up.last_report = now
        if up.received < up.size:
            return
        self.upload = None
        log.info("received %s (%d bytes) in %.2f s", up.name, up.size,
                 time.monotonic() - up.start)
        d.display.set_status(0, f"Receive complete: {shorten(up.name)}")
        time.sleep(0.1)
        d.display.clear_status()
        time.sleep(0.1)
        if self.wis_events:
            # Behaviour BusyTag.Lib expects from some firmware builds (not v3.0).
            self.send("+evn:WIS,1\r\n\r\nOK\r\n")
            self.event("WIS,0")
        else:
            self.send("\r\nOK\r\n")
        d.display.gif_resume()

    # -- display ---------------------------------------------------------------------

    def cmd_ssp(self, name):
        if not name:
            raise AtError(E_ARGS)
        d = self.dev
        # A path starting with the storage base path is taken as is, anything else is
        # relative to it; the stored and reported name is the part after the last '/'.
        if name.startswith(BASE_PATH):
            if not name.startswith(BASE_PATH + "/"):
                raise AtError(E_FILE)
            name = name[len(BASE_PATH) + 1:]
        path = d.file_path(name)
        if path is None or not path.is_file() or path.suffix.lower() not in (".gif", ".png"):
            raise AtError(E_FILE)
        if not d.show(name):
            raise AtError(E_FAILED)
        return f"OK\r\n+evn:SP,{name}\r\n"

    def cmd_sdc(self, arg):
        v = sscanf(arg or "", "%02X%02X%02X")
        if len(v) != 3:
            raise AtError(E_ARGS)
        rgb = tuple(v)
        self.dev.fill_color = rgb  # type: ignore[assignment]
        self.dev.display.fill(rgb)  # type: ignore[arg-type]
        return "OK"

    def cmd_sqr(self, arg):
        (v,) = scan_ints(arg, 1)
        if not 0 <= v <= 1:
            raise AtError(E_ARGS)
        d = self.dev
        if v == 1:
            if not d.show_ap_qr():
                raise AtError(E_FAILED)
        elif d.display.qr_displayed:
            d.hide_qr()
        return "OK"

    def cmd_sdb(self, arg):
        (v,) = scan_ints(arg, 1)
        if not 0 <= v <= 100:
            raise AtError(E_ARGS)
        self.dev.backlight.set(v)
        self._set("brightness", v)
        return "OK"

    def cmd_sdd(self, arg):
        (v,) = scan_ints(arg, 1)
        if not 0 <= v <= 1:
            raise AtError(E_ARGS)
        self.dev.backlight.set_dim_enabled(bool(v))
        self._set("dim_enabled", bool(v))
        return "OK"

    def cmd_sddc(self, arg):
        sec, duty = scan_ints(arg, 2)
        if not (1 <= sec <= 120 and 0 <= duty <= 20):
            raise AtError(E_ARGS)
        bl = self.dev.backlight
        bl.set_dim_timeout(sec)
        bl.dim_duty = duty
        with self.dev.lock:
            self.dev.config.dim_timeout, self.dev.config.dim_duty = sec, duty
        self.dev.save()
        return "OK"

    def cmd_ssm(self, arg):
        (v,) = scan_ints(arg, 1)
        if not 0 <= v <= 1:
            raise AtError(E_ARGS)
        self._set("status_messages", bool(v))
        self.dev.display.set_status_messages_enabled(bool(v))
        return "OK"

    def cmd_stb(self, arg):
        (v,) = scan_ints(arg, 1)
        if not 0 <= v <= 1:
            raise AtError(E_ARGS)
        self._set("toolbar", bool(v))
        self.dev.display.set_toolbar_enabled(bool(v))
        return "OK"

    def cmd_gtbi(self, arg):
        c = self.dev.config
        return "".join(f"+TBI:{i},{int(c.item_enabled[i])},{int(c.item_right[i])}\r\n"
                       for i in range(3)) + "OK"

    def cmd_stbi(self, arg):
        item, enabled, side = scan_ints(arg, 3)
        if not (0 <= item <= 2 and 0 <= enabled <= 1 and 0 <= side <= 1):
            raise AtError(E_ARGS)
        with self.dev.lock:
            self.dev.config.item_enabled[item] = bool(enabled)
            self.dev.config.item_right[item] = bool(side)
        self.dev.save()
        self.dev.display.set_toolbar_item(item, bool(enabled), bool(side))
        return "OK"

    def cmd_sbo(self, arg):
        (v,) = scan_ints(arg, 1)
        if not 0 <= v <= 100:
            raise AtError(E_ARGS)
        self._set("bar_opacity", v)
        self.dev.display.set_opacity(v)
        return "OK"

    def cmd_stbr(self, arg):
        (v,) = scan_ints(arg, 1)
        if not 0 <= v <= 1:
            raise AtError(E_ARGS)
        self._set("toolbar_rssi", bool(v))
        self.dev.display.set_rssi_enabled(bool(v))
        return "OK"

    def cmd_stz(self, arg):
        if not arg or len(arg) > 39:
            raise AtError(E_ARGS)
        self._set("timezone", arg)
        os.environ["TZ"] = arg
        time.tzset()
        return "OK"

    def cmd_sdpr(self, arg):
        (v,) = scan_ints(arg, 1)
        self.dev.download_progress = v != 0
        return "OK"

    # -- Wi-Fi (no network in the simulator) ---------------------------------------

    def cmd_sap(self, arg):
        """AT+AP=<ssid>,<password>[,...]: save, switch to AP mode if needed, start the AP."""
        parts = (arg or "").split(",")
        if len(parts) < 2:
            raise AtError(E_ARGS)
        d = self.dev
        with d.lock:
            d.config.ap_ssid, d.config.ap_password = parts[0][:32], parts[1][:64]
            if d.wifi_mode not in (2, 3):
                d.wifi_mode = 2          # wifi_manager_set_mode: runtime, not saved
        d.save()
        return "OK"

    def cmd_ssta(self, arg):
        parts = (arg or "").split(",")
        if len(parts) != 2:
            raise AtError(E_ARGS)
        with self.dev.lock:
            self.dev.config.sta_ssid, self.dev.config.sta_password = parts
        self.dev.save()
        return "OK"

    def cmd_sapkick(self, arg):
        if not re.fullmatch(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", (arg or "").strip()):
            raise AtError(E_ARGS)
        raise AtError(E_FAILED)    # no station connected

    def cmd_gapst(self, arg):
        if self.dev.wifi_mode not in (2, 3):
            return "+APST:ERROR"
        self.send("+APST:0\r\n")
        return "OK"

    def cmd_swm(self, arg):
        (v,) = scan_ints(arg, 1)
        if not 0 <= v <= 3:
            raise AtError(E_ARGS)
        d = self.dev
        with d.lock:
            d.wifi_mode = v
            d.config.wifi_mode = v
            ls = d.local_server
            if v in (2, 3):
                ls.running = True        # the AP start event starts the local server (port 80)
            elif v == 0 or ls.running:
                ls.running = False
        d.save()
        return "OK"

    def cmd_gls(self, arg):
        ls = self.dev.local_server
        return "+LS:%d,%d,%d,%s" % (ls.running, ls.port, ls.auth_required,
                                    "RUNNING" if ls.running else "STOPPED")

    def cmd_sls(self, arg):
        """AT+LS=<enable>,<port>,<token>: port 1024..65535; a token also turns auth on."""
        parts = (arg or "").split(",")
        if len(parts) < 3:
            raise AtError(E_ARGS)
        enable, port = atoi(parts[0]), atoi(parts[1])
        if not 1024 <= port <= 65535:
            raise AtError(E_ARGS)
        d = self.dev
        with d.lock:
            ls = d.local_server
            ls.port = port
            if parts[2] and len(parts[2]) < 64:
                ls.token = parts[2]
                ls.auth_required = True
            if enable and d.wifi_mode == 0:
                ls.running = False       # local_server_start needs Wi-Fi
                raise AtError(E_FAILED)
            ls.running = enable != 0
        return "OK"

    def cmd_glt(self, arg):
        return f"+LT:{self.dev.local_server.token}"

    def cmd_lt(self, arg):
        self.dev.local_server.token = random_token(63)
        return f"+LT:{self.dev.local_server.token}"

    # -- LEDs ------------------------------------------------------------------------

    def cmd_ssc(self, arg):
        v = sscanf(arg or "", "%d,%02X%02X%02X")
        if len(v) != 4:
            raise AtError(E_ARGS)
        d = self.dev
        with d.lock:
            d.config.solid_mask = v[0] & 0xFFFF
            d.config.solid_color = to_hex((v[1], v[2], v[3]))
            solid = d.config.solid()
            d.leds.set_mode(SOLID)
            d.leds.set_solid_color(solid)
            d.leds.set_solid_color_immediate(solid)
        d.save()
        return "OK"

    def cmd_gcp(self, arg):
        for s in self.dev.config.steps() or []:
            self.send("+CP:%d,%s,%d,%d\r\n" % (s.led_mask, to_hex(s.color), signed32(s.ticks),
                                               signed32(s.delay_ms)))
        return "OK"

    def cmd_gdpl(self, arg):
        for i, (name, _) in enumerate(PRESETS):
            self.send(f"+DPL:{i},{name}\r\n")
        return "OK"

    def cmd_scp(self, arg):
        (n,) = scan_ints(arg, 1)
        if n >= MAX_PATTERN_LINES + 1:
            raise AtError(E_PATTERN)
        d = self.dev
        with d.lock:
            d.leds.enable_led_mode(False)
            d.config.set_steps(None)
        self.pattern_rx = []
        self.pattern_rx_count = n & 0xFF
        self.pattern_rx_last = time.monotonic()
        return ">"

    def pattern_data(self, chunk: str) -> None:
        """at_receive_pattern_data (one input line)"""
        self.pattern_rx_last = time.monotonic()
        rx = self.pattern_rx
        assert rx is not None
        for line in chunk.split("\r"):
            if not line:
                continue
            step = parse_cp(line)
            if step is None:
                log.info("invalid pattern line %r", line)
                self.dev.last_error = E_ARGS
            elif len(rx) < self.pattern_rx_count:
                rx.append(step)
        if self.pattern_rx_count <= len(rx):
            self.pattern_rx = None
            d = self.dev
            with d.lock:
                d.config.set_steps(rx or None)
                d.leds.set_pattern(rx)
            d.save()
            self.send("\r\nOK\r\n")

    def cmd_scpd(self, arg):
        d = self.dev
        with d.lock:
            d.leds.enable_led_mode(False)
            d.config.set_steps(None)
        text = re.sub(r"\\r(\\n)?", "\r", arg or "")
        steps: list[Step] = []
        for line in text.split("\r"):
            if not line:
                continue
            if line.startswith("\n"):
                line = line[1:]
            step = parse_cp(line)
            if step is None:
                # Steps are appended to the configuration as they are parsed: the prefix
                # stays readable with AT+CP?, but is neither installed nor marked dirty.
                with d.lock:
                    d.config.set_steps(steps or None)
                raise AtError(E_ARGS)
            steps.append(step)
        if not steps:
            raise AtError(E_ARGS)
        with d.lock:
            d.config.set_steps(steps)
            d.leds.set_pattern(steps)
        d.save()
        return "OK"

    def cmd_spp(self, arg):
        enabled, repeat = scan_ints(arg, 2)
        if not (0 <= enabled <= 1 and 0 <= repeat <= 255):
            raise AtError(E_ARGS)
        d = self.dev
        with d.lock:
            if d.config.pattern is None:
                raise AtError(E_PATTERN)
            d.config.pattern_enabled = enabled != 0
            d.config.pattern_repeat = repeat
            leds = d.leds
            solid = d.config.solid()
            if enabled == 0:
                leds.set_mode(SOLID)
                leds.set_solid_color(solid)
                leds.set_solid_color_immediate(solid)
            else:
                leds.set_solid_color(solid)
                leds.set_mode(PATTERN)
                leds.step_index = 0
                leds.period_ms = 1
                leds.set_repeat(repeat)
                leds.enable_led_mode(True)
        return "OK"

    def cmd_sdp(self, arg):
        try:
            idx = atoi(arg or "")
        except ValueError:
            idx = 0
        if not 0 <= idx < len(PRESETS):
            raise AtError(E_ARGS)
        name, steps = PRESETS[idx]
        log.info("default pattern %d: %s", idx, name)
        d = self.dev
        with d.lock:
            d.leds.set_pattern(steps)
            d.config.set_steps(steps)
        d.save()
        return "OK"


def TOTAL_SIZE(d: Device) -> int:  # noqa: N802
    return d.free_space() + d.used_space()
