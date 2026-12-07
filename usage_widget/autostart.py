"""Starts the widget with Windows through a shortcut in the user's Startup folder (no registry changes)."""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


# FOLDERID_Startup: {B97D20BB-F46A-4C97-BA10-5E3608430854}
_FOLDERID_STARTUP = _GUID(
    0xB97D20BB, 0xF46A, 0x4C97,
    (ctypes.c_ubyte * 8)(0xBA, 0x10, 0x5E, 0x36, 0x08, 0x43, 0x08, 0x54),
)


def _fallback_startup_dir() -> Path:
    base = os.environ.get("APPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Roaming") \
        / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _startup_dir() -> Path:
    """Resolve the user's Startup folder via SHGetKnownFolderPath, falling back to %APPDATA%."""
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is not None:
        try:
            shell32 = win_dll("shell32")
            ole32 = win_dll("ole32")
            sh_get = shell32.SHGetKnownFolderPath
            sh_get.argtypes = [
                ctypes.POINTER(_GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            sh_get.restype = ctypes.c_long
            co_free = ole32.CoTaskMemFree
            co_free.argtypes = [ctypes.c_void_p]
            co_free.restype = None

            ptr = ctypes.c_void_p()
            hr = sh_get(ctypes.byref(_FOLDERID_STARTUP), 0, None, ctypes.byref(ptr))
            try:
                if hr == 0 and ptr.value:
                    resolved = ctypes.wstring_at(ptr.value)
                    if resolved:
                        return Path(resolved)
            finally:
                if ptr.value:
                    co_free(ptr)
        except (OSError, AttributeError):
            pass
    return _fallback_startup_dir()


def _data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "usage-widget"


SHORTCUT = _startup_dir() / "AI usage widget.lnk"
TARGET_RECORD = _data_dir() / "autostart-target.txt"
WIDGET = Path(__file__).resolve().with_name("widget.py")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _pythonw() -> str | None:
    """pythonw.exe beside this Python; None if missing, since python.exe would open a console window."""
    windowless = Path(sys.executable).with_name("pythonw.exe")
    return str(windowless) if windowless.is_file() else None


def _read_recorded_target() -> str | None:
    try:
        text = TARGET_RECORD.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return text or None


def _write_recorded_target(target: str) -> None:
    try:
        TARGET_RECORD.parent.mkdir(parents=True, exist_ok=True)
        TARGET_RECORD.write_text(target, encoding="utf-8")
    except OSError:
        pass


def _remove_recorded_target() -> None:
    try:
        TARGET_RECORD.unlink(missing_ok=True)
    except OSError:
        pass


def _same_target(recorded: str | None, current: str) -> bool:
    if not recorded:
        return False
    return os.path.normcase(os.path.normpath(recorded)) == os.path.normcase(os.path.normpath(current))


def is_enabled() -> bool:
    try:
        return SHORTCUT.is_file()
    except OSError:          # e.g. a redirected Startup folder we may not read
        return False


def enable() -> bool:
    """Creates the Startup shortcut. Returns True on success."""
    def q(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    if getattr(sys, "frozen", False):
        target = sys.executable
        arguments = ""
        working_dir = Path(target).parent
    else:
        target = _pythonw()
        if target is None:
            return False
        arguments = '"' + str(WIDGET) + '"'
        working_dir = WIDGET.parent

    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut(" + q(str(SHORTCUT)) + ");"
        "$s.TargetPath = " + q(target) + ";"
        "$s.Arguments = " + q(arguments) + ";"
        "$s.WorkingDirectory = " + q(str(working_dir)) + ";"
        "$s.Description = 'Shows how much of your AI plans is used';"
        "$s.Save()"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, timeout=30, creationflags=NO_WINDOW, check=True)
    except (OSError, subprocess.SubprocessError):
        return False
    if not is_enabled():
        return False
    _write_recorded_target(target)
    return True


def refresh() -> None:
    """When running as the exe, point an existing shortcut at this copy, in case the exe was moved
    or the shortcut still starts an older copy. Does nothing when Start with Windows is off or the
    recorded target already matches this copy."""
    if not getattr(sys, "frozen", False) or not is_enabled():
        return
    if _same_target(_read_recorded_target(), sys.executable):
        return
    enable()


def disable() -> bool:
    """Removes the Startup shortcut. Returns True when it is gone."""
    try:
        SHORTCUT.unlink(missing_ok=True)
    except OSError:
        return False
    if not is_enabled():
        _remove_recorded_target()
        return True
    return False
