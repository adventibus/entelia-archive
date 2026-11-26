"""Grid references never reach a model: they go out as tokens and come back as written.

What must hold: a reference gets the same token every time in one mask, in the order first met;
a token the mask never issued stays as it is; JSON values are masked string by string. (That an
agentic agent's model sees only tokens is `test_agentic.py`.)
"""

from __future__ import annotations

from command_framework.grid_mask import GridMask


def test_the_mask_round_trips_and_keeps_unknown_tokens():
    mask = GridMask()
    sent = mask.mask("From 52S CH 6376824709 to CH 649392, then 52S CH 6376824709 again.")
    assert sent == "From GRID-001 to GRID-002, then GRID-001 again."
    assert mask.unmask("Hold GRID-002; avoid GRID-009.") == "Hold CH 649392; avoid GRID-009."
    assert mask.mask_value({"at": ["CH 1234 5678"], "n": 3}) == {"at": ["GRID-003"], "n": 3}
