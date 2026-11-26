"""The firmware's 25 built-in LED patterns (AT+DP / AT+GDPL).

Names from the firmware's table led_pattern_names (0x3c133f4c), steps from the
led_pattern_* builders (FW 0x4200d124..0x4200d318); colours converted from the
firmware's 0xBBRRGG to RRGGBB.
"""
from .led import Step

_COLORS = [("Red", (255, 0, 0)), ("Green", (0, 255, 0)), ("Blue", (0, 0, 255)),
           ("Yellow", (255, 255, 0)), ("Magenta", (255, 0, 255)), ("Cyan", (0, 255, 255)),
           ("White", (255, 255, 255))]
OFF = (0, 0, 0)


def _dim(c: tuple[int, int, int]) -> tuple[int, int, int]:
    return tuple(0x11 if v else 0 for v in c)  # type: ignore[return-value]


PRESETS: list[tuple[str, list[Step]]] = [
    ("Purple Glow", [Step(0x7F, (0x08, 0x00, 0x10), 120, 10),
                     Step(0x7F, (0x30, 0x00, 0x50), 100, 5),
                     Step(0x7F, (0xB4, 0x00, 0xFF), 80, 15),
                     Step(0x7F, (0xFF, 0x00, 0xB4), 100, 15),
                     Step(0x7F, (0xB4, 0x00, 0xFF), 80, 15),
                     Step(0x7F, (0x30, 0x00, 0x50), 100, 5)]),
    ("Police 1", [Step(0x78, (255, 0, 0), 5, 50), Step(0x78, OFF, 5, 50),
                  Step(0x0F, (0, 0, 255), 5, 50), Step(0x0F, OFF, 5, 50)]),
    ("Police 2", [Step(m, c, 3, 20) for m, col in ((0x78, (255, 0, 0)), (0x0F, (0, 0, 255)))
                  for c in (col, OFF, col, OFF)]),
    *[(f"{n} Flashes", [Step(0x7F, c, 5, 10), Step(0x7F, OFF, 5, 10)]) for n, c in _COLORS],
    *[(f"{n} Running", [Step(0x80 | (1 << i), c, 10, 0) for i in range(7)])
      for n, c in _COLORS],
    *[(f"{n} Pulses", [Step(0x7F, c, 150, 10), Step(0x7F, _dim(c), 150, 10)])
      for n, c in _COLORS],
    ("Rainbow", [Step(0x7F, c, 80, 20) for c in (
        (255, 0, 0), (255, 128, 0), (255, 255, 0), (0, 255, 0), (0, 255, 255), (0, 0, 255),
        (128, 0, 255), (255, 0, 255))]),
]
assert len(PRESETS) == 25
