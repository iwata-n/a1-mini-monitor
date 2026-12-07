"""Publish the A1 viewer and owner settings using a per-user LaunchAgent and Tailscale Serve."""
import json
import subprocess
import sys
import time
from urllib.request import urlopen

from a1_mini_monitor.tailnet_viewer import VIEWER_PORT

from .launch_agent import agent_loaded, app_directory, register_agent, runtime_python


def install():
    if sys.platform != "darwin":
        raise SystemExit("この常駐設定はmacOSで実行してください。")
    app = app_directory()
    python = runtime_python(app)
    if not python.is_file():
        raise SystemExit("先に python3 -m scripts.install_service を実行してください。")
    node = json.loads(subprocess.check_output(["tailscale", "status", "--json"]))
    if node["BackendState"] != "Running":
        raise SystemExit("Tailscaleに接続してから実行してください。")
    owner = (node.get("User") or {}).get(str(node["Self"].get("UserID")), {}).get("LoginName")
    if not owner:
        raise SystemExit("このMacが所属するTailscaleユーザーを確認できませんでした。")
    name = node["Self"]["DNSName"].rstrip(".")
    authority = f"{name}:8443"
    target = f"http://127.0.0.1:{VIEWER_PORT}"
    config = json.loads(subprocess.check_output(["tailscale", "serve", "status", "--json"])) or {}
    if (config.get("AllowFunnel") or {}).get(authority):
        raise SystemExit("8443はFunnelで使用中です。")
    if "8443" in (config.get("TCP") or {}):
        handlers = (config.get("Web") or {}).get(authority, {}).get("Handlers")
        if handlers != {"/": {"Proxy": target}}:
            raise SystemExit("8443は別のサービスが使用しています。")
    owner_file = app / "tailnet-owner.txt"
    tmp = owner_file.with_suffix(".new")
    tmp.write_text(owner, encoding="utf-8")
    tmp.replace(owner_file)
    label = "local.a1-print-monitor.viewer"
    agent = {"Label": label, "ProgramArguments": [str(python), "-m", "a1_mini_monitor.tailnet_viewer",
             "--authority", authority, "--owner-file", str(owner_file)],
             "WorkingDirectory": str(app), "KeepAlive": True, "RunAtLoad": True,
             "StandardErrorPath": str(app / "viewer-errors.log")}
    register_agent(agent, loaded=agent_loaded(label))
    for attempt in range(30):
        try:
            with urlopen(target + "/status", timeout=2) as response:
                view = json.load(response)
                if "phase" not in view or "preferences" in view:
                    raise SystemExit("閲覧用サービスを確認できませんでした。")
            break
        except OSError:
            if attempt == 29:
                raise
            time.sleep(0.3)
    subprocess.run(["tailscale", "serve", "--bg", "--https=8443", target], check=True)
    print(f"https://{authority}/")


if __name__ == "__main__":
    install()
