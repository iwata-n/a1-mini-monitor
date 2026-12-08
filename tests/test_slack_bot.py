import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from a1_mini_monitor import slack_bot as bot
from a1_mini_monitor.preferences import Preferences


WORKSPACE = "fixture-workspace.slack.com"
CHANNEL_ID = "C12345"


class BotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"A1_SLACK_WORKSPACE": WORKSPACE, "A1_SLACK_CHANNEL_ID": CHANNEL_ID}))
        self.store = self.enterContext(patch("a1_mini_monitor.slack_bot.Keyring")).return_value
        self.api = self.enterContext(patch("a1_mini_monitor.slack_bot.api"))
        self.upload = self.enterContext(patch("a1_mini_monitor.slack_bot.upload_bytes"))

    def test_no_slack_call_without_configured_destination(self):
        token = "xoxb-example"
        for key in ("A1_SLACK_WORKSPACE", "A1_SLACK_CHANNEL_ID"):
            with patch.dict(os.environ, {key: ""}):
                with self.assertRaisesRegex(RuntimeError, key):
                    bot.save_token(token)
                with self.assertRaisesRegex(RuntimeError, key):
                    bot.deliver_bot("test")
        self.store.get_password.assert_not_called()
        self.store.set_password.assert_not_called()
        self.api.assert_not_called()

    def test_identity_and_scopes_before_storage(self):
        token = "xoxb-example"
        self.assertEqual(Preferences.parse({"slack_transport":"connector"}).slack_transport, "bot")
        for domain, bot_id, scopes in [(WORKSPACE, None, {"chat:write", "files:write"}),
                                       ("other.slack.com", "B1", {"chat:write", "files:write"}),
                                       (WORKSPACE, "B1", {"chat:write"})]:
            self.api.return_value = ({"bot_id":bot_id,"url":"https://"+domain},scopes)
            with self.assertRaises(ValueError):
                bot.save_token(token)
        self.store.set_password.assert_not_called()
        self.api.return_value = ({"bot_id":"B1","user":"monitor","url":"https://"+WORKSPACE},
                                 {"chat:write","files:write"})
        self.assertEqual(bot.save_token(token),"monitor")
        self.store.set_password.assert_called_once_with(bot.SERVICE, CHANNEL_ID, token)

    def test_text_and_missing_bot(self):
        self.store.get_password.return_value = None
        with self.assertRaisesRegex(RuntimeError,"登録"):
            bot.deliver_bot("test")
        self.api.assert_not_called()
        self.store.get_password.return_value = "xoxb-example"
        self.api.return_value = ({"channel":CHANNEL_ID,"ts":"42.123"},set())
        self.assertIn("p42123",bot.deliver_bot("test"))
        self.assertEqual(self.api.call_args.args[:2], ("xoxb-example","chat.postMessage"))

    def test_photo_uses_single_bot_share(self):
        self.store.get_password.return_value = "xoxb-example"
        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp)/"print.jpg"
            photo.write_bytes(b"\xff\xd8content\xff\xd9")
            self.api.side_effect = [({"file_id":"F123","upload_url":"signed"},set()),
                                    ({"files":[{"id":"F123"}]},set())]
            bot.deliver_bot("印刷完了",photo)
            self.upload.assert_called_once_with("signed",photo.read_bytes())
            self.assertEqual([c.args[1] for c in self.api.call_args_list],
                             ["files.getUploadURLExternal","files.completeUploadExternal"])
            self.assertEqual(self.api.call_args.args[2]["channel_id"],CHANNEL_ID)
            self.assertEqual(self.api.call_args.args[2]["initial_comment"],"印刷完了")

    def test_photo_first_and_subsequent_text_use_original_parent_after_upload_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "job.ts"
            photo = Path(tmp) / "print.jpg"
            photo.write_bytes(b"\xff\xd8data\xff\xd9")
            self.api.side_effect = [
                ({"channel": CHANNEL_ID, "ts": "101.123456"}, set()),
                ({"file_id": "F123", "upload_url": "signed"}, set()),
                RuntimeError("upload failed"),
                ({"channel": CHANNEL_ID, "ts": "102.123456"}, set()),
                ({"file_id": "F234", "upload_url": "signed"}, set()),
                ({"files": [{"id": "F234"}]}, set()),
            ]
            with self.assertRaisesRegex(RuntimeError, "upload failed"):
                bot.deliver_bot("判定", photo, thread_file=root)
            bot.deliver_bot("スロット切り替え", thread_file=root)
            bot.deliver_bot("印刷完了", photo, thread_file=root)
            posts = [c.args[2] for c in self.api.call_args_list if c.args[1] != "files.getUploadURLExternal"]
            self.assertEqual([p.get("thread_ts") for p in posts], [None] + ["101.123456"] * 3)
            self.assertEqual(posts[-1]["initial_comment"], "印刷完了")

    def test_revoked_photo_leaves_one_text_notification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "job.ts"
            root.write_text("101.123456")
            photo = Path(tmp) / "print.jpg"
            photo.write_bytes(b"\xff\xd8data\xff\xd9")
            self.api.side_effect = [
                ({"file_id": "F123", "upload_url": "signed"}, set()),
                ({"channel": CHANNEL_ID, "ts": "102.123456"}, set()),
            ]
            bot.deliver_bot("印刷完了", photo, thread_file=root,
                            photo_cancelled=lambda: self.upload.called)
            self.assertEqual([call.args[1] for call in self.api.call_args_list],
                             ["files.getUploadURLExternal", "chat.postMessage"])
            self.assertEqual(self.api.call_args.args[2]["text"], "印刷完了")
            self.assertEqual(self.api.call_args.args[2]["thread_ts"], "101.123456")

    def test_concurrent_first_posts_share_one_parent(self):
        self.api.return_value = ({"channel": CHANNEL_ID, "ts": "101.123456"}, set())
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(2) as pool:
            root = Path(tmp) / "job.ts"
            list(pool.map(lambda message: bot.deliver_bot(message, thread_file=root), ["判定", "冷却"]))
            fields = [call.args[2] for call in self.api.call_args_list]
            self.assertEqual([f.get("thread_ts") for f in fields], [None, "101.123456"])
