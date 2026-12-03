from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import brain
from pet_engine import PetStatus


class GatewayError(Exception):
    status_code = 400


class ReplyUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.brain = brain.DaFeiYuBrain()
        self.calls = []
        self.failures = []
        self.status = PetStatus(80, 80, 0, 1, "", None, 0, 0, 0, "happy")
        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self.gateway_call))
        )
        client.with_options = lambda **kwargs: client
        self.brain._chat_client = client
        self.addCleanup(patch.stopall)
        patch.multiple(
            brain.settings,
            DEEPSEEK_API_KEY="sk-unit-test",
            ENABLE_WEB_SEARCH=True,
            ENABLE_SMART_THINKING=True,
            SMART_THINKING_MAX_TOKENS=2048,
            MEMORY_DIARY_INJECT=False,
            TOOLS_ALL_TO_DSH=True,
            ENABLE_USER_PROFILES=True,
            ENABLE_GROUP_FILE_READER=True,
            L3_INJECT_ALL=True,
        ).start()
        patch.object(brain.tuning, "get_int", side_effect=lambda key, default: 0 if key == "LIFE_INJECT_ON" else default).start()
        patch.object(brain.metrics, "record").start()
        patch.object(brain.memory_store, "render_context", return_value="").start()
        patch.object(brain.l3_inject, "load_notes", return_value=[]).start()
        self.file_excerpt = patch.object(brain.l3_inject, "load_file_excerpt", return_value="").start()
        self.profile = patch.object(brain, "get_user_profile", return_value="").start()
        patch.object(brain, "web_search", return_value="查到资料").start()

    def gateway_call(self, **kwargs):
        self.calls.append(deepcopy(kwargs))
        if self.failures:
            raise self.failures.pop(0)
        return SimpleNamespace(
            usage=SimpleNamespace(total_tokens=110, prompt_tokens=100, prompt_cache_hit_tokens=90),
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(
                        tool_calls=None,
                        reasoning_content="内部推理",
                        content="<think>草稿</think>结论在这里",
                    ),
                )
            ],
        )

    def reply(self, text, **kwargs):
        return self.brain.reply("小王", text, self.status, {}, [], group_id="群甲", **kwargs)

    def test_text_turns_share_tools_and_report_prompt_cache(self):
        with self.assertLogs(brain.logger, level="INFO") as logs:
            self.reply("哈哈哈")
            self.reply("查一下今天的天气")
            self.reply("这把真离谱", interest_hint="想接梗")
            self.reply("后台任务已完成", job_report="播报")
            self.reply("开黑吗")
        self.assertEqual([call["tool_choice"] for call in self.calls], ["auto", "none", "none", "none", "auto"])
        self.assertTrue(all(call["tools"] == brain.SEARCH_TOOLS for call in self.calls))
        self.assertEqual(sum("90/100 tokens (90.0%)" in line for line in logs.output), 5)

    def test_rejected_tool_choice_retries_without_tools_and_warns_once(self):
        self.failures.append(GatewayError("unsupported tool_choice: none"))
        with self.assertLogs(brain.logger, level="WARNING") as logs:
            self.reply("这是群友的话", interest_hint="接个梗")
            self.reply("另一个话题", interest_hint="再接个梗")
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.calls[0]["tool_choice"], "none")
        self.assertTrue(all("tools" not in call and "tool_choice" not in call for call in self.calls[1:]))

    def test_block_cutoff_remains_stable_as_new_messages_arrive(self):
        def history(count):
            return [
                {"id": index, "role": "user", "sender": "群友", "content": "你好"}
                for index in range(1, count + 1)
            ]

        with patch.object(brain.settings, "L3_INJECT_MAX_TOKENS", 800):
            with patch.object(brain, "estimate_tokens", return_value=4):
                heads = [brain._select_l3_history(history(n), "", "")[0]["id"] for n in range(121, 126)]
                selected = brain._select_l3_history(history(150), "", "")
        self.assertEqual(heads, [80] * 5)
        self.assertLessEqual(len(selected) * 10, 800)
        self.assertEqual(selected[-1]["id"], 150)

    def test_slow_intent_and_fallback_keep_visible_text_clean(self):
        fast = self.reply("晚上打两把")
        for text in ("算一下拿到两张红牌的概率", "推导贝叶斯公式", "帮我排错，这段程序进不了循环"):
            slow = self.reply(text)
            self.assertEqual(self.calls[-1]["extra_body"]["thinking"]["type"], "enabled")
            self.assertEqual(self.calls[-1]["max_tokens"], 2048)
            self.assertEqual(slow.text, "结论在这里")
        self.assertEqual(self.calls[0]["extra_body"]["thinking"]["type"], "disabled")
        self.assertEqual(fast.text, "结论在这里")
        self.failures.append(GatewayError("thinking enabled is unsupported"))
        self.reply("计算二项分布的方差")
        self.assertEqual(self.calls[-1]["extra_body"]["thinking"]["type"], "disabled")

    def test_profile_and_file_only_live_in_the_current_user_message(self):
        self.profile.return_value = "喜欢打排位"
        self.file_excerpt.return_value = "表格的唯一内容"
        self.reply("总结刚才的表格")
        messages = self.calls[0]["messages"]
        self.profile.assert_called_once_with("群甲", "小王")
        self.file_excerpt.assert_called_once_with("群甲", "总结刚才的表格")
        self.assertIn("喜欢打排位", messages[-1]["content"])
        self.assertIn("表格的唯一内容", messages[-1]["content"])
        self.assertNotIn("喜欢打排位", messages[0]["content"])
        self.assertNotIn("表格的唯一内容", messages[0]["content"])
        self.assertEqual(self.calls[0]["tool_choice"], "none")

    def test_slow_timeout_retries_once_using_fast_thinking(self):
        self.failures.append(TimeoutError())
        reply = self.reply("算一下数学概率")
        modes = [call["extra_body"]["thinking"]["type"] for call in self.calls]
        self.assertEqual(modes, ["enabled", "disabled"])
        self.assertEqual(reply.text, "结论在这里")

    def test_web_excerpts_are_reference_and_language_guidance_stays_static(self):
        webpage = "网页正文摘录（外部资料，example.org）：A page in English."
        with patch.object(brain.l3_inject, "load_notes", return_value=[webpage]) as notes:
            self.reply("刚才的链接说了什么？")
        self.reply("晚上开黑吗")
        notes.assert_called_once_with("群甲", limit=5, query="刚才的链接说了什么？")
        messages = self.calls[0]["messages"]
        self.assertEqual(messages[0], self.calls[1]["messages"][0])
        self.assertIn("默认用自然、口语化的简体中文", messages[0]["content"])
        self.assertIn("明确要求另一种语言或翻译时", messages[0]["content"])
        self.assertIn("【网页资料】用中文转述", messages[-1]["content"])
        self.assertIn(webpage, messages[-1]["content"])
        self.assertNotIn(webpage, self.calls[1]["messages"][-1]["content"])

    def test_gateway_error_uses_chinese_fallback_without_raw_diagnostics(self):
        self.failures.append(GatewayError("Bad Request: invalid message format"))
        with self.assertLogs(brain.logger, level="WARNING") as logs:
            reply = self.reply("在吗")
        self.assertEqual(reply.bubbles, ["刚卡了一下，你再说一遍？"])
        self.assertIn("HTTP 状态=400", logs.output[-1])
        self.assertNotIn("invalid message format", reply.text)

    def test_prefetch_without_results_keeps_reply_tools_available(self):
        with patch.object(brain, "web_search", return_value="") as search:
            self.reply("这个配置多少钱")
        search.assert_called_once_with("这个配置多少钱", max_results=4, explain_miss=False)
        self.assertEqual(self.calls[0]["tool_choice"], "auto")
