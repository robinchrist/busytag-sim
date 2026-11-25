"""Simulated BusyTag state: settings, file storage, display state and the LED engine.

Behaviour follows a static analysis of firmware v3.0 (see docs/protocol.md).
Everything here is thread-safe behind one lock; the protocol thread mutates it, the
LED thread advances patterns, and the GUI reads snapshots.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Callable

NUM_LEDS = 7
# Mask bit 7: LEDs outside the mask go dark (AT+SC) or back to the solid-colour
# frame (pattern lines).
EXCLUSIVE_BIT = 0x80
# FAT on a 3 MiB "storage" partition; the exact usable size is not known.
TOTAL_STORAGE = 3_104_768
MAX_FILENAME = 255
FADE_TICK = 0.00025      # pattern fade timer: 250 us
FADE_STEP = 5            # levels per channel per fade step
ENDLESS = 255            # PP repeat count meaning "until stopped"

RGB = tuple[int, int, int]
OFF: RGB = (0, 0, 0)


def parse_hex(color: str) -> RGB:
    color = color.strip().lstrip("#")
    if len(color) != 6:
        raise ValueError(f"bad colour {color!r}")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def to_hex(rgb: RGB) -> str:
    return "%02X%02X%02X" % rgb


def led_output(rgb: RGB) -> RGB:
    """What the LED shows: colours mixing two or more channels are driven at 30%."""
    if sum(1 for c in rgb if c) >= 2:
        return (round(rgb[0] * 0.3), round(rgb[1] * 0.3), round(rgb[2] * 0.3))
    return rgb


@dataclass
class PatternLine:
    led_bits: int
    color: str
    speed: int
    delay: int


@dataclass
class Settings:
    """Persisted device settings (the firmware keeps these in NVS)."""
    image: str = "def.png"
    brightness: int = 100
    solid_bits: int = 127
    solid_color: str = "990000"
    pattern: list[PatternLine] = field(default_factory=lambda: [
        PatternLine(127, "1291AF", 100, 0), PatternLine(127, "FF0000", 100, 0)])
    toolbar: bool = True
    status_messages: bool = False
    toolbar_rssi: bool = False
    bar_opacity: int = 60
    # id -> (enabled, side); ids 0..2 shown as Wi-Fi, clock, temperature
    toolbar_items: dict[int, tuple[bool, int]] = field(
        default_factory=lambda: {0: (True, 0), 1: (True, 1), 2: (False, 1)})
    wifi_mode: int = 0
    timezone: str = ""
    power_save: bool = False
    auto_dim: bool = False
    dim_after: int = 60      # seconds idle, 1..120 (default unknown)
    dim_level: int = 5       # backlight level when dimmed, 0..20 (default unknown)

    def to_json(self) -> dict:
        d = self.__dict__.copy()
        d["pattern"] = [p.__dict__ for p in self.pattern]
        d["toolbar_items"] = {str(k): list(v) for k, v in self.toolbar_items.items()}
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Settings":
        s = cls()
        for k, v in d.items():
            if k == "pattern":
                s.pattern = [PatternLine(**p) for p in v]
            elif k == "toolbar_items":
                s.toolbar_items = {int(i): (bool(e), int(side)) for i, (e, side) in v.items()}
            elif hasattr(s, k):
                setattr(s, k, v)
        return s


class LedEngine:
    """Solid colour and pattern playback for the 7 LEDs, timed like firmware v3.0.

    A pattern line moves each channel of the masked LEDs towards its colour by up to
    5 levels every (speed + 1) x 250 us, so speed is a fade *rate*. Its delay (ms)
    starts with the line and overlaps the fade; the next line starts once both the
    fade and the delay are done.
    """

    def __init__(self):
        self.leds: list[RGB] = [OFF] * NUM_LEDS
        self.base: list[RGB] = [OFF] * NUM_LEDS   # frame set by the last AT+SC
        self.playing = False
        self.repeat = 0
        self._lines: list[PatternLine] = []
        self._pass = 0
        self._index = 0
        self._start = 0.0
        self._from: list[RGB] = []
        self._to: list[RGB] = []

    def set_solid(self, bits: int, color: RGB) -> None:
        out = list(self.leds)
        for i in range(NUM_LEDS):
            if bits & (1 << i):
                out[i] = color
            elif bits & EXCLUSIVE_BIT:
                out[i] = OFF
        self.leds = out
        self.base = list(out)

    def revert(self) -> None:
        self.playing = False
        self.leds = list(self.base)

    def start(self, lines: list[PatternLine], repeat: int, now: float) -> None:
        self._lines = list(lines)
        self.repeat = repeat
        self.playing = True
        self._pass = 0
        self._begin(0, now)

    def _begin(self, index: int, now: float) -> None:
        self._index = index
        self._start = now
        line = self._lines[index]
        color = parse_hex(line.color)
        self._from = list(self.leds)
        self._to = [color if line.led_bits & (1 << i)
                    else self.base[i] if line.led_bits & EXCLUSIVE_BIT
                    else self.leds[i]
                    for i in range(NUM_LEDS)]

    def _line_times(self, line: PatternLine) -> tuple[float, float]:
        """(fade duration, total line duration) in seconds."""
        delta = max((abs(b - a) for c0, c1 in zip(self._from, self._to)
                     for a, b in zip(c0, c1)), default=0)
        fade = math.ceil(delta / FADE_STEP) * (max(line.speed, 0) + 1) * FADE_TICK
        return fade, max(fade, max(line.delay, 0) / 1000.0)

    def tick(self, now: float) -> bool:
        """Advance playback; returns True when the pattern has just finished."""
        if not self.playing:
            return False
        while True:
            line = self._lines[self._index]
            _, total = self._line_times(line)
            t = now - self._start
            move = int(t / ((max(line.speed, 0) + 1) * FADE_TICK)) * FADE_STEP

            def step(a: int, b: int) -> int:
                return b if abs(b - a) <= move else a + (move if b > a else -move)

            self.leds = [(step(c0[0], c1[0]), step(c0[1], c1[1]), step(c0[2], c1[2]))
                         for c0, c1 in zip(self._from, self._to)]
            if t < total:
                return False
            nxt = self._index + 1
            if nxt >= len(self._lines):
                self._pass += 1
                if self.repeat != ENDLESS and self._pass >= self.repeat:
                    self.revert()
                    return True
                nxt = 0
            end = self._start + total
            self._begin(nxt, end if now - end < 1.0 else now)


@dataclass
class Snapshot:
    leds: list[RGB]          # as shown (30% rule applied)
    image: str
    image_version: int
    display_mode: str        # "image" | "color" | "qr"
    fill_color: RGB
    receiving: tuple[str, int] | None
    backlight: int           # effective backlight, 0..100
    toolbar: bool
    bar_opacity: int
    toolbar_items: dict[int, tuple[bool, int]]
    playing: bool
    storage_dir: Path


class Device:
    def __init__(self, storage: Path, name: str, firmware: str):
        self.lock = threading.RLock()
        self.name = name
        self.firmware = firmware
        self.storage = storage
        self.files_dir = storage / "files"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self._state_file = storage / "state.json"
        self.settings = self._load()
        self.engine = LedEngine()
        self.engine.set_solid(self.settings.solid_bits, parse_hex(self.settings.solid_color))
        self.image_version = 0
        # Not persisted by the firmware:
        self.display_mode = "image"
        self.fill_color: RGB = (0xFF, 0xFF, 0xFF)
        self.download_progress = False
        self.receiving: tuple[str, int] | None = None
        self.last_input = time.monotonic()
        # Called (outside the lock) with event lines such as "+evn:PP,0".
        self.on_event: Callable[[str], None] = lambda line: None
        if not any(self.files_dir.iterdir()):
            default = resources.files("busytag_sim") / "assets" / "def.png"
            with resources.as_file(default) as src:
                shutil.copy(src, self.files_dir / "def.png")

    # -- persistence ---------------------------------------------------------

    def _load(self) -> Settings:
        try:
            return Settings.from_json(json.loads(self._state_file.read_text()))
        except (OSError, ValueError, TypeError):
            return Settings()

    def save(self) -> None:
        with self.lock:
            data = json.dumps(self.settings.to_json(), indent=2)
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(data)
        os.replace(tmp, self._state_file)

    # -- files ---------------------------------------------------------------

    def file_path(self, name: str) -> Path | None:
        """Path for a device file name, or None if the name is not a plain file name."""
        if not name or len(name) > MAX_FILENAME or "/" in name or name in (".", ".."):
            return None
        return self.files_dir / name

    def list_files(self) -> list[tuple[str, int]]:
        return sorted((p.name, p.stat().st_size) for p in self.files_dir.iterdir()
                      if p.is_file() and not p.name.startswith("."))

    def free_space(self) -> int:
        return max(0, TOTAL_STORAGE - sum(size for _, size in self.list_files()))

    def write_file(self, name: str, data: bytes) -> None:
        path = self.file_path(name)
        assert path is not None
        tmp = path.with_name("." + name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        with self.lock:
            if name == self.settings.image:
                self.image_version += 1

    def is_displayed(self, name: str) -> bool:
        with self.lock:
            return self.display_mode == "image" and name == self.settings.image

    def delete_file(self, name: str) -> str:
        """Returns "" on success, else an ERROR code."""
        path = self.file_path(name)
        if path is None or not path.is_file():
            return "3"
        with self.lock:
            if name == self.settings.image:
                return "0"  # firmware refuses to delete the displayed file
        path.unlink()
        return ""

    def format(self) -> None:
        for p in self.files_dir.iterdir():
            p.unlink()
        with self.lock:
            self.image_version += 1

    # -- display -------------------------------------------------------------

    def show(self, name: str) -> bool:
        path = self.file_path(name)
        if path is None or not path.is_file():
            return False
        with self.lock:
            self.settings.image = name
            self.display_mode = "image"
            self.image_version += 1
        self.save()
        return True

    def fill(self, rgb: RGB) -> None:
        """AT+DC: stop the image and fill the panel with one colour."""
        with self.lock:
            self.fill_color = rgb
            self.display_mode = "color"

    def show_qr(self, on: bool) -> None:
        with self.lock:
            if on:
                self.display_mode = "qr"
            elif self.display_mode == "qr":
                self.display_mode = "image"
                self.image_version += 1

    def input_activity(self) -> None:
        self.last_input = time.monotonic()  # any USB input wakes a dimmed backlight

    def backlight(self) -> int:
        with self.lock:
            s = self.settings
            idle = time.monotonic() - self.last_input
            if s.auto_dim and idle >= s.dim_after and s.dim_level < s.brightness:
                return s.dim_level
            return s.brightness

    # -- LEDs ----------------------------------------------------------------

    def set_solid(self, bits: int, color: str) -> None:
        rgb = parse_hex(color)
        events = []
        with self.lock:
            if self.engine.playing:
                self.engine.playing = False
                events.append("+evn:PP,0")
            self.settings.solid_bits = bits
            self.settings.solid_color = to_hex(rgb)
            self.engine.set_solid(bits, rgb)
        self.save()
        for e in events:
            self.on_event(e)

    def set_pattern(self, lines: list[PatternLine]) -> None:
        """Replace the stored pattern (persisted); a running one is stopped."""
        with self.lock:
            self.settings.pattern = list(lines)
            if self.engine.playing:
                self.engine.revert()
        self.save()

    def play(self, allow: bool, repeat: int) -> None:
        events = []
        with self.lock:
            if allow and repeat > 0:
                self.engine.start(self.settings.pattern, repeat, time.monotonic())
                events.append("+evn:PP,1")
            elif self.engine.playing:
                # PP=0 (or a count of 0) jumps straight back to the solid colour.
                self.engine.revert()
                events += self._revert_events()
        for e in events:
            self.on_event(e)

    def _revert_events(self) -> list[str]:
        s = self.settings
        return ["+evn:PP,0", f"+evn:SC,{s.solid_bits},{s.solid_color}"]

    def tick(self) -> None:
        events = []
        with self.lock:
            if self.engine.tick(time.monotonic()):
                events = self._revert_events()
        for e in events:
            self.on_event(e)

    def snapshot(self) -> Snapshot:
        backlight = self.backlight()
        with self.lock:
            s = self.settings
            return Snapshot([led_output(c) for c in self.engine.leds], s.image,
                            self.image_version, self.display_mode, self.fill_color,
                            self.receiving, backlight, s.toolbar, s.bar_opacity,
                            dict(s.toolbar_items), self.engine.playing, self.files_dir)

    def run_led_thread(self, stop: threading.Event, hz: float = 100.0) -> None:
        while not stop.wait(1.0 / hz):
            self.tick()
