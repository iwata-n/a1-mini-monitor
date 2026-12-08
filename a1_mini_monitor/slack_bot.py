"""Post monitor notifications using the Slack app's own bot identity."""
from html import escape
import http.client
import json
import os
import re
import threading
from urllib.parse import urlencode, urlsplit

import sys as _sys
if _sys.platform == 'darwin':
    from keyring.backends.macOS import Keyring
else:  # Linux/WSL: use the configured keyring backend instead of the macOS Keychain
    from keyring import get_keyring as Keyring
from keyring.errors import KeyringError

from .slack_connector import slack_channel_id, upload_bytes

SERVICE = "A1 mini 造形監視 Slack Bot"
_ROOT_LOCK = threading.Lock()
_STANDALONE = object()


def slack_workspace():
    workspace = os.environ.get("A1_SLACK_WORKSPACE", "").strip().lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.enterprise)?\.slack\.com", workspace):
        raise RuntimeError("A1_SLACK_WORKSPACE にSlackワークスペースのホスト名を指定してください。")
    return workspace


def api(token, method, fields):
    conn = http.client.HTTPSConnection("slack.com", timeout=20)
    try:
        conn.request("POST", "/api/" + method, urlencode(fields), {
            "Authorization": "Bearer " + token, "Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Slack APIへの接続に失敗しました（HTTP {response.status}）。")
        result = json.loads(response.read())
        if not result.get("ok"):
            code = result.get("error")
            hint = {
                "not_in_channel": "Botを 設定したチャンネル に招待してください。",
                "channel_not_found": "Botから 設定したチャンネル にアクセスできません。招待を確認してください。",
                "missing_scope": "Botにchat:writeとfiles:writeを追加し、再インストールしてください。",
                "invalid_auth": "Botトークンを確認してください。",
                "token_revoked": "Botトークンを再登録してください。",
            }.get(code, "Slack APIが投稿または認証を受理しませんでした。")
            raise RuntimeError(hint)
        return result, set((response.getheader("x-oauth-scopes") or "").split(","))
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        raise RuntimeError("Slack APIの応答を確認できませんでした。") from None
    finally:
        conn.close()


def save_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"xoxb-[A-Za-z0-9-]+", token):
        raise ValueError("Bot User OAuth Token（xoxb-で始まる値）を入力してください。")
    workspace, channel = slack_workspace(), slack_channel_id()
    identity, scopes = api(token, "auth.test", {})
    if not identity.get("bot_id") or urlsplit(identity.get("url", "")).hostname != workspace:
        raise ValueError("対象ワークスペースのBotトークンを入力してください。")
    if not {"chat:write", "files:write"} <= {s.strip() for s in scopes}:
        raise ValueError("Botにchat:writeとfiles:writeを付与して再インストールしてください。")
    try:
        Keyring().set_password(SERVICE, channel, token)
    except KeyringError:
        raise RuntimeError("Botトークンをキーチェーンに保存できませんでした。") from None
    return identity["user"]


def post_message(token, text, channel, thread_ts=None):
    fields = {"channel": channel, "text": text, "unfurl_links": "false", "unfurl_media": "false"}
    if thread_ts:
        fields["thread_ts"] = thread_ts
    result, _ = api(token, "chat.postMessage", fields)
    if result.get("channel") != channel or not re.fullmatch(r"[0-9]+\.[0-9]+", str(result.get("ts"))):
        raise RuntimeError("Botによる投稿の受理結果を確認できませんでした。")
    return result["ts"]


def message_link(ts, workspace, channel):
    return f"https://{workspace}/archives/{channel}/p" + ts.replace(".", "")


def deliver_bot(message, photo=None, cancelled=lambda: False, *, thread_file=_STANDALONE,
                photo_cancelled=lambda: False):
    def check_active():
        if cancelled():
            raise RuntimeError("監視停止のためSlack投稿を見送りました。")
    check_active()
    workspace, channel = slack_workspace(), slack_channel_id()
    message = escape(message, quote=False)
    try:
        token = Keyring().get_password(SERVICE, channel)
    except KeyringError:
        raise RuntimeError("Botトークンをキーチェーンから読み込めませんでした。") from None
    if not token:
        raise RuntimeError("Slack Bot設定画面でBotトークンを登録してください。")
    parent = None
    posted_parent = False
    if thread_file is None:
        raise RuntimeError("印刷ジョブのSlackスレッドを特定できませんでした。")
    if thread_file is not _STANDALONE:
        with _ROOT_LOCK:
            check_active()
            if thread_file.exists():
                parent = thread_file.read_text().strip()
                if not re.fullmatch(r"[0-9]+\.[0-9]+", parent):
                    raise RuntimeError("保存したSlackスレッドを確認できませんでした。")
            else:
                check_active()
                parent = post_message(token, message, channel)
                posted_parent = True
                tmp = thread_file.with_suffix(".tmp")
                tmp.write_text(parent)
                tmp.replace(thread_file)

    def text_only():
        if posted_parent:
            return message_link(parent, workspace, channel)
        check_active()
        return message_link(post_message(token, message, channel, parent), workspace, channel)

    if photo is None or photo_cancelled():
        return text_only()
    jpeg = photo.read_bytes()
    if not (jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")):
        raise RuntimeError("添付写真をJPEGとして確認できませんでした。")
    check_active()
    if photo_cancelled():
        return text_only()
    ticket, _ = api(token, "files.getUploadURLExternal", {"filename": photo.name, "length": len(jpeg),
                                                         "alt_txt": "A1 miniの造形写真"})
    file_id = ticket.get("file_id")
    if not re.fullmatch(r"F[A-Z0-9]+", str(file_id)) or not isinstance(ticket.get("upload_url"), str):
        raise RuntimeError("Slackのファイル転送先を確認できませんでした。")
    check_active()
    if photo_cancelled():
        return text_only()
    upload_bytes(ticket["upload_url"], jpeg)
    check_active()
    if photo_cancelled():
        return text_only()
    # Attach the first JPEG to the accepted text parent without repeating its caption.
    fields = {"channel_id": channel, "initial_comment": "造形写真" if posted_parent else message,
              "files": json.dumps([{"id": file_id, "title": photo.name}])}
    if parent:
        fields["thread_ts"] = parent
    result, _ = api(token, "files.completeUploadExternal", fields)
    for f in result.get("files", []):
        if f.get("id") == file_id:
            return f.get("permalink") or f"https://{workspace}/archives/{channel}"
    raise RuntimeError("Botによる写真付き投稿の受理結果を確認できませんでした。")
