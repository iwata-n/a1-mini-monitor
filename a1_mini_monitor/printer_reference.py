"""Fetch and index a matching print from the printer's LAN cache."""
from contextlib import closing
from dataclasses import dataclass
import ftplib
from pathlib import Path
import re
import socket
import sqlite3
import tempfile
import threading
import time
from zipfile import BadZipFile, ZipFile

from . import model_reference
from .printer_telemetry import integer


ACTIVE = ("PREPARE", "RUNNING", "PAUSE")
PLATE_MEMBER = re.compile(r"Metadata/plate_(\d{1,3})\.gcode")
MAX_FILES = 8192
MAX_PLATES = 32
MAX_TRANSFER = model_reference.MAX_UPLOAD


def run_id(thread):
    name = Path(thread).stem if thread else ""
    return name if re.fullmatch(r"[0-9a-f]{32}", name) else None


@dataclass(frozen=True)
class Target:
    run: str
    job: str
    filename: str
    total: int

    @classmethod
    def from_progress(cls, progress):
        run = progress.get("_reference_run")
        filename = progress.get("gcode_file")
        job = progress.get("subtask_name") or filename
        total = integer(progress.get("total"))
        if progress.get("state") in ACTIVE and run and filename and job and total in range(1, 4001):
            return cls(run, job, filename, total)
        return None

    @property
    def plate(self):
        return model_reference.explicit_plate(self.filename)


class PrinterFiles(ftplib.FTP_TLS):
    def connect(self, address, serial):
        self.host, self.port = serial, 990
        raw = socket.create_connection((address, self.port), self.timeout)
        try:
            self.sock = self.context.wrap_socket(raw, server_hostname=serial)
        except OSError:
            raw.close()
            raise
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding)
        return self.getresp()

    def ntransfercmd(self, cmd, rest=None):
        raw, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        try:
            return self.context.wrap_socket(raw, server_hostname=self.host, session=self.sock.session), size
        except OSError:
            raw.close()
            raise

    def names(self, cancelled):
        items = []

        def append(name):
            if cancelled():
                raise InterruptedError
            if len(items) >= MAX_FILES:
                raise ValueError("プリンターの印刷キャッシュにファイルが多すぎます。")
            name = name.removeprefix("/cache/")
            if name and not any(c in name for c in "\r\n\x00/\\"):
                items.append(name)

        def mlsd(line):
            facts, _, name = line.partition(" ")
            if "type=file;" in facts.lower():
                append(name)

        try:
            self.retrlines("MLSD", mlsd)
        except ftplib.error_perm:
            items.clear()
            self.retrlines("NLST", append)
        return items

    def read_file(self, name, file, budget, cancelled):
        if cancelled():
            raise InterruptedError
        self.voidcmd("TYPE I")
        size = self.size(name)
        if not size or size > budget:
            raise ValueError("自動取得できるG-codeは合計96 MiBまでです。")
        with self.transfercmd("RETR " + name) as reader:
            left = size
            while left:
                if cancelled():
                    raise InterruptedError
                chunk = reader.recv(min(left, 65536))
                if not chunk:
                    raise EOFError("プリンターからの転送が途中で終了しました。")
                file.write(chunk)
                left -= len(chunk)
        self.voidresp()
        file.seek(0)
        return size


def candidates(target, names):
    key = model_reference.key
    filename = target.filename.replace("\\", "/").rsplit("/", 1)[-1]
    base = key(filename)
    if target.plate is not None:
        base = re.sub(r"(?:^|_)plate_\d{1,3}$", "", base) or key(target.job)
    archives = [name for name in names if name.lower().endswith(".3mf") and key(name) == base]
    exact = [name for name in archives if name == filename]
    archives = exact or archives
    files = []
    for name in names:
        if not name.lower().endswith(".gcode"):
            continue
        plate = model_reference.explicit_plate(name)
        if key(name) == base or re.fullmatch(re.escape(base) + r"_plate_\d{1,3}", key(name)):
            if target.plate is None or plate == target.plate:
                files.append((name, plate))
    direct = [(name, plate) for name, plate in files if name == filename]
    if direct:
        return [], direct
    return archives, files


def layer_count(stream, cancelled):
    count = 0
    while raw := stream.readline(65537):
        if cancelled():
            raise InterruptedError
        if len(raw) > 65536:
            raise ValueError("G-codeの行が長すぎます。")
        line = raw.strip()
        if line.startswith(b"; total layer number:"):
            count = int(line.split(b":", 1)[1])
            break
        if line in (b"; CHANGE_LAYER", b";LAYER_CHANGE"):
            count += 1
    if count <= 0:
        raise ValueError("G-codeの全層数を読み取れないプレートがあります。")
    return count


def from_archive(file, target, cancelled):
    """Inspect each eligible plate's layer count before choosing an archive member."""
    with ZipFile(file) as archive:
        names = archive.namelist()
        if len(names) > 4096 or len(names) != len(set(names)):
            raise ValueError("プリンターの3MFに重複または多数のファイルがあります。")
        plates = [(name, int(match[1])) for name in names if (match := PLATE_MEMBER.fullmatch(name))]
        if target.plate is not None:
            plates = [(name, plate) for name, plate in plates if plate == target.plate]
        if len(plates) > MAX_PLATES:
            raise ValueError("G-codeの候補プレートが多すぎます。")
        matches = []
        for name, plate in plates:
            if archive.getinfo(name).file_size > model_reference.MAX_GCODE:
                raise ValueError("3MF内のG-codeが大きすぎます。")
            with archive.open(name) as gcode:
                if layer_count(gcode, cancelled) == target.total:
                    matches.append((name, plate))
        if len(matches) > 1:
            raise ValueError("全層数が同じプレートが複数あり、特定できません。")
        if matches:
            name, plate = matches[0]
            with archive.open(name) as stream:
                yield stream, plate


def download_reference(ftp, directory, target, cancelled):
    ftp.cwd("/cache")
    archives, files = candidates(target, ftp.names(cancelled))
    if len(archives) > 1:
        raise ValueError("同じ名前の3MFが複数あり、特定できません。")
    budget = MAX_TRANSFER
    if archives:
        with tempfile.TemporaryFile(dir=directory) as file:
            budget -= ftp.read_file(archives[0], file, budget, cancelled)
            try:
                choices = from_archive(file, target, cancelled)
                with closing(choices):
                    choice = next(choices, None)
                    if choice:
                        yield choice
                        return
            except BadZipFile:
                pass
    if len(files) > MAX_PLATES:
        raise ValueError("G-codeの候補プレートが多すぎます。")
    with tempfile.TemporaryFile(dir=directory) as selected:
        plate, matched = None, False
        for name, number in files:
            with tempfile.TemporaryFile(dir=directory) as file:
                budget -= ftp.read_file(name, file, budget, cancelled)
                if layer_count(file, cancelled) != target.total:
                    continue
                if matched:
                    raise ValueError("全層数が同じプレートが複数あり、特定できません。")
                file.seek(0)
                while chunk := file.read(65536):
                    if cancelled():
                        raise InterruptedError
                    selected.write(chunk)
                matched, plate = True, number
        if matched:
            selected.seek(0)
            yield selected, plate
            return
    raise FileNotFoundError("印刷中のジョブと全層数が一致するG-codeが見つかりません。")


class AutomaticReference:
    def __init__(self, output, host, serial, code, tls, stop, *, bed_mm=180):
        self.bed_mm = bed_mm
        self.output, self.host, self.serial, self.code, self.tls = output, host, serial, code, tls
        self.stop = stop
        self.condition = threading.Condition()
        self.target = None
        self.state = None
        self.generation = 0

    def observe(self, progress):
        target = Target.from_progress(progress or {})
        with self.condition:
            if target != self.target:
                self.target = target
                self.generation += 1
                self.state = {"state": "fetching"} if target else None
                self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return self.state

    def run(self):
        processed = None
        retry_at = 0
        while not self.stop.is_set():
            with self.condition:
                target = self.target
                generation = self.generation
                if target is None or (generation == processed and time.monotonic() < retry_at):
                    self.condition.wait(0.5)
                    continue
                processed = generation
                self.state = {"state": "fetching"}
            retry_at = float("inf")
            try:
                self.prepare(target, generation)
                state = {"state": "ready"}
            except InterruptedError:
                processed = None
                continue
            except (FileNotFoundError, ValueError) as exc:
                state = {"state": "unavailable", "reason": str(exc)[:200]}
                if isinstance(exc, FileNotFoundError):
                    retry_at = time.monotonic() + 120
            except (ftplib.Error, OSError, EOFError, sqlite3.Error, RuntimeError, BadZipFile, NotImplementedError):
                state = {"state": "unavailable", "reason": "プリンターからG-codeを取得できませんでした。"}
                retry_at = time.monotonic() + 120
            with self.condition:
                if self.generation == generation:
                    self.state = state

    def prepare(self, target, generation=None):
        generation = self.generation if generation is None else generation
        try:
            if model_reference.cached_automatic(self.output, {"_reference_run": target.run,
                    "gcode_file": target.filename, "total_layer_num": target.total}):
                return
        except (sqlite3.Error, ValueError, TypeError):
            pass
        deadline = time.monotonic() + 180

        def cancelled():
            if self.stop.is_set() or self.generation != generation:
                return True
            if time.monotonic() > deadline:
                raise TimeoutError("G-code取得の時間切れ")
            return False

        self.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.output) as tmp:
            path = Path(tmp) / model_reference.AUTO_DB
            with closing(PrinterFiles(timeout=7, context=self.tls)) as ftp:
                ftp.connect(self.host, self.serial)
                ftp.login("bblp", self.code)
                ftp.prot_p()
                with closing(download_reference(ftp, tmp, target, cancelled)) as result:
                    stream, plate = next(result)
                    model_reference.build_automatic(path, stream, run=target.run, job=target.job,
                                                    filename=target.filename, total=target.total, plate=plate,
                                                    cancelled=cancelled, bed_mm=self.bed_mm)
            if not cancelled():
                path.replace(self.output / model_reference.AUTO_DB)
