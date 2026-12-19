import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from astrbot.api.message_components import Image, Reply
from astrbot.core.pipeline.process_stage.stage import ProcessStage

import main


async def collect(generator):
    return [item async for item in generator]


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        block = patch.object(main, "BLOCKLIST", self.root / "blocklist.json")
        block.start()
        self.addCleanup(block.stop)
        self.plugin = main.MyPlugin(MagicMock())
        self.api = AsyncMock()
        self.event = MagicMock()
        self.event.bot.api.call_action = self.api
        self.event.get_message_type.return_value = main.MessageType.GROUP_MESSAGE
        self.event.get_group_id.return_value = "123"
        self.event.get_sender_id.return_value = "456"
        self.event.get_messages.return_value = [Reply(id="78")]
        self.event.plain_result.side_effect = str

    async def convert(self):
        result = await collect(self.plugin.convert_command(self.event))
        self.event.should_call_llm.assert_called_with(True)
        self.event.stop_event.assert_not_called()
        return result

    def test_formats(self):
        for header, suffix in [
            (b"GIF89a", ".gif"),
            (b"GIF87a", ".gif"),
            (b"\x89PNG\r\n\x1a\n", ".png"),
            (b"\xff\xd8\xff", ".jpg"),
            (b"RIFF1234WEBP", ".webp"),
            (b"BM", ".bmp"),
        ]:
            self.assertEqual(main._extension(header), suffix)
        with self.assertRaises(main.ConversionError):
            main._extension(b"<html>")

    def test_cdn(self):
        for url in (
            "file:///x",
            "http://localhost",
            "https://a.qq.com.example.com",
            "https://a.qq.com@localhost",
        ):
            self.assertIsNone(main._cdn_url(url))

    async def test_cross_host_reply(self):
        url = "https://multimedia.nt.qq.com.cn.invalid/a"
        self.assertIsNone(main._cdn_url(url))
        url = "https://multimedia.nt.qq.com/download?key=%2F"
        self.api.side_effect = [
            {"message": [{"type": "image", "data": {"file": "fake.jpg", "url": url}}]},
            {},
        ]

        async def chunks(size):
            yield b"RIFF1234"
            yield b"WEBPdata"

        with patch("main.aiohttp.ClientSession") as session:
            session.return_value.__aenter__.return_value = MagicMock()
            get = session.return_value.__aenter__.return_value.get
            response = get.return_value.__aenter__.return_value
            response.status = 200
            response.content.iter_chunked = chunks
            self.assertEqual(await self.convert(), [])
            get.assert_called_once_with(
                main.URL(url, encoded=True), allow_redirects=False
            )
        self.assertEqual(self.api.await_count, 2)
        self.api.assert_awaited_with(
            "send_group_msg",
            group_id="123",
            message=[
                {
                    "type": "file",
                    "data": {
                        "file": "base64://"
                        + base64.b64encode(b"RIFF1234WEBPdata").decode(),
                        "name": "图片.webp",
                    },
                }
            ],
        )

    async def test_private_direct(self):
        path = self.root / "wrong name.jpg"
        path.write_bytes(b"GIF89a")
        self.event.get_message_type.return_value = main.MessageType.FRIEND_MESSAGE
        self.event.get_messages.return_value = [
            Image(file="id", url="https://a.qq.com/img")
        ]
        self.api.side_effect = [{"file": str(path)}, {}]
        with patch("main._download", side_effect=main.DownloadError):
            self.assertEqual(await self.convert(), [])
        self.api.assert_awaited_with(
            "send_private_msg",
            user_id="456",
            message=[
                {"type": "file", "data": {"file": path.as_uri(), "name": "图片.gif"}}
            ],
        )

    async def test_face(self):
        self.api.return_value = {"message": [{"type": "face", "data": {"id": 1}}]}
        self.assertIn("内置表情", (await self.convert())[0])
        self.api.assert_awaited_once_with("get_msg", message_id="78")

    async def test_timeout(self):
        async def hanging(*args, **kwargs):
            await asyncio.sleep(30)

        self.api.side_effect = hanging
        with patch.object(main, "TIMEOUT", 0.01):
            self.assertIn("超时", (await self.convert())[0])

    async def test_blocklist(self):
        main.BLOCKLIST.write_text('{"group_id":[123]}')
        self.assertIn("禁止", (await self.convert())[0])
        self.api.assert_not_awaited()
        self.assertEqual(await collect(self.plugin.delblock(self.event)), ["删除成功"])
        self.assertEqual(main._blocked_groups(), set())
        self.assertEqual(await collect(self.plugin.addblock(self.event)), ["添加成功"])
        self.assertEqual(main._blocked_groups(), {"123"})
        main.BLOCKLIST.write_text("{")
        self.assertIn("读取失败", (await self.convert())[0])
        self.assertEqual(main.BLOCKLIST.read_text(), "{")

    async def test_rename(self):
        self.api.side_effect = [
            {"message": [{"type": "image", "data": {"url": "https://a.qq.com/a"}}]},
            {},
        ]
        with patch("main._download", return_value=("base64://abcd", ".png")):
            self.assertEqual(
                await collect(self.plugin.rename(self.event, "[开心]")), []
            )
        params = self.api.await_args.kwargs
        self.assertNotIn("user_id", params)
        self.assertEqual(params["message"][0]["data"]["summary"], "[开心]")
        self.event.should_call_llm.assert_called_once_with(True)

    async def test_invalid_reply(self):
        self.api.return_value = {"message": "[CQ:image]"}
        self.assertIn("引用消息", (await self.convert())[0])

    async def test_limit(self):
        async def chunks(size):
            yield b"GIF89a"
            yield b"x"

        with (
            patch("main.aiohttp.ClientSession") as session,
            patch.object(main, "MAX_BYTES", 6),
        ):
            session.return_value.__aenter__.return_value = MagicMock()
            response = session.return_value.__aenter__.return_value.get.return_value.__aenter__.return_value
            response.status = 200
            response.content.iter_chunked = chunks
            with self.assertRaisesRegex(main.ConversionError, "超过"):
                await main._download(main.URL("https://a.qq.com/a"))

    async def test_astrbot_default_llm_pipeline(self):
        stage = ProcessStage()
        stage.ctx = MagicMock()
        stage.ctx.astrbot_config = {"provider_settings": {"enable": True}}
        stage.agent_sub_stage = MagicMock()

        async def agent(event):
            yield None

        stage.agent_sub_stage.process.side_effect = agent

        async def handle(event):
            async for result in self.plugin.convert_command(event):
                yield result

        stage.star_request_sub_stage = MagicMock()
        stage.star_request_sub_stage.process.side_effect = handle
        command = self.event
        command.get_extra.return_value = ["转换"]
        command.get_messages.return_value = [Image(file="id")]
        command.should_call_llm.side_effect = lambda flag: (
            main.AstrMessageEvent.should_call_llm(command, flag)
        )
        chat = MagicMock()
        chat.get_extra.return_value = []
        for event in (command, chat):
            event.call_llm = False
            event.is_at_or_wake_command = True
            event._has_send_oper = False
            event.get_result.return_value = None
        with patch("main._resolve", return_value=("base64://abcd", ".png")):
            await collect(stage.process(command))
        self.api.assert_awaited_once()
        stage.agent_sub_stage.process.assert_not_called()
        command.stop_event.assert_not_called()
        await collect(stage.process(chat))
        stage.agent_sub_stage.process.assert_called_once_with(chat)

    async def test_subscription_timeout(self):
        self.api.return_value = {
            "message": [
                {
                    "type": "mface",
                    "data": {"url": "https://i.gtimg.cn/club/item/1", "file": "x"},
                }
            ]
        }
        with patch("main._download", side_effect=asyncio.TimeoutError):
            self.assertIn("超时", (await self.convert())[0])
        self.api.assert_awaited_once()

    async def test_send_failure_not_retried(self):
        self.event.get_messages.return_value = [Image(file="id")]
        self.api.side_effect = RuntimeError("private detail")
        with patch("main._resolve", return_value=("base64://abcd", ".gif")):
            result = await self.convert()
        self.assertIn("send_group_msg", result[0])
        self.assertNotIn("private detail", result[0])
        self.api.assert_awaited_once()

    async def test_raw_mface_skipped_by_adapter(self):
        self.event.get_platform_name.return_value = "aiocqhttp"
        self.event.get_messages.return_value = []
        self.event.message_obj.raw_message.message = [
            {"type": "mface", "data": {"url": "https://i.gtimg.cn/club/item/1"}}
        ]
        with patch("main._download", return_value=("base64://abcd", ".gif")):
            self.assertEqual(await self.convert(), [])
        self.api.assert_awaited_once()
        self.assertEqual(
            self.api.await_args.kwargs["message"][0]["data"]["name"], "图片.gif"
        )

    async def test_snowluma_get_image_returns_url_in_file(self):
        url = "https://multimedia.nt.qq.com.cn/download?appid=1&rkey=a%2Fb%2B"
        self.api.side_effect = [
            {"message": [{"type": "image", "data": {"file": "opaque-id"}}]},
            {"file": url},
            {},
        ]
        with (
            patch(
                "main._download", return_value=("base64://R0lGODlh", ".gif")
            ) as download,
            patch("main._local_image") as local,
        ):
            self.assertEqual(await self.convert(), [])
            local.assert_not_called()
            download.assert_awaited_once_with(main.URL(url, encoded=True))
        self.api.assert_any_await("get_image", file_id="opaque-id")
        self.api.assert_awaited_with(
            "send_group_msg",
            group_id="123",
            message=[
                {
                    "type": "file",
                    "data": {"file": "base64://R0lGODlh", "name": "图片.gif"},
                }
            ],
        )

    async def test_snowluma_direct_file_link(self):
        url = "https://multimedia.nt.qq.com.cn/download?key=%2B"
        self.event.get_messages.return_value = [Image(file=url)]
        with patch(
            "main._download", return_value=("base64://abcd", ".png")
        ) as download:
            self.assertEqual(await self.convert(), [])
            download.assert_awaited_once_with(main.URL(url, encoded=True))
        self.api.assert_awaited_once()
        self.assertEqual(self.api.await_args.args, ("send_group_msg",))

    async def test_expired_link_never_used_as_id(self):
        url = "https://multimedia.nt.qq.com.cn/download?key=expired"
        self.event.get_messages.return_value = [Image(file=url, url=url)]
        with patch("main._download", side_effect=main.DownloadError) as download:
            self.assertIn("失效", (await self.convert())[0])
            download.assert_awaited_once()
        self.api.assert_not_awaited()

    async def test_untrusted_file_link(self):
        url = "https://multimedia.nt.qq.com.cn.invalid/download"
        self.event.get_messages.return_value = [Image(file=url)]
        with patch("main._download") as download:
            self.assertIn("缺少", (await self.convert())[0])
            download.assert_not_awaited()
        self.api.assert_not_awaited()
