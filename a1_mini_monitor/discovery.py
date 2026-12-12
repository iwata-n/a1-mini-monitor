"""Find Bambu printers from their SSDP replies and LAN announcements."""
import ipaddress
import re
import selectors
import socket
import time
from contextlib import ExitStack

from .printers import UNKNOWN, detect

GROUP = "239.255.255.250"
SERVICE = "urn:bambulab-com:device:3dprinter:1"
PORTS = (1990, 2021)


def candidate(packet, sender):
    lines = packet.decode("utf-8", errors="replace").splitlines()
    if not lines or lines[0].strip().upper() not in ("NOTIFY * HTTP/1.1", "HTTP/1.1 200 OK"):
        return None
    headers = {}
    for line in lines[1:]:
        if not line.strip():
            break
        key, sep, val = line.partition(":")
        if sep:
            headers[key.strip().lower()] = val.strip()
    service = headers.get("nt", headers.get("st", "")).lower()
    if not service.startswith("urn:bambulab-com:device:") or headers.get("nts", "").lower() == "ssdp:byebye":
        return None
    serial = headers.get("usn", "")
    if not re.fullmatch(r"[A-Za-z0-9]{1,64}", serial):
        return None
    ip = ipaddress.IPv4Address(sender)
    if ip.is_multicast or ip.is_unspecified or ip.is_loopback:
        return None
    model = headers.get("devmodel.bambu.com", "")
    printer = detect(serial, model)
    if printer != UNKNOWN:
        model = printer.name
    return {"host": str(ip), "serial": serial, "model": model[:80],
            "name": headers.get("devname.bambu.com", "")[:80]}


def discover(duration=8):
    found = {}
    with ExitStack() as stack:
        selector = stack.enter_context(selectors.DefaultSelector())
        probe = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        probe.bind(("", 0))
        probe.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        selector.register(probe, selectors.EVENT_READ)
        listening = False
        for port in PORTS:
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(("", port))
            except OSError:
                continue  # The sender can still receive unicast replies on its own port.
            try:
                membership = socket.inet_aton(GROUP) + socket.inet_aton("0.0.0.0")
                listener.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            except OSError:
                pass  # Bound sockets can also receive broadcast announcements.
            selector.register(listener, selectors.EVENT_READ)
            listening = True
        sent = False
        for port in PORTS:
            request = (f"M-SEARCH * HTTP/1.1\r\nHOST: {GROUP}:{port}\r\n"
                       f'MAN: "ssdp:discover"\r\nMX: 2\r\nST: {SERVICE}\r\n\r\n')
            try:
                probe.sendto(request.encode("ascii"), (GROUP, port))
                sent = True
            except OSError:
                if port == PORTS[-1] and not (sent or listening):
                    raise
        deadline = time.monotonic() + duration
        while (remaining := deadline - time.monotonic()) > 0:
            for key, _ in selector.select(remaining):
                data, (ip, _) = key.fileobj.recvfrom(8192)
                printer = candidate(data, ip)
                if printer:
                    found[printer["serial"]] = printer
    return sorted(found.values(), key=lambda p: (p["model"], p["name"], p["serial"]))
