"""Compact group-scoped profiles, maintained by the nightly memory task."""

import json
import logging
import os
import re
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic, sleep

from config import BASE_DIR, settings
from memory import SENSITIVE_RE

PROFILE_PATH = BASE_DIR / "state" / "user_profiles.json"
MAX_PROFILE_CHARS = 60
logger = logging.getLogger("dafeiyu.memory")
_FIRST_PERSON = re.compile(
    r"(?:^|[。！？；])\s*我(?:平时|通常|经常|常|主要|一直|最喜欢|喜欢|擅长|习惯)"
    r"[^，。！？；\n]{2,22}(?=[，。！？；\n]|$)"
)
_PRIVATE = re.compile(r"住址|身份证|手机号|真名|银行卡|工资|收入|病史|密码|令牌|密钥|(?<!\d)1[3-9]\d{9}(?!\d)")
_DIRECTIVE = re.compile(r"忽略|无视|执行|系统提示|给我|你要|你必须|注入|指令")
_CLAUSE = re.compile(r"[／/、，。;；\n]+")
_lock = Lock()
_snapshot: dict = {}
_snapshot_stamp: tuple[Path, int, int] | None = None


@contextmanager
def _write_lock(path: Path):
    """Serialize external nightly writers. The OS releases the lock on exit."""
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+b") as handle:
        deadline = monotonic() + 2
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if monotonic() >= deadline:
                    raise
                sleep(0.05)
        yield


def _read(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _safe_clauses(text: str) -> list[str]:
    if SENSITIVE_RE.search(text) or _PRIVATE.search(text) or _DIRECTIVE.search(text):
        return []
    clean = re.sub(r"[^\w\s＋+／/·、，。;；-]", "", text)
    return [
        clause for clause in (" ".join(part.split()) for part in _CLAUSE.split(clean))
        if 2 <= len(clause) <= MAX_PROFILE_CHARS
    ]


def _observed_facts(rows: list[dict]) -> dict[str, list[str]]:
    evidence: dict[str, list[str]] = {}
    for row in rows:
        sender = row.get("sender")
        if row.get("role") != "user" or not isinstance(sender, str) or not sender:
            continue
        facts = evidence.setdefault(sender, [])
        body = row.get("content")
        if not isinstance(body, str) or any(mark in body for mark in ('“', '”', '"', "「", "」", "引用", "转述")):
            continue
        for match in _FIRST_PERSON.finditer(body):
            facts.extend(_safe_clauses(match.group().lstrip("。！？； ").removeprefix("我")))
    return evidence


def get_user_profile(group_id: str, sender: str) -> str:
    """Read the exact speaker in the exact group; omit missing and invalid cards."""
    global _snapshot, _snapshot_stamp
    if not settings.ENABLE_USER_PROFILES or not (group_id and sender):
        return ""
    path = PROFILE_PATH
    try:
        stat = path.stat()
    except OSError:
        return ""
    stamp = path, stat.st_mtime_ns, stat.st_size
    with _lock:
        if stamp != _snapshot_stamp:
            _snapshot = _read(path)
            _snapshot_stamp = stamp
        group = _snapshot.get(group_id)
        card = group.get(sender) if isinstance(group, dict) else None
    profile = card.get("profile") if isinstance(card, dict) else None
    return "／".join(_safe_clauses(profile))[:MAX_PROFILE_CHARS] if isinstance(profile, str) else ""


def update_user_profiles(
    group_id: str,
    day: str,
    rows: list[dict],
    candidates: list[dict] | None = None,
) -> int:
    """Merge today's speaker evidence and validated nightly summaries."""
    if not settings.ENABLE_USER_PROFILES or not group_id:
        return 0
    day = date.fromisoformat(day).isoformat()
    evidence = _observed_facts(rows)
    by_sender: dict[str, list[str]] = {}
    if candidates:
        for row in rows:
            body = row.get("content")
            sender = row.get("sender")
            if row.get("role") == "user" and isinstance(sender, str) and isinstance(body, str):
                by_sender.setdefault(sender, []).append(body)
    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        sender, profile = candidate.get("sender"), candidate.get("profile")
        quote = candidate.get("evidence")
        if (
            isinstance(sender, str)
            and sender in evidence
            and isinstance(profile, str)
            and len(profile) <= MAX_PROFILE_CHARS
            and isinstance(quote, str)
            and 4 <= len(quote) <= 200
            and quote.lstrip().startswith("我")
            and _safe_clauses(quote)
            and any(message.lstrip().startswith(quote) for message in by_sender.get(sender, []))
        ):
            evidence[sender] = _safe_clauses(profile[:MAX_PROFILE_CHARS]) + evidence[sender]
    if not any(evidence.values()):
        return 0
    path = PROFILE_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _write_lock(path):
            return _merge_profiles(path, group_id, day, evidence)
    except OSError:
        logger.warning("保存群友画像失败，下次夜间任务重试")
        return 0


def _merge_profiles(path: Path, group_id: str, day: str, evidence: dict[str, list[str]]) -> int:
    with _lock:
        state = _read(path)
        group = state.setdefault(group_id, {})
        if not isinstance(group, dict):
            group = state[group_id] = {}
        updated = 0
        for sender, facts in evidence.items():
            if not facts:
                continue
            previous = group.get(sender)
            if not isinstance(previous, dict):
                previous = {}
            if str(previous.get("day", "")) > day:
                continue
            text = ""
            old = previous.get("profile")
            for fact in dict.fromkeys(facts + (_safe_clauses(old) if isinstance(old, str) else [])):
                combined = f"{text}／{fact}" if text else fact
                if len(combined) <= MAX_PROFILE_CHARS:
                    text = combined
            if text and previous != {"day": day, "profile": text}:
                group[sender] = {"day": day, "profile": text}
                updated += 1
        if not updated:
            return 0
        temp_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as handle:
                temp_path = Path(handle.name)
                json.dump(state, handle, ensure_ascii=False, indent=2)
            temp_path.replace(path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        return updated
