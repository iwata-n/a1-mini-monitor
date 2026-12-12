"""Read a bounded printer camera burst and select the sharpest photo for one inspection."""
from contextlib import closing, nullcontext
from datetime import datetime
import io
import socket
import struct
import subprocess
import time

import numpy as np
from PIL import Image

from .private_files import save_bytes
from .printers import select

BURST_SIZE = 8
DEFAULT_ROI = (0.2, 0.25, 0.8, 0.85)
MAX_PIXELS = 4096 * 2160


def _open_frame(data):
    try:
        image = Image.open(io.BytesIO(data), formats=("JPEG",))
    except Image.DecompressionBombError:
        raise ValueError("カメラ画像が大きすぎます。") from None
    if image.width * image.height > MAX_PIXELS:
        image.close()
        raise ValueError("カメラ画像が大きすぎます。")
    return image


def read_exact(stream, size, deadline, cancelled=None):
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("カメラ受信の時間切れ")
        if cancelled and cancelled():
            raise EOFError("カメラ受信を終了しました。")
        stream.settimeout(min(1, remaining) if cancelled else remaining)
        try:
            chunk = stream.recv(size - len(data))
        except TimeoutError:
            if cancelled:
                continue
            raise
        if not chunk:
            raise EOFError("カメラ接続の終了")
        data.extend(chunk)
    return bytes(data)


def camera_frames(host, serial, code, tls, *, continuous=False, cancelled=None, printer_model=""):
    if select(serial, printer_model).camera == "rtsps":
        from .rtsps import frames
        yield from frames(host, serial, code, tls, continuous=continuous, cancelled=cancelled)
        return
    auth = struct.pack("<4I32s32s", 64, 0x3000, 0, 0, b"bblp", code.encode("ascii"))
    with socket.create_connection((host, 6000), timeout=8) as sock:
        if cancelled and cancelled():
            return
        with tls.wrap_socket(sock, server_hostname=serial) as stream:
            if cancelled and cancelled():
                return
            stream.sendall(auth)
            deadline = time.monotonic() + 35
            index = 0
            while continuous or index < BURST_SIZE:
                if cancelled and cancelled():
                    return
                if continuous:
                    deadline = time.monotonic() + 35
                try:
                    header = read_exact(stream, 16, deadline, cancelled)
                    size, = struct.unpack_from("<I", header)
                    if not 4 <= size <= 8 * 1024 * 1024:
                        raise ValueError(f"カメラのフレーム長が範囲外 ({size})")
                    frame = read_exact(stream, size, deadline, cancelled)
                except (TimeoutError, EOFError):
                    if index == 0:
                        raise
                    return
                index += 1
                if frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9"):
                    yield frame


def first_valid_photo(frames):
    with closing(frames):
        for frame in frames:
            try:
                with _open_frame(frame) as image:
                    image.load()
            except (OSError, ValueError):
                continue
            return frame
    raise ValueError("表示できるJPEG画像を取得できませんでした。")


def sharpness(frame, roi):
    with _open_frame(frame) as image:
        x0, y0, x1, y1 = roi
        region = image.crop((int(image.width*x0), int(image.height*y0),
                             int(image.width*x1), int(image.height*y1))).convert("L")
        region.thumbnail((640, 480), Image.Resampling.LANCZOS)
        pixels = np.asarray(region, dtype=np.float32)
    if min(pixels.shape) < 8 or not 20 < pixels.mean() < 235 or np.ptp(pixels) < 30:
        return 0.0
    # Ignore the crop border. Sharp edges give a higher Laplacian variance.
    lap = (pixels[:-2, 1:-1] + pixels[2:, 1:-1] + pixels[1:-1, :-2]
           + pixels[1:-1, 2:] - 4 * pixels[1:-1, 1:-1])
    return float(lap.var())


def check(state, frames, analyze, output, roi, threshold, before_ai=None, preview=None, *,
          bed_check=False, paused_check=False, cancelled=lambda: False, android=None):
    if state != "RUNNING" and not (bed_check and state == "PREPARE") and not (paused_check and state == "PAUSE"):
        return {"event": "idle", "printer_state": state}
    best, score, count = None, 0.0, 0
    with android.inspection(cancelled) if android is not None else nullcontext() as capture:
        for sample in frames():
            if cancelled():
                return {"event": "cancelled"}
            frame, received_at = sample if isinstance(sample, tuple) else (sample, time.monotonic())
            try:
                quality = sharpness(frame, roi)
            except (OSError, ValueError):
                continue
            if count == 0 and preview is not None:
                preview(frame)
            count += 1
            if quality > score:
                best, score = frame, quality
                if capture is not None and score >= threshold:
                    capture.select(received_at)
        if cancelled():
            return {"event": "cancelled"}
        if count == 0:
            raise ValueError("有効なJPEG画像を取得できません")
        details = {"frames": count, "sharpness": round(score, 2)}
        if best is None or score < threshold:
            return {"event": "quality_skip", **details}
        if capture is not None:
            capture.wait()
        if cancelled():
            return {"event": "cancelled"}
        if before_ai is not None:
            skip = before_ai()
            if skip:
                return skip
        android_jpeg = capture.jpeg() if capture is not None else None
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    photo = output / f"{stamp}.jpg"
    save_bytes(photo, best)
    try:
        if cancelled():
            raise RuntimeError("AI判定を中止しました。")
        result = analyze(photo, android_jpeg=android_jpeg) if android_jpeg is not None else analyze(photo)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as err:
        result = {"event": "analysis_error", "error": str(err)}
    if cancelled():
        photo.unlink(missing_ok=True)
        return {"event": "cancelled"}
    if result.get("event") == "analysis_error":
        return {**result, "photo": photo.name, **details}
    details["camera_views"] = ["builtin", "android"] if android_jpeg is not None else ["builtin"]
    if android_jpeg is not None:
        details["_android_jpeg"] = android_jpeg
    return {"event": "inspection", "photo": photo.name, **result, **details}
