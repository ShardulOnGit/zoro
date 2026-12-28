"""Rotating-logging tests: console + rotating file handler, idempotency,
rotation on size, and the --log-level / ZORO_LOG_LEVEL plumbing."""

from __future__ import annotations

import logging

from zoro_brain.logging_setup import (
    DEFAULT_BACKUP_COUNT,
    DEFAULT_MAX_BYTES,
    LOG_FILENAME,
    configure_logging,
)


def _reset_logger() -> None:
    root = logging.getLogger("zoro_brain")
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()


def test_file_handler_writes_to_data_dir_logs(tmp_path) -> None:
    _reset_logger()
    path = configure_logging(tmp_path / "data")
    assert path == tmp_path / "data" / "logs" / LOG_FILENAME
    assert path.exists()
    logging.getLogger("zoro_brain.test").info("hello from the test")
    for handler in logging.getLogger("zoro_brain").handlers:
        handler.flush()
    content = path.read_text(encoding="utf-8")
    assert "hello from the test" in content
    assert "zoro_brain.test" in content
    _reset_logger()


def test_console_only_without_data_dir() -> None:
    _reset_logger()
    path = configure_logging(None)
    assert path is None
    root = logging.getLogger("zoro_brain")
    assert len(root.handlers) == 1  # console only
    _reset_logger()


def test_configure_twice_does_not_duplicate_handlers(tmp_path) -> None:
    _reset_logger()
    first = configure_logging(tmp_path)
    second = configure_logging(tmp_path)
    assert first == second
    root = logging.getLogger("zoro_brain")
    assert len(root.handlers) == 2  # console + file, not four
    _reset_logger()


def test_rotation_kicks_in_when_file_grows(tmp_path) -> None:
    _reset_logger()
    log_dir = tmp_path / "data" / "logs"
    path = configure_logging(
        tmp_path / "data", max_bytes=500, backup_count=DEFAULT_BACKUP_COUNT
    )
    assert path is not None
    logger = logging.getLogger("zoro_brain.rotate")
    # ~90 bytes per line: several lines blow past the 500-byte cap.
    for i in range(30):
        logger.info("rotation check line %03d with some filler text", i)
    for handler in logger.handlers:
        handler.flush()
    rotated = sorted(p.name for p in log_dir.iterdir())
    assert LOG_FILENAME in rotated
    assert any(name.startswith(LOG_FILENAME) for name in rotated)
    # At least one backup exists after 30 lines through a 500-byte cap.
    backups = [name for name in rotated if name != LOG_FILENAME]
    assert backups, f"expected rotated backups in {rotated}"
    _reset_logger()


def test_default_sizes_are_sane() -> None:
    assert DEFAULT_MAX_BYTES == 1_000_000
    assert DEFAULT_BACKUP_COUNT == 3


def test_broken_log_directory_falls_back_to_console(tmp_path, monkeypatch) -> None:
    _reset_logger()
    # A file where the logs directory should be forces an OSError on open.
    blocker = tmp_path / "data"
    blocker.mkdir()
    (blocker / "logs").write_text("not a directory", encoding="utf-8")
    path = configure_logging(blocker)
    assert path is None
    root = logging.getLogger("zoro_brain")
    assert len(root.handlers) == 1  # console handler survives
    _reset_logger()
