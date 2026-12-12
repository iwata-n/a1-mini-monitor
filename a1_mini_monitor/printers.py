"""Known Bambu Lab LAN models. Never use a broadcast device name as a trusted label."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Printer:
    name: str
    ssdp: str
    prefix: str
    camera: str
    bed_mm: int = 256

    @property
    def feeder_label(self):
        if self.name == "P3C":
            return "AMS 3P"
        return "AMS Lite" if self.name in ("A1 mini", "A1") else "AMS"

    @property
    def monitor_only(self):
        # Only the original A1 mini flow has been validated for automatic print controls.
        return self.name != "A1 mini"


MODELS = (
    Printer("A1 mini", "N1", "030", "jpeg", 180),
    Printer("A1", "N2S", "039", "jpeg"),
    Printer("P1P", "C11", "01S", "jpeg"),
    Printer("P1S", "C12", "01P", "jpeg"),
    Printer("P2S", "N7", "22E", "rtsps"),
    Printer("P3C", "N11", "331", "rtsps"),
    Printer("X1C", "BL-P001", "00M", "rtsps"),
    Printer("X1", "BL-P002", "00M", "rtsps"),
    Printer("X1E", "C13", "03W", "rtsps"),
)
UNKNOWN = Printer("Bambu Lab", "", "", "jpeg", 180)
BY_NAME = {item.name: item for item in MODELS}


def detect(serial, advertised=""):
    for item in MODELS:
        if advertised.strip().upper() in (item.ssdp, item.name.upper()):
            return item
    return next((item for item in MODELS if serial.upper().startswith(item.prefix)), UNKNOWN)


def select(serial, selected=""):
    inferred = detect(serial)
    if selected == "":
        return inferred
    if not isinstance(selected, str) or selected not in BY_NAME:
        raise ValueError("プリンターの機種を選択してください。")
    model = BY_NAME[selected]
    if inferred != UNKNOWN and inferred.prefix != model.prefix:
        raise ValueError("シリアル番号と機種が一致しません。機種の自動判別をお試しください。")
    return model
