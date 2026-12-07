"""Print a systemd user unit for the installed package in this checkout."""
import argparse
import json
from pathlib import Path


def render(args):
    python = Path(__file__).resolve().parents[1] / ".venv/bin/python"
    monitor = args.service == "monitor"
    if monitor:
        description = "A1 mini print monitor"
        after = "network-online.target"
        command = [str(python), "-m", "a1_mini_monitor", "--service", "--no-browser",
                   "--port", str(args.monitor_port)]
        if args.output:
            command += ["--output", str(args.output.expanduser().resolve())]
        environment = "EnvironmentFile=-%h/.config/a1-mini-monitor/service.env"
    else:
        description = "A1 mini Tailnet viewer"
        after = "network-online.target a1-monitor.service"
        command = [str(python), "-m", "a1_mini_monitor.tailnet_viewer", "--authority", args.authority,
                   "--owner-file", str(args.owner_file.expanduser().resolve())]
        environment = f"Environment=A1_MONITOR_PORT={args.monitor_port}"
    # Escape systemd's specifiers and disable environment substitution in ExecStart.
    exec_start = " ".join(json.dumps(arg.replace("%", "%%"), ensure_ascii=False) for arg in command)
    return f"""[Unit]
Description={description}
After={after}

[Service]
WorkingDirectory=%h
{environment}
ExecStart=:{exec_start}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitor-port", type=int, default=8765)
    services = parser.add_subparsers(dest="service", required=True)
    services.add_parser("monitor").add_argument("--output", type=Path)
    viewer = services.add_parser("viewer")
    viewer.add_argument("--authority", required=True)
    viewer.add_argument("--owner-file", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.monitor_port <= 65535:
        parser.error("--monitor-port must be between 1 and 65535")
    print(render(args), end="")


if __name__ == "__main__":
    main()
