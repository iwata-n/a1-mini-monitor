"""Install or update the signed-in Mac user's A1 monitor LaunchAgent."""
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path


def install():
    if sys.platform != "darwin":
        raise SystemExit("この常駐設定はmacOSで実行してください。")
    uv, codex = shutil.which("uv"), shutil.which("codex")
    if not uv:
        raise SystemExit("uvをPATHに追加してください。")
    label = "local.a1-print-monitor"
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{label}"
    loaded = subprocess.run(["launchctl", "print", target], capture_output=True).returncode == 0
    if not loaded:
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", 8765))
            except OSError:
                raise SystemExit("ポート8765を使用中のWebサーバーを終了してから再実行してください。") from None
    app = Path.home() / "Library/Application Support/A1 Print Monitor"
    app.mkdir(mode=0o700, parents=True, exist_ok=True)
    source = Path(__file__).resolve().parent
    for name in ("monitor.py", "webui.py", "model_reference.py", "print_geometry.py", "printer_reference.py", "live_camera.py", "preferences.py", "lan_codes.py", "discovery.py", "anomalies.py",
                 "openai_inspection.py", "print_events.py", "printer_telemetry.py", "telemetry_history.py", "printer_link.py", "slack_connector.py", "slack_bot.py",
                 "shell.html", "settings.html", "monitor.html", "print-preview.html", "print-preview.js", "telemetry.html",
                 "verdict.schema.json", "first-layer.schema.json"):
        tmp = app / (name + ".new")
        shutil.copyfile(source / name, tmp)
        tmp.replace(app / name)
    runtime = [uv, "--cache-dir", str(app / "runtime")]
    script = ["run", "--script", str(app / "monitor.py")]
    subprocess.run(runtime + script + ["--help"], stdout=subprocess.DEVNULL, check=True)
    # All dependencies are present before registering a service that can start offline.
    args = runtime + ["--offline"] + script + ["--service"]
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
    plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    plist.parent.mkdir(parents=True, exist_ok=True)
    if loaded:
        subprocess.run(["launchctl", "bootout", target], check=True)
    tmp = plist.with_suffix(".new")
    tmp.write_bytes(plistlib.dumps(agent))
    tmp.replace(plist)
    # bootout returns while the previous job can still be unregistering.
    for attempt in range(10):
        result = subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True, text=True)
        if result.returncode == 0:
            return
        if not loaded or result.returncode != 5 or attempt == 9:
            raise SystemExit(result.stderr.strip())
        time.sleep(1)


if __name__ == "__main__":
    install()
