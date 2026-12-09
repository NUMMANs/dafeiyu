"""生活线「照抄原文」拦截的回归测试（2026-12-02）。

现场：2026-12-01 17:02 群里问「肥鱼晚上玩什么」，她第一条气泡直接是
「下锅捞出来全破了，最后连汤一起喝了」——12:40 那段 detail 的尾巴，
群友当场问「咋没发全」「咋还有半句话」。这一组测试钉住三件事：

1. 判定：连续 ≥8 个字一字不差才算照抄，短重合和无关句子不能误伤；
2. 出口：命中的气泡会被改写成她自己的话；改写还照抄就撤掉，宁可少一条；
3. 正常轮次零额外调用（不照抄就不该多问一次模型）。
"""

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import brain
import daily_life
from pet_engine import PetStatus

DETAIL = "照着视频冷水下锅，捞起来全是破的，最后连汤一起喝了"
ECHO = "下锅捞出来全破了，最后连汤一起喝了"
REWRITTEN = "冷水下锅煮的，捞起来全是片儿，汤都喝干净了"


def _state(date: str, slots: list[dict]) -> dict:
    return {"date": date, "slots": slots}


TODAY_STATE = lambda: _state(  # noqa: E731 - 每次调用重新算「今天」，跨天跑测试不会假失败
    dt.datetime.now().strftime("%Y-%m-%d"),
    [{"at": "12:40", "title": "饺子煮成一锅片汤", "detail": DETAIL}],
)


class _Completions:
    def __init__(self, owner):
        self.owner = owner

    def create(self, **kwargs):
        self.owner.calls.append(kwargs)
        content = self.owner.replies.pop(0) if self.owner.replies else ""
        return SimpleNamespace(
            usage=SimpleNamespace(total_tokens=10, prompt_tokens=10, prompt_cache_hit_tokens=0),
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(tool_calls=None, reasoning_content="", content=content),
                )
            ],
        )


class _Client:
    """够 brain 用的最小客户端：chat.completions.create + with_options。"""

    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.chat = SimpleNamespace(completions=_Completions(self))

    def with_options(self, **_kwargs):
        return self


class VerbatimDetectionTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(daily_life, "_load", side_effect=TODAY_STATE)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(patch.stopall)

    def test_echo_of_detail_tail_is_caught(self):
        self.assertEqual(daily_life.verbatim_source(ECHO), DETAIL)

    def test_echo_of_title_is_caught(self):
        self.assertTrue(daily_life.verbatim_source("饺子煮成一锅片汤"))

    def test_punctuation_does_not_hide_the_echo(self):
        self.assertTrue(daily_life.verbatim_source("下锅捞出来全破了 最后连汤，一起喝了"))

    def test_short_overlap_is_not_an_echo(self):
        # 「连汤一起喝了」只有 6 个字，短于阈值，算正常说话
        self.assertEqual(daily_life.verbatim_source("连汤一起喝了"), "")

    def test_unrelated_sentence_is_clean(self):
        self.assertEqual(daily_life.verbatim_source("晚上啊看你们，人齐我就上号"), "")
        self.assertEqual(daily_life.verbatim_source("不知道啊，我今天没怎么玩"), "")

    def test_yesterday_state_is_ignored(self):
        with patch.object(daily_life, "_load", return_value=_state("1999-01-01", TODAY_STATE()["slots"])):
            self.assertEqual(daily_life.verbatim_source(ECHO), "")


class DeechoTests(unittest.TestCase):
    def setUp(self):
        self.brain = brain.DaFeiYuBrain()
        patcher = patch.object(daily_life, "_load", side_effect=TODAY_STATE)
        patcher.start()
        self.addCleanup(patch.stopall)

    def _run(self, replies, bubbles):
        client = _Client(replies)
        # 生产路径里改写走 self._create（关思考链），所以假客户端要挂到 brain 上
        self.brain._chat_client = client
        out = self.brain._deecho_life(bubbles, client, "deepseek-flash", "肥鱼晚上玩什么", "像群友说话")
        return out, client

    def test_echo_is_rewritten(self):
        out, client = self._run([REWRITTEN], [ECHO, "晚上啊看你们，人齐我就上号"])
        self.assertEqual(out, [REWRITTEN, "晚上啊看你们，人齐我就上号"])
        self.assertEqual(len(client.calls), 1)
        prompt = client.calls[0]["messages"][0]["content"]
        self.assertIn(ECHO, prompt)
        self.assertIn(DETAIL, prompt)

    def test_rewrite_call_leaves_room_for_thinking(self):
        # 2026-12-09 两次静默的真凶：max_tokens=120 全被 reasoning 吃掉，content 空串。
        # 这条钉住「改写必须关思考、并且给够正文空间」。
        _out, client = self._run([REWRITTEN], [ECHO])
        call = client.calls[0]
        self.assertGreaterEqual(call["max_tokens"], 200)
        self.assertEqual(call["extra_body"]["thinking"]["type"], "disabled")

    def test_echo_with_own_words_is_not_blocked(self):
        # 抄了原文但自己也说了 12 字以上：那是拿这件事当话题，不是贴备忘录（12-09 误伤）
        bubble = f"我一没打游戏二没吃东西，就{DETAIL}"
        out, client = self._run(["不该被调用"], [bubble])
        self.assertEqual(out, [bubble])
        self.assertEqual(client.calls, [])

    def test_rewrite_that_still_echoes_is_dropped(self):
        out, _client = self._run(["最后连汤一起喝了"], [ECHO, "晚上啊看你们，人齐我就上号"])
        self.assertEqual(out, ["晚上啊看你们，人齐我就上号"])

    def test_all_echo_with_failed_rewrite_sends_nothing(self):
        out, _client = self._run([""], [ECHO])
        self.assertEqual(out, [])

    def test_echo_with_useful_head_keeps_the_head(self):
        # 改写失败也别整条扔：前半句是她自己的话，只剪掉抄来的那段
        bubble = f"烧鹅饭听着就香 我还没定，{DETAIL}"
        out, _client = self._run([""], [bubble])
        self.assertEqual(len(out), 1)
        self.assertIn("烧鹅饭听着就香", out[0])
        self.assertNotIn("冷水下锅", out[0])

    def test_echo_with_trailing_glue_keeps_the_head(self):
        # 抄段后面只跟了个「就」这种挂钩词，不能再整条撤掉（12-09 的静默就是这么来的）
        bubble = f"一天在家待着啥也没干，就{DETAIL}"
        out, _client = self._run([""], [bubble])
        self.assertEqual(out, ["一天在家待着啥也没干"])

    def test_echo_at_head_keeps_her_own_tail(self):
        # 抄段在开头、后面是她自己的反应：留她自己那句
        bubble = f"{DETAIL}，我人都看傻了，没缓过来"
        out, _client = self._run([""], [bubble])
        self.assertEqual(out, ["我人都看傻了，没缓过来"])

    def test_clean_bubbles_cost_no_extra_call(self):
        out, client = self._run(["不该被调用"], ["我也在纠结玩什么", "原神吧"])
        self.assertEqual(out, ["我也在纠结玩什么", "原神吧"])
        self.assertEqual(client.calls, [])

    def test_quotes_from_rewrite_are_stripped(self):
        out, _client = self._run([f"「{REWRITTEN}」"], [ECHO])
        self.assertEqual(out, [REWRITTEN])


class ReplyIntegrationTests(unittest.TestCase):
    """走完整 reply()：注入生活线 → 模型照抄 → 出口改写 → 发出去的是改写版。"""

    def setUp(self):
        self.brain = brain.DaFeiYuBrain()
        self.status = PetStatus(80, 80, 0, 1, "", None, 0, 0, 0, "happy")
        self.addCleanup(patch.stopall)
        patch.multiple(
            brain.settings,
            DEEPSEEK_API_KEY="sk-unit-test",
            ENABLE_WEB_SEARCH=False,
            ENABLE_SMART_THINKING=False,
            MEMORY_DIARY_INJECT=False,
            ENABLE_USER_PROFILES=False,
            ENABLE_GROUP_FILE_READER=False,
            TOOLS_ALL_TO_DSH=True,
        ).start()
        patch.object(brain.memory_store, "render_context", return_value="").start()
        patch.object(brain.memory_store, "render_diary_context", return_value="").start()
        patch.object(brain.l3_inject, "load_notes", return_value=[]).start()
        patch.object(brain.metrics, "record").start()
        patch.object(brain, "get_user_profile", return_value="").start()
        patch.object(daily_life, "_load", side_effect=TODAY_STATE).start()
        self.life_note = patch.object(
            daily_life, "context_line", return_value="【你今天】\n- " + DETAIL
        ).start()
        patch.object(daily_life, "question_hint", return_value="").start()

    def _reply(self, replies):
        client = _Client(replies)
        self.brain._chat_client = client
        result = self.brain.reply("小王", "肥鱼晚上玩什么", self.status, {}, [], group_id="群甲")
        return result, client

    def test_echo_bubble_is_rewritten_before_sending(self):
        result, client = self._reply([f"{ECHO}||晚上啊看你们，人齐我就上号", REWRITTEN])
        self.assertEqual(result.bubbles, [REWRITTEN, "晚上啊看你们，人齐我就上号"])
        self.assertNotIn(ECHO, result.text)
        self.assertEqual(len(client.calls), 2)  # 一轮回复 + 一次改写

    def test_no_life_line_means_no_extra_call(self):
        self.life_note.return_value = ""
        result, client = self._reply([f"{ECHO}||晚上啊看你们，人齐我就上号"])
        # 没注入生活线时不做拦截，但也只会调一次模型
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result.bubbles[0], ECHO)


if __name__ == "__main__":
    unittest.main()
