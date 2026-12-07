"""Desktop widget showing AI plan usage limits (PyQt5 on Windows 11).

Run directly as:
    python widget.py [--demo]
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
import getpass
import hashlib
import json
import logging
import logging.handlers
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, Callable

# Allow running directly as a script (`python widget.py [--demo]`).
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

try:
    import winreg
except ImportError:
    winreg = None  # type: ignore[assignment]

from PyQt5.QtCore import (
    QObject, QPoint, QPointF, QRect, QRectF, QRunnable, Qt, QThreadPool, QTimer, QUrl, pyqtSignal,
)
from PyQt5.QtGui import (
    QColor, QDesktopServices, QFont, QFontMetrics, QGuiApplication, QIcon, QPainter, QPainterPath,
    QPen, QPixmap,
)
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from PyQt5.QtWidgets import (
    QAction, QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton, QSizePolicy,
    QSystemTrayIcon, QVBoxLayout, QWidget,
)

import autostart
import demo_data
import readers
from version import VERSION

logger = logging.getLogger("usage_widget")

APP_TITLE = "AI plan usage"
CARD_WIDTH = 330
CARD_RADIUS = 12.0
SCREEN_MARGIN = 16
BAR_HEIGHT = 6
REFRESH_INTERVAL_MS = 30_000
UI_TICK_VISIBLE_MS = 1_000
UI_TICK_HIDDEN_MS = 15_000
SLEEP_JUMP_SECONDS = 90.0
RESUME_REFRESH_DELAY_MS = 10_000
ALERT_THRESHOLD = 90.0
# Tolerate minor resets_at timestamp jitter between polls; real windows shift by hours/days.
ALERT_RESET_TOLERANCE_S = 300.0
MAX_TOOLTIP_LEN = 127
NO_SERVICES_PLACEHOLDER = (
    "Pick which services to show: right-click here or on the tray icon, then Show services."
)
_MISSING = object()

THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#202020", "border": "#383838", "divider": "#2E2E2E",
        "text": "#F2F2F2", "muted": "#9E9E9E",
        "badge_bg": "#2E2E32", "badge_border": "#424247", "badge_text": "#D4D4D4",
        "track": "#333333", "green": "#3FB950", "amber": "#D29922", "red": "#E5534B", "stale": "#737982",
        "btn_bg": "#2B2B2B", "btn_hover": "#373737", "btn_pressed": "#252525", "btn_border": "#3F3F3F",
        "icon_hover": "#323232", "icon_pressed": "#292929",
    },
    "light": {
        "bg": "#FAFAFA", "border": "#DCDCDC", "divider": "#EAEAEA",
        "text": "#1A1A1A", "muted": "#666666",
        "badge_bg": "#EFEFEF", "badge_border": "#D8D8D8", "badge_text": "#444444",
        "track": "#E4E4E4", "green": "#2DA44E", "amber": "#BF8700", "red": "#CF222E", "stale": "#969BA3",
        "btn_bg": "#F0F0F0", "btn_hover": "#E5E5E5", "btn_pressed": "#DADADA", "btn_border": "#D2D2D2",
        "icon_hover": "#E9E9E9", "icon_pressed": "#DDDDDD",
    },
}


# ---------------------------------------------------------------------------
# Storage, logging and settings
# ---------------------------------------------------------------------------

def get_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    path = (Path(base) if base else Path.home() / "AppData" / "Local") / "usage-widget"
    path.mkdir(parents=True, exist_ok=True)
    return path


def setup_logging() -> None:
    handler = logging.handlers.RotatingFileHandler(
        get_data_dir() / "widget.log", maxBytes=200 * 1024, backupCount=2, encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)

    def _sys_hook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            return
        logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))
        if sys.stderr is not None:  # pythonw.exe has no console / stderr
            sys.__excepthook__(exc_type, exc_value, exc_tb)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        name = args.thread.name if args.thread else "unknown"
        logger.error("Uncaught exception in thread %s", name,
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


class SettingsStore:
    """Loads and atomically saves %LOCALAPPDATA%\\usage-widget\\settings.json."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (get_data_dir() / "settings.json")
        self.pos: tuple[int, int] | None = None
        self.keep_on_top: bool = False
        self.card_visible: bool = True
        self.alerted: dict[str, float | None] = {}
        self.services: dict[str, bool] = {}
        self._load()

    def _load(self) -> None:
        raw: dict[str, Any] | None = None
        can_save = True
        if self.path.is_file():
            try:
                parsed = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    raw = parsed
                else:
                    can_save = False
            except (OSError, ValueError) as exc:
                logger.warning("Could not read settings.json (%s); using defaults", exc)
                can_save = False

        if raw is not None:
            pos = raw.get("pos")
            if (isinstance(pos, list) and len(pos) == 2
                    and all(isinstance(v, (int, float)) for v in pos)):
                self.pos = (int(pos[0]), int(pos[1]))
            if isinstance(raw.get("keep_on_top"), bool):
                self.keep_on_top = raw["keep_on_top"]
            if isinstance(raw.get("card_visible"), bool):
                self.card_visible = raw["card_visible"]
            if isinstance(raw.get("alerted"), dict):
                self.alerted = {
                    k: (float(v) if v is not None else None)
                    for k, v in raw["alerted"].items()
                    if isinstance(k, str) and (v is None or isinstance(v, (int, float)))
                }
            if isinstance(raw.get("services"), dict):
                self.services = {
                    k: v
                    for k, v in raw["services"].items()
                    if isinstance(k, str) and isinstance(v, bool)
                }

        known_ids = [sid for sid, _name in readers.SERVICES]
        missing = [sid for sid in known_ids if sid not in self.services]
        if missing:
            detected = readers.detect()
            for sid in missing:
                self.services[sid] = bool(detected.get(sid, False))
            if can_save:
                self.save()

    def save(self) -> None:
        payload = {
            "pos": list(self.pos) if self.pos is not None else None,
            "keep_on_top": self.keep_on_top,
            "card_visible": self.card_visible,
            "alerted": self.alerted,
            "services": self.services,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, indent=2, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            logger.exception("Failed to save settings.json")


# ---------------------------------------------------------------------------
# Theme, formatting and tray helpers
# ---------------------------------------------------------------------------

def current_theme_name() -> str:
    """Read Windows AppsUseLightTheme; default to dark if unreadable."""
    if winreg is None:
        return "dark"
    try:
        subkey = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(value) == 1 else "dark"
    except (OSError, ValueError, TypeError):
        return "dark"


def make_font(pt: float, weight: int = QFont.Normal) -> QFont:
    font = QFont("Segoe UI")
    font.setPointSizeF(pt)
    font.setWeight(weight)
    return font


def _usage_tier(used: float | None) -> str:
    if used is None:
        return "stale"
    return "red" if used >= 90.0 else ("amber" if used >= 70.0 else "green")


def format_updated_ago(generated_at: float | None, now: float) -> str:
    if generated_at is None:
        return "loading\u2026"
    delta = max(0.0, now - float(generated_at))
    if delta < 60.0:
        return "updated just now"
    if delta < 3600.0:
        return f"updated {int(delta // 60)} min ago"
    if delta < 86400.0:
        return f"updated {int(delta // 3600)}h ago"
    return f"updated {int(delta // 86400)}d ago"


def format_reset_time(resets_at: float, now: float) -> str:
    remaining = resets_at - now
    if remaining < 24 * 3600:
        if remaining < 60:
            return "resets in <1m"
        total_mins = min(23 * 60 + 59, int(math.ceil(remaining / 60.0)))
        hours, mins = divmod(total_mins, 60)
        if hours == 0:
            return f"resets in {mins}m"
        return f"resets in {hours}h" if mins == 0 else f"resets in {hours}h {mins}m"

    dt = datetime.fromtimestamp(resets_at)
    hour12 = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"resets {dt.strftime('%a')} {hour12}:{dt.minute:02d} {ampm}"


def describe_window(window: dict[str, Any], now: float, stale: bool) -> tuple[str, float, str, bool]:
    """Return (right_text, fill_ratio, color_key, muted_text)."""
    if window.get("idle"):
        return "not started", 0.0, "stale", True
    resets_at = window.get("resets_at")
    if resets_at is not None and float(resets_at) <= now:
        return "reset \u00b7 waiting for new reading", 0.0, "stale", True
    used = window.get("used")
    if used is None:
        return "unknown", 0.0, "stale", True

    clamped = max(0.0, min(100.0, float(used)))
    pct = int(round(clamped))
    right = f"{pct}% \u00b7 {format_reset_time(float(resets_at), now)}" if resets_at is not None else f"{pct}%"
    return right, clamped / 100.0, ("stale" if stale else _usage_tier(clamped)), stale


def format_alert_message(name: str, label: str, used: float, resets_at: float | None, now: float) -> str:
    pct = int(round(max(0.0, min(100.0, used))))
    clean = label.strip()
    limit_part = clean if clean.lower().endswith("limit") else (f"{clean} limit" if clean else "limit")
    base = f"{name} {limit_part} {pct}% used"
    return f"{base}, {format_reset_time(resets_at, now)}" if (resets_at is not None and resets_at > now) else base


def highest_ok_usage(snapshot: dict[str, Any] | None, now: float) -> float | None:
    if not snapshot:
        return None
    highest: float | None = None
    for svc in snapshot.get("services") or ():
        if svc.get("status") != "ok":
            continue
        for w in svc.get("windows") or ():
            if w.get("idle") or w.get("used") is None:
                continue
            resets_at = w.get("resets_at")
            if resets_at is not None and float(resets_at) <= now:
                continue
            val = max(0.0, min(100.0, float(w["used"])))
            if highest is None or val > highest:
                highest = val
    return highest


def _is_service_enabled(service: dict[str, Any], enabled: set[str] | frozenset[str]) -> bool:
    sid = str(service.get("id") or "")
    if sid in enabled:
        return True
    if any(sid == entry_id for entry_id, _name in readers.SERVICES):
        return False
    # Sub-entries like "antigravity-3p" belong to their parent selectable service ("antigravity").
    return any(sid.startswith(f"{entry_id}-") for entry_id in enabled)


def _filter_snapshot(snapshot: dict[str, Any], enabled: set[str] | frozenset[str]) -> dict[str, Any]:
    services = [
        s for s in (snapshot.get("services") or ())
        if isinstance(s, dict) and _is_service_enabled(s, enabled)
    ]
    return {**snapshot, "services": services}


def build_tray_tooltip(snapshot: dict[str, Any] | None, now: float, *, any_enabled: bool = True) -> str:
    if not any_enabled:
        return f"{APP_TITLE}\nNo services selected"
    if not snapshot:
        return f"{APP_TITLE}\nLoading\u2026"
    services = snapshot.get("services") or []
    if not services:
        return APP_TITLE

    name_counts: dict[str, int] = {}
    for svc in services:
        n = str(svc.get("name") or "")
        name_counts[n] = name_counts.get(n, 0) + 1

    def _render(compact: bool) -> str:
        lines: list[str] = []
        for svc in services:
            name = str(svc.get("name") or svc.get("id") or "Service")
            detail = str(svc.get("detail") or "").strip()
            label = f"{name} ({detail.split()[0]})" if (not compact and name_counts.get(name, 0) > 1 and detail) else name
            status = svc.get("status")
            if status in ("ok", "stale"):
                parts: list[str] = []
                for w in svc.get("windows") or ():
                    if w.get("idle"):
                        parts.append("-")
                    elif w.get("resets_at") is not None and float(w["resets_at"]) <= now:
                        parts.append("0%")
                    elif w.get("used") is None:
                        parts.append("?")
                    else:
                        parts.append(f"{int(round(max(0.0, min(100.0, float(w['used'])))))}%")
                suffix = ("*" if compact else " (stale)") if status == "stale" else ""
                lines.append(f"{label} {' / '.join(parts) if parts else '-'}{suffix}")
            elif status == "error":
                lines.append(f"{label}: {'err' if compact else 'error'}")
            elif status == "link":
                lines.append(f"{label}: web")
            else:
                lines.append(label)
        return "\n".join(lines)

    for compact in (False, True):
        text = _render(compact)
        if len(text) <= MAX_TOOLTIP_LEN:
            return text
    return text[: MAX_TOOLTIP_LEN - 1] + "\u2026"


def render_tray_icon(highest_used: float | None) -> QIcon:
    """Draw a multi-size circular tray icon with QPainter (no image files)."""
    palette = {"stale": "#808080", "green": "#2DA44E", "amber": "#C9860C", "red": "#D93B34"}
    fill = QColor(palette[_usage_tier(highest_used)])
    text = "" if highest_used is None else str(int(round(highest_used)))

    icon = QIcon()
    for size in (16, 20, 24, 32, 48, 64):
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        margin = 0.5 if size <= 20 else 1.0
        p.setPen(Qt.NoPen)
        p.setBrush(fill)
        p.drawEllipse(QRectF(margin, margin, size - 2 * margin, size - 2 * margin))

        # Only draw the percentage inside the circle when it fits legibly.
        if text:
            min_px = 9
            max_px = max(min_px, int(round(size * 0.58)))
            for px in range(max_px, min_px - 1, -1):
                font = QFont("Segoe UI")
                font.setPixelSize(px)
                font.setWeight(QFont.Bold)
                fm = QFontMetrics(font)
                h = fm.tightBoundingRect(text).height() or fm.capHeight()
                if fm.horizontalAdvance(text) <= size * 0.80 and h <= size * 0.66:
                    p.setFont(font)
                    p.setPen(QColor("#FFFFFF"))
                    p.drawText(QRectF(0, 0, size, size), Qt.AlignCenter, text)
                    break
        p.end()
        icon.addPixmap(pm)
    return icon


def _open_https_url(url: str) -> None:
    if isinstance(url, str) and url.startswith("https://"):
        qurl = QUrl(url)
        if qurl.isValid() and qurl.scheme().lower() == "https":
            QDesktopServices.openUrl(qurl)


def _make_label(
    text: str, pt: float, weight: int = QFont.Normal, name: str = "primary",
    align: Qt.AlignmentFlag | None = None, wrap: bool = False,
) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName(name)
    lbl.setFont(make_font(pt, weight))
    if align is not None:
        lbl.setAlignment(align)
    if wrap:
        lbl.setWordWrap(True)
        lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
    return lbl


# ---------------------------------------------------------------------------
# Custom flat widgets
# ---------------------------------------------------------------------------

class RefreshButton(QPushButton):
    """Small flat button with a vector-drawn clockwise refresh arrow."""

    def __init__(self, theme: dict[str, str]) -> None:
        super().__init__()
        self._theme = theme
        self._busy = False
        self.setFixedSize(24, 24)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Refresh now")
        self.setFocusPolicy(Qt.NoFocus)
        self.setAttribute(Qt.WA_Hover, True)

    def apply_theme(self, theme: dict[str, str]) -> None:
        self._theme = theme
        self.update()

    def set_busy(self, busy: bool, queued: bool = False) -> None:
        self._busy = busy
        self.setToolTip("Refresh queued\u2026" if queued else ("Refreshing\u2026" if busy else "Refresh now"))
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self.isDown() or self.underMouse():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(self._theme["icon_pressed" if self.isDown() else "icon_hover"]))
            p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), 5.0, 5.0)

        p.setPen(QPen(QColor(self._theme["muted" if self._busy else "text"]), 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        cx, cy, r = self.width() / 2.0, self.height() / 2.0, 5.2
        # Sweep 295 deg clockwise from 3 o'clock (0 deg) to ~1 o'clock (+65 deg).
        p.drawArc(QRectF(cx - r, cy - r, 2 * r, 2 * r), 0, -295 * 16)
        theta = math.radians(65.0)
        tip = QPointF(cx + r * math.cos(theta), cy - r * math.sin(theta))
        fx, fy = math.sin(theta), math.cos(theta)     # clockwise tangent
        nx, ny = math.cos(theta), -math.sin(theta)    # outward normal
        wing = 3.2
        p.drawLine(tip, QPointF(tip.x() + wing * (-0.75 * fx + 0.65 * nx), tip.y() + wing * (-0.75 * fy + 0.65 * ny)))
        p.drawLine(tip, QPointF(tip.x() + wing * (-0.75 * fx - 0.65 * nx), tip.y() + wing * (-0.75 * fy - 0.65 * ny)))
        p.end()


class MenuButton(QPushButton):
    """Small flat button with a vector-drawn horizontal ellipsis (\u22ef)."""

    def __init__(self, theme: dict[str, str]) -> None:
        super().__init__()
        self._theme = theme
        self.setFixedSize(24, 24)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Menu")
        self.setFocusPolicy(Qt.NoFocus)
        self.setAttribute(Qt.WA_Hover, True)

    def apply_theme(self, theme: dict[str, str]) -> None:
        self._theme = theme
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self.isDown() or self.underMouse():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(self._theme["icon_pressed" if self.isDown() else "icon_hover"]))
            p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), 5.0, 5.0)

        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self._theme["text"]))
        cx, cy, r, step = self.width() / 2.0, self.height() / 2.0, 1.3, 4.4
        for dx in (-step, 0.0, step):
            p.drawEllipse(QRectF(cx + dx - r, cy - r, 2 * r, 2 * r))
        p.end()


class UsageBar(QWidget):
    """6 px flat rounded usage bar."""

    def __init__(self) -> None:
        super().__init__()
        self._ratio = 0.0
        self._track = QColor("#333333")
        self._fill = QColor("#3FB950")
        self.setFixedHeight(BAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_state(self, ratio: float, track_hex: str, fill_hex: str) -> None:
        clamped = max(0.0, min(1.0, ratio))
        track, fill = QColor(track_hex), QColor(fill_hex)
        if clamped != self._ratio or track != self._track or fill != self._fill:
            self._ratio, self._track, self._fill = clamped, track, fill
            self.update()

    def paintEvent(self, event) -> None:
        w, h = float(self.width()), float(self.height())
        if w <= 0 or h <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        radius = h / 2.0
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0.0, 0.0, w, h), radius, radius)
        p.setPen(Qt.NoPen)
        p.setBrush(self._track)
        p.drawPath(clip)
        if self._ratio > 0.0:
            p.setClipPath(clip)
            p.setBrush(self._fill)
            p.drawRoundedRect(QRectF(0.0, 0.0, min(w, max(h * 0.65, w * self._ratio)), h), radius, radius)
        p.end()


class WindowRow(QWidget):
    """One limit row: label left, percentage + countdown right, 6 px bar below."""

    def __init__(self, window: dict[str, Any], stale: bool, theme: dict[str, str], now: float) -> None:
        super().__init__()
        self._window = window
        self._stale = stale
        self._theme = theme

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        self._label = _make_label(str(window.get("label") or ""), 8.5)
        self._label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        self._right = _make_label("", 8.5, align=Qt.AlignRight | Qt.AlignVCenter)
        self._right.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        top.addWidget(self._label)
        top.addWidget(self._right)

        self._bar = UsageBar()
        layout.addLayout(top)
        layout.addWidget(self._bar)
        self.refresh_time(now)

    def apply_theme(self, theme: dict[str, str], now: float) -> None:
        self._theme = theme
        self.refresh_time(now)

    def refresh_time(self, now: float) -> None:
        text, ratio, color_key, muted = describe_window(self._window, now, self._stale)
        if self._right.text() != text:
            self._right.setText(text)
        target_name = "muted" if muted else "primary"
        if self._right.objectName() != target_name:
            self._right.setObjectName(target_name)
            self._right.style().unpolish(self._right)
            self._right.style().polish(self._right)
            self._right.update()
        self._bar.set_state(ratio, self._theme["track"], self._theme[color_key])


class ServiceSection(QWidget):
    """One service block: header (name, detail, badge) plus rows, message or link."""

    def __init__(self, service: dict[str, Any], theme: dict[str, str], now: float) -> None:
        super().__init__()
        self._rows: list[WindowRow] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        name_lbl = _make_label(str(service.get("name") or service.get("id") or ""), 9.5, QFont.Medium)
        name_lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        header.addWidget(name_lbl)
        if service.get("detail"):
            header.addWidget(_make_label(str(service["detail"]), 8.5, name="muted"))
        header.addStretch(1)
        if service.get("badge"):
            badge = _make_label(str(service["badge"]), 7.5, QFont.Medium, name="badge")
            badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            header.addWidget(badge)
        layout.addLayout(header)

        status = str(service.get("status") or "error")
        msg_raw = service.get("message")
        if status in ("stale", "error", "link"):
            msg = str(msg_raw) if msg_raw else ("Unavailable" if status == "error" else "")
            if msg:
                layout.addWidget(_make_label(msg, 8.0, name="muted", wrap=True))

        if status in ("ok", "stale"):
            for w in service.get("windows") or ():
                if isinstance(w, dict):
                    row = WindowRow(w, stale=(status == "stale"), theme=theme, now=now)
                    self._rows.append(row)
                    layout.addWidget(row)
        elif status == "link":
            link = service.get("link")
            btn = QPushButton("Open usage page")
            btn.setObjectName("linkBtn")
            btn.setFont(make_font(8.5))
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            if isinstance(link, str) and link.startswith("https://"):
                btn.clicked.connect(lambda _checked=False, url=link: _open_https_url(url))
            else:
                btn.setEnabled(False)
            layout.addWidget(btn, 0, Qt.AlignLeft)

    def apply_theme(self, theme: dict[str, str], now: float) -> None:
        for row in self._rows:
            row.apply_theme(theme, now)

    def refresh_time(self, now: float) -> None:
        for row in self._rows:
            row.refresh_time(now)


# ---------------------------------------------------------------------------
# Background worker and single-instance IPC
# ---------------------------------------------------------------------------

class _WorkerSignals(QObject):
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)


class _Worker(QRunnable):
    """Runs a callable in QThreadPool and delivers its result or error via Qt signals."""

    def __init__(self, fn: Callable[[], Any], label: str) -> None:
        super().__init__()
        self.setAutoDelete(False)  # Caller retains reference until signal delivery.
        self._fn = fn
        self._label = label
        self.signals = _WorkerSignals()

    def run(self) -> None:
        try:
            try:
                result = self._fn()
            except Exception as exc:
                logger.exception("%s failed", self._label)
                self.signals.failed.emit(str(exc))
                return
            self.signals.succeeded.emit(result)
        except RuntimeError:
            # The widget let go of this worker while it ran (the app is quitting); nobody is listening.
            logger.debug("%s finished after its receiver was gone", self._label)


def _instance_server_name() -> str:
    identity = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser()}"
    return f"usage-widget-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:16]}"


def notify_existing_instance(server_name: str) -> bool:
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if not sock.waitForConnected(400):
        return False
    sock.write(b"SHOW\n")
    sock.flush()
    sock.waitForBytesWritten(400)
    sock.disconnectFromServer()
    return True


class SingleInstanceServer(QObject):
    showRequested = pyqtSignal()

    def __init__(self, server_name: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.UserAccessOption)
        self._server.newConnection.connect(self._on_connection)
        QLocalServer.removeServer(server_name)
        if not self._server.listen(server_name):
            logger.warning("Could not listen on local server %s: %s", server_name, self._server.errorString())

    def _on_connection(self) -> None:
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            if sock is None:
                continue
            handled = [False]

            def _read(s: QLocalSocket = sock, flag: list[bool] = handled) -> None:
                if flag[0]:
                    return
                if b"SHOW" in s.readAll().data():
                    flag[0] = True
                    self.showRequested.emit()
                s.disconnectFromServer()

            sock.readyRead.connect(_read)
            sock.disconnected.connect(sock.deleteLater)
            if sock.bytesAvailable() > 0:
                _read()

    def close(self) -> None:
        self._server.close()


# ---------------------------------------------------------------------------
# Main widget: frameless card, tray icon, refresh loop and alerts
# ---------------------------------------------------------------------------

class UsageWidget(QWidget):
    """Frameless translucent desktop card plus tray icon, refresh loop and alerts."""

    def __init__(self, app: QApplication, hub: Any, server: SingleInstanceServer) -> None:
        super().__init__(None)
        self._app = app
        self._hub = hub
        self._server = server
        self._settings = SettingsStore()
        self._theme_name = current_theme_name()
        self._theme = THEMES[self._theme_name]

        self._snapshot: dict[str, Any] | None = None
        self._generated_at: float | None = None
        self._sections: list[ServiceSection] = []
        self._drag_offset: QPoint | None = None
        self._drag_moved = False

        self._refresh_in_flight = False
        self._pending_refresh = False
        self._pending_force_refresh = False
        self._active_snapshot_worker: _Worker | None = None
        self._active_autostart_worker: _Worker | None = None
        self._shutting_down = False
        self._last_wall_time = time.time()
        self._last_tray_state: tuple[int | None, str, str] = (None, "", "")

        # Window setup: frameless, translucent, no taskbar entry, not on top by default.
        flags = Qt.FramelessWindowHint | Qt.Tool
        if self._settings.keep_on_top:
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowTitle(APP_TITLE)
        self.setFixedWidth(CARD_WIDTH)

        # Shared context menu for tray icon, card right-click and card menu button (unparented
        # so hiding the card or toggling WindowStaysOnTopHint never affects the tray menu).
        self._menu = QMenu()
        self._menu.aboutToShow.connect(self._sync_menu_state)
        self._toggle_action = self._add_action("Hide card", self.toggle_card)
        self._add_action("Refresh now", lambda: self.request_refresh(force=True))
        self._menu.addSeparator()
        self._services_menu = self._menu.addMenu("Show services")
        self._service_actions: dict[str, QAction] = {}
        for sid, label in readers.SERVICES:
            self._service_actions[sid] = self._add_action(
                label,
                lambda checked=False, s=sid: self._on_service_toggled(s, checked),
                checkable=True,
                checked=self._settings.services.get(sid, False),
                menu=self._services_menu,
            )
        self._on_top_action = self._add_action(
            "Keep on top", self._on_keep_on_top_toggled, checkable=True, checked=self._settings.keep_on_top,
        )
        self._autostart_action = self._add_action(
            "Start with Windows", self._on_autostart_toggled, checkable=True, checked=autostart.is_enabled(),
        )
        self._menu.addSeparator()
        version_action = self._menu.addAction(f"AI Usage Widget {VERSION}")
        version_action.setEnabled(False)
        self._add_action("Quit", self.quit_app)

        # Card layout: header + divider + service body.
        self._root_layout = QVBoxLayout(self)
        self._root_layout.setContentsMargins(14, 12, 14, 14)
        self._root_layout.setSpacing(10)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        title = _make_label(APP_TITLE, 10.0, QFont.DemiBold)
        title.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        self._updated_label = _make_label("loading\u2026", 8.0, name="muted", align=Qt.AlignRight | Qt.AlignVCenter)
        self._updated_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._refresh_btn = RefreshButton(self._theme)
        self._refresh_btn.clicked.connect(lambda: self.request_refresh(force=True))
        self._menu_btn = MenuButton(self._theme)
        self._menu_btn.clicked.connect(self._open_menu)
        header.addWidget(title)
        header.addWidget(self._updated_label)
        header.addWidget(self._refresh_btn)
        header.addWidget(self._menu_btn)
        self._root_layout.addLayout(header)
        self._root_layout.addWidget(self._make_divider())

        self._body_layout = QVBoxLayout()
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(10)
        self._root_layout.addLayout(self._body_layout)

        if self._enabled_services():
            self._show_placeholder("Loading usage data\u2026")
        else:
            self._updated_label.setText("")
            self._show_placeholder(NO_SERVICES_PLACEHOLDER)
        self._apply_theme(self._theme_name, time.time())
        self._fit_height()
        self.ensure_on_screen()

        # Tray icon (parented to app so card HWND recreation never affects it).
        self._tray = QSystemTrayIcon(app)
        self._tray.setContextMenu(self._menu)
        self._tray.activated.connect(lambda r: self.toggle_card() if r == QSystemTrayIcon.Trigger else None)
        self._update_tray(time.time())
        if not QSystemTrayIcon.isSystemTrayAvailable():
            logger.warning("System tray is not available at startup")
        self._tray.show()

        self._app.screenRemoved.connect(lambda _s: QTimer.singleShot(0, self.ensure_on_screen))
        self._server.showRequested.connect(self.show_card)

        # Timers: 30s hub refresh, UI countdown/clock-jump timer, and resume delay timer.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(REFRESH_INTERVAL_MS)
        self._refresh_timer.timeout.connect(lambda: self.request_refresh(force=False))
        self._refresh_timer.start()

        self._ui_timer = QTimer(self)
        self._ui_timer.timeout.connect(self._on_ui_tick)

        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        self._resume_timer.setInterval(RESUME_REFRESH_DELAY_MS)
        self._resume_timer.timeout.connect(lambda: self.request_refresh(force=True))

        if self._settings.card_visible:
            self.show()
            self._ui_timer.start(UI_TICK_VISIBLE_MS)
        else:
            self._ui_timer.start(UI_TICK_HIDDEN_MS)

        QTimer.singleShot(0, lambda: self.request_refresh(force=False))

    # -- Menu and visibility -------------------------------------------------

    def _add_action(
        self, text: str, slot, checkable: bool = False, checked: bool = False, menu: QMenu | None = None,
    ) -> QAction:
        target = self._menu if menu is None else menu
        action = QAction(text, target)
        action.setCheckable(checkable)
        if checkable:
            action.setChecked(checked)
        action.triggered.connect(slot)
        target.addAction(action)
        return action

    def _enabled_services(self) -> set[str]:
        return {sid for sid, _name in readers.SERVICES if self._settings.services.get(sid, False)}

    def _open_menu(self) -> None:
        self._menu.exec_(self._menu_btn.mapToGlobal(QPoint(0, self._menu_btn.height())))
        if not self._shutting_down:
            self._menu_btn.update()

    def _sync_menu_state(self) -> None:
        self._toggle_action.setText("Hide card" if self.isVisible() else "Show card")
        for sid, action in self._service_actions.items():
            action.setChecked(self._settings.services.get(sid, False))
        self._on_top_action.setChecked(self._settings.keep_on_top)
        if self._active_autostart_worker is None:
            self._autostart_action.setChecked(autostart.is_enabled())

    def _on_service_toggled(self, service_id: str, checked: bool) -> None:
        enabled_flag = bool(checked)
        self._settings.services[service_id] = enabled_flag
        self._settings.save()

        now = time.time()
        enabled = self._enabled_services()
        if not enabled:
            self._show_no_services_state(now)
            return

        if enabled_flag:
            if not (self._snapshot and self._snapshot.get("services")):
                self._snapshot = None
                self._generated_at = None
                self._show_placeholder("Loading usage data\u2026")
                self._refresh_time_labels(now)
                self._fit_height()
                self.ensure_on_screen()
                self._update_tray(now)
            self.request_refresh(force=False, queue=True)
            return

        if self._snapshot is not None:
            filtered = _filter_snapshot(self._snapshot, enabled)
            if filtered["services"]:
                self._snapshot = filtered
                self._render_sections(filtered["services"], now)
                self._refresh_time_labels(now)
                self._fit_height()
                self.ensure_on_screen()
                self._update_tray(now)
            else:
                self._snapshot = None
                self._generated_at = None
                self._show_placeholder("Loading usage data\u2026")
                self._refresh_time_labels(now)
                self._fit_height()
                self.ensure_on_screen()
                self._update_tray(now)
                self.request_refresh(force=False, queue=True)

    def show_card(self) -> None:
        self._check_theme_change()
        self.ensure_on_screen()
        self._refresh_time_labels(time.time())
        self.show()
        self.raise_()
        self.activateWindow()
        self._ui_timer.setInterval(UI_TICK_VISIBLE_MS)
        if not self._settings.card_visible:
            self._settings.card_visible = True
            self._settings.save()

    def hide_card(self) -> None:
        self.hide()
        self._ui_timer.setInterval(UI_TICK_HIDDEN_MS)
        if self._settings.card_visible:
            self._settings.card_visible = False
            self._settings.save()

    def toggle_card(self) -> None:
        self.hide_card() if self.isVisible() else self.show_card()

    def _on_keep_on_top_toggled(self, checked: bool) -> None:
        on_top = bool(checked)
        self._settings.keep_on_top = on_top
        self._settings.save()
        if bool(self.windowFlags() & Qt.WindowStaysOnTopHint) == on_top:
            return
        was_visible, pos = self.isVisible(), self.pos()
        # Changing window flags hides a Qt5 window, so restore position and visibility.
        self.setWindowFlag(Qt.WindowStaysOnTopHint, on_top)
        self.move(pos)
        if was_visible:
            self.show()
            self.raise_()

    def _on_autostart_toggled(self, checked: bool) -> None:
        if self._active_autostart_worker is not None:
            return
        desired = bool(checked)
        self._autostart_action.setEnabled(False)
        worker = _Worker(autostart.enable if desired else autostart.disable, f"autostart({desired})")
        worker.signals.succeeded.connect(lambda ok, d=desired: self._on_autostart_done(d, bool(ok)))
        worker.signals.failed.connect(lambda _err, d=desired: self._on_autostart_done(d, False))
        self._active_autostart_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_autostart_done(self, desired: bool, ok: bool) -> None:
        self._active_autostart_worker = None
        if self._shutting_down:
            return
        self._autostart_action.setEnabled(True)
        self._autostart_action.setChecked(autostart.is_enabled())
        if not ok:
            verb = "enable" if desired else "disable"
            self._tray.showMessage(APP_TITLE, f"Could not {verb} 'Start with Windows'.", QSystemTrayIcon.Warning, 5000)

    # -- Layout, theme and positioning --------------------------------------

    @staticmethod
    def _make_divider() -> QFrame:
        line = QFrame()
        line.setObjectName("divider")
        line.setFrameShape(QFrame.HLine)
        line.setFixedHeight(1)
        return line

    def _clear_body(self) -> None:
        self._sections.clear()
        while self._body_layout.count():
            widget = self._body_layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def _show_placeholder(self, text: str) -> None:
        self._clear_body()
        self._body_layout.addWidget(_make_label(text, 8.5, name="muted", wrap=True))

    def _render_sections(self, services: list[dict[str, Any]], now: float) -> None:
        self._clear_body()
        for idx, svc in enumerate(services):
            if idx > 0:
                self._body_layout.addWidget(self._make_divider())
            section = ServiceSection(svc, self._theme, now)
            self._sections.append(section)
            self._body_layout.addWidget(section)

    def _show_no_services_state(self, now: float) -> None:
        self._snapshot = None
        self._generated_at = None
        self._pending_refresh = False
        self._pending_force_refresh = False
        if self._refresh_in_flight:
            self._refresh_btn.set_busy(busy=True, queued=False)
        self._show_placeholder(NO_SERVICES_PLACEHOLDER)
        self._refresh_time_labels(now)
        self._fit_height()
        self.ensure_on_screen()
        self._update_tray(now)

    def _apply_theme(self, theme_name: str, now: float) -> None:
        self._theme_name = theme_name
        t = THEMES[theme_name]
        self._theme = t
        # Style child elements via QSS while painting the rounded card surface in paintEvent.
        self.setStyleSheet(
            f"QLabel#primary {{ color: {t['text']}; background: transparent; }}"
            f"QLabel#muted {{ color: {t['muted']}; background: transparent; }}"
            f"QLabel#badge {{ color: {t['badge_text']}; background-color: {t['badge_bg']};"
            f"  border: 1px solid {t['badge_border']}; border-radius: 7px; padding: 1px 7px; }}"
            f"QFrame#divider {{ background-color: {t['divider']}; border: none; }}"
            f"QPushButton#linkBtn {{ color: {t['text']}; background-color: {t['btn_bg']};"
            f"  border: 1px solid {t['btn_border']}; border-radius: 5px; padding: 4px 10px; }}"
            f"QPushButton#linkBtn:hover {{ background-color: {t['btn_hover']}; }}"
            f"QPushButton#linkBtn:pressed {{ background-color: {t['btn_pressed']}; }}"
            f"QPushButton#linkBtn:disabled {{ color: {t['muted']}; }}"
        )
        self._refresh_btn.apply_theme(t)
        self._menu_btn.apply_theme(t)
        for section in self._sections:
            section.apply_theme(t, now)
        self.update()

    def _check_theme_change(self) -> None:
        name = current_theme_name()
        if name != self._theme_name:
            self._apply_theme(name, time.time())

    def _fit_height(self) -> None:
        # Widgets added to a visible window are shown only by a queued event, so the layout would
        # still treat new rows as hidden and size the card to its header alone. Show them now.
        for i in range(self._body_layout.count()):
            child = self._body_layout.itemAt(i).widget()
            if child is not None and not child.testAttribute(Qt.WA_WState_ExplicitShowHide):
                child.show()
        self._root_layout.invalidate()
        self._root_layout.activate()
        h = (self._root_layout.heightForWidth(CARD_WIDTH)
             if self._root_layout.hasHeightForWidth() else self._root_layout.sizeHint().height())
        self.setFixedSize(CARD_WIDTH, max(h, self._root_layout.minimumSize().height(), 64))

    def _default_position(self) -> QPoint:
        screen = QGuiApplication.primaryScreen() or (QGuiApplication.screens()[0] if QGuiApplication.screens() else None)
        if screen is None:
            return QPoint(SCREEN_MARGIN, SCREEN_MARGIN)
        avail = screen.availableGeometry()
        return QPoint(
            max(avail.x(), avail.x() + avail.width() - self.width() - SCREEN_MARGIN),
            max(avail.y(), avail.y() + avail.height() - self.height() - SCREEN_MARGIN),
        )

    def ensure_on_screen(self) -> None:
        if self._settings.pos is not None:
            cand = QPoint(self._settings.pos[0], self._settings.pos[1])
            screen = QGuiApplication.screenAt(cand + QPoint(min(self.width(), CARD_WIDTH) // 2, 8))
            if screen is not None:
                # Clamp to that display without forgetting the saved spot, so a card that grows near
                # the bottom edge moves up on the same display instead of jumping to another one.
                avail = screen.availableGeometry()
                x = max(avail.left(), min(cand.x(), avail.right() + 1 - self.width()))
                y = max(avail.top(), min(cand.y(), avail.bottom() + 1 - self.height()))
                target = QPoint(x, y)
                if self.pos() != target:
                    self.move(target)
                return
        default_pos = self._default_position()
        if self.pos() != default_pos:
            self.move(default_pos)

    def _refresh_time_labels(self, now: float) -> None:
        text = format_updated_ago(self._generated_at, now) if self._enabled_services() else ""
        if self._updated_label.text() != text:
            self._updated_label.setText(text)
        for section in self._sections:
            section.refresh_time(now)

    # -- Refresh loop, tray updates and alerts -------------------------------

    def request_refresh(self, force: bool = False, queue: bool = False) -> None:
        if self._shutting_down:
            return
        enabled = frozenset(self._enabled_services())
        if not enabled:
            self._pending_refresh = False
            self._pending_force_refresh = False
            if self._refresh_in_flight:
                self._refresh_btn.set_busy(busy=True, queued=False)
            return
        if self._refresh_in_flight:
            if force or queue:
                self._pending_refresh = True
                if force:
                    self._pending_force_refresh = True
                self._refresh_btn.set_busy(busy=True, queued=True)
            return

        self._refresh_in_flight = True
        self._pending_refresh = False
        self._pending_force_refresh = False
        self._refresh_btn.set_busy(busy=True, queued=False)

        def _fetch() -> dict[str, Any]:
            result = self._hub.snapshot(force=force, enabled=enabled)
            if not isinstance(result, dict):
                raise TypeError(f"Expected dict from snapshot(), got {type(result).__name__}")
            return result

        worker = _Worker(_fetch, f"hub.snapshot(force={force}, enabled={sorted(enabled)})")
        worker.signals.succeeded.connect(self._on_snapshot_finished)
        worker.signals.failed.connect(self._on_snapshot_failed)
        self._active_snapshot_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _finish_refresh_cycle(self) -> None:
        self._refresh_in_flight = False
        self._active_snapshot_worker = None
        self._refresh_btn.set_busy(busy=False, queued=False)
        if not self._shutting_down and self._pending_refresh:
            force = self._pending_force_refresh
            self._pending_refresh = False
            self._pending_force_refresh = False
            self.request_refresh(force=force)

    def _on_snapshot_finished(self, snapshot: Any) -> None:
        if self._shutting_down:
            self._active_snapshot_worker = None
            return
        try:
            self._show_snapshot(snapshot)
        except Exception:
            logger.exception("Could not show the new reading")
        finally:
            self._finish_refresh_cycle()

    def _show_snapshot(self, snapshot: Any) -> None:
        now = time.time()
        self._check_theme_change()
        enabled = self._enabled_services()
        if not enabled:
            self._show_no_services_state(now)
            return

        filtered = _filter_snapshot(snapshot, enabled)
        services = filtered["services"]
        if not services and self._pending_refresh:
            self._snapshot = None
            self._generated_at = None
            self._show_placeholder("Loading usage data\u2026")
            self._refresh_time_labels(now)
            self._fit_height()
            self.ensure_on_screen()
            self._update_tray(now)
            return

        self._snapshot = filtered
        gen = filtered.get("generated_at")
        self._generated_at = float(gen) if isinstance(gen, (int, float)) else now

        if not services:
            self._show_placeholder("No usage numbers yet for the services you chose.")
        else:
            self._render_sections(services, now)

        self._refresh_time_labels(now)
        self._fit_height()
        self.ensure_on_screen()
        self._update_tray(now)
        self._check_alerts(filtered, now)

    def _on_snapshot_failed(self, err: str) -> None:
        if self._shutting_down:
            self._active_snapshot_worker = None
            return
        if self._enabled_services() and self._generated_at is None:
            self._show_placeholder(f"Failed to read usage: {err}")
            self._fit_height()
            self.ensure_on_screen()
        self._finish_refresh_cycle()

    def _on_ui_tick(self) -> None:
        if self._shutting_down:
            return
        now = time.time()
        jump = now - self._last_wall_time
        self._last_wall_time = now
        if jump > SLEEP_JUMP_SECONDS:
            logger.info("Wall clock jumped by %.1fs; forcing refresh in 10s", jump)
            self._resume_timer.start()
        if self.isVisible():
            self._refresh_time_labels(now)
        if self._snapshot is not None:
            self._update_tray(now)

    def _update_tray(self, now: float) -> None:
        any_enabled = bool(self._enabled_services())
        snapshot = self._snapshot if any_enabled else None
        highest = highest_ok_usage(snapshot, now)
        rounded = int(round(highest)) if highest is not None else None
        tier = _usage_tier(highest)
        tooltip = build_tray_tooltip(snapshot, now, any_enabled=any_enabled)
        state = (rounded, tier, tooltip)
        if state == self._last_tray_state and not self._tray.icon().isNull():
            return
        if (rounded, tier) != self._last_tray_state[:2] or self._tray.icon().isNull():
            self._tray.setIcon(render_tray_icon(highest))
        if tooltip != self._last_tray_state[2]:
            self._tray.setToolTip(tooltip)
        self._last_tray_state = state

    def _check_alerts(self, snapshot: dict[str, Any], now: float) -> None:
        messages: list[str] = []
        changed = False
        for svc in snapshot.get("services") or ():
            if not isinstance(svc, dict) or svc.get("status") != "ok":
                continue
            sid = str(svc.get("id") or svc.get("name") or "")
            sname = str(svc.get("name") or sid)
            for w in svc.get("windows") or ():
                if not isinstance(w, dict) or w.get("idle") or w.get("used") is None:
                    continue
                used = float(w["used"])
                if used < ALERT_THRESHOLD:
                    continue
                resets_val = float(w["resets_at"]) if w.get("resets_at") is not None else None
                if resets_val is not None and resets_val <= now:
                    continue

                label = str(w.get("label") or "")
                key = f"{sid}|{label}"
                prev = self._settings.alerted.get(key, _MISSING)
                if prev is not _MISSING:
                    if prev is None and resets_val is None:
                        continue
                    if (prev is not None and resets_val is not None
                            and abs(float(prev) - resets_val) <= ALERT_RESET_TOLERANCE_S):
                        continue

                self._settings.alerted[key] = float(int(round(resets_val))) if resets_val is not None else None
                changed = True
                messages.append(format_alert_message(sname, label, used, resets_val, now))

        if changed:
            self._settings.save()
        if messages:
            self._tray.showMessage(APP_TITLE, "\n".join(messages), QSystemTrayIcon.Warning, 8000)

    def quit_app(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._refresh_timer.stop()
        self._ui_timer.stop()
        self._resume_timer.stop()
        self.hide()
        self._tray.hide()
        self._menu.deleteLater()
        self._server.close()
        QThreadPool.globalInstance().clear()
        QThreadPool.globalInstance().waitForDone(2000)
        self._app.quit()

    # -- Qt painting and mouse events ----------------------------------------

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setBrush(QColor(self._theme["bg"]))
        p.setPen(QPen(QColor(self._theme["border"]), 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), CARD_RADIUS, CARD_RADIUS)
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()
            self._drag_moved = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            target = event.globalPos() - self._drag_offset
            if target != self.pos():
                self.move(target)
                self._drag_moved = True
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            if self._drag_moved:
                self._drag_moved = False
                pos = self.pos()
                self._settings.pos = (pos.x(), pos.y())
                self._settings.save()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        self._menu.exec_(event.globalPos())
        event.accept()


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description="AI plan usage desktop widget")
    parser.add_argument("--demo", action="store_true", help="Use DemoHub sample data")
    args, qt_args = parser.parse_known_args(sys.argv[1:] if argv is None else argv)

    # High-DPI attributes must be set before constructing QApplication.
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    if hasattr(Qt, "HighDpiScaleFactorRoundingPolicy"):
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("usage-widget")
    app.setQuitOnLastWindowClosed(False)

    server_name = _instance_server_name()
    # A named mutex decides which copy runs, even when two start at the same moment.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    mutex = kernel32.CreateMutexW(None, False, "Local\\" + server_name)
    if mutex and ctypes.get_last_error() == 183:          # ERROR_ALREADY_EXISTS
        for _attempt in range(10):                         # the other copy may still be starting
            if notify_existing_instance(server_name):
                break
            time.sleep(0.3)
        logger.info("Another copy is running; asked it to show itself and exiting")
        return 0

    server = SingleInstanceServer(server_name, app)
    hub = demo_data.DemoHub() if args.demo else readers.UsageHub()
    logger.info("Starting widget (demo=%s)", args.demo)

    widget = UsageWidget(app, hub, server)
    app._usage_widget = widget  # type: ignore[attr-defined]
    app._instance_mutex = mutex  # type: ignore[attr-defined]  # held until the process ends
    threading.Thread(target=autostart.refresh, name="autostart-refresh", daemon=True).start()
    code = app.exec_()
    if QThreadPool.globalInstance().activeThreadCount():
        # A reader is still waiting on a slow program; don't let it keep this process alive unseen.
        logger.info("Quitting while a reading is still in progress")
        logging.shutdown()
        os._exit(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
