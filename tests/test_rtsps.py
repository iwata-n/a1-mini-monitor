import io
from fractions import Fraction
import re
import ssl
import struct
import unittest
from unittest.mock import MagicMock, patch

import av
from PIL import Image

from a1_mini_monitor import rtsps


def video(width=160, height=96):
    codec = av.CodecContext.create("libx264", "w")
    codec.width, codec.height = width, height
    codec.pix_fmt = "yuv420p"
    codec.time_base = Fraction(1, 10)
    codec.options = {"preset": "ultrafast", "tune": "zerolatency"}
    frame = av.VideoFrame.from_image(Image.new("RGB", (width, height), "orange"))
    packet = bytes(codec.encode(frame)[0])
    return [part for part in re.split(rb"\x00\x00\x00?\x01", packet) if part]


def rtsp(status, sequence, extra="", body=b""):
    return (f"RTSP/1.0 {status}\r\nCSeq: {sequence}\r\n{extra}Content-Length: {len(body)}\r\n\r\n".encode()
            + body)


def interleave(nals):
    data = bytearray()
    for i, nal in enumerate(nals):
        packet = struct.pack(">BBHII", 128, 96 + 128 * (i == len(nals)-1), i, 100, 1) + nal
        data.extend(struct.pack(">BBH", 36, 0, len(packet)) + packet)
    return bytes(data)


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.tls = MagicMock(check_hostname=True, verify_mode=ssl.CERT_REQUIRED)
        self.socket = self.tls.wrap_socket.return_value.__enter__.return_value
        self.connect = self.enterContext(patch("a1_mini_monitor.rtsps.socket.create_connection"))

    def frames(self):
        return rtsps.frames("192.0.2.1", "331SAMPLE", "demo-secret", self.tls)

    def test_verified_h264_session_yields_jpeg_without_exposing_password_in_uri(self):
        sdp = b"m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:trackID=0\r\n"
        challenge = 'WWW-Authenticate: Digest realm="test", nonce="abc", qop="auth"\r\n'
        response = (rtsp("401 Unauthorized", 1, challenge) + rtsp("200 OK", 2, body=sdp)
                    + rtsp("200 OK", 3, "Session: abc;timeout=60\r\n") + rtsp("200 OK", 4)
                    + interleave(video()))
        self.socket.recv.side_effect = io.BytesIO(response).read
        reader = self.frames()
        with Image.open(io.BytesIO(next(reader))) as image:
            self.assertEqual(image.size, (160, 96))
            self.assertEqual(image.format, "JPEG")
        reader.close()
        self.connect.assert_called_once_with(("192.0.2.1", 322), timeout=8)
        self.assertEqual(self.tls.wrap_socket.call_args.kwargs["server_hostname"], "331SAMPLE")
        messages = [call.args[0] for call in self.socket.sendall.call_args_list]
        self.assertEqual([m.split()[0] for m in messages], [b"DESCRIBE", b"DESCRIBE", b"SETUP", b"PLAY"])
        self.assertIn(b"Digest ", messages[1])
        self.assertIn(b"interleaved=0-1", messages[2])
        self.assertNotIn(b"demo-secret", b"".join(messages))
        self.assertNotIn(b"Authorization", messages[0])

    def test_no_insecure_or_redirect_fallback(self):
        self.tls.check_hostname = False
        with self.assertRaises(ValueError):
            next(self.frames())
        self.connect.assert_not_called()
        self.tls.check_hostname = True
        self.socket.recv.side_effect = io.BytesIO(rtsp("302 Found", 1, "Location: rtsp://example.com\r\n")).read
        with self.assertRaisesRegex(RuntimeError, "Liveview"):
            next(self.frames())
        self.assertEqual(self.connect.call_count, 1)

    def test_certificate_failure_before_auth_is_sanitized(self):
        self.tls.wrap_socket.side_effect = ssl.SSLError("demo-secret")
        with self.assertRaises(RuntimeError) as exc:
            next(self.frames())
        self.socket.sendall.assert_not_called()
        self.assertNotIn("demo-secret", str(exc.exception))

    def test_invalid_lengths_and_overlimit_are_rejected(self):
        self.socket.recv.side_effect = io.BytesIO(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\nContent-Length: 9999999\r\n\r\n").read
        with self.assertRaises(RuntimeError):
            next(self.frames())
        with patch.object(rtsps, "MAX_FRAME", 5), self.assertRaises(ValueError):
            list(rtsps.access_units([(b"\x65aa", True)]))
        with self.assertRaises(ValueError):
            list(rtsps.access_units([(b"\x78\x7f\xffz", True)]))

    def test_interleaved_aggregation_and_fragmentation(self):
        packets = [(b"\x78\x00\x02\x67a\x00\x02\x68b", False),
                   (b"\x7c\x85abc", False), (b"\x7c\x45def", True)]
        self.assertEqual(list(rtsps.access_units(packets)),
                         [rtsps.START + b"\x67a" + rtsps.START + b"\x68b" + rtsps.START + b"\x65abcdef"])

    def test_keepalive_can_arrive_between_interleaved_video_frames(self):
        stream = rtsps.Stream(self.socket, "192.0.2.1", "example", lambda: False)
        stream.session = "mock"
        stream.keepalive = 20
        sequence = iter([0, 21, 22, 23, 24])
        stream.read = io.BytesIO(interleave([b"\x65a"]) + rtsp("200 OK", 1) + interleave([b"\x65b"])).read
        with patch("a1_mini_monitor.rtsps.time.monotonic", side_effect=lambda: next(sequence)):
            packets = stream.packets(96)
            self.assertEqual(next(packets), (b"\x65a", True))
            self.assertEqual(next(packets), (b"\x65b", True))
            self.assertTrue(self.socket.sendall.call_args.args[0].startswith(b"OPTIONS "))

    def test_cancelled_before_connect(self):
        self.assertEqual(list(rtsps.frames("192.0.2.1", "331DEMO", "fake", self.tls, cancelled=lambda: True)), [])
        self.connect.assert_not_called()
