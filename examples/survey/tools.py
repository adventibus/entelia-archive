"""The survey sample's tool: a site measurement. Deterministic (the same site always measures
the same), and read-only, so the runtime may run it again after a crash."""

from __future__ import annotations

import hashlib

from entelia import tool


@tool(name="survey.measure", policy="read_only")
async def measure(site: str) -> dict:
    """Measure a site: a condition score (0 to 100) and the class it falls in."""
    digest = hashlib.sha256(site.encode()).digest()
    score = digest[0] * 100 // 255
    grade = "good" if score >= 60 else "fair" if score >= 30 else "poor"
    return {"site": site, "score": score, "grade": grade}
