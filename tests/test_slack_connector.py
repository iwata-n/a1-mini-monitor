import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from a1_mini_monitor.slack_connector import share_photo, tool_payload, upload_bytes


CHANNEL_ID = "C12345"


class PhotoPostTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"A1_SLACK_CHANNEL_ID": CHANNEL_ID}))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.photo = Path(folder.name) / "frame.jpg"
        self.data = b"\xff\xd8frame\xff\xd9"
        self.photo.write_bytes(self.data)
        self.url = "https://files.slack.com/upload/v1/AbC?signature=Ab%2F"
        self.ticket = {"file_id":"F123","upload_url":self.url}
        self.call = Mock(side_effect=[self.ticket, {"file_id":"F123","permalink":"https://example.slack.com/files/U123/F123"}])

    def test_one_shared_file_with_exact_frame_and_comment(self):
        with patch("a1_mini_monitor.slack_connector.upload_bytes") as upload:
            self.assertIn("F123", share_photo(self.call,"元の判定",self.photo,lambda:False))
        upload.assert_called_once_with(self.url,self.data)
        first, second = [c.args for c in self.call.call_args_list]
        self.assertEqual(first[2]["content_length"],len(self.data))
        self.assertEqual(second[2], {"file_id":"F123","channel_id":CHANNEL_ID,
                                     "initial_comment":"元の判定","title":"frame.jpg"})

    def test_connector_labelled_ticket(self):
        call = Mock(side_effect=[{"result":f"Upload URL generated successfully!\nFile ID: F123\nUpload URL: {self.url}\n"},
                                 {"result":"Uploaded: https://example.slack.com/files/U123/F123/frame.jpg"}])
        with patch("a1_mini_monitor.slack_connector.upload_bytes") as upload:
            share_photo(call,"caption",self.photo,lambda:False)
            upload.assert_called_once_with(self.url,self.data)

    def test_transfer_failure_and_stop_never_share(self):
        with patch("a1_mini_monitor.slack_connector.upload_bytes", side_effect=RuntimeError("transfer failed")):
            with self.assertRaises(RuntimeError):
                share_photo(self.call,"caption",self.photo,lambda:False)
        self.assertEqual(self.call.call_count,1)
        call = Mock(return_value=self.ticket)
        with patch("a1_mini_monitor.slack_connector.upload_bytes"):
            with self.assertRaisesRegex(RuntimeError,"監視停止"):
                share_photo(call,"caption",self.photo,Mock(side_effect=[False,True]))
        self.assertEqual(call.call_count,1)

    def test_signed_url_and_upload_headers(self):
        with patch("a1_mini_monitor.slack_connector.http.client.HTTPSConnection") as connect:
            conn=connect.return_value
            conn.getresponse.return_value.status=200
            upload_bytes(self.url,self.data)
            conn.request.assert_called_once_with("POST","/upload/v1/AbC?signature=Ab%2F",
                self.data,{"Content-Type":"image/jpeg","Content-Length":str(len(self.data))})
            with self.assertRaises(RuntimeError):
                upload_bytes("https://example.com/upload/secret",self.data)
            self.assertEqual(connect.call_count,1)

    def test_connector_errors(self):
        with self.assertRaises(RuntimeError):
            tool_payload({"isError":True})
        self.assertEqual(tool_payload({"content":[{"type":"text","text":'{"file_id":"F123"}'}]}),
                         {"file_id":"F123"})
