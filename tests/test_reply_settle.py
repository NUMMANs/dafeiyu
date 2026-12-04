"""「开口前短去抖」的回归测试（2026-12-04）。

现场：2026-12-03 18:42 xxkk🥕 先 @ 问「这个电脑多少钱 怎么样」，图 12 秒后才到，
她按「没图」答一轮、按「纯图」答一轮，两轮都只看到半截信息。
这组测试钉住四件事：

1. 判定通过后不立刻生成，先等 REPLY_SETTLE_SEC；期间新到的文字并进同一轮；
2. 期间到的图直接挂到这一轮（图文一起看），不再单独走「纯图要不要接」；
3. 引用我的消息是强信号，不去抖；指令不并入，直接让挂起的那轮发车；
4. 等太久有封顶（REPLY_SETTLE_MAX_WAIT_SEC），不会因为群里一直说话就永远不开口。
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bot_core as core_module
from bot_core import BotResponse
from pet_engine import PetEngine


class ReplySettleTests(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.image = Path(workspace) / "pc.png"
        self.image.write_bytes(b"fixture")
        engine = PetEngine(Path(workspace) / "test.db")
        self.addCleanup(engine._conn.close)
        self.enterContext(patch.object(core_module, "pet_engine", engine))
        self.enterContext(patch.multiple(
            core_module.settings,
            BOT_NAME="大肥鱼",
            TRIGGER_KEYWORDS=["@大肥鱼"],
            GROUP_AT_ONLY=True,
            TOOL_LINK_ENABLED=False,
            ENABLE_TOOL_ROUTER=False,
            ENABLE_TRIGGER_DEBOUNCE=False,
            ENABLE_REPLY_SETTLE=True,
            REPLY_SETTLE_SEC=1.2,
            REPLY_SETTLE_MAX_WAIT_SEC=3.0,
        ))
        self.clock = self.enterContext(patch.object(core_module.time, "time", return_value=1000))
        self.enterContext(patch.object(core_module.sticker_manager, "maybe_steal_meme"))
        self.enterContext(patch.object(core_module.sticker_manager, "to_web_url", return_value=None))
        self.enterContext(patch.object(core_module.emotion_sm, "on_user_message"))
        self.enterContext(patch.object(core_module.heartflow, "drain"))
        self.core = core_module.DaFeiYuBotCore()
        self.compose = self.enterContext(patch.object(
            self.core, "_compose_reply",
            return_value=BotResponse(should_reply=True, text="看到了", bubbles=["看到了"]),
        ))
        self.caption = self.enterContext(patch.object(self.core, "_caption_image_async"))
        self.roast = self.enterContext(patch.object(self.core, "_worth_roasting_image"))

    def test_mention_waits_then_answers_once(self):
        result = self.core.handle_message("甲群", "甲", "@大肥鱼 这电脑怎么样")
        self.assertFalse(result.should_reply)
        self.compose.assert_not_called()

        self.clock.return_value = 1001.0  # 1000 + 1.2 才到点，这会儿还没到
        self.assertEqual(self.core.pop_due_triggers(now=1001.0), [])
        self.compose.assert_not_called()

        self.clock.return_value = 1002
        results = self.core.pop_due_triggers(now=1002)
        self.assertEqual(len(results), 1)
        self.assertEqual(self.compose.call_count, 1)
        self.assertIn("这电脑怎么样", self.compose.call_args.kwargs["text"])

    def test_follow_up_text_merges_into_same_turn(self):
        self.core.handle_message("甲群", "甲", "@大肥鱼 这电脑怎么样")
        self.clock.return_value = 1001
        merged = self.core.handle_message("甲群", "甲", "京东上好像七千多")
        self.assertFalse(merged.should_reply)
        self.clock.return_value = 1002.4  # 第二句在 1001 到，due = 1002.2，已到点
        results = self.core.pop_due_triggers(now=1002.4)
        self.assertEqual(len(results), 1)
        text = self.compose.call_args.kwargs["text"]
        self.assertIn("这电脑怎么样", text)
        self.assertIn("京东上好像七千多", text)
        self.assertEqual(self.compose.call_count, 1)

    def test_image_arriving_during_window_joins_the_turn(self):
        self.core.handle_message("甲群", "甲", "@大肥鱼 这个配置多少钱")
        self.clock.return_value = 1000.6
        merged = self.core.handle_message("甲群", "甲", image_path=self.image)
        self.assertFalse(merged.should_reply)
        self.roast.assert_not_called()  # 不能再去走「纯图要不要接」
        self.clock.return_value = 1002
        self.core.pop_due_triggers(now=1002)
        kwargs = self.compose.call_args.kwargs
        self.assertEqual(kwargs["image_path"], self.image)
        self.assertFalse(kwargs["image_only"])
        self.assertEqual(self.compose.call_count, 1)

    def test_quoted_reply_skips_the_wait(self):
        result = self.core.handle_message(
            "甲群", "甲", "@大肥鱼 那你说呢", quoted_sender="大肥鱼",
        )
        self.assertTrue(result.should_reply)
        self.assertEqual(self.compose.call_count, 1)

    def test_wait_is_capped_while_group_keeps_talking(self):
        self.core.handle_message("甲群", "甲", "@大肥鱼 这电脑怎么样")
        for offset in (0.8, 1.6, 2.4):  # 每来一句都往后推 due
            self.clock.return_value = 1000 + offset
            self.core.handle_message("甲群", "甲", f"补充 {offset}")
        # 封顶 3.0s：即使 due 被推到 1003.6，到 1003 也必须发车
        self.clock.return_value = 1003
        results = self.core.pop_due_triggers(now=1003)
        self.assertEqual(len(results), 1)

    def test_command_flushes_pending_reply(self):
        self.core.handle_message("甲群", "甲", "@大肥鱼 这电脑怎么样")
        self.clock.return_value = 1000.4
        with patch.object(self.core, "_handle_command", return_value=None) as cmd:
            self.core.handle_message("甲群", "甲", "/状态")
            cmd.assert_called_once()
        # 指令不并入，挂起的那轮立刻到点
        self.clock.return_value = 1000.5
        results = self.core.pop_due_triggers(now=1000.5)
        self.assertEqual(len(results), 1)
        self.assertNotIn("/状态", self.compose.call_args.kwargs["text"])

    def test_lead_delay_hint_is_carried_to_sender(self):
        self.core.handle_message("甲群", "甲", "@大肥鱼 这电脑怎么样")
        self.clock.return_value = 1002
        results = self.core.pop_due_triggers(now=1002)
        self.assertGreaterEqual(results[0][1].lead_delay_hint, 0.0)


if __name__ == "__main__":
    unittest.main()
