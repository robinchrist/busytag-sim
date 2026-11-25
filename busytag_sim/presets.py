"""The firmware's 25 built-in LED presets (AT+DP / AT+GDPL).

Names and order come from the firmware (v3.0). The firmware's line data was not
extracted; lines are taken from BusyTag.Lib's predefined patterns of the same name,
"Rainbow" from the library's commented-out version, and "Purple Glow" is invented.
"""
from .device import PatternLine

_COLORS = [("Red", "FF0000", "110000"), ("Green", "00FF00", "001100"),
           ("Blue", "0000FF", "000011"), ("Yellow", "FFFF00", "111100"),
           ("Magenta", "FF00FF", "110011"), ("Cyan", "00FFFF", "001111"),
           ("White", "FFFFFF", "111111")]


def _p(*lines: tuple[int, str, int, int]) -> list[PatternLine]:
    return [PatternLine(*line) for line in lines]


PRESETS: list[tuple[str, list[PatternLine]]] = [
    ("Purple Glow", _p((127, "8000FF", 150, 10), (127, "100020", 150, 10))),
    ("Police 1", _p((120, "FF0000", 5, 50), (120, "000000", 5, 50),
                    (15, "0000FF", 5, 50), (15, "000000", 5, 50))),
    ("Police 2", _p(*[(m, c, 3, 20) for m, col in ((120, "FF0000"), (15, "0000FF"))
                      for c in (col, "000000", col, "000000")])),
    *[(f"{n} Flashes", _p((127, c, 5, 10), (127, "000000", 5, 10))) for n, c, _ in _COLORS],
    *[(f"{n} Running", _p(*[(128 | (1 << i), c, 10, 0) for i in range(7)]))
      for n, c, _ in _COLORS],
    *[(f"{n} Pulses", _p((127, c, 150, 10), (127, dim, 150, 10))) for n, c, dim in _COLORS],
    ("Rainbow", _p(*[(127, c, 80, 20) for c in ("FF0000", "FF8000", "FFFF00", "00FF00",
                                                 "00FFFF", "0000FF", "8000FF", "FF00FF")])),
]
assert len(PRESETS) == 25
