"""Core Journal Log Counter - v26.12.26a (26 Dec 2026).

Counts Home Assistant Core WARNING and ERROR header lines directly from the
Supervisor Core journal (GET http://supervisor/core/logs) and stores the result
in the existing System Log helpers through the Core API proxy
(http://supervisor/core/api/). Standard library only. All logging goes to stdout
through external_logger (JSON Lines); nothing is written to the Core journal.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from external_logger import ExternalLogger, clean_text  # noqa: E402

VERSION = "v26.12.26a"
COMPONENT = "core_journal_log_counter"

SUPERVISOR = "http://supervisor"
# Supervisor /core/logs: `?lines=N` returns the last N journal entries of the Core
# journal (boot 0 = retained journal across Core restarts); `format=plain` returns
# the raw Core message, which already starts with HA's own timestamp + offset.
CORE_LOGS_PATH = "/core/logs"
CORE_API_PATH = "/core/api"

HEADER = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\.\d+(?:[+-]\d{2}:\d{2}|Z))\s+"
    r"(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\(([^)]+)\)\s+\[([^\]]+)\]\s*(.*)$"
)

# Existing helper entity ids (unchanged; dashboards and sensors read these).
COUNTER_WARNINGS = "counter.ha_system_log_warnings"
COUNTER_ERRORS = "counter.ha_system_log_errors"
SLOT_COUNTERS = [f"counter.ha_log_warn_slot_{i}" for i in (1, 2, 3)]
SLOT_KEYS = [f"input_text.ha_log_warn_slot_{i}_key" for i in (1, 2, 3)]
SLOT_MSGS = [f"input_text.ha_log_warn_slot_{i}_msg" for i in (1, 2, 3)]
ERROR_TEXTS = [f"input_text.ha_log_error_{i}" for i in (1, 2, 3, 4, 5)]
CLOSE_REQUEST = "input_text.ha_log_journal_close_request"
CLOSE_READY = "input_text.ha_log_journal_close_ready"
PERIOD_ENTITIES = [COUNTER_WARNINGS, COUNTER_ERRORS, *SLOT_COUNTERS, *SLOT_KEYS, *SLOT_MSGS]
ALL_ENTITIES = [*PERIOD_ENTITIES, *ERROR_TEXTS, CLOSE_REQUEST, CLOSE_READY]

MAX_TEXT = 255
MAX_SHORT = 80
_EMPTY_STATES = ("", "unknown", "unavailable", None)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
@dataclass
class Record:
    ts: datetime
    level: str
    logger: str
    msg: str
    order: int


def parse_timestamp(raw: str, tz: ZoneInfo) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T", 1)).astimezone(tz)


def parse_records(text: str, tz: ZoneInfo) -> list[Record]:
    """Return one Record per Core log header line; continuation, traceback and s6 lines are ignored."""
    records: list[Record] = []
    for line in text.splitlines():
        m = HEADER.match(line)
        if not m:
            continue
        try:
            ts = parse_timestamp(m.group(1), tz)
        except ValueError:
            continue
        records.append(Record(ts, m.group(2), m.group(4), m.group(5), len(records)))
    return records


def period_bounds(ts: datetime) -> tuple[datetime, datetime]:
    """Half-open 6-hour period [start, start+6h) containing ts (00/06/12/18:00 starts)."""
    start = ts.replace(hour=(ts.hour // 6) * 6, minute=0, second=0, microsecond=0)
    return start, start + timedelta(hours=6)


# ---------------------------------------------------------------------------
# Slot-key normaliser: logger|<short normalised message> (Option A)
# ---------------------------------------------------------------------------
_RULES: list[tuple[re.Pattern[str], str]] = [
    # log_central correlation suffix
    (re.compile(r"\s*\(ts=\S+, log_id=[^,]*, run_id=[^)]*\)\s*$"), ""),
    # Option A: all custom-integration loader warnings share one key
    (re.compile(r"\bcustom integration (?!<integration>)\S+"), "custom integration <integration>"),
    # URLs
    (re.compile(r"\b(?:https?|wss?|app)://\S+"), "<url>"),
    # ISO timestamps and dates/times
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}:\d{2}|Z)?"), "<ts>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "<date>"),
    (re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b"), "<time>"),
    # UUIDs, MAC addresses, bracketed numeric ids, long hex ids
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<uuid>"),
    (re.compile(r"\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b"), "<mac>"),
    (re.compile(r"\[\d{6,}\]"), "[<id>]"),
    (re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b"), "<hex>"),
    # IP addresses
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"),
    # entity ids
    (re.compile(
        r"\b(?:automation|script|sensor|binary_sensor|light|switch|media_player|climate|cover|fan|input_\w+|"
        r"counter|timer|update|button|number|select|scene|camera|device_tracker|person|zone|assist_satellite|"
        r"event|notify|todo|lock|vacuum|weather|sun|remote|siren|humidifier|water_heater|valve|image|text|date|"
        r"datetime|time|conversation|stt|tts|wake_word|ai_task)\.[a-z0-9_]+\b"), "<entity>"),
    # device names in the Amazon communications-settings warning
    (re.compile(r"(for device ).*?(, used cached values)"), r"\1<device>\2"),
    # filesystem paths (only after "path:"/"file:" or an absolute path starting with "/")
    (re.compile(r"((?:path|file): )\S+"), r"\1<path>"),
    (re.compile(r"(?<![\w.])/[\w.\-]+(?:/[\w.\-]+)*/?"), "<path>"),
    # remaining numbers (counts, durations, versions, line numbers)
    (re.compile(r"\d+(?:\.\d+)?"), "<n>"),
]


def normalise_message(msg: str) -> str:
    s = clean_text(msg).strip()
    for rx, rep in _RULES:
        s = rx.sub(rep, s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:MAX_SHORT].rstrip()


def slot_key(logger: str, msg: str) -> str:
    return clean_text(logger + "|" + normalise_message(msg))[:MAX_TEXT]


def last_segment(logger: str) -> str:
    return logger.rsplit(".", 1)[-1]


def slot_message(rec: Record) -> str:
    """Existing slot message format: 'HH:MM <last_logger_segment>: <message[:100]>'."""
    raw = clean_text(rec.msg).strip()
    return clean_text(f"{rec.ts:%H:%M} {last_segment(rec.logger)}: {raw[:100]}")[:MAX_TEXT]


def error_line(rec: Record) -> str:
    """Existing last-5 error format: 'YYYY-MM-DD HH:MM <last_logger_segment>: <message>'."""
    raw = clean_text(rec.msg).strip()
    return clean_text(f"{rec.ts:%Y-%m-%d %H:%M} {last_segment(rec.logger)}: {raw}")[:MAX_TEXT]


@dataclass
class Slot:
    key: str = ""
    msg: str = ""
    count: int = 0


def build_slots(warnings: list[Record]) -> list[Slot]:
    """First-seen 3-slot algorithm, replayed over the period's warnings in journal order.

    A key already in a slot increments that slot; otherwise the first empty slot is
    used; otherwise slot 3 is replaced (count reset to 1). The slot message shows the
    newest occurrence of the key in that slot, as the event automation did.
    """
    slots = [Slot(), Slot(), Slot()]
    for rec in warnings:
        key = slot_key(rec.logger, rec.msg)
        msg = slot_message(rec)
        match = next((s for s in slots if s.key and s.key == key), None)
        if match is not None:
            match.count += 1
            match.msg = msg
            continue
        empty = next((s for s in slots if not s.key), None)
        target = empty if empty is not None else slots[2]
        target.key, target.msg, target.count = key, msg, 1
    return slots


@dataclass
class PeriodResult:
    start: datetime
    end: datetime
    warnings: int
    errors: int
    slots: list[Slot]


def count_period(records: list[Record], start: datetime, end: datetime) -> PeriodResult:
    in_period = sorted((r for r in records if start <= r.ts < end), key=lambda r: (r.ts, r.order))
    warnings = [r for r in in_period if r.level == "WARNING"]
    errors = [r for r in in_period if r.level == "ERROR"]
    return PeriodResult(start, end, len(warnings), len(errors), build_slots(warnings))


def last_errors(records: list[Record], limit: int = 5) -> list[str]:
    """Newest first, across all retained ERROR header lines (not period-scoped)."""
    errs = sorted((r for r in records if r.level == "ERROR"), key=lambda r: (r.ts, r.order), reverse=True)
    return [error_line(r) for r in errs[:limit]]


def period_targets(result: PeriodResult) -> dict[str, str]:
    targets = {COUNTER_WARNINGS: str(result.warnings), COUNTER_ERRORS: str(result.errors)}
    for i, slot in enumerate(result.slots):
        targets[SLOT_COUNTERS[i]] = str(slot.count)
        targets[SLOT_KEYS[i]] = slot.key
        targets[SLOT_MSGS[i]] = slot.msg
    return targets


# ---------------------------------------------------------------------------
# Coverage guard
# ---------------------------------------------------------------------------
@dataclass
class Coverage:
    status: str  # complete | line_limit | journal_start | empty
    oldest: datetime | None
    lines: int

    @property
    def partial(self) -> bool:
        return self.status != "complete"


def assess_coverage(text: str, records: list[Record], start: datetime, requested_lines: int) -> Coverage:
    """Decide whether the fetched journal covers everything from ``start``.

    * complete: the oldest parsed header is at or before ``start``.
    * line_limit: oldest is after ``start`` and the response filled the requested
      line count, so older entries exist but were cut off by ``?lines=``.
    * journal_start: oldest is after ``start`` and fewer lines than requested came
      back, so the retained journal itself begins after ``start`` (host OS reboot
      or journal rotation).
    * empty: no header line could be parsed.
    """
    lines = len(text.splitlines())
    if not records:
        return Coverage("empty", None, lines)
    oldest = min(r.ts for r in records)
    if oldest <= start:
        return Coverage("complete", oldest, lines)
    if lines >= requested_lines:
        return Coverage("line_limit", oldest, lines)
    return Coverage("journal_start", oldest, lines)


# ---------------------------------------------------------------------------
# Home Assistant access through the Supervisor proxy
# ---------------------------------------------------------------------------
class HAClient:
    def __init__(self, token: str, base: str = SUPERVISOR, timeout: float = 30.0) -> None:
        self._token = token
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, str]:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode("utf-8", errors="replace")

    def fetch_core_logs(self, lines: int) -> str:
        query = urllib.parse.urlencode({"lines": int(lines), "format": "plain", "no_colors": ""})
        status, body = self._request("GET", f"{CORE_LOGS_PATH}?{query}")
        if status != 200:
            raise RuntimeError(f"GET {CORE_LOGS_PATH} returned HTTP {status}")
        return body

    def get_states(self) -> dict[str, str]:
        status, body = self._request("GET", f"{CORE_API_PATH}/states")
        if status != 200:
            raise RuntimeError(f"GET states returned HTTP {status}")
        return {s["entity_id"]: s["state"] for s in json.loads(body)}

    def set_value(self, entity_id: str, value: str) -> None:
        domain = entity_id.split(".", 1)[0]
        if domain == "counter":
            path, payload = "counter/set_value", {"entity_id": entity_id, "value": int(value)}
        elif domain == "input_text":
            path, payload = "input_text/set_value", {"entity_id": entity_id, "value": value}
        else:
            raise ValueError(f"unsupported domain for {entity_id}")
        status, _ = self._request("POST", f"{CORE_API_PATH}/services/{path}", payload)
        if status != 200:
            raise RuntimeError(f"POST {path} for {entity_id} returned HTTP {status}")


def _norm_state(value: str | None) -> str:
    return "" if value in _EMPTY_STATES else str(value)


class Writer:
    """Idempotent writes: only call a service when the target differs from the current state."""

    def __init__(self, client: HAClient, log: ExternalLogger) -> None:
        self.client = client
        self.log = log

    def apply(self, states: dict[str, str], targets: dict[str, str], run_id: str) -> int:
        calls = 0
        for entity_id, value in targets.items():
            if entity_id not in states:
                self.log.warning("WRITE skipped, entity not found", run_id=run_id, entity_id=entity_id)
                continue
            current = _norm_state(states[entity_id])
            if entity_id.startswith("counter."):
                same = current.split(".")[0] == str(value) if current else False
            else:
                same = current == value
            if same:
                continue
            try:
                self.client.set_value(entity_id, value)
                calls += 1
                states[entity_id] = str(value)
                self.log.debug("WRITE changed", run_id=run_id, entity_id=entity_id, value=value)
            except Exception as err:  # report, keep going with the other entities
                self.log.error("WRITE failed", run_id=run_id, entity_id=entity_id, cause=str(err))
        return calls


# ---------------------------------------------------------------------------
# Handshake
# ---------------------------------------------------------------------------
_CLOSE_REQUEST = re.compile(r"^boundary=(?P<boundary>[^|\s]+)\|log_id=(?P<log_id>[^|\s]*)$")


def parse_close_request(value: str) -> tuple[datetime, str] | None:
    m = _CLOSE_REQUEST.match(value.strip())
    if not m:
        return None
    try:
        boundary = datetime.fromisoformat(m.group("boundary").replace("Z", "+00:00"))
    except ValueError:
        return None
    if boundary.tzinfo is None:
        return None
    return boundary, m.group("log_id")


# ---------------------------------------------------------------------------
# Counter engine
# ---------------------------------------------------------------------------
@dataclass
class Options:
    poll_interval_seconds: int = 30
    handshake_poll_seconds: int = 5
    log_lines: int = 20000
    timezone: str = "Asia/Dubai"
    log_verbosity: str = "INFO"
    log_format: str = "json"
    log_file_path: str = "/share/estate_logs/estate.ndjson"
    log_max_bytes: int = 10_485_760
    log_backup_count: int = 5

    @classmethod
    def load(cls, path: str = "/data/options.json") -> "Options":
        opts = cls()
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return opts
        for name in ("poll_interval_seconds", "handshake_poll_seconds", "log_lines", "log_max_bytes", "log_backup_count"):
            if name in data:
                setattr(opts, name, int(data[name]))
        for name in ("timezone", "log_verbosity", "log_format", "log_file_path"):
            if name in data:
                setattr(opts, name, str(data[name]))
        return opts


class Counter:
    def __init__(self, client: HAClient, log: ExternalLogger, options: Options,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.client = client
        self.log = log
        self.options = options
        self.tz = ZoneInfo(options.timezone)
        self.clock = clock or (lambda: datetime.now(self.tz))
        self.writer = Writer(client, log)
        self.frozen_token: str | None = None
        self.last_recount = 0.0
        self._runs = 0
        self._guard_logged: str | None = None

    def new_run_id(self) -> str:
        self._runs += 1
        return f"{int(time.time() * 1000)}-run-{COMPONENT}-{self._runs}"

    # -- journal -----------------------------------------------------------
    def _journal(self, run_id: str) -> tuple[str, list[Record]]:
        text = self.client.fetch_core_logs(self.options.log_lines)
        records = parse_records(text, self.tz)
        self.log.debug("JOURNAL fetched", run_id=run_id, lines=len(text.splitlines()), headers=len(records),
                       requested_lines=self.options.log_lines)
        return text, records

    def _guard_period_targets(self, text: str, records: list[Record], result: PeriodResult,
                              states: dict[str, str], run_id: str, log_id: str | None) -> dict[str, str]:
        targets = period_targets(result)
        cov = assess_coverage(text, records, result.start, self.options.log_lines)
        if not cov.partial:
            self._guard_logged = None
            return targets
        kept = []
        for counter in (COUNTER_WARNINGS, COUNTER_ERRORS):
            stored = _norm_state(states.get(counter))
            try:
                stored_n = int(float(stored)) if stored else 0
            except ValueError:
                stored_n = 0
            if stored_n > int(targets[counter]):
                kept.append(counter)
        key = f"{cov.status}|{result.start.isoformat()}|{cov.oldest}"
        if key != self._guard_logged:
            self._guard_logged = key
            self.log.warning(
                "COVERAGE partial: recount does not cover the whole period",
                run_id=run_id, log_id=log_id, reason=cov.status,
                period_start=result.start.isoformat(),
                oldest_journal=cov.oldest.isoformat() if cov.oldest else None,
                recount_warnings=result.warnings, recount_errors=result.errors,
                stored_warnings=_norm_state(states.get(COUNTER_WARNINGS)),
                stored_errors=_norm_state(states.get(COUNTER_ERRORS)),
                kept_stored=kept or None,
            )
        if kept:
            # Keep the previously stored complete period values (counters and slots).
            return {}
        return targets

    def _error_targets(self, records: list[Record], states: dict[str, str]) -> dict[str, str]:
        newest = last_errors(records)
        if len(newest) >= len(ERROR_TEXTS):
            lines = newest
        else:
            # Fewer than 5 retained errors: keep older stored lines that the journal no longer holds.
            lines = list(newest)
            for entity in ERROR_TEXTS:
                stored = _norm_state(states.get(entity))
                if stored and stored not in lines and len(lines) < len(ERROR_TEXTS):
                    lines.append(stored)
        return {entity: (lines[i] if i < len(lines) else "") for i, entity in enumerate(ERROR_TEXTS)}

    # -- cycles ------------------------------------------------------------
    def recount_open_period(self) -> int:
        run_id = self.new_run_id()
        states = self.client.get_states()
        text, records = self._journal(run_id)
        start, end = period_bounds(self.clock().astimezone(self.tz))
        result = count_period(records, start, end)
        targets = self._guard_period_targets(text, records, result, states, run_id, None)
        targets.update(self._error_targets(records, states))
        calls = self.writer.apply(states, targets, run_id)
        self.log.debug("RECOUNT open period", run_id=run_id, period_start=start.isoformat(),
                       warnings=result.warnings, errors=result.errors, writes=calls)
        return calls

    def handle_close_request(self, states: dict[str, str], request: str) -> int:
        """Freeze the ended period for a pending close request. Returns service calls made."""
        ready = _norm_state(states.get(CLOSE_READY))
        if self.frozen_token == request or ready == request or ready.startswith(request + "|"):
            return 0  # already frozen; hold until period close clears the request
        parsed = parse_close_request(request)
        run_id = self.new_run_id()
        if parsed is None:
            if self.frozen_token != "invalid:" + request:
                self.frozen_token = "invalid:" + request
                self.log.error("HANDSHAKE close_request malformed; holding period writes", run_id=run_id,
                               close_request=request)
            return 0
        boundary, log_id = parsed
        boundary = boundary.astimezone(self.tz)
        start = boundary - timedelta(hours=6)
        text, records = self._journal(run_id)
        result = count_period(records, start, boundary)
        targets = self._guard_period_targets(text, records, result, states, run_id, log_id)
        calls = self.writer.apply(states, targets, run_id)
        w = _norm_state(states.get(COUNTER_WARNINGS)) or str(result.warnings)
        e = _norm_state(states.get(COUNTER_ERRORS)) or str(result.errors)
        w, e = w.split(".")[0], e.split(".")[0]
        self.log.info("HANDSHAKE_FROZEN", run_id=run_id, log_id=log_id, boundary=boundary.isoformat(),
                      W=int(w), E=int(e), writes=calls)
        ready_value = f"{request}|W={w}|E={e}"[:MAX_TEXT]
        calls += self.writer.apply(states, {CLOSE_READY: ready_value}, run_id)
        self.frozen_token = request
        return calls

    def cycle(self, monotonic: float | None = None) -> str:
        """One poll: returns 'held', 'frozen', 'recount' or 'idle'."""
        now = time.monotonic() if monotonic is None else monotonic
        states = self.client.get_states()
        request = _norm_state(states.get(CLOSE_REQUEST))
        if request:
            before = self.frozen_token
            self.handle_close_request(states, request)
            # While a close request is pending, never overwrite with the new open period.
            return "frozen" if self.frozen_token != before else "held"
        if self.frozen_token is not None:
            self.log.debug("HANDSHAKE cleared, resuming open-period recount", close_request=self.frozen_token)
            self.frozen_token = None
            self.last_recount = 0.0
        if self.last_recount == 0.0 or now - self.last_recount >= self.options.poll_interval_seconds:
            self.recount_open_period()
            self.last_recount = now if now != 0.0 else 1e-9
            return "recount"
        return "idle"


_STOP = False


def _handle_signal(signum: int, _frame: Any) -> None:
    global _STOP
    _STOP = True


def main() -> int:
    options = Options.load()
    file_path = options.log_file_path.strip() or None
    log = ExternalLogger(COMPONENT, VERSION, verbosity=options.log_verbosity,
                         timezone=options.timezone, log_format=options.log_format, stdout=True,
                         file_path=file_path, max_bytes=options.log_max_bytes,
                         backup_count=options.log_backup_count)
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    log.info(f"START Core Journal Log Counter {VERSION} (26 Dec 2026)",
             poll_interval_seconds=options.poll_interval_seconds,
             handshake_poll_seconds=options.handshake_poll_seconds,
             log_lines=options.log_lines, timezone=options.timezone,
             log_file=file_path, log_file_active=log.file_active)
    if not token:
        log.error("SUPERVISOR_TOKEN missing; stopping")
        return 1
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    counter = Counter(HAClient(token), log, options)
    last_error = None
    while not _STOP:
        try:
            counter.cycle()
            last_error = None
        except Exception as err:
            if str(err) != last_error:
                log.error("CYCLE failed", cause=str(err))
                last_error = str(err)
        slept = 0.0
        while not _STOP and slept < options.handshake_poll_seconds:
            time.sleep(0.5)
            slept += 0.5
    log.info(f"STOP Core Journal Log Counter {VERSION}")
    log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
