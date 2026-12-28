"""Streaming file checks used by the independent verifier.

The verifier must never silently truncate what it inspects: a needle after the first two
megabytes of a file still counts. These helpers read files in bounded chunks and apply the
same newline normalisation as the old whole-file implementation.
"""

from __future__ import annotations

import codecs
import hashlib
from pathlib import Path
from typing import Iterator

CHUNK_SIZE = 64 * 1024


def normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalized_chunks(path: Path, chunk_size: int = CHUNK_SIZE) -> Iterator[str]:
    """Yield UTF-8 (errors=replace) chunks with CRLF/CR normalised to LF."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending_cr = False
    with path.open("rb") as handle:
        while True:
            raw = handle.read(chunk_size)
            final = not raw
            text = decoder.decode(raw, final=final)
            if pending_cr:
                text = "\r" + text
                pending_cr = False
            if not final and text.endswith("\r"):
                text = text[:-1]
                pending_cr = True
            if text:
                yield normalize_text(text)
            if final:
                break


def stream_contains(path: Path, needle: str, chunk_size: int = CHUNK_SIZE) -> bool:
    """True when ``needle`` occurs anywhere in the normalised file text."""
    target = normalize_text(needle)
    if target == "":
        return True
    keep = len(target) - 1
    tail = ""
    for chunk in _normalized_chunks(path, chunk_size):
        window = tail + chunk
        if target in window:
            return True
        tail = window[-keep:] if keep else ""
    return False


def stream_equals(path: Path, expected: str, chunk_size: int = CHUNK_SIZE) -> bool:
    """Match the historical rule: ``content == expected`` or equal after stripping trailing LFs."""
    target = normalize_text(expected).rstrip("\n")
    position = 0
    for chunk in _normalized_chunks(path, chunk_size):
        for char in chunk:
            if position < len(target):
                if char != target[position]:
                    return False
                position += 1
            elif char != "\n":
                return False
    return position == len(target)


def stream_sha256(path: Path, chunk_size: int = CHUNK_SIZE) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            raw = handle.read(chunk_size)
            if not raw:
                break
            digest.update(raw)
    return digest.hexdigest()


__all__ = [
    "CHUNK_SIZE",
    "normalize_text",
    "stream_contains",
    "stream_equals",
    "stream_sha256",
]
