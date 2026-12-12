import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from a1_mini_monitor import openai_inspection


class ResponsesTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.photo = Path(workspace.name) / "frame.jpg"
        self.photo.write_bytes(b"test frame")
        self.key = self.enterContext(patch.object(openai_inspection, "api_key", return_value="test-key"))
        self.https = self.enterContext(patch("a1_mini_monitor.openai_inspection.http.client.HTTPSConnection"))
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200

    def inspect(self):
        return openai_inspection.inspect(self.photo, "test-model", "inspect")

    def test_oversized_answer_is_rejected_before_parsing(self):
        self.response.read.return_value = b" " * (1024 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, "大きすぎ"):
            self.inspect()
        self.response.read.assert_called_once_with(1024 * 1024 + 1)

    def test_sends_one_image_prompt_schema_and_selected_model(self):
        verdict = {"verdict": "suspect", "reason": "造形がずれている"}
        self.response.read.return_value = json.dumps({"status": "completed", "output": [
            {"type": "reasoning"}, {"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(verdict)}]}]}).encode()
        self.assertEqual(self.inspect(), verdict)
        self.https.assert_called_once_with("api.openai.com", timeout=120)
        method, path, raw, headers = self.conn.request.call_args.args
        self.assertEqual((method, path, headers["Authorization"]), ("POST", "/v1/responses", "Bearer test-key"))
        body = json.loads(raw)
        self.assertFalse(body["store"])
        self.assertEqual(body["model"], "test-model")
        self.assertTrue(body["text"]["format"]["strict"])
        self.assertEqual(body["text"]["format"]["schema"]["required"], ["verdict", "reason"])
        prompt, image = body["input"][0]["content"]
        self.assertEqual(prompt, {"type": "input_text", "text": "inspect"})
        self.assertEqual(image["image_url"], "data:image/jpeg;base64," + base64.b64encode(self.photo.read_bytes()).decode())

    def test_reference_follows_camera_image(self):
        self.response.status = 429
        with self.assertRaises(RuntimeError):
            openai_inspection.inspect(self.photo, "test-model", "inspect", reference=b"diagram")
        content = json.loads(self.conn.request.call_args.args[2])["input"][0]["content"]
        self.assertTrue(content[1]["image_url"].startswith("data:image/jpeg;"))
        self.assertEqual(content[2]["image_url"], "data:image/png;base64," + base64.b64encode(b"diagram").decode())

    def test_cancellation_during_connection_prevents_inference_request(self):
        cancelled = Mock(side_effect=[False, True])
        with self.assertRaisesRegex(RuntimeError, "中止"):
            openai_inspection.inspect(self.photo, "test-model", "inspect", cancelled=cancelled)
        self.conn.connect.assert_called_once()
        self.conn.request.assert_not_called()
        self.conn.close.assert_called_once()

    def test_errors_never_include_server_body(self):
        self.response.read.return_value = b"sensitive response"
        for code in (401, 429, 500):
            self.response.status = code
            with self.assertRaisesRegex(RuntimeError, str(code)) as error:
                self.inspect()
            self.assertNotIn("sensitive", str(error.exception))
        self.response.read.assert_not_called()

    def test_incomplete_refused_or_malformed_response_cannot_trigger_action(self):
        for status, part in (("incomplete", {"type": "output_text", "text": "{}"}),
                             ("completed", {"type": "refusal"}), ("completed", {"type": "output_text", "text": "bad"})):
            self.response.read.return_value = json.dumps({"status": status, "output": [
                {"type": "message", "content": [part]}]}).encode()
            with self.assertRaises(ValueError):
                self.inspect()
