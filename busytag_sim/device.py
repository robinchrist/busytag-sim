"""Simulated BusyTag state: configuration, file storage, display, backlight and LEDs.

Behaviour follows a static analysis of firmware v3.0 (see docs/protocol.md). One lock
(`lock`) guards the configuration and the LED controller; the display has its own.
The protocol thread calls in, the LED thread advances the LED timers, the GUI reads
snapshots.
"""
from __future__ import annotations

import json
import logging
import os
import random
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from importlib import resources
from pathlib import Path
from typing import Callable

from .led import PATTERN, SOLID, LedController, Solid, Step
from .screen import Display, ToolbarData, qr_url

log = logging.getLogger("busytag_sim.device")

# FAT on the 3 MiB "storage" partition; the exact usable size is not known.
TOTAL_STORAGE = 3_104_768
MAX_PATH = 0x7F           # file_rx_entry.path: "/data/<name>" must fit
BASE_PATH = "/data"
AP_PASSWORD_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
TOKEN_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
# Station MAC of the simulated device; gadget.sh uses the same default as USB serial.
DEFAULT_MAC = "D4F98D5100A1"

RGB = tuple[int, int, int]


def parse_hex(color: str) -> RGB:
    color = color.strip().lstrip("#")
    if len(color) != 6:
        raise ValueError(f"bad colour {color!r}")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def to_hex(rgb: RGB) -> str:
    return "%02X%02X%02X" % tuple(rgb)


@dataclass
class Config:
    """dev_config_t, the persisted configuration (NVS in the firmware).

    Where the firmware's defaults on a fresh device are not known (they come from a
    config.json that was not analysed), the values are the simulator's choice.
    """
    image: str = "def.png"
    brightness: int = 100
    status_messages: bool = False
    toolbar: bool = True
    timezone: str = "UTC0"
    wifi_mode: int = 1
    ws_url: str = "wss://iot.busytag.com/realtime/ws"
    registration_url: str = "https://iot.busytag.com/registry/v1/register"
    setup_url: str = "https://iot.busytag.com/s"
    device_id: str = ""
    solid_mask: int = 127
    solid_color: str = "990000"
    pattern_enabled: bool = False
    pattern_repeat: int = 1
    # None: no custom pattern (AT+PP= then gives ERROR:4)
    pattern: list[list] | None = field(default_factory=lambda: [
        [127, "1291AF", 100, 0], [127, "FF0000", 100, 0]])
    ap_ssid: str = ""
    ap_password: str = ""
    sta_ssid: str = ""
    sta_password: str = ""
    # Top bar: items 0 Wi-Fi, 1 temperature, 2 clock (firmware's static defaults)
    item_enabled: list[bool] = field(default_factory=lambda: [True, False, True])
    item_right: list[bool] = field(default_factory=lambda: [False, False, True])
    bar_opacity: int = 20
    toolbar_rssi: bool = False
    power_save: bool = False
    dim_enabled: bool = False
    dim_timeout: int = 30
    dim_duty: int = 5

    @classmethod
    def from_json(cls, d: dict) -> "Config":
        c = cls()
        for k, v in d.items():
            if hasattr(c, k):
                setattr(c, k, v)
        return c

    def steps(self) -> list[Step] | None:
        if self.pattern is None:
            return None
        return [Step(m & 0xFF, parse_hex(col), t, dl) for m, col, t, dl in self.pattern]

    def set_steps(self, steps: list[Step] | None) -> None:
        self.pattern = None if steps is None else [
            [s.led_mask, to_hex(s.color), s.ticks, s.delay_ms] for s in steps]

    def solid(self) -> Solid:
        return Solid(self.solid_mask & 0xFFFF, parse_hex(self.solid_color))


class Backlight:
    """display_brightness: PWM duty 0..100 and idle dimming."""

    def __init__(self):
        self.duty = 100
        self.dim_enabled = False
        self.dim_duty = 5
        self.dim_timeout = 30.0
        self.dimmed = False
        self.last_activity = time.monotonic()

    def set(self, duty: int) -> None:
        self.dimmed = False
        self.duty = duty
        self.last_activity = time.monotonic()

    def activity(self) -> None:
        self.last_activity = time.monotonic()
        self.dimmed = False

    def set_dim_enabled(self, on: bool) -> None:
        self.dim_enabled = on
        self.last_activity = time.monotonic()
        if not on:
            self.dimmed = False

    def set_dim_timeout(self, seconds: int) -> None:
        self.dim_timeout = float(seconds)
        self.last_activity = time.monotonic()

    def level(self) -> int:
        """Current PWM duty, after display_brightness_dim_tick."""
        if (self.dim_enabled and not self.dimmed and self.dim_duty < self.duty
                and time.monotonic() - self.last_activity >= self.dim_timeout):
            self.dimmed = True
        return self.dim_duty if self.dimmed else self.duty


@dataclass
class Snapshot:
    leds: list[RGB]          # strip output (3/5 rule applied)
    lcd_version: int
    lcd: bytes               # 240x280 RGB565, native byte order
    backlight: int           # PWM duty 0..100
    playing: bool
    image: str


@dataclass
class LocalServer:
    """local_server_config (RAM only): port, running, auth_required, auth_token."""
    port: int = 80
    running: bool = False
    auth_required: bool = True
    token: str = field(default_factory=lambda: "".join(
        random.choice(TOKEN_CHARS) for _ in range(32)))


class Device:
    def __init__(self, storage: Path, firmware: str, mac: str = DEFAULT_MAC):
        self.lock = threading.RLock()
        # One station MAC gives the USB serial number, AT+GID and the device name
        # (usb_cdc_get_mac_address_str / usb_cdc_get_device_name).
        self.mac = mac.upper()
        self.name = "busytag-" + self.mac[6:]
        self.firmware = firmware
        self.storage = storage
        self.files_dir = storage / "files"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self._state_file = storage / "state.json"
        self.config = self._load()
        # Called with event text such as "PP,0" (sent as "+evn:PP,0").
        self.on_event: Callable[[str], None] = lambda text: None
        self.temperature = 34.5
        self._boot()

    # -- boot ----------------------------------------------------------------------

    def _init_defaults(self) -> None:
        """dev_config_init_defaults: identity and the default access point, saved."""
        c = self.config
        changed = False
        if not c.device_id:
            c.device_id = self.mac
            changed = True
        if not c.ap_ssid:
            c.ap_ssid = self.name
            c.ap_password = "".join(random.choice(AP_PASSWORD_CHARS) for _ in range(12))
            changed = True
        if changed:
            self.save()

    def reboot(self, factory_reset: bool = False) -> None:
        """AT+RST / AT+FR: restart; a factory reset also formats storage and erases NVS."""
        self.display.stop_decoder()
        if factory_reset:
            self.format()
            with self.lock:
                self.config = Config()
            self.save()
        self._boot()

    def _boot(self) -> None:
        self._init_defaults()
        if not any(self.files_dir.iterdir()):
            default = resources.files("busytag_sim") / "assets" / "def.png"
            with resources.as_file(default) as src:
                shutil.copy(src, self.files_dir / "def.png")
        c = self.config
        self.fill_color: RGB = (0xFF, 0xFF, 0xFF)   # AT+DC? before any AT+DC= (Guess)
        self.download_progress = False
        self.last_error = 0
        self.wifi_mode = c.wifi_mode                 # runtime mode (wifi_manager)
        self.local_server = LocalServer(running=c.wifi_mode in (2, 3))
        self.backlight = Backlight()
        self.display = Display(self._toolbar_data)
        with self.lock:
            self.leds = LedController(self._mode_hook, self._color_hook)
        os.environ["TZ"] = c.timezone
        time.tzset()
        bl = self.backlight
        bl.set(c.brightness)
        bl.dim_enabled = c.dim_enabled
        bl.dim_duty = c.dim_duty
        bl.dim_timeout = float(c.dim_timeout)
        d = self.display
        d.toolbar_enabled = c.toolbar
        d.item_enabled = [bool(x) for x in c.item_enabled]
        d.item_right = [bool(x) for x in c.item_right]
        d.opacity = c.bar_opacity
        d.rssi_enabled = c.toolbar_rssi
        d.status_messages_enabled = c.status_messages
        # LEDs: pattern installed, solid colour shown at once, mode solid.
        with self.lock:
            self.leds.set_pattern(c.steps() or [])
            self.leds.mode = SOLID
            self.leds.set_solid_color_immediate(c.solid())
        # Restore the saved image, else the first displayable one, else white.
        if not self.display.start(self.files_dir / c.image):
            first = next((n for n, _ in self.list_files()
                          if n.lower().endswith((".png", ".gif"))), None)
            if first is None or not self.display.start(self.files_dir / first):
                self.display.clear_white()

    def _toolbar_data(self) -> ToolbarData:
        # No Wi-Fi in the simulator: the link is never up.
        return ToolbarData(temp_c=int(self.temperature))

    # -- events --------------------------------------------------------------------

    def _mode_hook(self, enable: int) -> None:
        self.on_event(f"PP,{enable}")

    def _color_hook(self, solid: Solid) -> None:
        self.on_event("SC,%d,%s" % (solid.led_mask, to_hex(solid.color)))

    # -- persistence ---------------------------------------------------------------

    def _load(self) -> Config:
        try:
            return Config.from_json(json.loads(self._state_file.read_text()))
        except (OSError, ValueError, TypeError):
            return Config()

    def save(self) -> None:
        with self.lock:
            data = json.dumps(asdict(self.config), indent=2)
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(data)
        os.replace(tmp, self._state_file)

    # -- files ---------------------------------------------------------------------

    def file_path(self, name: str) -> Path | None:
        """Path for a device file name, or None if it is not a plain file name."""
        if (not name or "/" in name or name in (".", "..")
                or len(BASE_PATH) + 1 + len(name.encode()) > MAX_PATH - 1):
            return None
        return self.files_dir / name

    def list_files(self) -> list[tuple[str, int]]:
        return sorted((p.name, p.stat().st_size) for p in self.files_dir.iterdir()
                      if p.is_file() and not p.name.startswith("."))

    def used_space(self) -> int:
        return sum(size for _, size in self.list_files())

    def free_space(self) -> int:
        return max(0, TOTAL_STORAGE - self.used_space())

    def format(self) -> None:
        for p in self.files_dir.iterdir():
            p.unlink()

    def is_displayed(self, name: str) -> bool:
        path = self.file_path(name)
        return path is not None and self.display.current_path == str(path)

    # -- display -------------------------------------------------------------------

    def show(self, name: str) -> bool:
        if not self.display.start(self.files_dir / name):
            return False
        self.backlight.activity()
        with self.lock:
            self.config.image = name
        self.save()
        return True

    def show_ap_qr(self) -> bool:
        """wifi_qr_show_ap_qr: only in AP or AP+STA mode."""
        c = self.config
        if self.wifi_mode not in (2, 3) or not c.ap_ssid:
            return False
        url = qr_url(c.setup_url, c.device_id, c.ap_ssid, c.ap_password, self.name,
                     self.firmware)
        self.display.show_qr(url, f"SSID: {c.ap_ssid}\nPassword: {c.ap_password}\n"
                                  "IP: 192.168.4.1")
        return True

    def hide_qr(self) -> None:
        """AT+QR=0 with a QR shown: restore the configured image, else white."""
        self.display.qr_displayed = False
        image = self.config.image
        if not image or not self.display.start(self.files_dir / image):
            self.display.clear_white()

    # -- LEDs ----------------------------------------------------------------------

    def run_toolbar_task(self, stop: threading.Event) -> None:
        """toolbar_refresh_task: every 3 s (survives reboots, which replace the display)."""
        while not stop.wait(3.0):
            self.display.toolbar_task_tick()

    def run_led_thread(self, stop: threading.Event) -> None:
        while not stop.wait(0.004):
            with self.lock:
                self.leds.advance(time.monotonic())

    def leds_now(self) -> None:
        """Catch the LED timers up before a command acts on the controller."""
        self.leds.advance(time.monotonic())

    def snapshot(self) -> Snapshot:
        version, lcd = self.display.snapshot()
        with self.lock:
            leds = self.leds.output()
            playing = self.leds.mode == PATTERN and self.leds.running()
            image = self.config.image
        return Snapshot(leds, version, lcd, self.backlight.level(), playing, image)
