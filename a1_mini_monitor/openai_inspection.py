"""Use the Mac user's Keychain and OpenAI Responses API for image inspection."""
import base64
import http.client
import json
import re

import sys as _sys
if _sys.platform == 'darwin':
    from keyring.backends.macOS import Keyring
else:  # Linux/WSL: use the configured keyring backend instead of the macOS Keychain
    from keyring import get_keyring as Keyring
from keyring.errors import KeyringError

from .resources import verdict_schema


def api_key(entered=""):
    if not isinstance(entered, str) or (entered and not re.fullmatch(r"sk-[A-Za-z0-9_-]{8,500}", entered)):
        raise ValueError("OpenAI APIキーの形式を確認してください。")
    service, account = "A1 mini 造形監視 OpenAI API", "image-inspection"
    try:
        store = Keyring()
        if entered:
            store.set_password(service, account, entered)
            return entered
        saved = store.get_password(service, account)
    except KeyringError:
        raise RuntimeError("OpenAI APIキーのキーチェーンへのアクセスを許可してください。") from None
    if not saved:
        raise ValueError("OpenAI APIキーを入力してください。")
    return saved


def inspect(photo, model, prompt, *, first_layer=False, reference=None, android_jpeg=None, cancelled=lambda: False):
    image = base64.b64encode(photo.read_bytes()).decode("ascii")
    schema = json.loads(verdict_schema(first_layer).read_text(encoding="utf-8"))
    body = {"model": model, "store": False, "input": [{"role": "user", "content": [
        {"type": "input_text", "text": prompt},
        {"type": "input_image", "image_url": "data:image/jpeg;base64," + image}]}],
        "text": {"format": {"type": "json_schema", "name": "print_inspection",
                            "strict": True, "schema": schema}}}
    if android_jpeg is not None:
        external = base64.b64encode(android_jpeg).decode("ascii")
        body["input"][0]["content"].append({"type": "input_image", "image_url": "data:image/jpeg;base64," + external})
    if reference:
        diagram = base64.b64encode(reference).decode("ascii")
        body["input"][0]["content"].append({"type": "input_image", "image_url": "data:image/png;base64," + diagram})
    headers = {"Authorization": "Bearer " + api_key(), "Content-Type": "application/json"}
    request = json.dumps(body).encode()
    conn = http.client.HTTPSConnection("api.openai.com", timeout=120)
    try:
        if cancelled():
            raise RuntimeError("AI判定を中止しました。")
        conn.connect()
        if cancelled():
            raise RuntimeError("AI判定を中止しました。")
        conn.request("POST", "/v1/responses", request, headers)
        response = conn.getresponse()
        if response.status != 200:
            hints = {400: "モデルの画像入力と構造化出力への対応を確認してください。",
                     401: "APIキーを確認してください。", 403: "プロジェクトの権限を確認してください。",
                     404: "モデル名と利用権限を確認してください。", 429: "利用枠とレート上限を確認してください。"}
            raise RuntimeError(f"OpenAI API判定失敗（HTTP {response.status}）。" + hints.get(response.status, ""))
        raw = response.read()
    except (OSError, http.client.HTTPException):
        raise RuntimeError("OpenAI APIと通信できませんでした。") from None
    finally:
        conn.close()

    try:
        result = json.loads(raw)
        if result["status"] == "completed":
            parts = [part for item in result["output"] if item["type"] == "message"
                     for part in item["content"]]
            if len(parts) == 1 and parts[0]["type"] == "output_text":
                return json.loads(parts[0]["text"])
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError("OpenAI APIから完了した画像判定を取得できませんでした。")
