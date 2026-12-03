import json
import socket
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import dsh_worker_runner
import l3_inject
import link_reader
from adapters.wxauto_adapter import WxAutoAdapter
from file_reader import MAX_FILE_BYTES, extract_file_summary


class AttachmentTests(unittest.TestCase):
    def test_plain_chinese_file_limits(self):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "笔记.txt"
            file.write_bytes(("第一段重要内容\n" + "省略这里\n" * 100 + "最后一段重点").encode("gb18030"))
            excerpt = extract_file_summary(file, max_chars=120)
            self.assertIn("第一段重要内容", excerpt)
            self.assertIn("最后一段重点", excerpt)
            self.assertLessEqual(len(excerpt), 120)
            with file.open("wb") as stream:
                stream.truncate(MAX_FILE_BYTES + 1)
            self.assertEqual(extract_file_summary(file), "")

    def test_attachment_lookup_only_in_matching_group_and_file_context(self):
        with TemporaryDirectory() as directory, patch.object(l3_inject, "DATA_FILE", Path(directory) / "notes.json"):
            l3_inject.record_file_excerpt("甲群", "值班安排.pdf", "周一是甲的班")
            l3_inject.record_file_excerpt("甲群", "调度.csv", "周二是乙的班")
            l3_inject.record_file_excerpt("乙群", "值班安排.pdf", "周一是乙的班")
            self.assertIn("周一是甲的班", l3_inject.load_file_excerpt("甲群", "帮我总结刚才那个PDF文件"))
            self.assertIn("周二是乙的班", l3_inject.load_file_excerpt("甲群", "看看刚发的表格"))
            self.assertIn("周一是乙的班", l3_inject.load_file_excerpt("乙群", "值班安排.pdf 写了什么"))
            self.assertEqual(l3_inject.load_file_excerpt("甲群", "列出本机文件目录"), "")
            self.assertEqual(l3_inject.load_file_excerpt("未授权群", "总结附件"), "")
            self.assertEqual(l3_inject.load_notes("甲群"), [])
            with patch.object(l3_inject.time, "time", return_value=time.time() + 6 * 3600 + 1):
                self.assertEqual(l3_inject.load_file_excerpt("甲群", "总结附件"), "")

    def test_wechat_file_metadata_from_local_db_xml(self):
        content = ("wxid_sender:\n<msg><appmsg><title>中文资料.pdf</title><type>6</type>"
                   "<appattach><totallen>1543</totallen></appattach></appmsg></msg>")
        self.assertEqual(WxAutoAdapter._group_file_info(SimpleNamespace(), "link", content), ("中文资料.pdf", 1543))
        self.assertEqual(WxAutoAdapter._group_file_info(SimpleNamespace(), "text", "C:\\private.pdf"), ("", 0))

    def test_wechat_cached_attachment_is_parsed_and_written_to_l3(self):
        def download_file(*, user, local_id, save_dir):
            self.assertEqual((user, local_id), ("work@chatroom", 42))
            file = Path(save_dir) / "会议记录.txt"
            file.write_text("项目周五交付。", encoding="utf-8")
            return str(file)

        message = SimpleNamespace(type="file", filename="会议记录.txt", content="", local_id=42)
        chat = SimpleNamespace(_wxid="work@chatroom")
        with TemporaryDirectory() as directory, patch.object(l3_inject, "DATA_FILE", Path(directory) / "notes.json"):
            adapter = WxAutoAdapter(groups=["项目群"])
            with patch.object(adapter, "_get_media_downloader", return_value=SimpleNamespace(download_file=download_file)):
                adapter._dispatch_message("项目群", message, chat)
                adapter._file_pool.shutdown(wait=True)
            self.assertIn("项目周五交付", l3_inject.load_file_excerpt("项目群", "总结刚才的文件"))


class LinkTests(unittest.TestCase):
    def test_web_notes_only_enter_relevant_turns(self):
        webpage = "网页正文摘录（外部资料，example.org）：This is the page introduction."
        summary = "网页摘要（外部资料）：The event opens next week."
        legacy = "刚后台读过的一个链接：Another English excerpt."
        work = "后台任务产出已准备好"
        with TemporaryDirectory() as directory, patch.object(l3_inject, "DATA_FILE", Path(directory) / "notes.json"):
            l3_inject.record_notes("甲群", [webpage, summary, legacy, work])
            l3_inject.record_notes("乙群", ["网页摘要（外部资料）：This belongs to another group."])
            self.assertEqual(l3_inject.load_notes("甲群", query="晚上开黑吗？"), [work])
            self.assertEqual(
                l3_inject.load_notes("甲群", query="刚才那篇讲了什么？"),
                [webpage, summary, legacy, work],
            )

    def test_page_body_direct_then_reader_for_javascript_shell(self):
        example = "https://example.org/article"
        body = "这是网页实际的正文，用来验证网页内容抽取流程。" * 12
        with patch.object(link_reader, "_request_text", side_effect=["<div>Enable JavaScript</div>", body]) as fetch, \
             patch.object(link_reader, "is_public_url", return_value=True):
            self.assertEqual(link_reader.fetch_page_text(example, enable_jina=True), body)
            self.assertEqual(fetch.call_args_list[0].args, (example,))
            self.assertEqual(fetch.call_args_list[1].args, ("https://r.jina.ai/" + example,))
            self.assertEqual(fetch.call_args_list[1].kwargs, {"timeout": 15.0, "jina": True})

    def test_blocks_private_addresses_and_skips_reader_for_sensitive_queries(self):
        self.assertFalse(link_reader.is_public_url("http://127.0.0.1/test"))
        self.assertFalse(link_reader.is_public_url("http://[::ffff:192.168.1.1]/test"))
        self.assertFalse(link_reader.is_public_url("https://user:secret@example.org/test"))
        with patch.object(link_reader, "_request_text", return_value="") as fetch, \
             patch.object(link_reader, "is_public_url", return_value=True):
            self.assertEqual(link_reader.fetch_page_text("https://example.org/article?%74oken=secret", enable_jina=True), "")
            self.assertEqual(fetch.call_count, 1)

    def test_fake_ip_replacement_still_rejects_private_resolver_answers(self):
        fake_address = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.5", 443))]
        with patch.object(link_reader.socket, "getaddrinfo", return_value=fake_address), \
             patch.object(link_reader, "_resolve_fake_ip_host", return_value=("10.1.2.3",)):
            self.assertFalse(link_reader.is_public_url("https://example.org/"))

    def test_worker_uses_codebuddy_only_for_unread_public_articles(self):
        urls = ["https://example.org/available", "https://example.org/dynamic", "https://example.org/?token=abc"]
        job = {"kind": "link", "backend": "codebuddy", "urls": urls, "l3_inject_max": 5}
        with TemporaryDirectory() as directory, patch.object(link_reader, "is_public_url", return_value=True), \
             patch.object(dsh_worker_runner, "_fetch_page_text", side_effect=["正文", "", ""]), \
             patch.object(l3_inject, "record_notes", return_value=1), \
             patch.object(dsh_worker_runner, "_run_codebuddy", return_value=(None, "not available")) as fallback:
            output = Path(directory)
            dsh_worker_runner._run_link_job(job, output, time.time())
            self.assertEqual(fallback.call_args.args[0]["urls"], [urls[1]])
            self.assertNotIn("token=abc", fallback.call_args.args[1])
            self.assertEqual(json.loads((output / "done.json").read_text(encoding="utf-8"))["l3_inject"], 1)


if __name__ == "__main__":
    unittest.main()
