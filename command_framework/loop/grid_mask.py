"""Grid references never reach a model: they go out as tokens and come back as written.

A model has no use for real coordinates: positions, distances and areas are computed by tools,
and the model only reads what was computed. A coordinate in a prompt is one a model can change
and hand back, and the changed value would then look computed. So every military grid reference
(MGRS, with or without its zone, 2 to 5 digits per axis) leaves as `GRID-001`, `GRID-002`, ... in
the order first met, and every token in a reply is turned back into the reference it stands for.
A token the mask never issued stays as it is: a coordinate the model made up should stay visible,
not turn into a real one.

One mask belongs to one conversation (`JournaledLlm`): the same reference always gets the same
token in it, so the same input gives the same prompts.
"""

from __future__ import annotations

import re
from typing import Any

_PAIRS = "|".join(rf"\d{{{n}}}[  ]?\d{{{n}}}" for n in (5, 4, 3, 2))
#: A grid reference: optional zone and band (`52S`), the square (`CH`), easting and northing.
GRID = re.compile(
    rf"(?<![A-Za-z0-9])(?:\d{{1,2}}[C-X][  ]?)?[A-Z]{{2}}[  ]?(?:{_PAIRS})(?![A-Za-z0-9])"
)
TOKEN = re.compile(r"(?<![A-Za-z0-9])GRID-\d{3}(?!\d)")


class GridMask:
    """`mask(text)` before a model sees it, `unmask(text)` on what it answers."""

    def __init__(self) -> None:
        self._token_of: dict[str, str] = {}
        self._grid_of: dict[str, str] = {}

    def _token(self, match: re.Match[str]) -> str:
        grid = match.group(0)
        key = grid.replace(" ", " ")
        if key not in self._token_of:
            token = f"GRID-{len(self._token_of) + 1:03d}"
            self._token_of[key], self._grid_of[token] = token, grid
        return self._token_of[key]

    def mask(self, text: str) -> str:
        return GRID.sub(self._token, text) if text else text

    def unmask(self, text: str) -> str:
        if not text:
            return text
        return TOKEN.sub(lambda m: self._grid_of.get(m.group(0), m.group(0)), text)

    def mask_value(self, value: Any) -> Any:
        """Every string inside a JSON-like value, masked (tool arguments and results)."""
        return _each_string(value, self.mask)

    def unmask_value(self, value: Any) -> Any:
        return _each_string(value, self.unmask)


def _each_string(value: Any, change: Any) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {key: _each_string(item, change) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_each_string(item, change) for item in value]
    return value


__all__ = ["GRID", "TOKEN", "GridMask"]
