"""出口防漏的回归测试（2026-12-04 加固）。

2026-12-03 两起事故：
- 11:03 她回复「鱼打算吃啥」，正文里混进 5 条英文计划（`||` 切开），原样发进群；
- 11:04 有人问「看下是不是你改的思考出问题了」，她**照着历史里的任务汇报格式**
  凭空编了一份 `[我的后台任务·…] 查看近期改动中思考链… → 结论：…` 发进群。
  这条带「我」字，旧规则会剥掉标记、把正文照发——等于给模型留了借壳说话的后门。

这一组钉住：思考链必须拦、任务标记只在「真的在播报」时放行、正常中英混说不误伤。
"""

import unittest
from unittest.mock import patch

import brain

LEAK_EN_BUBBLES = [
    "Figuring out what to eat. The group chat is in Chinese, I need to reply in Chinese.",
    "I need to reply to 鱼打算吃啥. The user wants a short reply with bubbles. Keep it short.",
    "Keep it short, natural. I should mention 烧鹅饭 and my morning.",
    "分隔? Actually I must use || to separate bubbles.",
]
FAKE_JOB_REPORT = (
    "[我的后台任务·这活是我自己干的，不是群友干的] "
    "查看近期改动中思考链（thinking / alwaysThinkingEnabled）相关配置是否被改动。 "
    "→ 结论：思考链这条不是这两天代码改坏的，是模型参数被关掉了。"
)


class LeakGuardTests(unittest.TestCase):
    def test_english_planning_bubbles_are_dropped(self):
        self.assertEqual(brain.drop_leaks(LEAK_EN_BUBBLES), [])

    def test_fabricated_job_report_is_dropped(self):
        # 历史里没有这单活，她却在模仿汇报格式——带「我」也不能放
        self.assertEqual(brain.drop_leaks([FAKE_JOB_REPORT]), [])

    def test_real_job_report_keeps_body_but_loses_the_mark(self):
        out = brain.drop_leaks([FAKE_JOB_REPORT], allow_task_mark=True)
        self.assertEqual(len(out), 1)
        self.assertNotIn("我的后台任务", out[0])
        self.assertIn("结论", out[0])

    def test_normal_chinese_with_english_words_survives(self):
        keep = [
            "这配置够我打十把不掉帧了",
            "arc 那个包 30G，官网写的 80",
            "lol 又更新，一小时起步",
            "晚上啊看你们，人齐我就上号",
        ]
        self.assertEqual(brain.drop_leaks(keep), keep)

    def test_finalize_bubbles_keeps_pipeline_flags(self):
        # 普通回复（job_report=False）里出现任务标记，整条撤掉
        with patch.object(brain.tuning, "get_int", return_value=2):
            self.assertEqual(brain.finalize_bubbles(FAKE_JOB_REPORT, "happy"), [])
            kept = brain.finalize_bubbles(FAKE_JOB_REPORT, "happy", allow_task_mark=True)
        self.assertEqual(len(kept), 1)
        self.assertNotIn("我的后台任务", kept[0])


if __name__ == "__main__":
    unittest.main()
