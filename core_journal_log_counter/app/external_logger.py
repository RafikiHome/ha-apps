"""external_logger - generic, Home Assistant independent structured logger (v26.12.26a).

Python 3 standard library only. Usable by any script or app outside Home Assistant.

* Formats: ``json`` (default, JSON Lines / NDJSON: one compact UTF-8 JSON object per
  line, emoji kept as real characters) and ``text`` (human readable key=value).
* Destinations: stdout (default), an optional rotating file, or both.
* Verbosity: DEBUG < INFO < WARNING < ERROR < QUIET (QUIET writes nothing).
* Optional trace ids ``log_id`` and ``run_id`` and arbitrary structured fields.
* Configurable timezone for timestamps (default ``Asia/Dubai``).
* Emoji / UTF-8 safe: lone surrogates are replaced, never written.
* Extra structured fields are nested under ``fields`` so the top-level schema stays
  stable for log aggregators.
* File output uses ``RotatingFileHandler`` (UTF-8), creates missing parent
  directories, and falls back to the remaining destinations (stdout) with a
  WARNING line if the file cannot be opened or written.

Example::

    from external_logger import ExternalLogger
    log = ExternalLogger("my_component", "v26.12.26a", verbosity="INFO",
                         log_format="json", file_path="/var/log/my_component.ndjson")
    log.info("START", run_id="123-run-a", items=4)
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import sys
import threading
from datetime import datetime
from typing import Any, TextIO
from zoneinfo import ZoneInfo

__version__ = "v26.12.26a"

LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "QUIET": 100}
FORMATS = ("json", "text")
_SURROGATES = re.compile("[\ud800-\udfff]")
_RESERVED = ("timestamp", "level", "component", "version", "message")
_HEAD = ("timestamp", "level", "component", "version", "message")


def clean_text(value: Any) -> str:
    """Return ``value`` as text without lone surrogate code points."""
    text = value if isinstance(value, str) else str(value)
    if _SURROGATES.search(text):
        text = _SURROGATES.sub("\ufffd", text)
    return text


def _json_safe(value: Any) -> Any:
    if isinstance(value, str):
        return clean_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return {clean_text(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return clean_text(value)


def _text_value(value: Any) -> str:
    if isinstance(value, (dict, list, tuple, set)):
        text = json.dumps(_json_safe(value), ensure_ascii=False, separators=(",", ":"))
    else:
        text = clean_text(value)
    if text == "" or re.search(r"[\s\"\\\\=]", text):
        return json.dumps(text, ensure_ascii=False)
    return text


class _StdoutHandler(logging.Handler):
    """Write already formatted lines to the current ``sys.stdout`` (or a given stream)."""

    def __init__(self, stream: TextIO | None = None) -> None:
        super().__init__()
        self._stream = stream

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stream = self._stream if self._stream is not None else sys.stdout
            stream.write(record.getMessage() + "\n")
            stream.flush()
        except Exception:  # pragma: no cover - logging must never raise
            self.handleError(record)


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that reports failures instead of printing tracebacks."""

    def __init__(self, *args: Any, on_error: Any = None, **kwargs: Any) -> None:
        kwargs.setdefault("encoding", "utf-8")
        super().__init__(*args, **kwargs)
        self._on_error = on_error

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        err = sys.exc_info()[1]
        if self._on_error is not None:
            self._on_error(f"cannot write log file {self.baseFilename}: {err}")


class ExternalLogger:
    """Structured logger writing JSON Lines (default) or text lines."""

    def __init__(
        self,
        component: str,
        version: str,
        *,
        verbosity: str = "INFO",
        timezone: str = "Asia/Dubai",
        log_format: str = "json",
        stdout: bool = True,
        stream: TextIO | None = None,
        file_path: str | os.PathLike[str] | None = None,
        max_bytes: int = 10_485_760,
        backup_count: int = 5,
        nest_fields: bool = True,
        log_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self.component = clean_text(component)
        self.version = clean_text(version)
        self.tz = ZoneInfo(timezone)
        self.timezone = timezone
        self._verbosity = self._check_verbosity(verbosity)
        self._format = self._check_format(log_format)
        self.default_log_id = log_id
        self.default_run_id = run_id
        self._lock = threading.Lock()
        self._handlers: list[logging.Handler] = []
        if stdout or stream is not None:
            self._handlers.append(_StdoutHandler(stream))
        self.nest_fields = nest_fields
        self.file_path = os.fspath(file_path) if file_path is not None else None
        self.file_error: str | None = None
        self._file_handler: logging.Handler | None = None
        if self.file_path is not None:
            try:
                parent = os.path.dirname(os.path.abspath(self.file_path))
                os.makedirs(parent, exist_ok=True)
                handler = _SafeRotatingFileHandler(
                    self.file_path,
                    maxBytes=int(max_bytes),
                    backupCount=int(backup_count),
                    encoding="utf-8",
                    on_error=self._file_failed,
                )
                self._file_handler = handler
                self._handlers.append(handler)
            except (OSError, ValueError) as err:
                self._file_failed(f"cannot open log file {self.file_path}: {err}")

    def _file_failed(self, reason: str) -> None:
        """Drop the file destination and report once on the remaining destinations."""
        if self._file_handler is not None and self._file_handler in self._handlers:
            self._handlers.remove(self._file_handler)
            try:
                self._file_handler.close()
            except Exception:
                pass
        self._file_handler = None
        if self.file_error is None:
            self.file_error = clean_text(reason)
            if self._handlers and LEVELS["WARNING"] >= LEVELS[self._verbosity]:
                line = self.format_record(
                    "WARNING", "LOG_FILE unavailable, continuing without file output", reason=self.file_error
                )
                record = logging.LogRecord("external_logger", LEVELS["WARNING"], __file__, 0, line, None, None)
                for handler in list(self._handlers):
                    handler.handle(record)

    # -- configuration -----------------------------------------------------
    @staticmethod
    def _check_verbosity(value: str) -> str:
        name = str(value).strip().upper()
        if name not in LEVELS:
            raise ValueError(f"unknown verbosity {value!r}; use one of {', '.join(LEVELS)}")
        return name

    @staticmethod
    def _check_format(value: str) -> str:
        name = str(value).strip().lower()
        if name not in FORMATS:
            raise ValueError(f"unknown log format {value!r}; use 'json' or 'text'")
        return name

    @property
    def verbosity(self) -> str:
        return self._verbosity

    @verbosity.setter
    def verbosity(self, value: str) -> None:
        self._verbosity = self._check_verbosity(value)

    @property
    def log_format(self) -> str:
        return self._format

    @property
    def file_active(self) -> bool:
        return self._file_handler is not None

    def enabled(self, level: str) -> bool:
        return LEVELS[level] >= LEVELS[self._verbosity]

    # -- formatting --------------------------------------------------------
    def format_record(
        self,
        level: str,
        message: Any,
        *,
        log_id: str | None = None,
        run_id: str | None = None,
        when: datetime | None = None,
        **fields: Any,
    ) -> str:
        now = (when or datetime.now(self.tz)).astimezone(self.tz)
        record: dict[str, Any] = {
            "timestamp": now.isoformat(timespec="milliseconds"),
            "level": level,
            "component": self.component,
            "version": self.version,
            "message": clean_text(message),
        }
        lid = log_id if log_id is not None else self.default_log_id
        rid = run_id if run_id is not None else self.default_run_id
        if lid is not None and str(lid) != "":
            record["log_id"] = clean_text(lid)
        if rid is not None and str(rid) != "":
            record["run_id"] = clean_text(rid)
        extra: dict[str, Any] = {}
        for key, value in fields.items():
            if value is None:
                continue
            extra[clean_text(key)] = _json_safe(value)
        if extra:
            if self.nest_fields:
                record["fields"] = extra
            else:
                for name, value in extra.items():
                    if name in _RESERVED or name in ("log_id", "run_id", "fields"):
                        name = "field_" + name
                    record[name] = value
        if self._format == "json":
            return json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        head = (
            f"{record['timestamp']} {level} [{self.component} {self.version}] "
            f"{record['message']}"
        )
        flat: list[tuple[str, Any]] = []
        for k, v in record.items():
            if k in _HEAD:
                continue
            if k == "fields" and isinstance(v, dict):
                flat.extend(v.items())
            else:
                flat.append((k, v))
        tail = " ".join(f"{k}={_text_value(v)}" for k, v in flat)
        return f"{head} | {tail}" if tail else head

    # -- writing -----------------------------------------------------------
    def log(
        self,
        level: str,
        message: Any,
        *,
        log_id: str | None = None,
        run_id: str | None = None,
        **fields: Any,
    ) -> str | None:
        level = str(level).upper()
        if level not in LEVELS or level == "QUIET":
            raise ValueError(f"unknown log level {level!r}")
        if not self.enabled(level):
            return None
        line = self.format_record(level, message, log_id=log_id, run_id=run_id, **fields)
        record = logging.LogRecord("external_logger", LEVELS[level], __file__, 0, line, None, None)
        with self._lock:
            for handler in list(self._handlers):
                handler.handle(record)
        return line

    def debug(self, message: Any, **kw: Any) -> str | None:
        return self.log("DEBUG", message, **kw)

    def info(self, message: Any, **kw: Any) -> str | None:
        return self.log("INFO", message, **kw)

    def warning(self, message: Any, **kw: Any) -> str | None:
        return self.log("WARNING", message, **kw)

    def error(self, message: Any, **kw: Any) -> str | None:
        return self.log("ERROR", message, **kw)

    def close(self) -> None:
        with self._lock:
            for handler in self._handlers:
                handler.close()
