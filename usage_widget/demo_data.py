"""Sample readings for building and testing the widget without touching any account.

`DemoHub.snapshot(force=False, enabled=None)` returns the same shape and honors the same service IDs
as `readers.UsageHub` (see the module docstring of readers.py). Run `widget.py --demo`.
"""
from __future__ import annotations

import time
from collections.abc import Collection


def _snapshot(now: float) -> dict:
    hour = 3600.0
    return {
        "generated_at": now,
        "services": [
            {
                "id": "claude", "name": "Claude", "detail": "Pro",
                "status": "ok", "message": None, "as_of": now - 120,
                "badge": None, "link": None,
                "windows": [
                    {"label": "5-hour", "used": 36.0, "resets_at": now + 1.4 * hour, "idle": False},
                    {"label": "Weekly", "used": 82.0, "resets_at": now + 23 * hour, "idle": False},
                ],
            },
            {
                "id": "codex", "name": "Codex", "detail": "Plus",
                "status": "ok", "message": None, "as_of": now - 40,
                "badge": "2 free resets", "link": None,
                "windows": [
                    {"label": "5-hour", "used": 94.0, "resets_at": now + 3.5 * hour, "idle": False},
                    {"label": "Weekly", "used": 7.0, "resets_at": now + 4.7 * 24 * hour, "idle": False},
                ],
            },
            {
                "id": "antigravity", "name": "Antigravity", "detail": "Gemini models",
                "status": "stale", "message": "Couldn't reach Antigravity; showing the reading from 2:41 PM",
                "as_of": now - 50 * 60,
                "badge": None, "link": None,
                "windows": [
                    {"label": "5-hour", "used": None, "resets_at": None, "idle": True},
                    {"label": "Weekly", "used": 5.0, "resets_at": now + 5.2 * 24 * hour, "idle": False},
                ],
            },
            {
                "id": "antigravity-3p", "name": "Antigravity", "detail": "Claude and GPT models",
                "status": "error", "message": "Signed out of Antigravity", "as_of": None,
                "badge": None, "link": None,
                "windows": [],
            },
            {
                "id": "cursor", "name": "Cursor", "detail": None,
                "status": "link", "message": "Cursor shares no usage figures with other apps",
                "as_of": None, "badge": None, "link": "https://cursor.com/dashboard?tab=usage",
                "windows": [],
            },
        ],
    }


class DemoHub:
    """Stand-in for readers.UsageHub with fixed sample data; it reads nothing."""

    def snapshot(self, force: bool = False, enabled: Collection[str] | None = None) -> dict:
        time.sleep(0.3)   # the real hub can take a few seconds; the UI must not freeze meanwhile
        snapshot = _snapshot(time.time())
        if enabled is not None:
            snapshot["services"] = [
                service for service in snapshot["services"]
                if service["id"].removesuffix("-3p") in enabled
            ]
        return snapshot
