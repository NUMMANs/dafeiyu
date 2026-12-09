"""/命令 的话不算「她说的」——L3 注入与人格评判都不吃（2026-12-09）。

用户要求：`/命令` 触发的、非大肥鱼 LLM 决定的语言（/状态 /帮助 /统计 的模板话术，
/简报 /总结 /写日记 /dsh 里别的 LLM 与工具写的正文），不计入 L3 注入，也不进人格评判。

做法：chat_history 加 `source` 列，命令回复写 `command`；所有模型侧/复盘侧的读取
默认只要 `chat`。这组测试钉住四层：

1. 引擎默认查询剔掉 command，显式 sources=None 才拿全量（控制台用）；
2. brain._select_l3_history 再兜一道，调用方传全量也不会把命令话术喂给模型；
3. 真走一遍 handle_message("/状态")，落库标 command，且下一轮上下文里看不到它；
4. tools/persona_review.load_messages 夜间读库时按 source 过滤。
"""

import sqlite3
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bot_core as core_module
import brain
import pet_engine as pet_module
import tools.persona_review as review_module
from pet_engine import PetEngine


class EngineSourceTests(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.engine = PetEngine(Path(workspace) / "test.db")
        self.addCleanup(self.engine._conn.close)
        self.engine.append_history("甲群", "群友", "user", "今晚开黑吗")
        self.engine.append_history(
            "甲群", "大肥鱼", "assistant", "来啊，我打野", source=pet_module.SOURCE_CHAT,
        )
        self.engine.append_history(
            "甲群", "大肥鱼", "assistant",
            "🐋 【大肥鱼养殖报告】等级：咸鱼（EXP 120）",
            source=pet_module.SOURCE_COMMAND,
        )

    def test_recent_history_skips_commands_by_default(self):
        contents = [m["content"] for m in self.engine.get_recent_history("甲群", limit=10)]
        self.assertIn("来啊，我打野", contents)
        self.assertNotIn("🐋 【大肥鱼养殖报告】等级：咸鱼（EXP 120）", contents)

    def test_recent_history_can_ask_for_everything(self):
        contents = [
            m["content"]
            for m in self.engine.get_recent_history("甲群", limit=10, sources=None)
        ]
        self.assertIn("🐋 【大肥鱼养殖报告】等级：咸鱼（EXP 120）", contents)

    def test_list_history_and_day_range_skip_commands(self):
        listed = [m["content"] for m in self.engine.list_history("甲群")]
        self.assertNotIn("🐋 【大肥鱼养殖报告】等级：咸鱼（EXP 120）", listed)
        rows = self.engine.get_history_between("甲群", 0, datetime.now().timestamp() + 60)
        self.assertEqual([r["content"] for r in rows], ["今晚开黑吗", "来啊，我打野"])

    def test_old_rows_default_to_chat(self):
        """升级前的老库没有 source 列，补列后必须当「她自己说的」，不能被误杀。"""
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "old.db"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE chat_history (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " group_id TEXT NOT NULL, sender TEXT NOT NULL, role TEXT NOT NULL,"
                " content TEXT NOT NULL, image_path TEXT, sticker_url TEXT,"
                " created_ts REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO chat_history (group_id, sender, role, content, created_ts)"
                " VALUES ('甲群', '大肥鱼', 'assistant', '老版本的回复', 1.0)"
            )
            conn.commit()
            conn.close()
            old = PetEngine(db)
            self.assertEqual([r["content"] for r in old.list_history("甲群")], ["老版本的回复"])
            old._conn.close()


class L3SelectTests(unittest.TestCase):
    def test_select_l3_history_drops_command_rows_even_if_passed(self):
        rows = [
            {"role": "user", "sender": "群友", "content": "今晚玩啥", "source": "chat"},
            {"role": "assistant", "sender": "大肥鱼", "content": "🐋 【使用指南】/投喂 /摸鱼", "source": "command"},
            {"role": "assistant", "sender": "大肥鱼", "content": "上号", "source": "chat"},
        ]
        with patch.multiple(brain.settings, L3_INJECT_ALL=True, L3_INJECT_MAX_TOKENS=90000):
            picked = brain._select_l3_history(rows, sender="群友", text="今晚玩啥")
        self.assertEqual([p["content"] for p in picked], ["今晚玩啥", "上号"])


class CommandFlowTests(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.engine = PetEngine(Path(workspace) / "test.db")
        self.addCleanup(self.engine._conn.close)
        self.enterContext(patch.object(core_module, "pet_engine", self.engine))
        self.enterContext(patch.multiple(
            core_module.settings, BOT_NAME="大肥鱼", ENABLE_REPLY_SETTLE=False,
        ))
        self.core = core_module.DaFeiYuBotCore()

    def test_status_command_is_marked_and_not_in_next_context(self):
        resp = self.core.handle_message("甲群", "群友", "/状态")
        self.assertTrue(resp.should_reply)
        self.assertIn("养殖报告", resp.text)

        raw = self.engine.list_history("甲群", sources=None)
        self.assertEqual(raw[-1]["source"], pet_module.SOURCE_COMMAND)
        self.assertEqual(raw[0]["source"], pet_module.SOURCE_CHAT)  # 群友那句仍是 chat

        # 下一轮组装上下文时（_compose_reply 取历史的口径）不包含养殖报告
        contents = [m["content"] for m in self.engine.list_history("甲群")]
        self.assertNotIn(resp.text, contents)


class PersonaReviewTests(unittest.TestCase):
    def test_load_messages_ignores_command_replies(self):
        workspace = Path(self.enterContext(TemporaryDirectory()))
        db = workspace / "dafeiyu.db"
        ts = datetime(2026, 12, 8, 12, 0).timestamp()
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE chat_history (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " group_id TEXT NOT NULL, sender TEXT NOT NULL, role TEXT NOT NULL,"
            " content TEXT NOT NULL, image_path TEXT, sticker_url TEXT,"
            " created_ts REAL NOT NULL, source TEXT NOT NULL DEFAULT 'chat')"
        )
        conn.executemany(
            "INSERT INTO chat_history (group_id, sender, role, content, created_ts, source)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("甲群", "群友", "user", "今天好累", ts, "chat"),
                ("甲群", "大肥鱼", "assistant", "那就早点睡", ts + 5, "chat"),
                ("甲群", "大肥鱼", "assistant", "🧠 【大肥鱼四层记忆状态】", ts + 9, "command"),
            ],
        )
        conn.commit()
        conn.close()

        with patch.object(review_module, "DATA_DIR", workspace):
            groups = review_module.load_messages(date(2026, 12, 8))
        contents = [m["content"] for m in groups["甲群"]]
        self.assertIn("那就早点睡", contents)
        self.assertNotIn("🧠 【大肥鱼四层记忆状态】", contents)


if __name__ == "__main__":
    unittest.main()
