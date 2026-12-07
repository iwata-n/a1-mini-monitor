"""Publish the A1 viewer and owner settings using a per-user LaunchAgent and Tailscale Serve."""
import json
import os
import plistlib
import shutil
import subprocess
from pathlib import Path
from urllib.request import urlopen

from tailnet_viewer import VIEWER_PORT


def install():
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
    app = Path.home() / "Library/Application Support/A1 Print Monitor"
    app.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner_file = app / "tailnet-owner.txt"
    tmp = owner_file.with_suffix(".new")
    tmp.write_text(owner)
    tmp.replace(owner_file)
    for filename in ("tailnet_viewer.py", "tailnet-viewer.html", "telemetry.html"):
        tmp = app / (filename + ".new")
        shutil.copyfile(Path(__file__).with_name(filename), tmp)
        tmp.replace(app / filename)
    label = "local.a1-print-monitor.viewer"
    domain = f"gui/{os.getuid()}"
    agent = {"Label": label, "ProgramArguments": [shutil.which("python3"), str(app / "tailnet_viewer.py"),
             "--authority", authority], "KeepAlive": True, "RunAtLoad": True,
             "StandardErrorPath": str(app / "viewer-errors.log")}
    path = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(agent))
    if subprocess.run(["launchctl", "print", domain + "/" + label], capture_output=True).returncode:
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
    subprocess.run(["launchctl", "kickstart", "-k", domain + "/" + label], check=True)
    import time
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
