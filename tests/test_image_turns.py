from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bot_core as core_module
from adapters import wxauto_adapter as wx_module
from brain import BrainReply
import dsh_bridge
from pet_engine import PetEngine
import web_search


class ImageTurnTests(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.image = Path(workspace) / "config.png"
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
            ENABLE_TOOL_ROUTER=True,
            # 这些用例钉的是「图文配对」本身，关掉开口前去抖才能同步断言
            ENABLE_REPLY_SETTLE=False,
        ))
        self.clock = self.enterContext(patch.object(core_module.time, "time", return_value=1000))
        self.enterContext(patch.object(core_module.sticker_manager, "maybe_steal_meme"))
        self.enterContext(patch.object(core_module.emotion_sm, "on_user_message"))
        self.enterContext(patch.object(core_module.heartflow, "drain"))
        self.core = core_module.DaFeiYuBotCore()
        self.compose = self.enterContext(patch.object(
            self.core, "_compose_reply", wraps=self.core._compose_reply,
        ))
        self.reply = self.enterContext(patch.object(core_module.brain, "reply", return_value=BrainReply(
            text="看到了", bubbles=["看到了"], mood="happy", tokens_used=0, used_vision=True,
        )))

    def test_question_and_following_image_are_one_visual_turn(self):
        with patch.object(self.core, "_route_tool_task") as route:
            result = self.core.handle_message("甲群", "甲", "@大肥鱼 这个配置多少钱", wait_for_following_image=True)
            self.assertFalse(result.should_reply)
            self.reply.assert_not_called()
            self.clock.return_value = 1003
            self.core.note_following_image("甲群", "甲")
            self.assertEqual(self.core.pop_due_triggers(now=1005), [])
            self.clock.return_value = 1008
            result = self.core.handle_message("甲群", "甲", image_path=self.image)
            self.assertTrue(result.should_reply)
            self.reply.assert_called_once()
            turn = self.reply.call_args.kwargs
            self.assertEqual(turn["text"], "这个配置多少钱")
            self.assertEqual(turn["image_path"], self.image)
            self.assertFalse(turn["image_only"])
            self.assertEqual(self.core.pop_due_triggers(now=1012), [])
            route.assert_not_called()

    def test_wechat_adapter_holds_mention_while_decoding_the_next_image(self):
        adapter = wx_module.WxAutoAdapter(groups=["甲群"])
        self.addCleanup(adapter.stop)
        room = SimpleNamespace(_wxid="test@chatroom")
        text = SimpleNamespace(type="text", sender="甲", content="@大肥鱼")
        picture = SimpleNamespace(type="image", sender="甲", content="")

        def decode(*args, **kwargs):
            self.assertEqual(self.core.pop_due_triggers(now=1005), [])
            self.clock.return_value = 1006
            return self.image

        with patch.object(wx_module, "bot_core", self.core), patch.object(
            adapter, "_extract_image_path", side_effect=decode,
        ), patch.object(adapter, "_send_response") as send:
            adapter._dispatch_message("甲群", text, room)
            send.assert_not_called()
            self.clock.return_value = 1003
            adapter._dispatch_message("甲群", picture, room)
        send.assert_called_once()
        self.assertEqual(self.reply.call_args.kwargs["image_path"], self.image)
        self.assertFalse(self.reply.call_args.kwargs["image_only"])

    def test_other_senders_image_does_not_consume_pending_question_and_timeout_fires_once(self):
        with patch.object(self.core, "_caption_image_async"), patch.object(
            core_module.random, "random", return_value=1,
        ):
            self.core.handle_message("甲群", "甲", "@大肥鱼 看看这张图", wait_for_following_image=True)
            self.clock.return_value = 1001
            self.core.handle_message("乙群", "甲", image_path=self.image)
            # A different sender's attachment arriving in the same group also cannot take this slot.
            self.core.handle_message("甲群", "乙", image_path=self.image)
            self.compose.assert_not_called()
            results = self.core.pop_due_triggers(now=1004)
            self.assertEqual(len(results), 1)
            self.assertIn("没看到", results[0][1].text)
            self.assertEqual(self.core.pop_due_triggers(now=1008), [])
            self.reply.assert_not_called()

    def test_already_sent_image_and_ordinary_mention_keep_immediate_reply(self):
        with patch.object(self.core, "_route_tool_task", return_value=""), patch.object(
            self.core, "_caption_image_async",
        ), patch.object(core_module.random, "random", return_value=1):
            self.core.handle_message("甲群", "甲", image_path=self.image)
            result = self.core.handle_message("甲群", "甲", "@大肥鱼 看看这张图", wait_for_following_image=True)
            self.assertTrue(result.should_reply)
            self.assertEqual(self.reply.call_args.kwargs["image_path"], self.image)
            with patch.object(self.core, "_guard_repeat", return_value=False):
                result = self.core.handle_message("乙群", "甲", "@大肥鱼 晚上开黑", wait_for_following_image=True)
            self.assertTrue(result.should_reply)
            self.assertIsNone(self.reply.call_args.kwargs["image_path"])

    def test_visual_deliverable_dispatch_carries_relevant_image_summary(self):
        with patch.object(self.core, "_pick_referenced_image", return_value=(self.image, "甲")), patch.object(
            core_module.brain, "summarize_image", return_value="配置型号 RTX 5070，图片无标价",
        ), patch.object(core_module, "is_dsh_available", return_value=(True, "")), patch.object(
            core_module.brain, "judge_tool_need", return_value={"need": True, "task": "生成配置表格"},
        ) as judge, patch.object(core_module, "submit_dsh_job", return_value=(True, {"job_id": "fake"})) as dispatch, patch.object(
            core_module.metrics, "record",
        ):
            result = self.core._compose_reply("甲群", "乙", "@大肥鱼 按图帮我做成一份配置表格", "", 1000)
        self.assertTrue(result.should_reply)
        self.assertIn("RTX 5070", judge.call_args.kwargs["image_summary"])
        self.assertEqual(judge.call_args.kwargs["image_summary"], dispatch.call_args.kwargs["image_summary"])
        self.reply.assert_not_called()

    def test_backend_prompt_contains_image_summary_as_reference(self):
        root = self.image.parent
        with patch.multiple(dsh_bridge.settings, ENABLE_DSH=True, TOOL_BACKEND="dsh"), patch.object(
            dsh_bridge, "find_dsh_binary", return_value="synthetic-dsh",
        ), patch.object(dsh_bridge, "DSH_JOBS_DIR", root), patch.object(dsh_bridge.subprocess, "Popen"):
            ok, job = dsh_bridge.submit_dsh_job(
                "甲群", "甲", "生成配置表格", workdir=str(root), image_summary="型号 RTX 5070",
            )
        self.assertTrue(ok)
        self.assertEqual(job["task"], "生成配置表格")
        prompt = (root / job["job_id"] / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("所引用图片的识别摘要", prompt)
        self.assertIn("型号 RTX 5070", prompt)

    def test_search_miss_has_empty_prefetch_but_preserves_tool_explanation(self):
        with patch.object(web_search, "_DISK_CACHE", {}), patch.multiple(
            web_search, search_zhipu=lambda *a, **k: None, search_bocha=lambda *a, **k: None,
            search_tavily=lambda *a, **k: None, search_serper=lambda *a, **k: None, search_bing_rss=lambda *a, **k: None,
        ):
            self.assertEqual(web_search.web_search("RTX 5070 价格", explain_miss=False), "")
            self.assertIn("未能在网上查到", web_search.web_search("RTX 5070 价格"))
