"""Bounded extraction of local attachments, with optional Office/PDF converters."""

from __future__ import annotations

import logging
import re
import sys
import zipfile
from pathlib import Path

MAX_FILE_BYTES = 15 * 1024 * 1024
TEXT_SUFFIXES = frozenset({".csv", ".txt", ".md"})
OFFICE_SUFFIXES = frozenset({".docx", ".xlsx", ".pptx"})
SUPPORTED_SUFFIXES = TEXT_SUFFIXES | OFFICE_SUFFIXES | {".pdf"}
logger = logging.getLogger(__name__)


def _decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _compact(text: str, limit: int) -> str:
    lines = []
    for line in text.splitlines():
        line = re.sub(r"[\x00-\x1f\x7f]+", " ", line).strip()
        if line:
            lines.append(line)
    text = "\n".join(lines)
    if len(text) <= limit or limit < 50:
        return text[:limit]
    marker = "\n…（中间省略）…\n"
    remaining = limit - len(marker)
    head = remaining * 3 // 4
    return text[:head].rstrip() + marker + text[-(remaining - head):].lstrip()


def extract_file_summary(file_path: Path, max_chars: int = 3000) -> str:
    """Return a bounded text excerpt or an empty string when extraction is unavailable."""
    if max_chars <= 0:
        return ""
    path = Path(file_path)
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        return ""
    try:
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_FILE_BYTES:
            return ""
        if suffix in TEXT_SUFFIXES:
            with path.open("rb") as source:
                raw = source.read(MAX_FILE_BYTES + 1)
            return _compact(_decode(raw), max_chars) if len(raw) <= MAX_FILE_BYTES else ""
        if suffix in OFFICE_SUFFIXES:
            with zipfile.ZipFile(path) as archive:
                members = archive.infolist()
                if len(members) > 4000 or sum(item.file_size for item in members) > 60 * 1024 * 1024:
                    return ""
        from markitdown import MarkItDown

        converted = MarkItDown(enable_plugins=False).convert_local(str(path))
        return _compact(converted.text_content, max_chars)
    except ImportError:
        logger.debug("MarkItDown or the attachment converter is unavailable")
    except Exception as exc:
        logger.debug("Attachment extraction failed: %s", type(exc).__name__)
    return ""


if __name__ == "__main__" and len(sys.argv) == 2:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(extract_file_summary(Path(sys.argv[1])))
