import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from memory import FourLayerMemory
from memory_vectors import MemoryVectors
from user_profiles import get_user_profile, update_user_profiles


class MemoryUpgradeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.memory = FourLayerMemory(self.path / "mind_graph.json", self.path / "diary.jsonl")
        self.vectors = MemoryVectors(self.path / "mind_vectors.json", "local", "")
        self.memory._vectors = self.vectors

    @staticmethod
    def embed(texts, *, query=False):
        return [
            (1.0, 0.0) if any(word in text for word in ("老王", "编程")) else (0.0, 1.0)
            for text in texts
        ]

    def test_semantic_hit_without_literal_overlap_and_group_scope(self):
        target = "老王在深圳写 Go 后端"
        self.memory.remember(target, group_id="甲")
        self.memory.remember("深圳地铁首末班时间", group_id="甲")
        self.memory.remember("老王有两年 Python 编程经验", group_id="乙")

        with patch.object(MemoryVectors, "_embed", side_effect=self.embed):
            self.assertEqual(self.memory.refresh_vectors(), 3)
            payload = json.loads(self.vectors.path.read_text(encoding="utf-8"))
            self.assertEqual(len(payload["nodes"]), 3)
            for query in ("老王平时写啥代码", "他的编程工作是什么"):
                items = self.memory.recall(query, top_n=1, group_id="甲", reinforce=False)
                self.assertEqual([item["text"] for item in items], [target])
            self.assertEqual(self.memory.refresh_vectors(), 0)

    def test_unavailable_and_slow_backend_keep_literal_recall(self):
        target = "老王在深圳写 Go 后端"
        self.memory.remember(target, group_id="甲")
        with patch.object(self.vectors, "_embed", side_effect=ImportError("test backend absent")):
            self.assertEqual(self.memory.recall(target, group_id="甲")[0]["text"], target)

        self.vectors._retry_at = 0
        started = threading.Event()
        finished = threading.Event()

        def slow(texts, *, query=False):
            started.set()
            finished.wait(3)
            return self.embed(texts, query=query)

        with patch.object(self.vectors, "_embed", side_effect=slow), patch("memory_vectors.QUERY_TIMEOUT", 0.05):
            try:
                self.assertEqual(self.memory.recall(target, group_id="甲")[0]["text"], target)
                self.assertTrue(started.is_set())
            finally:
                finished.set()
                # Wait for the test worker before deleting its temporary directory.
                self.vectors.similarities(target, self.memory._vector_nodes("甲"), scope="甲")

    def test_profiles_are_group_scoped_update_incrementally_and_reject_wrong_speaker(self):
        with patch("user_profiles.PROFILE_PATH", self.path / "user_profiles.json"):
            rows = [
                {"sender": "老王", "role": "user", "content": "我平时写 Go 后端。"},
                {"sender": "老刘", "role": "user", "content": "随便聊两句"},
                {"sender": "助手", "role": "assistant", "content": "我经常打排位"},
            ]
            candidates = [{"sender": "老刘", "profile": "Go 后端", "evidence": "我平时写 Go 后端"}]
            self.assertEqual(update_user_profiles("甲", "2026-12-01", rows, candidates), 1)
            self.assertEqual(get_user_profile("甲", "老王"), "平时写 Go 后端")
            self.assertEqual(get_user_profile("乙", "老王"), "")
            self.assertEqual(get_user_profile("甲", "老刘"), "")
            self.assertEqual(get_user_profile("甲", "助手"), "")
            more = [{"sender": "老王", "role": "user", "content": "我喜欢科幻小说"}]
            self.assertEqual(update_user_profiles("甲", "2026-12-02", more), 1)
            self.assertEqual(get_user_profile("甲", "老王"), "喜欢科幻小说／平时写 Go 后端")
            self.assertEqual(update_user_profiles("甲", "2026-12-01", rows), 0)


if __name__ == "__main__":
    unittest.main()
