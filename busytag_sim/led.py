"""The LED controller of firmware v3.0 (./main/LED/led.c), ported function by function.

Two esp_timers drive it:
- led_mode_timer, every period_ms x 250 us (patterns use period 1), runs
  update_leds_handler. That acts once per tick_reload + 1 calls: one fade step
  (every channel up to 5 levels towards its target), or loading the next step.
- pattern_timer, every 1 ms, counts step_delay down.

The simulator replays both timers in time order from the LED thread (`advance`), so
fade speed, step timing, the end of a pattern and the events it fires match the
firmware's arithmetic, including its quirks (see docs/protocol.md).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

NUM_LEDS = 7
SOLID, PATTERN = 0, 1
LED_TICK = 0.00025      # s per led_mode_timer period unit
PATTERN_TICK = 0.001    # s
MAX_CATCH_UP = 10.0     # s of LED ticks replayed after a host stall

RGB = tuple[int, int, int]


@dataclass
class Step:
    """led_pattern_step_t / one "+CP:" line."""
    led_mask: int       # stored as a byte
    color: RGB
    ticks: int          # "speed": duration_ticks
    delay_ms: int

    def line(self) -> str:
        return "+CP:%d,%02X%02X%02X,%d,%d" % (self.led_mask, *self.color, self.ticks,
                                              self.delay_ms)


@dataclass
class Solid:
    """led_solid_t"""
    led_mask: int       # u16
    color: RGB


def scale_output(c: RGB) -> RGB:
    """leds_on_off: two or more non-zero channels -> every channel * 3 / 5."""
    if sum(1 for v in c if v) > 1:
        return (c[0] * 3 // 5, c[1] * 3 // 5, c[2] * 3 // 5)
    return c


class LedController:
    def __init__(self, mode_hook: Callable[[int], None],
                 color_hook: Callable[[Solid], None]):
        self.mode_hook = mode_hook
        self.color_hook = color_hook
        self.current: list[list[int]] = [[0, 0, 0] for _ in range(NUM_LEDS)]
        self.target: list[list[int]] = [[0, 0, 0] for _ in range(NUM_LEDS)]
        self.saved: list[list[int]] = [[0, 0, 0] for _ in range(NUM_LEDS)]
        self.mode = SOLID
        self.period_ms = 1
        self.tick_reload = 0
        self.tick_countdown = 0
        self.fade_done = 0
        self.step_delay = 0
        self.step_index = 0
        self.pattern: list[Step] = []
        self.repeat_total = 0
        self.repeat_remaining = 0
        self.last_solid = Solid(0, (0, 0, 0))
        self.led_timer_next: float | None = None     # None: timer stopped
        self.pattern_timer_next: float | None = None
        self.now = 0.0

    # -- timers -----------------------------------------------------------------------

    def _led_timer_start(self) -> None:
        self.led_timer_next = self.now + self.period_ms * LED_TICK

    def advance(self, now: float) -> None:
        """Run every timer callback due up to `now`, in time order.

        The device never stalls, so after a host-side stall every missed callback is
        replayed. Only after a very long gap (a suspended host) is the LED timer moved
        forward, as its skip_unhandled_events flag would; the 1 ms delay timer has no
        such flag and always catches up.
        """
        lt = self.led_timer_next
        if lt is not None and now - lt > MAX_CATCH_UP:
            self.led_timer_next = now - MAX_CATCH_UP
        while True:
            lt, pt = self.led_timer_next, self.pattern_timer_next
            if pt is not None and pt <= now and (lt is None or pt < lt):
                # Pattern ticks before the next LED tick only count step_delay down.
                until = now if lt is None else min(now, lt)
                n = int((until - pt) / PATTERN_TICK) + 1
                if lt is not None and pt + (n - 1) * PATTERN_TICK >= lt:
                    n -= 1
                n = max(n, 1)
                self.pattern_timer_next = pt + n * PATTERN_TICK
                self.step_delay = max(0, self.step_delay - n)
                continue
            if lt is None or lt > now:
                break
            self.now = lt
            self.led_timer_next = lt + self.period_ms * LED_TICK
            self.update_leds_handler()
        self.now = now

    # -- firmware functions -----------------------------------------------------------

    def set_target(self, led: int, color: RGB) -> None:
        self.target[led] = list(color)

    def pattern_step(self) -> None:
        """led_ctrl_pattern_step"""
        if not self.pattern:
            return
        self.fade_done = 0
        if self.step_delay != 0:
            return
        step = self.pattern[self.step_index]
        for i in range(NUM_LEDS):
            if step.led_mask & (1 << i):
                self.set_target(i, step.color)
            elif step.led_mask & 0x80:
                self.set_target(i, tuple(self.saved[i]))
        self.step_delay = step.delay_ms
        self.tick_reload = step.ticks & 0xFFFF
        self.step_index += 1
        if len(self.pattern) <= self.step_index:
            self.repeat_remaining = (self.repeat_remaining - 1) & 0xFF
            self.step_index = 0

    def set_repeat(self, repeat: int) -> None:
        self.repeat_total = self.repeat_remaining = repeat & 0xFF

    def enable_led_mode(self, enable: bool) -> None:
        """led_ctrl_enable_led_mode"""
        if enable:
            self._led_timer_start()
        else:
            self.led_timer_next = None
        self.mode_hook(1 if enable else 0)
        if self.mode == PATTERN:
            if enable:
                if self.pattern_timer_next is None:
                    self.pattern_timer_next = self.now + PATTERN_TICK
            else:
                self.pattern_timer_next = None

    def set_mode(self, mode: int) -> None:
        self.mode = mode
        if mode == SOLID:
            self.enable_led_mode(False)

    def set_pattern(self, steps: list[Step]) -> None:
        """led_ctrl_set_pattern: also restarts the LED timer if it was running."""
        running = self.led_timer_next is not None
        self.step_index = 0
        self.step_delay = 0
        self.pattern = list(steps)
        if running:
            self._led_timer_start()

    def set_solid_color_immediate(self, solid: Solid) -> None:
        for i in range(NUM_LEDS):
            if solid.led_mask & (1 << i):
                c = list(solid.color)
            elif (solid.led_mask >> NUM_LEDS) & 1:
                c = [0, 0, 0]
            else:
                continue
            self.current[i] = list(c)
            self.target[i] = list(c)
            self.saved[i] = list(c)

    def set_solid_color(self, solid: Solid) -> None:
        """led_ctrl_set_solid_color: targets only (fades), then the colour hook."""
        self.last_solid = Solid(solid.led_mask, solid.color)
        for i in range(NUM_LEDS):
            if solid.led_mask & (1 << i):
                self.set_target(i, solid.color)
            elif (solid.led_mask >> NUM_LEDS) & 1:
                self.set_target(i, (0, 0, 0))
        self.color_hook(solid)

    def fade_step(self) -> None:
        self.fade_done = 1
        for cur, tgt in zip(self.current, self.target):
            for ch in range(3):
                c, t = cur[ch], tgt[ch]
                if c != t:
                    self.fade_done = 0
                    cur[ch] = min(c + 5, t) if c < t else max(c - 5, t)

    def update_leds_handler(self) -> None:
        if self.tick_countdown != 0:
            self.tick_countdown -= 1
            return
        self.tick_countdown = self.tick_reload
        if self.fade_done == 0:
            self.fade_step()
        elif self.mode == SOLID:
            if self.repeat_remaining == 0:
                self.led_timer_next = None
                self.pattern_timer_next = None
        else:
            if self.mode == PATTERN:
                self.pattern_step()
            else:
                self.mode = SOLID
                self.set_solid_color(self.last_solid)
            if self.repeat_remaining == 0:
                if self.repeat_total == 0xFF:
                    self.repeat_remaining = self.repeat_total
                else:
                    self.set_solid_color(self.last_solid)
                    self.mode = SOLID
                    self.mode_hook(0)

    # -- output -----------------------------------------------------------------------

    def output(self) -> list[RGB]:
        """What the strip shows (leds_on_off)."""
        return [scale_output((c[0], c[1], c[2])) for c in self.current]

    def running(self) -> bool:
        return self.led_timer_next is not None
