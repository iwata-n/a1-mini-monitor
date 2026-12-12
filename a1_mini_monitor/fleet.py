"""Run isolated printer sessions. Slot 1 retains the original files and URLs."""
from copy import copy
import threading

from .session import MonitorSession

# Bounded number of concurrent camera decoders and MQTT workers.
SLOTS = range(1, 9)


class Fleet:
    def __init__(self, args, *services, factory=MonitorSession):
        self.args = args
        self.services, self.factory = services, factory
        self.lock = threading.Lock()
        self.shutdown = threading.Event()
        self.sessions = {1: self.make_session(1)}
        self.failures = set()
        for slot in SLOTS[1:]:
            try:
                if (self.directory(slot) / "printer.json").is_file():
                    session = self.make_session(slot)
                    self.check_serial(slot, session.serial)
                    self.sessions[slot] = session
            except (OSError, KeyError, TypeError, ValueError, RuntimeError):
                # A damaged secondary configuration must neither block startup nor be overwritten.
                self.failures.add(slot)

    def directory(self, slot):
        root = self.args.output / "printers"
        target = root / str(slot)
        if root.is_symlink() or target.is_symlink() or (target / "printer.json").is_symlink():
            raise ValueError("プリンターの保存先を確認してください。")
        return target

    def make_session(self, slot):
        args = copy(self.args)
        if slot != 1:
            args.output = self.directory(slot)
            args.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            args.output.mkdir(mode=0o700, exist_ok=True)
        return self.factory(args, *self.services, additional=slot != 1)

    def launch(self, session):
        threading.Thread(target=session.android_camera.run, daemon=True).start()
        if self.args.service:
            threading.Thread(target=session.maintain, args=(self.shutdown,), daemon=True).start()

    def start_services(self):
        for session in self.sessions.values():
            self.launch(session)

    def summary(self):
        with self.lock:
            sessions = tuple(self.sessions.items())
        return [s.summary(slot) for slot, s in sessions]

    def check_serial(self, slot, serial):
        if not isinstance(serial, str) or not serial.strip():
            raise ValueError("シリアル番号を入力してください。")
        for index, other in self.sessions.items():
            if index != slot and serial.strip().upper() == other.serial.upper():
                raise RuntimeError(f"このプリンターは既に {index} 台目に登録されています。")

    def start(self, slot, data):
        # Only this operation assigns serials. Automatic restarts reuse the saved binding.
        with self.lock:
            if self.shutdown.is_set():
                raise RuntimeError("監視サービスを終了しています。")
            creating = slot is None
            if creating:
                slot = next((n for n in SLOTS if n not in self.sessions and n not in self.failures), None)
                if slot is None:
                    raise RuntimeError("追加できるプリンターは合計8台までです。")
                if data.keys() - {"host", "serial", "code", "printer_model"}:
                    raise ValueError("新しいプリンターの接続情報だけを入力してください。")
            self.check_serial(slot, data.get("serial"))
            session = self.make_session(slot) if creating else self.sessions[slot]
            if not creating and session.serial and session.settings_path.exists() and (
                    data["serial"].strip().upper() != session.serial.upper()):
                raise ValueError("別の機体は「プリンターを追加」から登録してください。")
            session.start(data)
            if creating:
                self.sessions[slot] = session
                self.launch(session)
            return slot

    def close(self):
        with self.lock:
            self.shutdown.set()
            for session in self.sessions.values():
                session.android_camera.close()
                session.stop(remember=False)
