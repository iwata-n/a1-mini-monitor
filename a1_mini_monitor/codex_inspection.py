"""Invoke Codex in an ephemeral workspace with explicit image inputs."""
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

from .inspection_policy import PROMPT, validate_verdict
from .resources import verdict_schema
from .slack_connector import codex_env


def verify_login():
    if not shutil.which("codex"):
        raise RuntimeError("Codex CLI が PATH にありません")
    proc = subprocess.run(["codex", "login", "status"], env=codex_env(),
                          capture_output=True, text=True, timeout=20)
    if proc.returncode or "logged in using chatgpt" not in (proc.stdout+proc.stderr).lower():
        raise RuntimeError("codex login で ChatGPT アカウントにログインしてください")


def inspect_photo(photo, model="", prompt=PROMPT, *, first_layer=False, reference=None, android_jpeg=None,
                  cancelled=lambda: False):
    with tempfile.TemporaryDirectory(prefix="a1-inspect-") as workspace:
        answer = Path(workspace) / "result.json"
        command = ["codex", "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                   "-c", 'forced_login_method="chatgpt"', "--sandbox", "read-only",
                   "--disable", "apps", "--disable", "shell_tool", "--output-schema",
                   str(verdict_schema(first_layer)), "-o", str(answer),
                   "--image", str(photo.resolve())]
        if android_jpeg is not None:
            external = Path(workspace) / "android.jpg"
            external.write_bytes(android_jpeg)
            command.extend(["--image", str(external)])
        if reference:
            diagram = Path(workspace) / "planned-layer.png"
            diagram.write_bytes(reference)
            command.extend(["--image", str(diagram)])
        command.extend(["--", prompt])
        if model:
            command[2:2] = ["--model", model]
        env = codex_env()
        if cancelled():
            raise RuntimeError("AI判定を中止しました。")
        deadline = time.monotonic() + 120
        with subprocess.Popen(command, cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as proc:
            try:
                while True:
                    if cancelled():
                        raise RuntimeError("AI判定を中止しました。")
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise RuntimeError("Codex の画像判定が時間切れになりました。")
                    try:
                        _, stderr = proc.communicate(timeout=min(left, 0.25))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                # The CLI launcher can spawn the native Codex process as a child.
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
        if proc.returncode:
            # CLI diagnostics may contain account metadata. Report just the failure category.
            err = stderr.lower()
            reason = "利用上限" if any(word in err for word in ("usage limit", "quota", "rate limit")) else "接続・認証・CLI設定を確認"
            raise RuntimeError(f"Codex 判定失敗 ({proc.returncode}, {reason})")
        try:
            with answer.open("rb") as stream:
                raw = stream.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                raise ValueError
            result = json.loads(raw)
        except (OSError, ValueError, RecursionError):
            raise ValueError("Codex の判定結果を読み取れませんでした。") from None
    return validate_verdict(result, first_layer=first_layer)
