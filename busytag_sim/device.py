"""Simulated BusyTag state: settings, file storage and the LED engine.

Everything here is thread-safe behind one lock; the protocol thread mutates it, the
LED thread advances patterns, and the GUI reads snapshots.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Callable

NUM_LEDS = 7
# LED-mask bit 7 is not an LED: the running-light patterns set it on every step
# (129, 130, ... 192), which only makes sense as "turn the unmasked LEDs off".
EXCLUSIVE_BIT = 0x80
TOTAL_STORAGE = 8 * 1024 * 1024
MAX_FILENAME = 255

RGB = tuple[int, int, int]
OFF: RGB = (0, 0, 0)


def parse_hex(color: str) -> RGB:
    color = color.strip().lstrip("#")
    if len(color) != 6:
        raise ValueError(f"bad colour {color!r}")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def to_hex(rgb: RGB) -> str:
    return "%02X%02X%02X" % rgb


@dataclass
class PatternLine:
    led_bits: int
    color: str
    speed: int
    delay: int


@dataclass
class Settings:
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
    """Solid colour and pattern playback for the 7 LEDs.

    Pattern timing: each line fades the masked LEDs to its colour over
    ``speed * unit_ms`` and then holds for ``delay * unit_ms``. The unit is a
    guess (10 ms makes the library's predefined patterns look plausible).
    """

    def __init__(self, unit_ms: float = 10.0):
        self.unit = unit_ms / 1000.0
        self.leds: list[RGB] = [OFF] * NUM_LEDS
        self.playing = False
        self.repeat = 0
        self._lines: list[PatternLine] = []
        self._cycle = 0
        self._index = 0
        self._step_start = 0.0
        self._from: list[RGB] = []
        self._to: list[RGB] = []

    @staticmethod
    def apply_mask(leds: list[RGB], bits: int, color: RGB) -> list[RGB]:
        out = list(leds)
        for i in range(NUM_LEDS):
            if bits & (1 << i):
                out[i] = color
            elif bits & EXCLUSIVE_BIT:
                out[i] = OFF
        return out

    def set_solid(self, bits: int, color: RGB) -> None:
        self.leds = self.apply_mask(self.leds, bits, color)

    def start(self, lines: list[PatternLine], repeat: int, now: float) -> None:
        if not lines:
            return
        self._lines = list(lines)
        self.repeat = repeat
        self.playing = True
        self._cycle = 0
        self._begin_step(0, now)

    def stop(self) -> None:
        self.playing = False

    def _begin_step(self, index: int, now: float) -> None:
        self._index = index
        self._step_start = now
        line = self._lines[index]
        self._from = list(self.leds)
        self._to = self.apply_mask(self.leds, line.led_bits, parse_hex(line.color))

    def tick(self, now: float) -> bool:
        """Advance playback; returns True when the pattern has just finished."""
        if not self.playing:
            return False
        while True:
            line = self._lines[self._index]
            fade = line.speed * self.unit
            hold = line.delay * self.unit
            t = now - self._step_start
            if t < fade:
                f = t / fade
                self.leds = [(round(r0 + (r1 - r0) * f), round(g0 + (g1 - g0) * f),
                              round(b0 + (b1 - b0) * f))
                             for (r0, g0, b0), (r1, g1, b1) in zip(self._from, self._to)]
                return False
            self.leds = list(self._to)
            if t < fade + hold:
                return False
            nxt = self._index + 1
            if nxt >= len(self._lines):
                self._cycle += 1
                # 255 is what the library sends for "non-stop".
                if self.repeat != 255 and self._cycle >= max(self.repeat, 1):
                    self.playing = False
                    return True
                nxt = 0
            step_end = self._step_start + fade + hold
            self._begin_step(nxt, step_end if now - step_end < 1.0 else now)


@dataclass
class Snapshot:
    leds: list[RGB]
    image: str
    image_version: int
    brightness: int
    toolbar: bool
    bar_opacity: int
    toolbar_items: dict[int, tuple[bool, int]]
    playing: bool
    storage_dir: Path


class Device:
    def __init__(self, storage: Path, name: str, firmware: str, unit_ms: float):
        self.lock = threading.RLock()
        self.name = name
        self.firmware = firmware
        self.storage = storage
        self.files_dir = storage / "files"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self._state_file = storage / "state.json"
        self.settings = self._load()
        self.engine = LedEngine(unit_ms)
        self.engine.set_solid(self.settings.solid_bits, parse_hex(self.settings.solid_color))
        self.image_version = 0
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
        return sorted((p.name, p.stat().st_size) for p in self.files_dir.iterdir() if p.is_file())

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
            return name == self.settings.image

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

    # -- display / LEDs ----------------------------------------------------------

    def show(self, name: str) -> bool:
        path = self.file_path(name)
        if path is None or not path.is_file():
            return False
        with self.lock:
            self.settings.image = name
            self.image_version += 1
        self.save()
        return True

    def set_solid(self, bits: int, color: str) -> None:
        rgb = parse_hex(color)
        events = []
        with self.lock:
            if self.engine.playing:
                self.engine.stop()
                events.append("+evn:PP,0")
            self.settings.solid_bits = bits
            self.settings.solid_color = to_hex(rgb)
            self.engine.set_solid(bits, rgb)
        self.save()
        for e in events:
            self.on_event(e)

    def play(self, allow: bool, repeat: int) -> None:
        events = []
        with self.lock:
            if allow:
                self.engine.start(self.settings.pattern, repeat, time.monotonic())
                events.append("+evn:PP,1")
            elif self.engine.playing:
                self.engine.stop()
                events += self._revert_locked()
        for e in events:
            self.on_event(e)

    def _revert_locked(self) -> list[str]:
        s = self.settings
        self.engine.set_solid(127, OFF)
        self.engine.set_solid(s.solid_bits, parse_hex(s.solid_color))
        return ["+evn:PP,0", f"+evn:SC,{s.solid_bits},{s.solid_color}"]

    def tick(self) -> None:
        events = []
        with self.lock:
            if self.engine.tick(time.monotonic()):
                events = self._revert_locked()
        for e in events:
            self.on_event(e)

    def snapshot(self) -> Snapshot:
        with self.lock:
            s = self.settings
            return Snapshot(list(self.engine.leds), s.image, self.image_version, s.brightness,
                            s.toolbar, s.bar_opacity, dict(s.toolbar_items),
                            self.engine.playing, self.files_dir)

    def run_led_thread(self, stop: threading.Event, hz: float = 100.0) -> None:
        while not stop.wait(1.0 / hz):
            self.tick()
