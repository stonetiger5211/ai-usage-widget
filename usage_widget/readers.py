"""Reads how much of each AI plan's limits is used, without using any of it and without changing any app.

`SERVICES` lists the selectable service IDs and names in display order. `detect()` maps those IDs
to likely installation status, using only file and folder checks.

`UsageHub().snapshot(force=False, enabled=None)` returns a dict:

    {
      "generated_at": <unix time>,
      "services": [                       # in display order
        {
          "id": "claude" | "codex" | "antigravity" | "antigravity-3p" | "cursor",
          "name": "Claude",               # service name, shown in bold
          "detail": "Pro",                # plan or model group, shown muted after the name; may be None
          "status": "ok" | "stale" | "error" | "link",
              # ok: fresh numbers; stale: last known numbers, with `message` saying why;
              # error: no numbers at all, `message` says why; link: no numbers by design, show `link`
          "message": None | str,          # short sentence for stale, error and link
          "as_of": None | <unix time>,    # when the source last reported these numbers
          "badge": None | str,            # e.g. "2 free resets"
          "link": None | str,             # https URL to open in the browser (status "link")
          "windows": [
            {"label": "5-hour" | "Weekly",
             "used": None | float,        # percent used, 0-100; None when unknown
             "resets_at": None | <unix time>,
             "idle": bool},               # True when no window is running (nothing used yet)
          ],
        },
      ],
    }

Pass a collection of service IDs from `SERVICES` to read only those sources. `None` enables all
services, and an empty collection returns no rows. Selecting `antigravity` includes both of its
model groups when available. Each enabled source has its own refresh cadence. A refresh may take
several seconds, so call it off the UI thread. `force=True` refreshes enabled sources immediately
(the "Refresh now" action).
It never raises: failures come back as "stale" or "error" services.

Sources, all read-only:
- Claude: the Claude desktop app's own cached copy of its usage reading (Chromium disk cache under
  %APPDATA%\\Claude or the Store package's LocalCache). Fresh while the app is open; nothing is sent
  anywhere and no sign-in is touched. Newer versions of the app keep that cache in a SQLite database
  (`sqldb*` files) that this doesn't read and the app locks while running. When one is found and there
  is no recent reading, Claude becomes a link to its usage page, like Cursor.
- Codex: the usage figures Codex writes into its session logs after each request (instant while Codex
  is used on this PC), plus, now and then, Codex's own engine (`codex app-server`, from the Codex app)
  asked for `account/rateLimits/read`, which catches use on other devices. That question uses no quota.
- Antigravity: its official CLI, `agy usage --json`, which uses no quota. It runs with agy's self-update
  check turned off, because the updater agy starts opens a console window.
- Cursor: shares no usage figures with other programs, so it is a link to its usage page.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zlib
from collections.abc import Collection, Iterator
from pathlib import Path

log = logging.getLogger("usage_widget.readers")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HOME = Path.home()
APPDATA = Path(os.environ.get("APPDATA", str(HOME / "AppData" / "Roaming")))
LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", str(HOME / "AppData" / "Local")))

SERVICES = [("claude", "Claude"), ("codex", "Codex"),
            ("antigravity", "Antigravity"), ("cursor", "Cursor")]

FIVE_HOURS = 5 * 3600
WEEK = 7 * 24 * 3600


def _clock(ts: float) -> str:
    """'2:41 PM' today, 'Mon 2:41 PM' otherwise."""
    t = dt.datetime.fromtimestamp(ts)
    text = t.strftime("%I:%M %p").lstrip("0")
    return text if t.date() == dt.date.today() else t.strftime("%a ") + text


def _iso(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _reset_time(value: object) -> float | None:
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    reset = float(value)
    if reset > 1e11:          # milliseconds, not seconds
        reset /= 1000
    return reset if 0 < reset < 1e10 else None


def _window(label: str, used: object, resets_at: object, length: int, seen_at: float) -> dict:
    """One limit window. `seen_at` is when the source took this reading, not the time it is shown."""
    used_f = float(used) if isinstance(used, (int, float)) and math.isfinite(used) else None
    reset = _reset_time(resets_at)
    # A service that has no window running still reports a reset time, about one full window after
    # the reading was taken.
    idle = (used_f is None or used_f == 0) and (reset is None or abs(reset - seen_at - length) < 180)
    return {"label": label, "used": None if idle else used_f,
            "resets_at": None if idle else reset, "idle": idle}


def _service(sid: str, name: str, detail: str | None, **extra) -> dict:
    base = {"id": sid, "name": name, "detail": detail, "status": "error", "message": None,
            "as_of": None, "badge": None, "link": None, "windows": []}
    base.update(extra)
    return base


def _kill_tree(pid: int) -> None:
    """Ends a program together with anything it started, so no leftover holds its output open."""
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                       stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass


def _run(args: list[str], timeout: float, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                            cwd=tempfile.gettempdir(), env=env)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        proc.kill()
        # Give up on the output if something still holds the pipes; the reader threads are daemons.
        out, err = proc.communicate(timeout=5)
        raise subprocess.TimeoutExpired(args, timeout, out, err)
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


def _is_dir(path: Path) -> bool:
    try:
        return os.path.isdir(path)
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    try:
        return os.path.isfile(path)
    except OSError:
        return False


def _which(command: str) -> str | None:
    try:
        return shutil.which(command)
    except OSError:
        return None


def _package_paths(pattern: str) -> Iterator[Path]:
    try:
        yield from (LOCALAPPDATA / "Packages").glob(pattern)
    except OSError:
        return


# ---------------------------------------------------------------------------------------------- Claude

class ClaudeSource:
    """The Claude desktop app's cached answer from claude.ai/api/organizations/<org>/usage."""

    CACHE = APPDATA / "Claude" / "Cache" / "Cache_Data"
    USAGE_PAGE = "https://claude.ai/settings/usage"
    SIMPLE_MAGIC = 0xFCFB6D1BA7725C30
    FRESH = 30 * 60          # the app refreshes it every few minutes while it is open
    RESCAN = 10 * 60         # look for new cache entries at most this often

    def __init__(self) -> None:
        self.entries: set[Path] = set()
        self.scanned_at = 0.0
        self.cache_scanned_at: dict[Path, float] = {}  # last successful scan of each cache root
        self.reading: dict | None = None
        self.reading_mtime = 0.0
        self.locked = False      # the app keeps its cache in a database other programs can't open

    @classmethod
    def _cache_roots(cls) -> Iterator[Path]:
        yield cls.CACHE
        for package in _package_paths("Claude_*"):
            yield package / "LocalCache" / "Roaming" / "Claude" / "Cache" / "Cache_Data"

    def _key(self, path: Path) -> str | None:
        try:
            with path.open("rb") as f:
                head = f.read(512)
        except OSError:
            return None
        if len(head) < 24:
            return None
        magic, _version, key_len = struct.unpack_from("<QII", head)
        if magic != self.SIMPLE_MAGIC or not 0 < key_len <= len(head) - 24:
            return None
        return head[24:24 + key_len].decode("utf-8", "replace")

    @staticmethod
    def _is_usage_key(key: str) -> bool:
        path = key.split("https://claude.ai/api/organizations/", 1)
        return len(path) == 2 and path[1].split("?", 1)[0].endswith("/usage")

    def _scan(self, now: float) -> None:
        locked = failed = False
        for root in self._cache_roots():
            since = self.cache_scanned_at.get(root, 0) - 60
            try:
                with os.scandir(root) as it:
                    for e in it:
                        if e.name.startswith("sqldb"):     # Chromium's SQLite cache backend
                            locked = True
                        if not e.name.endswith("_0"):
                            continue
                        try:
                            if e.stat().st_mtime < since:
                                continue
                        except OSError:
                            continue
                        key = self._key(Path(e.path))
                        if key and self._is_usage_key(key):
                            self.entries.add(Path(e.path))
            except FileNotFoundError:
                self.cache_scanned_at.pop(root, None)
                continue
            except OSError as exc:
                log.info("Claude cache not readable: %s", exc)
                failed = True
                continue
            self.cache_scanned_at[root] = now
        self.scanned_at = now
        self.locked = locked or (failed and self.locked)   # keep it through a passing read error

    def _parse(self, path: Path) -> dict | None:
        raw = path.read_bytes()
        _magic, _version, key_len = struct.unpack_from("<QII", raw)
        body = raw[24 + key_len:]
        if body[:4] == b"\x28\xb5\x2f\xfd":                     # zstd, as claude.ai sends it
            import zstandard
            text = zstandard.ZstdDecompressor().decompressobj().decompress(body)
        elif body[:2] == b"\x1f\x8b":                           # gzip
            text = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body)
        else:
            text = body[body.find(b"{"):]
        obj, _end = json.JSONDecoder().raw_decode(text.decode("utf-8", "replace"))
        return obj if isinstance(obj, dict) and ("five_hour" in obj or "seven_day" in obj) else None

    @staticmethod
    def _plan() -> str | None:
        """'Pro' or 'Max', from Claude Code's account summary (~/.claude.json); no sign-in data is read."""
        try:
            with (HOME / ".claude.json").open(encoding="utf-8") as f:
                kind = (json.load(f).get("oauthAccount") or {}).get("organizationType")
        except (OSError, ValueError, AttributeError):
            return None
        if isinstance(kind, str) and kind.startswith("claude_"):
            return kind[len("claude_"):].replace("_", " ").title()
        return None

    def services(self, now: float, force: bool) -> list[dict]:
        if force or not hasattr(self, "plan"):
            self.plan = self._plan()
        svc = _service("claude", "Claude", self.plan)
        try:
            if force or (not self.entries and not self.locked) or now - self.scanned_at > self.RESCAN:
                self._scan(now)
            newest = None
            for p in list(self.entries):
                try:
                    m = p.stat().st_mtime
                except OSError:
                    self.entries.discard(p)
                    continue
                if newest is None or m > newest[0]:
                    newest = (m, p)
            if newest and newest[0] != self.reading_mtime:
                reading = self._parse(newest[1])
                if reading:
                    self.reading, self.reading_mtime = reading, newest[0]
        except Exception as exc:                                 # cache format changed, file busy...
            log.warning("Claude reading failed: %s", exc, exc_info=True)
        # A reading from before the app switched to its database would otherwise stay stale for good.
        if not self.reading or (self.locked and now - self.reading_mtime > self.FRESH):
            if self.locked:
                svc.update(status="link", link=self.USAGE_PAGE,
                           message="This version of the Claude app shares no usage figures with other apps")
            else:
                svc["message"] = "Open the Claude app once to get Claude's numbers"
            return [svc]
        r = self.reading
        windows = []
        for key, label, length in (("five_hour", "5-hour", FIVE_HOURS), ("seven_day", "Weekly", WEEK)):
            if key not in r:
                continue
            w = r[key] if isinstance(r[key], dict) else {}       # null: no window running
            windows.append(_window(label, w.get("utilization"), _iso(w.get("resets_at")),
                                   length, self.reading_mtime))
        svc.update(windows=windows, as_of=self.reading_mtime)
        if now - self.reading_mtime <= self.FRESH:
            svc["status"] = "ok"
        else:
            svc["status"] = "stale"
            svc["message"] = f"From the Claude app at {_clock(self.reading_mtime)}; open Settings, Usage in the Claude app to update"
        return [svc]


# ----------------------------------------------------------------------------------------------- Codex

class CodexSource:
    SESSIONS = Path(os.environ.get("CODEX_HOME") or HOME / ".codex") / "sessions"
    ASK_EVERY = 45 * 60      # how often to ask Codex's engine directly
    APP_RECHECK = 60 * 60    # wait this long before looking for a missing app again
    FRESH = 75 * 60          # a reading older than this is shown as stale

    def __init__(self) -> None:
        self.exe: str | None = None
        self.asked_at = 0.0                   # monotonic time of the last engine question
        self.app_missing_until = 0.0
        self.checked_resets: set[float] = set()
        self.log_reading: dict | None = None  # {"as_of", "limits"} from the session logs
        self.engine_reading: dict | None = None
        self.log_seen: dict[Path, float] = {}   # log file -> modification time when last read
        self.engine_error: str | None = None
        self.badge: str | None = None

    # The session logs -------------------------------------------------------------------------------
    def _recent_logs(self, keep: int = 5) -> list[tuple[float, Path]]:
        found = []
        today = dt.date.today()
        # Include tomorrow's folder in case Codex and the widget use different time zones.
        for offset in range(-7, 2):
            day = today + dt.timedelta(days=offset)
            folder = self.SESSIONS / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
            try:
                for p in folder.glob("rollout-*.jsonl"):
                    found.append((p.stat().st_mtime, p))
            except OSError:
                continue
        return sorted(found, reverse=True)[:keep]

    def _read_log(self) -> None:
        # A session that has made no request yet has no reading, so look past it to older ones.
        recent = self._recent_logs()
        for mtime, path in recent:
            if self.log_seen.get(path) == mtime:
                continue
            self.log_seen[path] = mtime
            try:
                self._read_one_log(path, mtime)
            except OSError as exc:
                log.info("Codex log %s unreadable: %s", path.name, exc)
        self.log_seen = {p: m for p, m in self.log_seen.items() if any(p == q for _m, q in recent)}

    @staticmethod
    def _windows(limits: dict, used: str, resets: str, minutes: str) -> list[tuple]:
        """The windows of a reading that carry numbers; [] when it has none."""
        return [(w.get(used), w.get(resets), w.get(minutes))
                for w in (limits.get("primary"), limits.get("secondary"))
                if isinstance(w, dict) and isinstance(w.get(minutes), (int, float))
                and (w.get(used) is not None or w.get(resets) is not None)]

    def _read_one_log(self, path: Path, mtime: float) -> None:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 512 * 1024))
            tail = f.read().decode("utf-8", "replace").splitlines()
        for line in reversed(tail):
            if '"rate_limits"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            limits = (d.get("payload") or {}).get("rate_limits")
            if isinstance(limits, dict) and limits.get("limit_id") in (None, "codex"):
                windows = self._windows(limits, "used_percent", "resets_at", "window_minutes")
                if not windows:
                    continue
                as_of = _iso(d.get("timestamp")) or mtime
                if not self.log_reading or as_of > self.log_reading["as_of"]:
                    self.log_reading = {"as_of": as_of,
                                        "limits": {"plan": limits.get("plan_type"), "windows": windows}}
                return

    # Codex's engine ---------------------------------------------------------------------------------
    def _find_exe(self) -> str | None:
        if self.exe and Path(self.exe).is_file():
            return self.exe
        out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "(Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | "
                    "Select-Object -First 1).InstallLocation"], 60)
        out.check_returncode()
        location = out.stdout.strip()
        exe = Path(location) / "app" / "resources" / "codex.exe" if location else None
        self.exe = str(exe) if exe and exe.is_file() else None
        return self.exe

    def _ask_engine(self) -> None:
        exe = self._find_exe()
        if not exe:
            self.app_missing_until = time.monotonic() + self.APP_RECHECK
            self.engine_error = "The Codex app isn't installed"
            return
        self.app_missing_until = 0.0
        proc = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                bufsize=1, creationflags=NO_WINDOW, cwd=tempfile.gettempdir())
        timer = threading.Timer(25, _kill_tree, args=(proc.pid,))
        timer.daemon = True
        timer.start()

        def send(msg: dict) -> None:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def reply(msg_id: int) -> dict | None:
            for line in proc.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == msg_id:
                    return msg
            return None

        try:
            send({"id": 1, "method": "initialize",
                  "params": {"clientInfo": {"name": "usage-widget", "title": "Usage widget", "version": "1.0"},
                             "capabilities": {"experimentalApi": True, "requestAttestation": False}}})
            res = reply(1)
            if res and "error" not in res:
                send({"method": "initialized"})
                send({"id": 2, "method": "account/rateLimits/read"})
                res = reply(2)
        finally:
            timer.cancel()
            _kill_tree(proc.pid)
            proc.kill()
            proc.wait(timeout=10)
        if not res or "error" not in res and "result" not in res:
            self.engine_error = "Codex didn't answer"
            return
        if "error" in res:
            msg = str((res.get("error") or {}).get("message") or "")
            self.engine_error = "Signed out of Codex" if "auth" in msg.lower() or "login" in msg.lower() \
                else "Codex couldn't read your usage"
            log.info("Codex engine error: %s", msg[:300])
            return
        result = res["result"] if isinstance(res.get("result"), dict) else {}
        free = [c for c in (result.get("rateLimitResetCredits") or {}).get("credits") or []
                if isinstance(c, dict) and c.get("status") == "available"]
        self.badge = f"{len(free)} free reset{'s' if len(free) != 1 else ''}" if free else None
        limits = result.get("rateLimits") if isinstance(result.get("rateLimits"), dict) else {}
        windows = self._windows(limits, "usedPercent", "resetsAt", "windowDurationMins")
        if not windows:
            self.engine_error = "Codex couldn't read your usage"
            log.info("Codex engine gave no usage numbers: %s", json.dumps(result)[:300])
            return
        self.engine_error = None
        self.engine_reading = {"as_of": time.time(), "limits": {"plan": limits.get("planType"),
                                                                 "windows": windows}}

    def _passed_resets(self, reading: dict | None, now: float) -> set[float]:
        if not reading:
            return set()
        return {reset for _used, value, _minutes in reading["limits"]["windows"]
                if (reset := _reset_time(value)) is not None and reading["as_of"] < reset <= now}

    def _best(self) -> dict | None:
        readings = [r for r in (self.log_reading, self.engine_reading) if r]
        return max(readings, key=lambda r: r["as_of"]) if readings else None

    def services(self, now: float, force: bool) -> list[dict]:
        svc = _service("codex", "Codex", None)
        try:
            self._read_log()
        except Exception as exc:
            log.warning("Codex logs unreadable: %s", exc, exc_info=True)
        best = self._best()
        passed_resets = self._passed_resets(best, now)
        tick = time.monotonic()
        elapsed = tick - self.asked_at
        due = (force or self.asked_at == 0 or elapsed >= self.ASK_EVERY
               or (elapsed >= 120 and bool(passed_resets - self.checked_resets)))
        if force or (due and tick >= self.app_missing_until):
            self.asked_at = tick
            self.checked_resets.update(passed_resets)
            try:
                self._ask_engine()
            except Exception as exc:
                self.engine_error = "Codex couldn't be asked"
                log.warning("Codex engine failed: %s", exc, exc_info=True)
            best = self._best()
        if not best:
            if tick < self.app_missing_until:
                svc["message"] = "Use Codex to get a reading here, or install the Codex app for automatic checks"
            else:
                svc["message"] = self.engine_error or "No Codex reading yet"
            return [svc]
        lim = best["limits"]
        plan = lim.get("plan")
        svc["detail"] = plan.capitalize() if isinstance(plan, str) and plan else None
        windows = []
        for used, resets, minutes in lim["windows"]:
            length = int(minutes or 0) * 60
            label = "5-hour" if minutes == 300 else "Weekly" if minutes == 10080 else f"{minutes}-minute"
            windows.append(_window(label, used, resets, length, best["as_of"]))
        svc.update(windows=windows, as_of=best["as_of"], badge=self.badge)
        if now - best["as_of"] <= self.FRESH:
            svc["status"] = "ok"
        else:
            svc["status"] = "stale"
            last_at = _clock(best["as_of"])
            if self.log_reading and tick < self.app_missing_until:
                svc["message"] = ("Updates when you use Codex. Install the Codex app for automatic checks. "
                                  f"Last reading at {last_at}")
            else:
                why = f"{self.engine_error}; " if self.engine_error else ""
                svc["message"] = f"{why}last reading at {last_at}"
        return [svc]


# ----------------------------------------------------------------------------------------- Antigravity

class AntigravitySource:
    ASK_EVERY = 15 * 60
    FRESH = 40 * 60
    GROUPS = (("Gemini Models", "antigravity", "Gemini models"),
              ("Claude and GPT models", "antigravity-3p", "Claude and GPT models"))

    def __init__(self) -> None:
        self.asked_at = 0.0
        self.reading: dict | None = None     # {"as_of", "groups": {name: [(window, remaining, reset)]}}
        self.error: str | None = None

    @staticmethod
    def _exe() -> str | None:
        exe = LOCALAPPDATA / "agy" / "bin" / "agy.exe"
        return str(exe) if _is_file(exe) else _which("agy")

    def _ask(self) -> None:
        exe = self._exe()
        if not exe:
            self.error = "Install Antigravity's command-line tool (agy) to see its numbers"
            return
        # agy checks for its own updates at most every 15 minutes, as often as this asks, by starting
        # a detached updater whose child opens a visible console window. Skip that check here; agy still
        # updates itself whenever it is used directly.
        env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
        out = _run([exe, "usage", "--json"], 45, env=env)
        try:
            data = json.loads(out.stdout)
            groups = data["command"]["data"]["groups"]
            if not isinstance(groups, list):
                raise ValueError("Expected a list of usage groups")
            parsed = {}
            for group in groups:
                buckets = group.get("buckets")
                if buckets is None:
                    buckets = []
                if not isinstance(buckets, list):
                    raise ValueError("Expected a list of usage buckets")
                parsed[group.get("name")] = [(b.get("window"), b.get("remaining_fraction"), b.get("reset_time"))
                                             for b in buckets]
        except (ValueError, KeyError, TypeError, AttributeError):
            parsed = None
        known = parsed is not None and any(group in parsed for group, _, _ in self.GROUPS)
        if (parsed is None or (parsed and not known)
                or (out.returncode and not any(parsed.get(group) for group, _, _ in self.GROUPS))):
            text = (out.stdout + out.stderr).lower()
            if "sign" in text or "login" in text or "auth" in text:
                self.error = "Signed out of Antigravity"
            elif out.returncode:
                self.error = "Couldn't reach Antigravity"
            else:
                self.error = "Antigravity's answer changed format"
            log.info("agy usage gave: %s", (out.stdout + out.stderr)[:500])
            return
        self.reading = {"as_of": time.time(), "groups": parsed}
        self.error = None

    def services(self, now: float, force: bool) -> list[dict]:
        if force or self.asked_at == 0 or time.monotonic() - self.asked_at > self.ASK_EVERY:
            self.asked_at = time.monotonic()
            try:
                self._ask()
            except Exception as exc:
                self.error = "Antigravity couldn't be asked"
                log.warning("agy usage failed: %s", exc, exc_info=True)
        if not self.reading:
            return [_service("antigravity", "Antigravity", None,
                             message=self.error or "No Antigravity reading yet")]
        out = []
        for group, sid, detail in self.GROUPS:
            buckets = self.reading["groups"].get(group)
            if not buckets:
                continue
            windows = []
            for window, remaining, reset in buckets:
                label, length = ("5-hour", FIVE_HOURS) if window == "5h" else ("Weekly", WEEK)
                used = None if not isinstance(remaining, (int, float)) else round((1 - remaining) * 100, 1)
                reset_ts = _iso(reset)
                if reset_ts is not None and reset_ts < 86400:      # 1970: no window running
                    reset_ts = None
                windows.append(_window(label, used, reset_ts, length, self.reading["as_of"]))
            windows.sort(key=lambda w: w["label"] != "5-hour")
            # The Claude and GPT group is shown only once it is used.
            if sid == "antigravity-3p" and all(w["idle"] for w in windows):
                continue
            svc = _service(sid, "Antigravity", detail, windows=windows, as_of=self.reading["as_of"])
            if now - self.reading["as_of"] <= self.FRESH:
                svc["status"] = "ok"
            else:
                svc["status"] = "stale"
                why = f"{self.error}; " if self.error else ""
                svc["message"] = f"{why}last reading at {_clock(self.reading['as_of'])}"
            out.append(svc)
        return out or [_service("antigravity", "Antigravity", None,
                                message=self.error or "No Antigravity usage to display")]


# ---------------------------------------------------------------------------------------------- Cursor

def cursor_service() -> dict:
    return _service("cursor", "Cursor", None, status="link",
                    message="Cursor shares no usage figures with other apps",
                    link="https://cursor.com/dashboard?tab=usage")


# ------------------------------------------------------------------------------------------------- Hub

def _desktop_app_detected(name: str) -> bool:
    if _is_dir(APPDATA / name):
        return True
    roots = [LOCALAPPDATA / "Programs"]
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        if root := os.environ.get(variable):
            roots.append(Path(root))
    return any(_is_file(root / name / f"{name}.exe") for root in roots)


def detect() -> dict[str, bool]:
    """Report likely installations without launching any programs or opening app data."""
    return {
        "claude": (any(_is_dir(root) for root in ClaudeSource._cache_roots())
                   or _is_file(LOCALAPPDATA / "AnthropicClaude" / "claude.exe")
                   or any(_is_dir(package) for package in _package_paths("Claude_*"))),
        "codex": (_is_dir(Path(os.environ.get("CODEX_HOME") or HOME / ".codex"))
                  or _which("codex") is not None
                  or any(_is_dir(package) for package in _package_paths("OpenAI.Codex_*"))),
        "antigravity": _desktop_app_detected("Antigravity") or AntigravitySource._exe() is not None,
        "cursor": (_desktop_app_detected("Cursor")
                   or _is_file(LOCALAPPDATA / "cursor-agent" / "cursor-agent.cmd")
                   or _which("cursor-agent") is not None),
    }


class UsageHub:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.claude = ClaudeSource()
        self.codex = CodexSource()
        self.antigravity = AntigravitySource()

    def snapshot(self, force: bool = False, enabled: Collection[str] | None = None) -> dict:
        with self.lock:
            now = time.time()
            services: list[dict] = []
            sources = {"claude": self.claude, "codex": self.codex, "antigravity": self.antigravity}
            for sid, name in SERVICES:
                if enabled is not None and sid not in enabled:
                    continue
                if sid == "cursor":
                    services.append(cursor_service())
                    continue
                try:
                    services += sources[sid].services(now, force)
                except Exception as exc:                      # never let one source break the card
                    log.error("%s reader crashed: %s", name, exc, exc_info=True)
                    services.append(_service(sid, name, None, message="Couldn't read its usage"))
            return {"generated_at": time.time(), "services": services}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    hub = UsageHub()
    t = time.time()
    print(json.dumps(hub.snapshot(), indent=1))
    print(f"first snapshot {time.time() - t:.1f} s")
    t = time.time()
    hub.snapshot()
    print(f"second snapshot {time.time() - t:.2f} s")
