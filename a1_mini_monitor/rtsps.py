"""Bambu's interleaved H.264 camera. TLS and RTSP stay in process.

The decoder only sees video packets. It cannot follow an SDP URL or open a
network connection, and neither the access code nor a camera URL is passed to
a shell, a process argument or the decoder's logs.
"""
import base64
import io
import re
import socket
import ssl
import time
from urllib.request import (HTTPDigestAuthHandler, Request, parse_http_list,
                            parse_keqv_list)

from .capture import BURST_SIZE, MAX_PIXELS, read_exact

MAX_FRAME = 8 << 20
START = b"\x00\x00\x00\x01"
PORT = 322
INVALID = "カメラから正常な映像を受信できません。LAN Only Liveview を確認してください。"


class Stream:
    """One authenticated TCP connection, one video track. No redirects or UDP."""
    def __init__(self, sock, host, code, cancelled):
        self.sock, self.code, self.cancelled = sock, code, cancelled
        address = f"[{host}]" if ":" in host else host
        self.url = f"rtsps://{address}:{PORT}/streaming/live/1"
        self.sequence = 0
        self.challenge = ""
        self.digest = HTTPDigestAuthHandler()
        self.deadline = time.monotonic() + 15

    def read(self, n):
        return read_exact(self.sock, n, self.deadline, self.cancelled)

    def authorize(self, method, url):
        scheme, _, value = self.challenge.partition(" ")
        if scheme.lower() == "basic":
            return "Basic " + base64.b64encode(("bblp:" + self.code).encode("ascii")).decode()
        if scheme.lower() == "digest":
            params = parse_keqv_list(parse_http_list(value))
            if "realm" in params and "nonce" in params:
                request = Request(url, method=method)
                request.selector = url  # RTSP uses the absolute request URI in Digest.
                self.digest.add_password(params["realm"], url, "bblp", self.code)
                response = self.digest.get_authorization(request, params)
                if response:
                    return "Digest " + response
        raise ValueError(INVALID)

    def send(self, method, url, **headers):
        self.sequence += 1
        fields = {"CSeq": self.sequence, "User-Agent": "BambuMonitor", **headers}
        if self.challenge:
            fields["Authorization"] = self.authorize(method, url)
        request = f"{method} {url} RTSP/1.0\r\n" + "".join(
            f"{key}: {value}\r\n" for key, value in fields.items())
        self.sock.sendall((request + "\r\n").encode("ascii"))

    def response(self, initial=b""):
        raw = bytearray(initial)
        while not raw.endswith(b"\r\n\r\n"):
            if len(raw) >= 16384:
                raise ValueError(INVALID)
            raw += self.read(1)
        status, *lines = raw.decode("ascii").split("\r\n")
        reply = {}
        for line in lines:
            name, sep, value = line.partition(":")
            if sep:
                if not value.isascii() or not value.strip().isprintable():
                    raise ValueError(INVALID)
                reply[name.lower()] = value.strip()
        length = int(reply.get("content-length", "0"))
        if not 0 <= length <= 65536 or reply.get("cseq") != str(self.sequence):
            raise ValueError(INVALID)
        body = self.read(length)
        return status, reply, body

    def request(self, method, url, **headers):
        for attempt in range(2):
            self.send(method, url, **headers)
            status, reply, body = self.response()
            if status.startswith("RTSP/1.0 200"):
                return reply, body
            if not attempt and status.startswith("RTSP/1.0 401"):
                self.challenge = reply.get("www-authenticate", "")
                if self.challenge:
                    continue
            raise ValueError(INVALID)

    def play(self):
        headers, sdp = self.request("DESCRIBE", self.url, Accept="application/sdp")
        tracks = re.split(r"(?m)^m=", sdp.decode("ascii").replace("\r", ""))
        video = next((part for part in tracks if part.startswith("video ")), "")
        payload = re.search(r"(?im)^a=rtpmap:(\d+) H264/", video)
        control = re.search(r"(?m)^a=control:(\S+)", video)
        if not payload or not control:
            raise ValueError(INVALID)
        track = control[1]
        base = headers.get("content-base", self.url).rstrip("/")
        if not track.startswith(("rtsp://", "rtsps://")):
            track = base + "/" + track.lstrip("/")
        if not re.fullmatch(r"rtsps?://[a-zA-Z0-9.:\[\]]+/[a-zA-Z0-9_./?&=%:+~-]+", track):
            raise ValueError(INVALID)
        # SDP controls the request URI only. Every exchange uses the original verified socket.
        setup, _ = self.request("SETUP", track, Transport="RTP/AVP/TCP;unicast;interleaved=0-1")
        session = setup.get("session", "").split(";")[0]
        if not re.fullmatch(r"[a-zA-Z0-9._~-]{1,128}", session):
            raise ValueError(INVALID)
        self.request("PLAY", self.url, Session=session)
        self.session = session
        timeout = re.search(r"timeout=(\d{1,4})", setup["session"], re.I)
        self.keepalive = max(2, min(20, int(timeout[1]) // 2)) if timeout else 20
        config = re.search(r"sprop-parameter-sets=([A-Za-z0-9+/=,]+)", video)
        extra = b"" if not config else b"".join(
            START + base64.b64decode(s, validate=True) for s in config[1].split(","))
        return int(payload[1]), extra

    def packets(self, payload):
        # OPTIONS responses can be interleaved with the next frames.
        due = time.monotonic() + self.keepalive
        waiting = False
        while not self.cancelled():
            if time.monotonic() >= due:
                if waiting:
                    raise TimeoutError(INVALID)
                self.send("OPTIONS", self.url, Session=self.session)
                waiting = True
                due = time.monotonic() + self.keepalive
            header = self.read(4)
            if waiting and header == b"RTSP":
                status, _, _ = self.response(header)
                if not status.startswith("RTSP/1.0 200"):
                    raise ValueError(INVALID)
                waiting = False
                continue
            if header[0] != 0x24:
                raise ValueError(INVALID)
            packet = self.read(int.from_bytes(header[2:], "big"))
            if header[1] != 0:  # RTCP, not video
                continue
            if len(packet) < 12 or packet[0] >> 6 != 2 or packet[1] & 127 != payload:
                raise ValueError(INVALID)
            pos = 12 + (packet[0] & 15) * 4
            if packet[0] & 0x10:
                pos += 4 + 4 * int.from_bytes(packet[pos+2:pos+4], "big")
            end = len(packet) - (packet[-1] if packet[0] & 0x20 else 0)
            if pos >= end:
                raise ValueError(INVALID)
            yield packet[pos:end], bool(packet[1] & 128)


def access_units(packets):
    """RFC 6184 single NAL, STAP-A and FU-A over an ordered TCP stream."""
    unit = bytearray()
    for data, marker in packets:
        kind = data[0] & 31
        if 1 <= kind <= 23:
            unit += START + data
        elif kind == 24:
            i = 1
            while i < len(data):
                n = int.from_bytes(data[i:i+2], "big")
                i += 2
                if n == 0 or i + n > len(data):
                    raise ValueError(INVALID)
                unit += START + data[i:i+n]
                i += n
        elif kind == 28 and len(data) > 2:
            if data[1] & 128:
                unit += START + bytes([(data[0] & 0xe0) | (data[1] & 31)])
            elif not unit:
                continue  # joined mid-frame
            unit += data[2:]
        else:
            raise ValueError(INVALID)
        if len(unit) > MAX_FRAME:
            raise ValueError(INVALID)
        if marker:
            yield bytes(unit)
            unit.clear()


def frames(host, serial, code, tls, *, continuous=False, cancelled=None):
    import av

    cancelled = cancelled or (lambda: False)
    if not tls.check_hostname or tls.verify_mode != ssl.CERT_REQUIRED:
        raise ValueError("カメラの証明書検証が必要です。")
    if cancelled():
        return
    try:
        with socket.create_connection((host, PORT), timeout=8) as raw, \
                tls.wrap_socket(raw, server_hostname=serial) as sock:
            stream = Stream(sock, host, code, cancelled)
            payload, extra = stream.play()
            codec = av.CodecContext.create("h264", "r")
            codec.thread_count = 1
            codec.options = {"max_pixels": str(MAX_PIXELS)}
            codec.extradata = extra
            stream.deadline = time.monotonic() + 30
            count, next_photo = 0, 0
            for packet in access_units(stream.packets(payload)):
                try:
                    decoded = codec.decode(av.Packet(packet))
                except av.error.InvalidDataError:
                    continue  # wait for the first keyframe
                for image in decoded:
                    now = time.monotonic()
                    if now < next_photo:
                        continue
                    if image.width * image.height > MAX_PIXELS:
                        raise ValueError(INVALID)
                    buf = io.BytesIO()
                    image.to_image().save(buf, "JPEG", quality=88)
                    if cancelled():
                        return
                    yield buf.getvalue()
                    next_photo = now + 0.25
                    count += 1
                    if continuous:
                        stream.deadline = time.monotonic() + 30
                    elif count >= BURST_SIZE:
                        return
    except (OSError, EOFError, ValueError, RuntimeError, av.error.FFmpegError):
        if not cancelled():
            raise RuntimeError(INVALID) from None
