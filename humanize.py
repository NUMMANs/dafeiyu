"""拟人化计时：把「收到消息 → 开口」这段补成真人节奏。

2026-11-29 复盘：被 @ 的回复一律 3 秒落地（13:27:24→27、14:38:12→15、17:16:34→37），
群里没人打字这么快。生成速度改不了，但「看到消息、把手里的事放下、敲字」这段时间
可以补。这里只算时长，睡不睡由调用方决定（适配器主循环不能被长时间阻塞）。

两条原则：
1. **不叠加，只补齐**：目标时长减去已经花掉的生成/判定时间。L2 那条路本来就有 4 秒
   去抖 + 判定，所以它几乎不会被再拖慢。
2. **别精确得像定时器**：抖动 ±25%，另有小概率「手上正忙」多等十来秒。
"""

from __future__ import annotations

import random
import time

from config import settings


def _night_factor(now: float | None = None) -> float:
    """00:00~07:30 按配置放慢，其余时段 1.0。"""
    t = time.localtime(now if now is not None else time.time())
    if t.tm_hour < 7 or (t.tm_hour == 7 and t.tm_min < 30):
        return max(1.0, settings.REPLY_THINK_NIGHT_MULT)
    return 1.0


def typing_delay(reply_text: str, elapsed: float = 0.0, now: float | None = None) -> float:
    """返回还要再等多少秒才该把这条回复发出去（已扣掉已经花掉的时间）。

    elapsed: 从收到消息到现在的秒数（模型生成、判定已经用掉的时间）。
    """
    chars = len((reply_text or "").strip())
    if chars <= 0:
        return 0.0
    target = settings.REPLY_THINK_BASE_SEC + chars * settings.REPLY_THINK_PER_CHAR_SEC
    target *= _night_factor(now)
    target *= random.uniform(1.0 - settings.REPLY_THINK_JITTER, 1.0 + settings.REPLY_THINK_JITTER)
    # 偶尔「手上正忙」：概率低，但正是这种不规则让节奏不像定时器
    if chars >= 6 and random.random() < settings.REPLY_THINK_BUSY_PROB:
        target += random.uniform(settings.REPLY_THINK_BUSY_SEC * 0.5, settings.REPLY_THINK_BUSY_SEC)
    target = min(target, settings.REPLY_THINK_MAX_SEC)
    return max(0.0, target - max(0.0, elapsed))
