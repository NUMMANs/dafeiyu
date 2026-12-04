import asyncio
import base64
from concurrent.futures import Future
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from fastapi import WebSocketDisconnect

from adapters.qq_onebot_adapter import handle_onebot_ws
from bot_core import BotResponse, bot_core
import voice_tts
import web_server


class VoiceSynthesisTests(unittest.TestCase):
    def test_clean_speech_strips_formatting_and_limits_input(self):
        text = "# 开黑 😂 || **上线** [攻略](https://example.com) (^_^) https://example.org"
        self.assertEqual(voice_tts.clean_speech_text(text, 48), "开黑，上线 攻略")
        self.assertEqual(voice_tts.clean_speech_text("甲" * 301, 400), "甲" * 300)

    def test_synthesize_prunes_old_files_and_falls_back_without_edge(self):
        class Communicate:
            def __init__(self, text, voice, *, rate):
                self.audio = text.encode()

            async def save(self, path):
                Path(path).write_bytes(self.audio)

        with tempfile.TemporaryDirectory() as test_dir:
            directory = Path(test_dir)
            now = time.time()
            for i in range(31):
                (directory / f"tts_recent{i}.mp3").touch()
            old = directory / "tts_old.mp3"
            old.touch()
            os.utime(old, (now - 90000, now - 90000))
            with (
                patch.object(voice_tts.settings, "ENABLE_TTS", True),
                patch.object(voice_tts.settings, "TTS_BACKEND", "edge"),
                patch.dict(sys.modules, {"edge_tts": types.SimpleNamespace(Communicate=Communicate)}),
            ):
                output, _ = voice_tts.synthesize_speech("测试一下语音播报", out_dir=directory)

            self.assertEqual(output.read_text(encoding="utf-8"), "测试一下语音播报")
            self.assertFalse(old.exists())
            self.assertEqual(len(list(directory.glob("tts_*.mp3"))), 30)
            with (
                patch.object(voice_tts.settings, "ENABLE_TTS", True),
                patch.object(voice_tts.settings, "TTS_BACKEND", "edge"),
                patch.dict(sys.modules, {"edge_tts": None}),
            ):
                self.assertEqual(voice_tts.synthesize_speech("测试语音", out_dir=directory), (None, "未安装 edge-tts"))
            self.assertFalse(list(directory.glob("*.part")))

    def test_shortcut_and_addressed_natural_reply(self):
        audio = Path("tts_example.mp3")
        with patch.object(voice_tts, "synthesize_speech", return_value=(audio, "成功")) as synth:
            result = bot_core._handle_command("room", "user", "/念 兄弟们开黑了")
            self.assertEqual(result.file_path, audio)
            self.assertEqual(result.get_bubbles(), [])
            synth.assert_called_once_with("兄弟们开黑了")

        answer = BotResponse(should_reply=True, text="亚索又来滑了", bubbles=["亚索又来滑了"])
        with (
            patch("bot_core.settings.ENABLE_REPLY_SETTLE", False),
            patch.object(bot_core, "_compose_reply", return_value=answer),
            patch.object(voice_tts, "synthesize_speech", return_value=(audio, "成功")) as synth,
        ):
            result = bot_core.handle_message("room", "user", f"@{voice_tts.settings.BOT_NAME} 用语音锐评一下亚索")
            self.assertEqual(result.file_path, audio)
            self.assertEqual(result.get_bubbles(), ["亚索又来滑了"])
            synth.assert_called_once_with("亚索又来滑了")

        with patch.object(voice_tts, "synthesize_speech", return_value=(None, "未安装")):
            result = bot_core._handle_command("room", "user", "/语音 兄弟们开黑了")
            self.assertEqual(result.get_bubbles(), ["兄弟们开黑了"])


class VoiceDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_qq_voice_does_not_wait_before_handling_another_message(self):
        class Socket:
            headers = {}
            query_params = {}

            def __init__(self):
                self.messages = asyncio.Queue()
                self.sent = asyncio.Queue()

            async def accept(self):
                pass

            async def receive_text(self):
                data = await self.messages.get()
                if data is None:
                    raise WebSocketDisconnect()
                return json.dumps(data)

            async def send_text(self, data):
                self.sent.put_nowait(json.loads(data))

        pending = Future()
        socket = Socket()
        first = BotResponse(should_reply=True, text="音频文字", voice_only=True, voice_pending=pending)
        second = BotResponse(should_reply=True, text="第二条", bubbles=["第二条"])
        message = {"post_type": "message", "message_type": "private", "user_id": 42, "self_id": 3}
        socket.messages.put_nowait({**message, "message": "/语音 音频文字"})
        socket.messages.put_nowait({**message, "message": "第二条"})
        with (
            tempfile.TemporaryDirectory() as test_dir,
            patch.object(voice_tts.settings, "QQ_ONEBOT_TOKEN", ""),
            patch.object(bot_core, "handle_message", side_effect=[first, second]),
        ):
            task = asyncio.create_task(handle_onebot_ws(socket))
            try:
                ordinary = await asyncio.wait_for(socket.sent.get(), 2)
                self.assertEqual(ordinary["params"]["message"][0]["data"]["text"], "第二条")
                path = Path(test_dir) / "sample.mp3"
                path.write_bytes(b"fake MP3")
                pending.set_result((path, "成功"))
                recorded = await asyncio.wait_for(socket.sent.get(), 2)
                expected_uri = "base64://" + base64.b64encode(b"fake MP3").decode()
                self.assertEqual(recorded["params"]["message"], [{"type": "record", "data": {"file": expected_uri}}])
            finally:
                socket.messages.put_nowait(None)
                await asyncio.wait_for(task, 2)

    async def test_web_voice_response_has_playable_url(self):
        result = BotResponse(
            should_reply=True,
            text="你好",
            voice_only=True,
            file_path=web_server.UPLOADS_DIR / "tts_example.mp3",
        )
        with patch.object(bot_core, "handle_message", return_value=result):
            response = await web_server.api_chat("room", "user", "/语音 你好", True, None)
        self.assertEqual(response["audio_url"], "/uploads/tts_example.mp3")
        self.assertEqual(response["reply_text"], "")
