"""Settings for a Web monitoring session and Slack incoming-webhook delivery."""
import http.client
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .printers import BY_NAME
from .credentials import Keyring, KeyringError


NOTIFICATION_EVENTS = {
    "ok": "AI判定：異常の兆候なし",
    "suspect": "AI判定：異常の疑い",
    "unclear": "AI判定：判定困難",
    "slot_first": "フィラメントの使用開始（最初に確認したスロット）",
    "slot_change": "使用スロットの切り替え",
    "finish": "印刷完了（Botでは写真付き）",
    "cool": "ベッド冷却完了",
}


@dataclass(frozen=True)
class Preferences:
    minutes: int = 10
    model: str = ""
    blurry: str = "wait"
    anomaly: str = "continue"
    slack_transport: str = "bot"
    notifications: tuple[str, ...] = ()
    cool_bed_c: int = 35
    ai_provider: str = "codex"
    api_model: str = "gpt-4.1-mini"
    ai_enabled: bool = True
    builtin_camera_enabled: bool | None = None
    printer_model: str = ""

    @classmethod
    def parse(cls, values):
        if not isinstance(values, dict):
            raise ValueError("監視設定を確認してください。")
        values = dict(values)
        legacy = {"slack_normal": ("ok", "unclear"), "slack_anomaly": ("suspect",),
                  "slack_events": ("slot_first", "slot_change", "finish", "cool")}
        inherited = []
        for key, names in legacy.items():
            enabled = values.pop(key, False)
            if type(enabled) is not bool:
                raise ValueError("Slack通知の設定を確認してください。")
            if enabled:
                inherited.extend(names)
        selected = values.get("notifications", inherited)
        if not isinstance(selected, (list, tuple)) or any(
                not isinstance(name, str) or name not in NOTIFICATION_EVENTS for name in selected):
            raise ValueError("Slack通知イベントを確認してください。")
        values["notifications"] = tuple(name for name in NOTIFICATION_EVENTS if name in selected)
        try:
            if values.get("slack_transport") == "connector":
                values = {**values, "slack_transport": "bot"}
            p = cls(**values)
        except TypeError:
            raise ValueError("監視設定を確認してください。") from None
        if not isinstance(p.printer_model, str) or (p.printer_model and p.printer_model not in BY_NAME):
            raise ValueError("プリンターの機種を確認してください。")
        if type(p.minutes) is not int or not 1 <= p.minutes <= 1440:
            raise ValueError("監視間隔を1〜1440分で入力してください。")
        if not isinstance(p.model, str) or (p.model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", p.model)):
            raise ValueError("Codexのモデル名を確認してください。")
        if p.ai_provider not in ("codex", "openai"):
            raise ValueError("画像判定の方式を選んでください。")
        if type(p.ai_enabled) is not bool:
            raise ValueError("AI異常検知の設定を確認してください。")
        if p.builtin_camera_enabled is not None and type(p.builtin_camera_enabled) is not bool:
            raise ValueError("内蔵カメラの設定を確認してください。")
        if not isinstance(p.api_model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", p.api_model):
            raise ValueError("OpenAI APIのモデル名を確認してください。")
        if p.blurry not in ("retry", "wait") or p.anomaly not in ("stop", "pause", "continue"):
            raise ValueError("再撮影または異常時の動作を選んでください。")
        if p.slack_transport not in ("bot", "webhook"):
            raise ValueError("Slackの投稿方法を選んでください。")
        if type(p.cool_bed_c) is not int or not 20 <= p.cool_bed_c <= 50:
            raise ValueError("冷却通知温度を20〜50°Cで入力してください。")
        return p


def model_names():
    cache = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"
    try:
        return [m["slug"] for m in json.loads(cache.read_text())["models"]
                if m.get("visibility") == "list" and "image" in m.get("input_modalities", [])]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def slack_url(serial, entered):
    service = "A1 mini 造形監視 Slack"
    try:
        store = Keyring()
        url = entered or store.get_password(service, serial.upper())
        if not isinstance(url, str) or not re.fullmatch(
            r"https://hooks\.slack\.com/services/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", url
        ):
            raise ValueError("SlackのIncoming Webhook URLを入力してください。")
        if entered:
            store.set_password(service, serial.upper(), url)
        return url
    except KeyringError:
        raise RuntimeError("SlackのWebhookをキーチェーンで読み書きできません。") from None


def result_text(result):
    labels = {"ok": "異常の兆候なし", "suspect": "異常の疑い", "unclear": "判定困難"}
    heading = result.get("printer_model", "Bambu Lab") + " · " + ("再確認 · " if result.get("recheck") else "") + labels[result["verdict"]]
    return "\n".join(filter(None, [heading, result["time"],
                                   result.get("progress"), result.get("model_reference"), result["reason"], result.get("action_status")]))


def post_result(url, result, *, cancelled=lambda: False):
    post_text(url, result_text(result), cancelled=cancelled)


def post_text(url, text, *, cancelled=lambda: False):
    parts = urlsplit(url)
    conn = http.client.HTTPSConnection(parts.hostname, timeout=10)
    try:
        body = json.dumps({"text": text, "mrkdwn": False, "unfurl_links": False, "unfurl_media": False}).encode()
        if cancelled():
            raise RuntimeError("監視停止のためSlack投稿を見送りました。")
        conn.request("POST", parts.path, body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200 or response.read(64).strip() != b"ok":
            raise RuntimeError(f"投稿失敗（HTTP {response.status}）")
    finally:
        conn.close()
