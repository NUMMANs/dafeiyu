"""Optional text-to-speech synthesis for chat replies."""

import asyncio
import logging
import re
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from config import UPLOADS_DIR, settings

logger = logging.getLogger("dafeiyu.tts")

VOICE_REQUEST = re.compile(r"用语音|语音回复|发(?:一)?条语音|念一下|读出来")
VOICE_COMMAND = re.compile(r"/(?:语音|念)(?:\s+|$)")
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\(https?://[^\s)]*\)")
_URL = re.compile(r"(?:https?://|www\.)[^\s，。！？；、）》】]+", re.IGNORECASE)
_EMOJI = re.compile(r"[\U0001f000-\U0001faff\u200d\u20e3\u2600-\u27bf\ufe0e\ufe0f]")
_KAOMOJI = re.compile(r"[（(](?:[^()（）\n\w]|[_oOω▽Д益]){2,24}[）)]")
_REPEATED_PUNCTUATION = re.compile(r"([，。！？；、,.!?;])(?:[，。！？；、,.!?;])+")
_MAX_FILES = 30
_MAX_AGE_SECONDS = 24 * 60 * 60
_TIMEOUT_SECONDS = 3.0
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dafeiyu-tts")
_slots = threading.BoundedSemaphore(4)
_cleanup_lock = threading.Lock()


def clean_speech_text(text: str, max_chars: int) -> str:
    text = _MARKDOWN_LINK.sub(r"\1", (text or "")[:4096])
    text = _URL.sub("", text)
    text = _EMOJI.sub("", text)
    text = _KAOMOJI.sub("", text)
    text = re.sub(r"[\u00b4^*~=]+[_.▽ωД益][\u00b4^*~=]+", "", text)
    text = text.replace("||", "，")
    text = re.sub(r"(?m)^\s*(?:[-+]|\d+[.)])\s+", "", text)
    text = re.sub(r"[#>*_`|\[\]/~]", "", text)
    text = _REPEATED_PUNCTUATION.sub(r"\1", text)
    text = re.sub(r"\s*([，。！？；、])\s*", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip(" ，。！？；、,.!?;")
    if not any(char.isalnum() for char in text):
        return ""
    return text[:max(1, min(300, max_chars))].rstrip()


def _cleanup(directory: Path, keep: Path) -> None:
    with _cleanup_lock:
        entries = []
        cutoff = time.time() - _MAX_AGE_SECONDS
        for path in directory.glob("tts_*.mp3"):
            try:
                entries.append((path.stat().st_mtime, path))
            except OSError:
                continue
        entries.sort(reverse=True)
        spare = _MAX_FILES - 1
        for modified, path in entries:
            if path == keep:
                continue
            if modified >= cutoff and spare:
                spare -= 1
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug("无法清理过期语音 %s", path.name)


async def _save_edge(text: str, voice: str, rate: str, path: Path) -> None:
    import edge_tts

    await asyncio.wait_for(
        edge_tts.Communicate(text, voice, rate=rate).save(str(path)),
        timeout=_TIMEOUT_SECONDS,
    )


def synthesize_speech(
    text: str,
    *,
    voice: str = "",
    rate: str = "",
    out_dir: Path | None = None,
) -> tuple[Path | None, str]:
    """Synthesize up to 300 readable characters into a temporary MP3."""
    if not settings.ENABLE_TTS:
        return None, "语音已关闭"
    cleaned = clean_speech_text(text, settings.TTS_MAX_CHARS)
    if not cleaned:
        return None, "没有可朗读的文字"
    if settings.TTS_BACKEND != "edge":
        return None, "当前语音后端未接入"
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return None, "请在线程中合成语音"

    directory = out_dir if out_dir is not None else UPLOADS_DIR
    output = directory / f"tts_{uuid.uuid4().hex}.mp3"
    partial = output.with_suffix(".part")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        asyncio.run(_save_edge(cleaned, voice or settings.TTS_VOICE, rate or settings.TTS_RATE, partial))
        if partial.stat().st_size <= 0:
            return None, "语音服务返回了空文件"
        partial.replace(output)
    except ImportError:
        return None, "未安装 edge-tts"
    except TimeoutError:
        return None, "语音合成超时"
    except Exception as exc:
        logger.warning("语音合成失败 (%s)", type(exc).__name__)
        return None, "语音合成失败"
    finally:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            logger.debug("无法清理临时语音 %s", partial.name)
    try:
        _cleanup(directory, output)
    except OSError:
        logger.debug("无法清理过期语音")
    return output, "语音已生成"


def submit_speech(text: str) -> Future[tuple[Path | None, str]] | None:
    """Submit without blocking a listener, with a bounded backlog."""
    if not settings.ENABLE_TTS or not _slots.acquire(blocking=False):
        return None
    try:
        pending = _pool.submit(synthesize_speech, text)
    except RuntimeError:
        _slots.release()
        return None
    pending.add_done_callback(lambda _pending: _slots.release())
    return pending
