"""L3 注入通道：工具 LLM 唯一被允许「往大肥鱼脑子里塞东西」的入口。

工具在沙箱里写 l3_inject.json，runner 读出来落进 data/l3_inject.json，
大肥鱼每轮说话时由 brain 读一遍拼进动态上下文。三处设计上的取舍：

1. 不进 chat_history。L3 会话层是整层注入的，一条旁注会被每一轮重复带着走，
   而且会永久留在历史里；这里用带过期时间的独立文件，到点自动消失。
2. 写入受控。工具只能写沙箱里的约定文件，真正落盘由 runner 做校验（长度、条数），
   它没有直接改记忆库或人格文件的路。
3. 全局条数封顶。后台任务再多也不会把上下文顶满，超了只留最新的。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from config import DATA_DIR

DATA_FILE = DATA_DIR / "l3_inject.json"
MAX_ENTRIES = 40
NOTE_MAX_CHARS = 200
FILE_EXCERPT_CHARS = 3000
_WEB_NOTE_PREFIXES = ("网页正文摘录（外部资料", "网页摘要（外部资料）", "刚后台读过的一个链接：")
_WEB_REFERENCE = re.compile(r"https?://|链接|网页|文章|公众号|专栏|帖子|原文|[这那]篇", re.I)
_FILE_REFERENCES = re.compile(
    r"(?<![a-z0-9])(?:pdf|word|excel|xlsx|docx|pptx|csv)(?![a-z0-9])"
    r"|文档|文件|附件|表格|幻灯片|刚才那份|刚发那份",
    re.I,
)
_RECENT_FILE_QUERY = re.compile(
    r"刚才|刚刚|刚发|上面|前面|这[个份张篇]|那[个份张篇]|发的|群里|"
    r"总结|概括|解读|分析|阅读|提取|梳理|写了什么|讲了什么|说了什么|是什么内容|有什么内容|帮.*看看"
)


def _read() -> dict[str, Any]:
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write(data: dict[str, Any]) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_name(f".{DATA_FILE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, DATA_FILE)


@contextlib.contextmanager
def _exclusive():
    """跨进程互斥：链接任务和派活任务可能同时收尾，别互相覆盖注文。

    用临时锁文件而不是 msvcrt/fcntl，Windows / Linux 都能跑；拿不到锁时最多等
    5 秒就跳过本次写入，陈旧锁超过 30 秒自动清掉。
    """
    lock = Path(str(DATA_FILE) + ".lock")
    fd = None
    deadline = time.time() + 5.0
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 30:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                break
            time.sleep(0.03)
    try:
        yield fd is not None
    finally:
        if fd is not None:
            os.close(fd)
            try:
                lock.unlink(missing_ok=True)
            except OSError:
                pass


def clean_note(raw: Any) -> str:
    """一句话事实：压掉换行和多余空白，超长截断。"""
    if not isinstance(raw, str):
        return ""
    text = " ".join(raw.replace("\u3000", " ").split())
    if not text:
        return ""
    return text[:NOTE_MAX_CHARS]


def record_notes(
    group_id: str,
    notes: list[str],
    job_id: str = "",
    ttl_hours: float = 6.0,
    max_notes: int = 5,
) -> int:
    """把一次任务提交的注入内容落盘，返回实际写入条数。"""
    if max_notes <= 0 or not notes:
        return 0
    cleaned: list[str] = []
    for raw in notes:
        text = clean_note(raw)
        if text and text not in cleaned:
            cleaned.append(text)
        if len(cleaned) >= max_notes:
            break
    if not cleaned:
        return 0

    with _exclusive() as acquired:
        if not acquired:
            return 0
        now = time.time()
        entries = [
            e for e in _read().get("entries", [])
            if isinstance(e, dict) and float(e.get("expire_ts") or 0) > now
        ]
        for text in cleaned:
            entries.append(
                {
                    "group_id": (group_id or "").strip(),
                    "text": text,
                    "job_id": job_id,
                    "created_ts": now,
                    "expire_ts": now + max(0.5, float(ttl_hours)) * 3600,
                }
            )
        _write({"entries": entries[-MAX_ENTRIES:]})
    return len(cleaned)


def is_web_note(text: str) -> bool:
    return text.startswith(_WEB_NOTE_PREFIXES)


def load_notes(group_id: str, limit: int = 5, *, query: str = "") -> list[str]:
    """取本群未过期的注文。只有聊到网页时才加入网页资料。"""
    if limit <= 0:
        return []
    now = time.time()
    out: list[str] = []
    for entry in _read().get("entries", []):
        if not isinstance(entry, dict) or entry.get("kind") == "file":
            continue
        if (entry.get("group_id") or "") != (group_id or ""):
            continue
        if float(entry.get("expire_ts") or 0) <= now:
            continue
        text = clean_note(entry.get("text"))
        if text and (not is_web_note(text) or _WEB_REFERENCE.search(query)):
            out.append(text)
    return out[-limit:]


def record_file_excerpt(group_id: str, filename: str, excerpt: str) -> None:
    """Keep recently read attachments within their source group for six hours."""
    filename = clean_note(filename)
    excerpt = excerpt.strip()[:FILE_EXCERPT_CHARS]
    if not group_id or not filename or not excerpt:
        return
    with _exclusive() as acquired:
        if not acquired:
            return
        now = time.time()
        entries = [
            e for e in _read().get("entries", [])
            if isinstance(e, dict) and float(e.get("expire_ts") or 0) > now
        ]
        entries.append({
            "kind": "file", "group_id": group_id, "filename": filename, "text": excerpt,
            "created_ts": now, "expire_ts": now + 6 * 3600,
        })
        _write({"entries": entries[-MAX_ENTRIES:]})


def load_file_excerpt(group_id: str, query: str) -> str:
    """Find a named attachment or the most recent one matching an explicit file reference."""
    now = time.time()
    query = query.casefold()
    entries = [
        e for e in _read().get("entries", [])
        if isinstance(e, dict) and e.get("kind") == "file" and e.get("group_id") == group_id
        and float(e.get("expire_ts") or 0) > now
    ]
    for entry in reversed(entries):
        filename = str(entry.get("filename") or "")
        stem = Path(filename).stem.casefold()
        if filename and (filename.casefold() in query or (len(stem) >= 3 and stem in query)):
            return f"{filename}\n{entry['text']}"
    references = _FILE_REFERENCES.findall(query)
    if not references or not _RECENT_FILE_QUERY.search(query):
        return ""
    suffixes = {
        "pdf": {".pdf"}, "word": {".docx"}, "docx": {".docx"},
        "excel": {".xlsx"}, "xlsx": {".xlsx"}, "表格": {".xlsx", ".csv"}, "csv": {".csv"},
        "pptx": {".pptx"}, "幻灯片": {".pptx"},
    }
    expected = set().union(*(suffixes.get(reference, set()) for reference in references))
    for entry in reversed(entries):
        filename = str(entry.get("filename") or "")
        if not expected or Path(filename).suffix.casefold() in expected:
            return f"{filename}\n{entry['text']}"
    return ""


def read_from_sandbox(sandbox: Path, max_notes: int = 5) -> list[str]:
    """从沙箱读工具写的 l3_inject.json（宽松解析：数组/对象/单字符串都收）。"""
    path = Path(sandbox) / "l3_inject.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return []
    raw_items: list[Any]
    if isinstance(data, dict):
        raw_items = data.get("notes") or data.get("items") or []
        if isinstance(raw_items, str):
            raw_items = [raw_items]
    elif isinstance(data, list):
        raw_items = data
    else:
        return []
    out: list[str] = []
    for raw in raw_items:
        text = clean_note(raw)
        if text and text not in out:
            out.append(text)
        if len(out) >= max(0, max_notes):
            break
    return out
