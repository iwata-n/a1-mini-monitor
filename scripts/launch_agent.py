"""Paths and registration shared by the macOS installers."""
import os
import plistlib
import subprocess
import time
from pathlib import Path


def app_directory():
    return Path.home() / "Library/Application Support/A1 Print Monitor"


def runtime_python(app):
    return app / ".venv/bin/python"


def agent_loaded(label):
    target = f"gui/{os.getuid()}/{label}"
    return subprocess.run(["launchctl", "print", target], capture_output=True).returncode == 0


def register_agent(agent, *, loaded):
    domain = f"gui/{os.getuid()}"
    label = agent["Label"]
    plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    plist.parent.mkdir(parents=True, exist_ok=True)
    tmp = plist.with_suffix(".new")
    tmp.write_bytes(plistlib.dumps(agent))
    if loaded:
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=True)
    tmp.replace(plist)
    # bootout returns while the previous job can still be unregistering.
    for attempt in range(10):
        result = subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True, text=True)
        if result.returncode == 0:
            return
        if not loaded or result.returncode != 5 or attempt == 9:
            raise SystemExit(result.stderr.strip())
        time.sleep(1)
