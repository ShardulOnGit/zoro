"""Rotating file + console logging for the brain.

``configure_logging`` attaches a size-capped :class:`RotatingFileHandler`
(default 1 MiB x 3 backups) under ``<data_dir>/logs/zoro.log`` to the
``zoro_brain`` logger tree, plus a console handler so the launcher and
``python -m zoro_brain`` both keep working. Safe to call twice (idempotent).
"""

from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

LOGGER_NAME = "zoro_brain"
DEFAULT_MAX_BYTES = 1_000_000  # ~1 MiB per file
DEFAULT_BACKUP_COUNT = 3
LOG_FILENAME = "zoro.log"
LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


def configure_logging(
    data_dir: str | Path | None,
    *,
    level: str = "INFO",
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> Path | None:
    """Wire rotating logs into the ``zoro_brain`` logger tree.

    Returns the log file path, or None when there is no data directory
    (console-only logging). Calling it twice never duplicates handlers.
    """
    root = logging.getLogger(LOGGER_NAME)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False

    if root.handlers:
        # Already configured: keep handlers, just refresh the level.
        return _log_path(data_dir)

    formatter = logging.Formatter(LOG_FORMAT)

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)

    path = _log_path(data_dir)
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                path,
                maxBytes=max(1_000, max_bytes),
                backupCount=max(0, backup_count),
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)
        except OSError:
            # A broken log destination must never stop the brain.
            root.warning(
                "Could not open the rotating log file; using console only.",
                exc_info=True,
            )
            return None
    return path


def _log_path(data_dir: str | Path | None) -> Path | None:
    if not data_dir:
        return None
    return Path(data_dir) / "logs" / LOG_FILENAME
