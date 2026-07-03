from __future__ import annotations

import atexit
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO


class _TeeStream:
    def __init__(self, original: TextIO, mirror: TextIO) -> None:
        self._original = original
        self._mirror = mirror

    def write(self, data: str) -> int:
        self._original.write(data)
        self._mirror.write(data)
        return len(data)

    def flush(self) -> None:
        self._original.flush()
        self._mirror.flush()

    def isatty(self) -> bool:
        return self._original.isatty()

    @property
    def encoding(self) -> str | None:
        return getattr(self._original, "encoding", None)


_VERBOSE_LOGGER_NAME = "hubspot_sandbox_refresh.verbose"
_log_file_handle: TextIO | None = None
_initialized_log_path: Path | None = None
_console_stdout: TextIO = sys.stdout
_console_stderr: TextIO = sys.stderr


def setup_run_logging(log_dir: Path, argv: list[str]) -> Path:
    global _log_file_handle, _initialized_log_path

    if _initialized_log_path is not None:
        return _initialized_log_path

    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    log_path = log_dir / f"run-{timestamp}.log"

    _log_file_handle = log_path.open("a", encoding="utf-8", buffering=1)
    sys.stdout = _TeeStream(sys.stdout, _log_file_handle)
    sys.stderr = _TeeStream(sys.stderr, _log_file_handle)

    logger = logging.getLogger(_VERBOSE_LOGGER_NAME)
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False

    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)

    logger.info("starting run argv=%s", argv)
    print(f"[log] writing verbose log to {log_path}")

    atexit.register(_close_log_file)
    _initialized_log_path = log_path
    return log_path


def get_verbose_logger() -> logging.Logger:
    return logging.getLogger(_VERBOSE_LOGGER_NAME)


def get_console_stdout() -> TextIO:
    return _console_stdout


def get_console_stderr() -> TextIO:
    return _console_stderr


def _close_log_file() -> None:
    global _log_file_handle
    if _log_file_handle is None:
        return
    sys.stdout = _console_stdout
    sys.stderr = _console_stderr
    _log_file_handle.flush()
    _log_file_handle.close()
    _log_file_handle = None
