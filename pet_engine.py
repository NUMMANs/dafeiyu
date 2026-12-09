import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from config import DATA_DIR

DB_PATH = DATA_DIR / "dafeiyu.db"
logger = logging.getLogger("dafeiyu.pet")

_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.I | re.S)
_THINK_OPEN_RE = re.compile(r"<think\b[^>]*>", re.I)
_THINK_ANY_RE = re.compile(r"</?(?:think|answer)\b[^>]*>", re.I)


def scrub_think(text: str) -> str:
    """
    清洗写进聊天历史的图片摘要：绝不能把视觉模型的思考草稿当成群友说的话存下来。

    未闭合的 `<think`（被 max_tokens 截断）后面全是草稿，直接丢弃；
    剥完什么都不剩就返回空串，由调用方退化成「[发了一张图片]」。
    """
    s = _THINK_BLOCK_RE.sub("", text or "")
    parts = _THINK_OPEN_RE.split(s)
    if len(parts) > 1:
        s = parts[0]
    if re.search(r"</think\s*>", s, flags=re.I):
        s = re.split(r"</think\s*>", s, flags=re.I)[-1]
    s = _THINK_ANY_RE.sub("", s)
    return " ".join(s.split()).strip()

LEVEL_TITLES = [
    (0, "Lv.1 小鱼苗"),
    (120, "Lv.2 摸鱼学徒"),
    (350, "Lv.3 白饭干饭王"),
    (800, "Lv.4 群聊大肥鱼"),
    (1600, "Lv.5 赛博深海巨鲸"),
    (3200, "Lv.6 吞噬Token之神"),
]


def calc_level(exp: int) -> tuple[int, str, int | None]:
    """返回 (等级数字, 称号, 下一级所需经验或None)"""
    level_idx = 0
    for idx, (threshold, _) in enumerate(LEVEL_TITLES):
        if exp >= threshold:
            level_idx = idx
    next_threshold = LEVEL_TITLES[level_idx + 1][0] if level_idx + 1 < len(LEVEL_TITLES) else None
    return level_idx + 1, LEVEL_TITLES[level_idx][1], next_threshold


def affinity_title(score: int) -> str:
    if score >= 85:
        return "挚爱饲主"
    if score >= 55:
        return "白饭金主"
    if score >= 25:
        return "熟脸铲屎官"
    return "路过群友"


def progress_bar(value: int, total: int = 100, width: int = 10) -> str:
    filled = max(0, min(width, round(value / total * width)))
    return "█" * filled + "░" * (width - filled)


@dataclass
class PetStatus:
    hunger: int
    mood: int
    exp: int
    level: int
    title: str
    next_exp: int | None
    total_tokens: int
    total_images: int
    total_messages: int
    mood_tag: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "hunger": self.hunger,
            "mood": self.mood,
            "exp": self.exp,
            "level": self.level,
            "title": self.title,
            "next_exp": self.next_exp,
            "total_tokens": self.total_tokens,
            "total_images": self.total_images,
            "total_messages": self.total_messages,
            "mood_tag": self.mood_tag,
            "is_hungry": self.hunger <= 25,
        }


def _caption_cap() -> int:
    """图片摘要落库上限；与 brain.IMAGE_CAPTION_CHARS 同一口径，夜间可热调。"""
    try:
        import tuning
        return tuning.get_int("IMAGE_CAPTION_CHARS", 400)
    except Exception:  # noqa: BLE001 - 拿不到配置就退回默认
        return 400


# chat_history.source：这一行的话是谁「决定」的。
#   chat    = 大肥鱼自己的 LLM 组织出来的话（默认，也是唯一算「她说过」的）
#   command = /命令 链路产出的文字：模板话术（/状态 /投喂 /帮助…），以及命令里
#             别的 LLM/工具写的正文（/简报 /总结 /写日记 /dsh…）
# 用户 2026-12-09 明确要求：命令触发的话不是她的语言，不计入 L3 注入与人格评判。
# 所以默认查询只取 chat；控制台/审计要看全部时显式传 sources=None。
SOURCE_CHAT = "chat"
SOURCE_COMMAND = "command"
SPEECH_SOURCES: tuple[str, ...] = (SOURCE_CHAT,)


def _source_clause(sources: tuple[str, ...] | None) -> tuple[str, tuple[str, ...]]:
    """把 sources 转成 SQL 片段。None = 不过滤（给控制台/审计用）。"""
    if not sources:
        return "", ()
    return " AND source IN (" + ",".join("?" * len(sources)) + ")", tuple(sources)


class PetEngine:
    """大肥鱼养成数值与群友记忆引擎（SQLite 持久化）"""

    def __init__(self, db_path: Path = DB_PATH):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pet_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    hunger INTEGER NOT NULL DEFAULT 75,
                    mood INTEGER NOT NULL DEFAULT 80,
                    exp INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    total_images INTEGER NOT NULL DEFAULT 0,
                    total_messages INTEGER NOT NULL DEFAULT 0,
                    last_decay_ts REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_affinity (
                    group_id TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    affinity INTEGER NOT NULL DEFAULT 10,
                    feed_count INTEGER NOT NULL DEFAULT 0,
                    msg_count INTEGER NOT NULL DEFAULT 0,
                    last_seen_ts REAL NOT NULL,
                    PRIMARY KEY (group_id, user_name)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    image_path TEXT,
                    sticker_url TEXT,
                    created_ts REAL NOT NULL,
                    source TEXT NOT NULL DEFAULT 'chat'
                )
                """
            )
            # 老库补列：2026-12-09 之前没有 source，一律当「她自己说的话」（chat）。
            cols = {row[1] for row in cur.execute("PRAGMA table_info(chat_history)").fetchall()}
            if "source" not in cols:
                cur.execute(
                    "ALTER TABLE chat_history ADD COLUMN source TEXT NOT NULL DEFAULT 'chat'"
                )
                logger.info("chat_history 补上 source 列（历史行默认 chat）")

            cur.execute("SELECT id FROM pet_state WHERE id = 1")
            if cur.fetchone() is None:
                cur.execute(
                    "INSERT INTO pet_state (id, hunger, mood, exp, total_tokens, total_images, total_messages, last_decay_ts) VALUES (1, 75, 80, 0, 0, 0, 0, ?)",
                    (time.time(),),
                )
            self._conn.commit()

    def _apply_natural_decay_locked(self) -> None:
        """随时间自然消耗饱食度与心情（每 30 分钟掉 2 点饱食度、1 点心情）"""
        cur = self._conn.cursor()
        row = cur.execute("SELECT * FROM pet_state WHERE id = 1").fetchone()
        now = time.time()
        elapsed_min = (now - row["last_decay_ts"]) / 60.0
        steps = int(elapsed_min // 30)
        if steps > 0:
            new_hunger = max(5, row["hunger"] - steps * 2)
            new_mood = max(15, row["mood"] - steps * 1)
            cur.execute(
                "UPDATE pet_state SET hunger = ?, mood = ?, last_decay_ts = ? WHERE id = 1",
                (new_hunger, new_mood, now),
            )
            self._conn.commit()

    def _infer_mood_tag(self, hunger: int, mood: int) -> str:
        if hunger <= 25:
            return "hungry"
        if mood >= 75:
            return "happy"
        if mood <= 40:
            return "sleepy"
        return "happy"

    def get_status(self) -> PetStatus:
        with self._lock:
            self._apply_natural_decay_locked()
            row = self._conn.execute("SELECT * FROM pet_state WHERE id = 1").fetchone()
            level, title, next_exp = calc_level(row["exp"])
            return PetStatus(
                hunger=row["hunger"],
                mood=row["mood"],
                exp=row["exp"],
                level=level,
                title=title,
                next_exp=next_exp,
                total_tokens=row["total_tokens"],
                total_images=row["total_images"],
                total_messages=row["total_messages"],
                mood_tag=self._infer_mood_tag(row["hunger"], row["mood"]),
            )

    def get_user_affinity(self, group_id: str, user_name: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_affinity WHERE group_id = ? AND user_name = ?",
                (group_id, user_name),
            ).fetchone()
            if not row:
                return {
                    "user_name": user_name,
                    "affinity": 10,
                    "title": affinity_title(10),
                    "feed_count": 0,
                    "msg_count": 0,
                }
            return {
                "user_name": row["user_name"],
                "affinity": row["affinity"],
                "title": affinity_title(row["affinity"]),
                "feed_count": row["feed_count"],
                "msg_count": row["msg_count"],
            }

    def record_interaction(
        self,
        group_id: str,
        user_name: str,
        tokens_used: int = 0,
        had_image: bool = False,
        hunger_delta: int = 4,
        mood_delta: int = 2,
        exp_delta: int = 8,
        affinity_delta: int = 2,
        is_feed: bool = False,
    ) -> PetStatus:
        with self._lock:
            self._apply_natural_decay_locked()
            row = self._conn.execute("SELECT * FROM pet_state WHERE id = 1").fetchone()

            # 吃掉的 Token 越多，额外多涨一点饱食度和经验（赛博吃白饭！）
            bonus_hunger = min(10, tokens_used // 250)
            bonus_exp = min(15, tokens_used // 150)

            new_hunger = max(0, min(100, row["hunger"] + hunger_delta + bonus_hunger))
            new_mood = max(0, min(100, row["mood"] + mood_delta))
            new_exp = row["exp"] + exp_delta + bonus_exp
            new_tokens = row["total_tokens"] + max(0, tokens_used)
            new_images = row["total_images"] + (1 if had_image else 0)
            new_msgs = row["total_messages"] + 1

            self._conn.execute(
                """
                UPDATE pet_state
                SET hunger = ?, mood = ?, exp = ?, total_tokens = ?, total_images = ?, total_messages = ?
                WHERE id = 1
                """,
                (new_hunger, new_mood, new_exp, new_tokens, new_images, new_msgs),
            )

            now = time.time()
            u_row = self._conn.execute(
                "SELECT * FROM user_affinity WHERE group_id = ? AND user_name = ?",
                (group_id, user_name),
            ).fetchone()
            if u_row is None:
                self._conn.execute(
                    """
                    INSERT INTO user_affinity (group_id, user_name, affinity, feed_count, msg_count, last_seen_ts)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        group_id,
                        user_name,
                        max(0, min(100, 10 + affinity_delta)),
                        1 if is_feed else 0,
                        1,
                        now,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE user_affinity
                    SET affinity = ?, feed_count = ?, msg_count = ?, last_seen_ts = ?
                    WHERE group_id = ? AND user_name = ?
                    """,
                    (
                        max(0, min(100, u_row["affinity"] + affinity_delta)),
                        u_row["feed_count"] + (1 if is_feed else 0),
                        u_row["msg_count"] + 1,
                        now,
                        group_id,
                        user_name,
                    ),
                )

            self._conn.commit()
            level, title, next_exp = calc_level(new_exp)
            return PetStatus(
                hunger=new_hunger,
                mood=new_mood,
                exp=new_exp,
                level=level,
                title=title,
                next_exp=next_exp,
                total_tokens=new_tokens,
                total_images=new_images,
                total_messages=new_msgs,
                mood_tag=self._infer_mood_tag(new_hunger, new_mood),
            )

    def get_leaderboard(self, group_id: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        with self._lock:
            if group_id:
                rows = self._conn.execute(
                    """
                    SELECT user_name, affinity, feed_count, msg_count
                    FROM user_affinity
                    WHERE group_id = ?
                    ORDER BY affinity DESC, feed_count DESC
                    LIMIT ?
                    """,
                    (group_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT user_name, MAX(affinity) as affinity, SUM(feed_count) as feed_count, SUM(msg_count) as msg_count
                    FROM user_affinity
                    GROUP BY user_name
                    ORDER BY affinity DESC, feed_count DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [
                {
                    "user_name": r["user_name"],
                    "affinity": r["affinity"],
                    "title": affinity_title(r["affinity"]),
                    "feed_count": r["feed_count"],
                    "msg_count": r["msg_count"],
                }
                for r in rows
            ]

    def append_history(
        self,
        group_id: str,
        sender: str,
        role: str,
        content: str,
        image_path: str | None = None,
        sticker_url: str | None = None,
        source: str = SOURCE_CHAT,
    ) -> None:
        """写一条会话历史。source=command 表示这不是她自己决定的语言（见文件头注释）。"""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO chat_history
                    (group_id, sender, role, content, image_path, sticker_url, created_ts, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (group_id, sender, role, content, image_path, sticker_url, time.time(), source),
            )
            self._conn.commit()

    def last_message_ts(self, group_id: str, role: str | None = None) -> float:
        """这个群最后一条历史消息的时间（可限定 role="assistant" 只看她自己说的）。

        用途：进程刚重启时内存里的「群里最后一次动静」是空的，而 wxauto 一天会重连
        几十次、回回重建实例——以前每次重启都从「此刻」重新计时，冷场分享永远等不够，
        现在用 db 里的真实时间戳把基线补回来。
        """
        sql = "SELECT MAX(created_ts) FROM chat_history WHERE group_id = ?"
        args: list[Any] = [group_id]
        if role:
            sql += " AND role = ?"
            args.append(role)
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        try:
            return float(row[0] or 0.0)
        except (TypeError, ValueError, IndexError):
            return 0.0

    def count_recent_messages(self, group_id: str, since_ts: float, role: str | None = None) -> int:
        """最近一段时间里有多少条消息（可限定 role="user" 只看群友说的）。

        用途：判断「群里现在有没有人」。她自己在空屋子里分享奇葩零食，
        群里只会觉得这机器人开始自言自语（2026-11-29 复盘：0:35、8:00 各一条）。
        """
        sql = "SELECT COUNT(*) FROM chat_history WHERE group_id = ? AND created_ts >= ?"
        args: list[Any] = [group_id, float(since_ts)]
        if role:
            sql += " AND role = ?"
            args.append(role)
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        try:
            return int(row[0] or 0)
        except (TypeError, ValueError, IndexError):
            return 0

    def get_recent_history(
        self,
        group_id: str,
        limit: int = 12,
        sources: tuple[str, ...] | None = SPEECH_SOURCES,
    ) -> list[dict[str, Any]]:
        """最近几条历史。默认只取「她自己说的」——命令模板话术不算（2026-12-09）。"""
        clause, extra = _source_clause(sources)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT sender, role, content, image_path, sticker_url, created_ts, source
                FROM chat_history
                WHERE group_id = ?
                """
                + clause
                + """
                ORDER BY id DESC
                LIMIT ?
                """,
                (group_id, *extra, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def get_history_between(
        self,
        group_id: str,
        start_ts: float,
        end_ts: float,
        limit: int = 3000,
        sources: tuple[str, ...] | None = SPEECH_SOURCES,
    ) -> list[dict[str, Any]]:
        """取某时间段内的完整群聊记录（按时间正序），供夜间 L1/L2 用全天素材。

        以前夜间养护只取「最近 40 条」，实测 11-25 当天 266 条里只看到 15%，
        上午和下午的内容完全没进提炼视野。这里按逻辑日整段取出来。
        默认剔除 /命令 产出的文字：那些不是她的语言，不该进夜间提炼与人格复盘。
        """
        clause, extra = _source_clause(sources)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT sender, role, content, image_path, sticker_url, created_ts, source
                FROM chat_history
                WHERE group_id = ? AND created_ts >= ? AND created_ts < ?
                """
                + clause
                + """
                ORDER BY id ASC
                LIMIT ?
                """,
                (group_id, start_ts, end_ts, *extra, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_groups_with_history(self) -> list[dict[str, Any]]:
        """列出库里有聊天记录的群（群号 / 条数 / 最近一条时间），供夜间外部写入遍历。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT group_id, COUNT(*) AS cnt, MAX(created_ts) AS last_ts
                FROM chat_history
                WHERE group_id != ''
                GROUP BY group_id
                ORDER BY cnt DESC
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            last_ts = float(r["last_ts"] or 0)
            out.append(
                {
                    "group_id": r["group_id"],
                    "cnt": int(r["cnt"]),
                    "last": datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d %H:%M")
                    if last_ts
                    else "",
                }
            )
        return out

    def count_history_between(self, start_ts: float, end_ts: float) -> int:
        """统计某时间段内的群聊消息条数（含机器人自己说的），供每日统计报告引用。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM chat_history WHERE created_ts >= ? AND created_ts < ?",
                (start_ts, end_ts),
            ).fetchone()
            return int(row[0]) if row else 0

    def list_history(
        self,
        group_id: str,
        limit: int | None = None,
        offset: int = 0,
        newest_first: bool = False,
        sources: tuple[str, ...] | None = SPEECH_SOURCES,
    ) -> list[dict[str, Any]]:
        """按 id 顺序取 L3 会话（默认从旧到新），供占用统计与压缩使用。

        默认只取她自己说的（source=chat）：/命令 的模板话术与命令链路里别的
        LLM/工具写的文字不进 L3，避免下一轮把「养殖报告」当成她刚说过的话。
        控制台要连命令回复一起显示时显式传 sources=None。
        """
        order = "DESC" if newest_first else "ASC"
        clause, extra = _source_clause(sources)
        sql = (
            "SELECT id, sender, role, content, image_path, created_ts, source "
            f"FROM chat_history WHERE group_id = ?{clause} ORDER BY id {order}"
        )
        args: tuple = (group_id, *extra)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args = (*args, limit, offset)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def delete_history_ids(self, ids: list[int]) -> int:
        """按 id 删除 L3 会话行（调用方必须先完成归档）。返回实际删除条数。"""
        if not ids:
            return 0
        deleted = 0
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                marks = ",".join("?" * len(chunk))
                cur = self._conn.execute(f"DELETE FROM chat_history WHERE id IN ({marks})", chunk)
                deleted += cur.rowcount or 0
            self._conn.commit()
        return deleted

    def update_history_content_by_image(self, group_id: str, image_path: str, caption: str) -> None:
        # 视觉模型偶尔会把 <think> 思考草稿当正文返回，这里必须洗掉再落库，
        # 否则这段话会作为一条「群友消息」永久留在历史里，每轮都喂给模型
        # 上限跟 brain 的图片摘要口径对齐（默认 400）：2026-12-03 那张配置截图
        # 只存下 23 字，型号/显卡一个没留，她后面两轮全靠猜。
        clean_cap = scrub_think(caption)[: _caption_cap()]
        clean_path = (image_path or "").strip()
        if not clean_path:
            return
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, content FROM chat_history
                WHERE group_id = ? AND image_path = ?
                ORDER BY id DESC LIMIT 1
                """,
                (group_id, clean_path),
            ).fetchone()
            if not row:
                return
            cur_content = (row["content"] or "").strip()
            if not clean_cap:
                # 摘要被洗空了（全是思考草稿），只在原来是空消息时补一个占位
                if cur_content:
                    return
                new_content = "[发了一张图片]"
            elif not cur_content:
                new_content = f"[发了一张图片：{clean_cap}]"
            elif "[图片内容：" not in cur_content and "[发了一张图片：" not in cur_content:
                new_content = f"{cur_content}\n[图片内容：{clean_cap}]"
            else:
                return
            self._conn.execute(
                "UPDATE chat_history SET content = ? WHERE id = ?",
                (new_content, row["id"]),
            )
            self._conn.commit()

    def get_recent_images(self, group_id: str, limit: int = 8) -> list[dict[str, Any]]:
        max_limit = max(1, limit)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT sender, content, image_path, created_ts
                FROM chat_history
                WHERE group_id = ? AND role = 'user' AND image_path IS NOT NULL AND image_path != ''
                ORDER BY id DESC
                LIMIT ?
                """,
                (group_id, max(max_limit * 3, 24)),
            ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            img_str = str(r["image_path"] or "").strip()
            if not img_str:
                continue
            p = Path(img_str)
            if not p.is_file() or p.stat().st_size <= 0:
                continue
            results.append(
                {
                    "index": len(results) + 1,
                    "sender": str(r["sender"] or "群友"),
                    "image_path": img_str,
                    "content": str(r["content"] or ""),
                    "created_ts": float(r["created_ts"] or 0.0),
                }
            )
            if len(results) >= max_limit:
                break
        return results


pet_engine = PetEngine()
