"""Build a local, read-only visual reference for a Bambu print from its 3MF."""
from contextlib import closing
import base64
import hashlib
import io
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from PIL import Image, ImageDraw, ImageChops
from .print_geometry import FEATURES, MAX_GCODE, MAX_PAYLOAD, preview_payload, root_path

MAX_UPLOAD = 96 * 1024 * 1024
SIZE = 360  # square layer preview, scaled to the configured bed
DB = "model-reference.sqlite"
AUTO_DB = "printer-model-reference.sqlite"
ARGS = re.compile(rb"([XYEIJR])\s*(-?(?:\d+(?:\.\d*)?|\.\d+))")
PREVIEW_URL = "/reference/preview"
PREVIEW_SCRIPT = "/print-preview.js"


def key(name):
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].casefold().strip()
    return unicodedata.normalize("NFC", re.sub(r"(?:\.gcode\.3mf|\.3mf|\.gcode)$", "", base))


def explicit_plate(name):
    match = re.search(r"(?:^|[/_])plate_(\d{1,3})\.gcode$", str(name or ""), re.I)
    return int(match[1]) if match else None


def png(im):
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def member(z, name, limit):
    info = z.getinfo(name)
    if info.file_size > limit:
        raise ValueError("3MF内のデータが大きすぎます。対象プレートのみを書き出してください。")
    return z.read(info)


def markup(z, name):
    data = member(z, name, 48 << 20)
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper() or b"\x00" in data:
        raise ValueError("3MFのXML形式に対応していません。")
    return ET.fromstring(data)


def meta(node):
    return {m.get("key"): m.get("value") for m in node.findall("metadata")}


def project_view(z, plate, instances, root=None):
    thumb = f"Metadata/plate_{plate}.png"
    if thumb in z.namelist():
        with Image.open(io.BytesIO(member(z, thumb, 8 << 20)), formats=["PNG"]) as im:
            if max(im.size) > 4096:
                raise ValueError("プレート画像が大きすぎます。")
            im.thumbnail((512, 512))
            return png(im.convert("RGB")), "完成予定のプレート画像"
    # Some project exports contain only build transforms, with no embedded thumbnail.
    if root is None:
        name = root_path(z)
        if not name:
            return None, ""
        root = markup(z, name)
    items = {}
    for item in root.findall("{*}build/{*}item"):
        items.setdefault(item.get("objectid"), []).append(item)
    points = []
    for inst in instances:
        matches = items.get(inst.get("object_id"), [])
        idx = int(inst.get("instance_id") or 0)
        if not 0 <= idx < len(matches):
            continue
        matrix = matches[idx].get("transform", "1 0 0 0 1 0 0 0 1 0 0 0").split()
        if len(matrix) == 12:
            x, y = map(float, matrix[9:11])
            if math.isfinite(x) and math.isfinite(y) and max(abs(x), abs(y)) < 1e6:
                points.append((x, y))
    if not points:
        return None, ""
    xs, ys = zip(*points)
    span = max(max(xs)-min(xs), max(ys)-min(ys), 20)
    im = Image.new("RGB", (SIZE, SIZE), "white")
    pen = ImageDraw.Draw(im)
    for x,y in points:
        px = SIZE/2 + (x-(max(xs)+min(xs))/2)*300/span
        py = SIZE/2 - (y-(max(ys)+min(ys))/2)*300/span
        pen.ellipse((px-5, py-5, px+5, py+5), fill="#125a71")
    return png(im), "各部品の配置原点を点で示す相対配置図（点の大きさは部品寸法と無関係）"


def arc_points(start, end, args, clockwise):
    if b"I" not in args and b"J" not in args:
        return [start, end]
    cx, cy = start[0]+args.get(b"I", 0), start[1]+args.get(b"J", 0)
    radius = math.hypot(start[0]-cx, start[1]-cy)
    first = math.atan2(start[1]-cy, start[0]-cx)
    last = math.atan2(end[1]-cy, end[0]-cx)
    sign = -1 if clockwise else 1
    angle = ((last-first)*sign) % math.tau
    if start == end:
        angle = math.tau
    steps = min(180, max(1, math.ceil(angle*radius/1.5)))
    return [start] + [(cx+radius*math.cos(first+sign*angle*i/steps),
                       cy+radius*math.sin(first+sign*angle*i/steps)) for i in range(1, steps)] + [end]


def slice_layers(stream, db, cancelled=lambda: False, *, bed_mm=180):
    scale = SIZE / bed_mm
    total = None
    n = 0
    remaining = at_start = height = None
    x = y = None
    epos = 0.
    relative = False
    relative_e = False
    feature = b""
    cumulative = Image.new("L", (SIZE, SIZE))
    layer = Image.new("L", cumulative.size)
    pen = ImageDraw.Draw(layer)

    def store():
        nonlocal cumulative
        # Pale grey shows the completed footprint. Teal includes the whole planned current layer.
        im = Image.new("RGB", cumulative.size, "white")
        im.paste("#afbac1", mask=cumulative)
        im.paste("#007863", mask=layer)
        db.execute("insert into layers values (?,?,?,?)", (n, height, at_start, png(im)))
        cumulative = ImageChops.lighter(cumulative, layer)

    while raw := stream.readline(65537):
        if cancelled():
            raise InterruptedError
        if len(raw) > 65536:
            raise ValueError("G-codeの行が長すぎます。")
        line = raw.strip()
        if line.startswith(b"; total layer number:"):
            total = int(line.split(b":", 1)[1])
        elif line in (b"; CHANGE_LAYER", b";LAYER_CHANGE"):
            if n:
                store()
            n += 1
            if n > 4000:
                raise ValueError("4000層を超えるプレートには対応していません。")
            layer.paste(0, (0, 0, SIZE, SIZE))
            height, at_start, feature = None, remaining, b""
        elif line.startswith(b"; MACHINE_END_GCODE_START"):
            break
        elif line.startswith(b"; Z_HEIGHT:"):
            height = round(float(line.split(b":", 1)[1]), 3)
            if not math.isfinite(height):
                raise ValueError("層の高さを読み取れません。")
        elif line.startswith(b"; FEATURE:"):
            feature = line.split(b":", 1)[1].strip().lower()
        elif line and not line.startswith(b";"):
            parts = line.split(b";", 1)[0].split(None, 1)
            cmd = parts[0]
            if cmd in (b"G90", b"G91"):
                relative = cmd == b"G91"
            elif cmd in (b"M82", b"M83"):
                relative_e = cmd == b"M83"
            elif cmd in (b"G0", b"G1", b"G2", b"G3", b"G92", b"M73") and len(parts) == 2:
                a = {k: float(v) for k,v in ARGS.findall(parts[1])}
                if any(not math.isfinite(v) or abs(v)>1e8 for v in a.values()):
                    raise ValueError("G-codeの座標が範囲外です。")
                if cmd == b"M73":
                    remaining = a.get(b"R", remaining)
                    continue
                if cmd == b"G92":
                    epos, x, y = a.get(b"E", epos), a.get(b"X", x), a.get(b"Y", y)
                    continue
                nx, ny = a.get(b"X", x), a.get(b"Y", y)
                if relative:
                    nx = None if x is None else x+a.get(b"X", 0)
                    ny = None if y is None else y+a.get(b"Y", 0)
                delta = a.get(b"E", 0) if relative_e else a.get(b"E", epos)-epos
                epos += delta
                if n and feature in FEATURES and delta > 0 and None not in (x,y,nx,ny) and (
                        b"X" in a or b"Y" in a or cmd in (b"G2", b"G3")):
                    points = [(x,y),(nx,ny)]
                    if cmd in (b"G2", b"G3"):
                        points = arc_points(points[0], points[1], a, cmd == b"G2")
                    pen.line([(scale*px, SIZE-1-scale*py) for px,py in points], fill=255)
                x, y = nx, ny
    if not n or (total is not None and n != total):
        raise ValueError("G-codeの層情報を照合できません。Bambu Studioで対象プレートを書き出してください。")
    store()
    if cumulative.getbbox() is None:
        raise ValueError("G-codeの造形経路を読み取れません。")
    return n


def register(output, data, job, plate, *, bed_mm=180):
    """Keep untrusted archive parsing out of the process serving printer status."""
    if not job.strip() or len(job) > 192 or not key(job) or re.fullmatch(r"plate_\d+", key(job)):
        raise ValueError("プリンターに表示される固有のジョブ名を入力してください。")
    if not 1 <= plate <= 256:
        raise ValueError("プレート番号を確認してください。")
    if not 0 < len(data) <= MAX_UPLOAD:
        raise ValueError("3MFは96 MiBまでです。")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        source = Path(tmp) / "source.3mf"
        source.write_bytes(data)
        path = Path(tmp) / DB
        try:
            worker = subprocess.run(
                [sys.executable, "-m", "a1_mini_monitor.model_reference", str(source), str(path)],
                input=json.dumps(dict(job=job.strip(), plate=plate, bed_mm=bed_mm)).encode(),
                capture_output=True, timeout=120,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("3MFの解析が制限時間を超えました。対象プレートのみを書き出してください。") from None
        if worker.returncode != 0 or not worker.stdout:
            raise ValueError("3MFを解析できませんでした。ファイルの形式とサイズを確認してください。")
        result = json.loads(worker.stdout)
        if "error" in result:
            raise ValueError(result["error"])
        path.replace(output / DB)
        return result


def build_registration(source, path, job, plate, bed_mm=180):
    try:
        with ZipFile(source) as z, closing(sqlite3.connect(path)) as db:
            db.execute("pragma max_page_count=65536")
            names = z.namelist()
            if len(names) > 4096 or len(set(names)) != len(names):
                raise ValueError("3MFの項目数またはファイル名が不正です。")
            gcode = f"Metadata/plate_{plate}.gcode"
            plates = {}
            if "Metadata/model_settings.config" in names:
                for node in markup(z, "Metadata/model_settings.config").findall("plate"):
                    plates[int(meta(node)["plater_id"])] = node
            plate_ids = set(plates) | {int(m[1]) for n in names
                                       if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n))}
            node = plates.get(plate)
            instances = [meta(i) for i in node.findall("model_instance")] if node is not None else []
            root = None
            if not plate_ids and plate == 1:
                name = root_path(z)
                if not name:
                    raise ValueError("3MFにモデルがありません。")
                root = markup(z, name)
                counts = {}
                for item in root.findall("{*}build/{*}item"):
                    obj = item.get("objectid")
                    idx = counts.get(obj, 0)
                    counts[obj] = idx + 1
                    if item.get("printable") not in ("0", "false"):
                        instances.append({"object_id": obj, "instance_id": idx})
            elif plate not in plate_ids:
                raise ValueError("指定プレートが見つかりません。対象のプレート番号を確認してください。")
            db.execute("create table layers(n integer primary key, z real, remaining real, image blob)")
            db.execute("create table project(info text, image blob)")
            preview, kind = None, ""
            layers = 0
            if gcode in names:
                if z.getinfo(gcode).file_size > MAX_GCODE:
                    raise ValueError("G-codeは展開後256 MiBまでです。")
                with z.open(gcode) as stream:
                    layers = slice_layers(stream, db, bed_mm=bed_mm)
            if not layers:
                preview, kind = project_view(z, plate, instances, root)
                if not preview and not instances:
                    raise ValueError("参照できるプレート画像または部品情報がありません。")
            label = (meta(node).get("plater_name") or "") if node is not None else ""
            if len(label) > 192:
                label = ""
            unique_name = label if label and sum(meta(p).get("plater_name") == label for p in plates.values()) == 1 else ""
            info = dict(job=job.strip(), plate=plate, objects=len(instances), layers=layers, view=kind,
                        multi=len(plate_ids)>1, plate_name=unique_name)
            db.execute("insert into project values (?,?)", (json.dumps(info), preview))
            geometry = preview_payload(z, plate, instances or None,
                                       bool(plates or len(plate_ids) > 1) and not instances)
            db.execute("create table preview(payload blob)")
            db.execute("insert into preview values (?)", (geometry,))
            db.commit()
    except (BadZipFile, ET.ParseError, KeyError, IndexError, UnicodeError, TypeError, RuntimeError,
            Image.DecompressionBombError, OverflowError, NotImplementedError) as exc:
        raise ValueError("3MFを読み取れません。Bambu Studioの書き出し内容を確認してください。") from exc
    return info


def build_automatic(path, stream, *, run, job, filename, total, plate, cancelled, bed_mm=180):
    with closing(sqlite3.connect(path)) as db:
        db.execute("create table layers(n integer primary key, z real, remaining real, image blob)")
        db.execute("create table project(info text, image blob)")
        layers = slice_layers(stream, db, cancelled, bed_mm=bed_mm)
        if layers != total:
            raise ValueError("予定経路とプリンターの全層数が一致しません。")
        info = dict(job=job, plate=plate, objects=0, layers=layers, view="", source="printer",
                    run=run, filename=filename)
        db.execute("insert into project values (?,?)", (json.dumps(info), None))
        db.commit()


def auto_matches(info, report):
    return (report.get("_reference_run") == info.get("run")
            and key(report.get("gcode_file")) == key(info.get("filename"))
            and str(report.get("total_layer_num")) == str(info["layers"])
            and explicit_plate(report.get("gcode_file")) in (None, info["plate"]))


def matches_plate(info, report):
    names = {key(report.get(k)) for k in ("subtask_name", "gcode_file")}
    pl = re.search(r"(?:^|/)plate_(\d+)\.gcode$", str(report.get("gcode_file") or ""), re.I)
    job = key(report.get("subtask_name") or report.get("gcode_file"))
    if key(info["job"]) != job or (pl and int(pl[1]) != info["plate"]):
        return False
    if info["multi"] and not pl and not (info["plate_name"] and key(info["plate_name"]) in names):
        return False
    return True


def matching_layer(info, report, matches):
    if not report or not matches(info, report):
        return None
    layer = int(report.get("layer_num") or 0)
    if layer < 1 or report.get("gcode_state") not in ("RUNNING", "PAUSE", "FINISH"):
        return None
    if info["layers"] and (int(report.get("total_layer_num") or 0) != info["layers"] or layer > info["layers"]):
        return None
    return layer


def _plate_view(path, report, matches):
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        raw, image = db.execute("select info,image from project").fetchone()
        info = json.loads(raw)
        view = dict(info=info, matched=False)
        layer = matching_layer(info, report, matches)
        if layer is None:
            return view
        z = minutes = None
        if info["layers"]:
            row = db.execute("select z,remaining,image from layers where n=?", (layer,)).fetchone()
            if not row:
                return view
            z, minutes, image = row
        return dict(info=info, matched=True, layer=layer, z=z, minutes=minutes, image=image)


def plate_view(output, report):
    if report and report.get("_reference_run"):
        try:
            automatic = _plate_view(output/AUTO_DB, report, auto_matches)
        except (sqlite3.Error, OSError, TypeError, ValueError):
            automatic = None
        if automatic and automatic["matched"]:
            return automatic
    return _plate_view(output/DB, report, matches_plate)


def cached_automatic(output, report):
    path = output/AUTO_DB
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        raw, = db.execute("select info from project").fetchone()
        return auto_matches(json.loads(raw), report)


def progress_report(progress):
    progress = progress or {}
    return {**progress, "layer_num": progress.get("layer"), "total_layer_num": progress.get("total"),
            "gcode_state": progress.get("state")}


def preview_identity(output, progress):
    try:
        stat = (output / DB).stat()
        version = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    except OSError:
        version = None
    progress = progress or {}
    job = [progress.get(k) for k in ("_reference_run", "subtask_name", "gcode_file", "total")]
    layer = int(progress.get("layer") or 0)
    total = int(progress.get("total") or 0)
    active = layer >= 1 and (not total or layer <= total) and progress.get("state") in ("RUNNING", "PAUSE", "FINISH")
    return hashlib.sha256(json.dumps([version, job, active]).encode()).hexdigest()


def dashboard_preview(output, progress):
    """Read only the precomputed visualization for the manually registered job."""
    path = output / DB
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=0.1)) as db:
            db.execute("pragma query_only=on")
            db.execute("begin")
            raw, = db.execute("select info from project").fetchone()
            info = json.loads(raw)
            layer = matching_layer(info, progress_report(progress), matches_plate)
            if layer is None or (info["layers"] and not db.execute("select 1 from layers where n=?", (layer,)).fetchone()):
                return b'{"state":"mismatch"}'
            if not db.execute("select 1 from sqlite_master where type='table' and name='preview'").fetchone():
                return b'{"state":"legacy"}'
            row = db.execute("select payload from preview where length(payload) <= ?", (MAX_PAYLOAD,)).fetchone()
            if row and isinstance(row[0], bytes):
                return row[0]
    except sqlite3.Error:
        if not path.exists():
            return b'{"state":"unregistered"}'
    except (OSError, TypeError, ValueError):
        pass
    return b'{"state":"error"}'


def dashboard_view(output, progress):
    view = plate_view(output, progress_report(progress))
    if view:
        view["info"] = {k: v for k, v in view["info"].items() if k not in ("run", "filename")}
        if image := view.pop("image", None):
            view["image_url"] = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
    return view


def lookup(output, report=None, *, include_source=False, allow_paused=False):
    states = ("RUNNING", "PAUSE") if allow_paused else ("RUNNING",)
    if report is not None and report.get("gcode_state") not in states:
        return None
    view = plate_view(output, report)
    if not view:
        return None
    info = view["info"]
    if report is None:
        return info
    if not view["matched"]:
        return None
    layer, image = view["layer"], view["image"]
    z, minutes = view["z"], view["minutes"]
    source = "取得したG-code" if info.get("source") == "printer" else "登録3MF"
    detail = source + (f"のプレート {info['plate']}、" if info["plate"] is not None else "、") + f"撮影時は第{layer}層。"
    if info["objects"]:
        detail += f"完成時の配置部品数は{info['objects']}個。"
    if info["layers"]:
        detail += "参照図はプレートを上から見た押出経路。灰色は前層まで、緑は現在層の全予定経路で、未造形部分も含む。"
        if z is not None:
            detail += f"予定高さ{z:g}mm。"
        if minutes is not None:
            detail += f"この層の開始時のスライサー推定残り時間は約{minutes:g}分。"
        remaining = report.get("mc_remaining_time")
        if str(remaining).isdecimal():
            detail += f"プリンター報告の残りは約{int(remaining)}分。時間差だけで異常と判定しない。"
    elif image:
        detail += f"参照図は{info['view']}。造形途中は完成形と異なる。"
    detail += "実写が1枚目。参照は補助情報で視点は一致しない。参照との差だけで異常・押出開始とせず、実写で確認できる兆候に基づいて判定する。"
    if include_source:
        return detail, image, "G-code参照" if info.get("source") == "printer" else "3MF参照"
    return detail, image


if __name__ == "__main__":
    if sys.platform.startswith("linux"):
        import resource
        cap = 768 << 20
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (cap if soft == resource.RLIM_INFINITY else min(cap, soft), hard))
    try:
        result = build_registration(*sys.argv[1:], **json.load(sys.stdin))
    except (ValueError, sqlite3.Error, OSError, MemoryError) as exc:
        result = {"error": str(exc) or "3MFの解析がメモリの上限を超えました。"}
    print(json.dumps(result))
