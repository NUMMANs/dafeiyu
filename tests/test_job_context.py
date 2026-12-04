"""派活上下文与参考图的回归测试（2026-12-04）。

现场：2026-12-03 18:43 群友 @「去网上搜一下」，派活只带了这一句，
工具既看不到那张配置截图、也不知道「这个」指什么，回了一句
「工作区里没有那张截图，我看不到群聊里的图片」，等于白派一单。

这组钉住：派活时把「最近群聊 + 光最近的图」写进任务，并把原图复制进沙箱。
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bot_core as core_module
import dsh_bridge
from pet_engine import PetEngine


class JobContextTests(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.workspace = Path(workspace)
        self.image = self.workspace / "pc.png"
        self.image.write_bytes(b"fixture")
        engine = PetEngine(self.workspace / "test.db")
        self.addCleanup(engine._conn.close)
        self.enterContext(patch.object(core_module, "pet_engine", engine))
        self.enterContext(patch.multiple(
            core_module.settings, BOT_NAME="大肥鱼", ENABLE_REPLY_SETTLE=False,
        ))
        self.core = core_module.DaFeiYuBotCore()
        engine.append_history(
            group_id="甲群", sender="xxkk🥕", role="user",
            content="这个电脑多少钱 怎么样", image_path=str(self.image),
        )
        engine.append_history(
            group_id="甲群", sender="大肥鱼", role="assistant",
            content="这配置够我打十把不掉帧了", sticker_url=None,
        )
        engine.append_history(
            group_id="甲群", sender="：^）", role="user", content="@大肥鱼 去网上搜一下",
        )

    def test_group_context_carries_recent_lines_and_images(self):
        text, images = self.core._job_group_context("甲群")
        self.assertIn("这个电脑多少钱", text)
        self.assertIn("这配置够我打十把不掉帧了", text)
        self.assertIn("去网上搜一下", text)
        self.assertEqual(images, [str(self.image)])


class DshPromptTests(unittest.TestCase):
    """真的走一遍 submit_dsh_job，只把「启动子进程」和「job 目录」换掉。"""

    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.workspace = Path(workspace)
        self.image = self.workspace / "pc.png"
        self.image.write_bytes(b"fixture")
        jobs = self.workspace / "jobs"
        jobs.mkdir()
        self.enterContext(patch.object(dsh_bridge, "DSH_JOBS_DIR", jobs))
        self.enterContext(patch.multiple(
            dsh_bridge.settings,
            ENABLE_DSH=True,
            TOOL_BACKEND="dsh",
            DSH_WORKDIR="",
            TOOL_SANDBOX_KEEP=5,
        ))
        self.spawn = self.enterContext(patch.object(dsh_bridge.subprocess, "Popen"))
        # 沙箱：测试里指到临时目录，别碰真实的 data/tool_sandbox
        self.sandbox = self.workspace / "sandbox"
        self.sandbox.mkdir()
        self.enterContext(patch.object(dsh_bridge.tool_guard, "make_sandbox", return_value=self.sandbox))
        self.enterContext(patch.object(dsh_bridge.tool_guard, "prune_sandboxes"))
        self.jobs = jobs

    def _prompt_of(self, payload: dict) -> str:
        job_id = payload["job_id"]
        return (self.jobs / job_id / "prompt.txt").read_text(encoding="utf-8")

    def test_work_job_prompt_contains_context_and_ref_image(self):
        ok, payload = dsh_bridge.submit_dsh_job(
            group_id="甲群",
            sender="：^）",
            task="在网上搜这台电脑的行情",
            group_context="xxkk🥕：这个电脑多少钱 怎么样\n大肥鱼：这配置够我打十把不掉帧了",
            ref_images=[str(self.image)],
        )
        self.assertTrue(ok)
        prompt = self._prompt_of(payload)
        self.assertIn("这个电脑多少钱", prompt)
        self.assertIn("只读参考", prompt)
        self.assertIn("ref_images", prompt)
        # 图片确实被复制进沙箱，工具能自己打开看
        copied = list((self.sandbox / "ref_images").glob("*.png"))
        self.assertEqual(len(copied), 1)

    def test_link_job_still_carries_urls(self):
        ok, payload = dsh_bridge.submit_dsh_job(
            group_id="甲群", sender="甲", task="读一下这个链接",
            kind="link", urls=["https://example.com/a"],
        )
        self.assertTrue(ok)
        prompt = self._prompt_of(payload)
        self.assertIn("https://example.com/a", prompt)


if __name__ == "__main__":
    unittest.main()
