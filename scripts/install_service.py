"""Install or update the signed-in Mac user's A1 monitor LaunchAgent."""
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from .launch_agent import agent_loaded, app_directory, register_agent, runtime_python


def install():
    if sys.platform != "darwin":
        raise SystemExit("この常駐設定はmacOSで実行してください。")
    uv, codex = shutil.which("uv"), shutil.which("codex")
    if not uv:
        raise SystemExit("uvをPATHに追加してください。")
    label = "local.a1-print-monitor"
    loaded = agent_loaded(label)
    if not loaded:
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", 8765))
            except OSError:
                raise SystemExit("ポート8765を使用中のWebサーバーを終了してから再実行してください。") from None
    app = app_directory()
    app.mkdir(mode=0o700, parents=True, exist_ok=True)
    source = Path(__file__).resolve().parents[1]
    subprocess.run(
        [uv, "--cache-dir", str(app / "runtime"), "sync", "--locked", "--no-editable",
         "--reinstall-package", "a1-mini-monitor", "--project", str(source)],
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(app / ".venv")},
        check=True,
    )
    command = [str(runtime_python(app)), "-m", "a1_mini_monitor"]
    subprocess.run(command + ["--help"], cwd=app, stdout=subprocess.DEVNULL, check=True)
    args = command + ["--service"]
    paths = [str(Path(uv).parent), "/usr/local/bin", "/usr/bin", "/bin"]
    if codex:
        paths.insert(0, str(Path(codex).parent))
    env = {"PATH": ":".join(paths)}
    for key in ("A1_SLACK_WORKSPACE", "A1_SLACK_CHANNEL_ID", "BAMBU_CA"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    agent = {"Label": label, "ProgramArguments": args, "RunAtLoad": True, "KeepAlive": True,
             "WorkingDirectory": str(app), "EnvironmentVariables": env,
             "StandardErrorPath": str(app / "service-errors.log"), "ThrottleInterval": 10}
    register_agent(agent, loaded=loaded)


if __name__ == "__main__":
    install()
