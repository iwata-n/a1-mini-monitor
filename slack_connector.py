"""Deliver monitor messages through the signed-in Codex app-server Slack connector."""
import http.client
import json
import os
import re
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit

def slack_channel_id():
    channel = os.environ.get("A1_SLACK_CHANNEL_ID", "").strip()
    if not re.fullmatch(r"[CG][A-Z0-9]+", channel):
        raise RuntimeError("A1_SLACK_CHANNEL_ID に投稿先チャンネルのIDを指定してください。")
    return channel


def codex_env():
    allowed = ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "CODEX_HOME",
               "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SSL_CERT_FILE")
    return {key: os.environ[key] for key in allowed if key in os.environ}


def request(process, seq, method, params):
    packet = {"id": seq, "method": method, "params": params}
    process.stdin.write(json.dumps(packet) + "\n")
    process.stdin.flush()
    for line in process.stdout:
        reply = json.loads(line)
        if "id" in reply and "method" in reply:
            raise RuntimeError("Slackコネクタが対話操作を要求しました。ChatGPTの接続と権限を確認してください。")
        if reply.get("id") == seq:
            if "error" in reply:
                raise RuntimeError("Codexがコネクタ要求を完了できませんでした。Slack接続と投稿権限を確認してください。")
            return reply["result"]
    raise RuntimeError("Codexとの接続が終了しました。")


def tool_payload(result):
    if result.get("isError"):
        raise RuntimeError("Slackのファイル添付に失敗しました。接続とファイル共有権限を確認してください。")
    payloads = [result.get("structuredContent")] + [p.get("text") for p in result.get("content", [])
                                                    if p.get("type") == "text"]
    for data in payloads:
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                continue
        if isinstance(data, dict):
            if data.get("ok") is False:
                raise RuntimeError("Slackがファイル添付を受理しませんでした。")
            return data
    raise RuntimeError("Slackのファイル応答を確認できませんでした。")


def upload_bytes(url, data):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.hostname != "files.slack.com" or parts.username is not None
            or parts.port not in (None, 443) or parts.fragment or not parts.path.startswith("/upload/")):
        raise RuntimeError("Slackのアップロード先を確認できませんでした。")
    connection = http.client.HTTPSConnection(parts.hostname, timeout=30)
    try:
        target = parts.path + ("?" + parts.query if parts.query else "")
        connection.request("POST", target, data, {"Content-Type":"image/jpeg", "Content-Length":str(len(data))})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Slackへの画像転送に失敗しました（HTTP {response.status}）。")
    finally:
        connection.close()


def share_photo(call, message, photo, cancelled, *, channel=None):
    channel = channel or slack_channel_id()
    data = photo.read_bytes()
    if not (data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")):
        raise RuntimeError("投稿する判定写真をJPEGとして確認できませんでした。")
    ticket = call(3, "slack_get_file_upload_url", {
        "filename":photo.name, "content_length":len(data), "alt_txt":"A1 miniの造形写真",
    })
    # Slack's connector also delivers the native ticket as two labelled lines.
    if isinstance(ticket.get("result"), str):
        fields = dict(line.split(": ", 1) for line in ticket["result"].splitlines()
                      if line.startswith(("File ID: ", "Upload URL: ")))
        ticket = {"file_id": fields.get("File ID"), "upload_url": fields.get("Upload URL")}
    file_id = ticket.get("file_id")
    if not isinstance(file_id, str) or not re.fullmatch(r"F[A-Z0-9]+", file_id):
        raise RuntimeError("SlackのファイルIDを確認できませんでした。")
    if cancelled():
        raise RuntimeError("監視停止のためSlack投稿を見送りました。")
    if not isinstance(ticket.get("upload_url"), str):
        raise RuntimeError("SlackのアップロードURLを取得できませんでした。")
    upload_bytes(ticket["upload_url"], data)
    if cancelled():
        raise RuntimeError("監視停止のためSlack投稿を見送りました。")
    result = call(4, "slack_complete_file_upload", {
        "file_id":file_id, "channel_id":channel, "initial_comment":message[:4900], "title":photo.name,
    })
    # Only accept a Slack file link containing the exact ID allocated for this JPEG.
    for field in ("permalink", "file_link", "result"):
        value = result.get(field)
        if not isinstance(value, str):
            continue
        for link in re.findall(r'https://[^\s<>"|)]+', value):
            parts = urlsplit(link)
            if (parts.hostname or "").endswith(".slack.com") and (
                    parts.path.startswith("/files/") and file_id in parts.path.split("/")
                    or parts.hostname == "files.slack.com" and parts.path.startswith("/files-pri/")
                    and any(segment.endswith("-" + file_id) for segment in parts.path.split("/"))):
                return link
    raise RuntimeError("写真付き投稿の受理結果が未確認です。")


def send_photo(message, photo, cancelled=lambda: False):
    return deliver(message, photo, cancelled)


def deliver(message, photo=None, cancelled=lambda: False):
    channel = slack_channel_id()
    with tempfile.TemporaryDirectory(prefix="a1-slack-") as cwd:
        with subprocess.Popen(["codex", "app-server", "--stdio", "--enable", "apps",
                               "-c", 'forced_login_method="chatgpt"'],
                              cwd=cwd, env=codex_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as proc:
            timer = threading.Timer(90, proc.kill)
            timer.start()
            attempted = False
            try:
                request(proc, 1, "initialize", {
                    "clientInfo": {"name": "a1-print-monitor", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                })
                proc.stdin.write('{"method":"initialized"}\n')
                proc.stdin.flush()
                session = request(proc, 2, "thread/start", {"cwd": cwd, "ephemeral": True,
                                  "sandbox": "read-only", "approvalPolicy": "never"})
                if cancelled():
                    raise RuntimeError("監視停止のためSlack投稿を見送りました。")
                attempted = True
                def call(seq, tool, args):
                    result = request(proc, seq, "mcpServer/tool/call", {
                        "threadId":session["thread"]["id"], "server":"codex_apps",
                        "tool":"slack." + tool, "arguments":args,
                    })
                    return tool_payload(result)
                if photo is not None:
                    return share_photo(call, message, photo, cancelled, channel=channel)
                reply = call(3, "slack_send_message", {"channel_id": channel, "message": message})
                if reply.get("message_context", {}).get("channel_id") != channel or not reply.get("message_link"):
                    raise RuntimeError("Slackの投稿結果を確認できませんでした。")
                return reply["message_link"]
            except (OSError, http.client.HTTPException, ValueError, KeyError, RuntimeError) as err:
                detail = str(err) if isinstance(err, RuntimeError) else "Codexとの通信に失敗しました。"
                if attempted:
                    detail += " 同じ判定は再送しません。"
                raise RuntimeError(detail) from None
            finally:
                timer.cancel()
                proc.kill()
