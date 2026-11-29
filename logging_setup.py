"""把 logs/bot.log 这个落盘 handler「钉」在 root logger 上。

2026-11-29 复盘时发现：`logs/bot.log` 从 11-28 11:03 之后再没写过一行，真实日志全跑到了
`wechatauto_logs/app_*.log`。原因是 wechatauto 连接微信时会自己 `basicConfig(force=True)`，
把 root 上的 handler 整组换掉——我们先挂的文件 handler 就这么被顶掉了。
控制台没人看、数据库又不记决策过程，等于一整天没有可查的日志。

做法：文件 handler 单独持有引用，后台线程每 20 秒检查一次，被抢走就重新挂回去。
handler 自己的 level 固定 INFO，所以哪怕对方把 root 设成 DEBUG，bot.log 也不会被 httpx 刷屏。
"""

from __future__ import annotations

import logging
import logging.handlers
import threading
import time
from pathlib import Path

from config import BASE_DIR

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

_FILE_HANDLER_NAME = "dafeiyu-bot-file"
_file_handler: logging.Handler | None = None
_guard_started = False
_lock = threading.Lock()


def _make_handler(log_dir: Path, level: int) -> logging.Handler:
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_dir / "bot.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.set_name(_FILE_HANDLER_NAME)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    return handler


def _guard() -> None:
    """后台守护：wechatauto 重连会重设 root handlers，被抢走就挂回来。"""
    logger = logging.getLogger("dafeiyu.logging")
    while True:
        time.sleep(20)
        try:
            root = logging.getLogger()
            if _file_handler is not None and _file_handler not in root.handlers:
                root.addHandler(_file_handler)
                logger.warning("logs/bot.log 的 handler 被第三方库顶掉了，已重新挂回")
        except Exception:  # noqa: BLE001 - 守护线程不能因为日志问题把进程带崩
            pass


def install_file_logging(level: int = logging.INFO) -> logging.Handler:
    """挂上 bot.log 落盘 handler（重复调用无副作用），并启动守护线程。"""
    global _file_handler, _guard_started
    with _lock:
        root = logging.getLogger()
        if root.level > level or root.level == logging.NOTSET:
            root.setLevel(level)
        if _file_handler is None:
            _file_handler = _make_handler(BASE_DIR / "logs", level)
        if _file_handler not in root.handlers:
            root.addHandler(_file_handler)
        if not _guard_started:
            _guard_started = True
            threading.Thread(target=_guard, daemon=True, name="log-guard").start()
        return _file_handler
