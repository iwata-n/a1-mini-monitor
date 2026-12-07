"""Bounded, local extraction of the selected print plate for the dashboard."""
from array import array
from base64 import b64encode
import json
import math
from pathlib import PurePosixPath
import re
import sys
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile

MAX_XML = 48 << 20
MAX_GCODE = 256 << 20
MAX_VERTICES = 500_000
MAX_TRIANGLES = 600_000
MAX_SEGMENTS = 350_000
MAX_PAYLOAD = 22 << 20
FEATURES = {b"outer wall", b"inner wall", b"overhang wall", b"bottom surface", b"top surface",
            b"sparse infill", b"internal solid infill", b"bridge", b"internal bridge", b"gap infill",
            b"floating vertical shell", b"support", b"support interface", b"brim", b"skirt", b"prime tower"}
UNITS = {"micron": 0.001, "millimeter": 1, "centimeter": 10, "inch": 25.4, "foot": 304.8, "meter": 1000}
PRODUCTION_PATH = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}path"
IDENTITY = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
WORDS = re.compile(rb"([A-Z])\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
COMMAND = re.compile(rb"([GMT]\d+)(?![\d.])")


class Unsupported(ValueError):
    pass


class LimitedTree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.count = self.depth = 0

    def start(self, tag, attributes):
        self.count += 1
        self.depth += 1
        if self.count > 1_300_000 or self.depth > 32:
            raise Unsupported("3MFの構造がプレビューの上限を超えています。")
        return super().start(tag, attributes)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)

    def doctype(self, *args):
        raise ValueError("DOCTYPE")


def xml(z, name, limit):
    info = z.getinfo(name)
    if info.file_size > limit:
        raise Unsupported("3MFのXMLがプレビューの上限を超えています。")
    data = z.read(info)
    # Accept UTF-8, as used by Bambu Studio, and reject entity declarations.
    data.decode("utf-8")
    if b"\x00" in data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("XML declaration")
    return ET.fromstring(data, parser=ET.XMLParser(target=LimitedTree()))


def model_path(raw):
    path = unquote(raw).removeprefix("/")
    if not path.lower().endswith(".model") or "\\" in path or ":" in path or any(
            part in ("", ".", "..") for part in path.split("/")):
        raise ValueError("3MF model path")
    return PurePosixPath(path).as_posix()


def root_path(z):
    if "_rels/.rels" in z.namelist():
        rels = xml(z, "_rels/.rels", 1 << 20)
        targets = [node for node in rels.findall("{*}Relationship") if
                   node.get("Type") == "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"]
        if targets:
            if len(targets) != 1 or targets[0].get("TargetMode") == "External":
                raise ValueError("3MF start part")
            return model_path(targets[0].attrib["Target"])
    return "3D/3dmodel.model" if "3D/3dmodel.model" in z.namelist() else None


def coordinate(value):
    value = float(value)
    if not math.isfinite(value) or abs(value) > 1e6:
        raise ValueError("Coordinate out of bounds")
    return value


def transform(element, parent_unit):
    raw = element.get("transform")
    matrix = tuple(map(coordinate, raw.split())) if raw is not None else IDENTITY
    if len(matrix) != 12:
        raise ValueError("3MF transform")
    # Store positions in millimeters. Translations belong to the parent model.
    return (*matrix[:9], *(x * parent_unit for x in matrix[9:]))


def apply(matrix, point):
    x, y, z = point
    return tuple(matrix[i] * x + matrix[i+3] * y + matrix[i+6] * z + matrix[i+9] for i in range(3))


def encoded(values):
    if sys.byteorder != "little":
        values.byteswap()
    return b64encode(values).decode("ascii")


def read_mesh(z, instances, ambiguous):
    root = root_path(z)
    if not root:
        return None
    documents = {}
    xml_size = 0

    def load(name):
        nonlocal xml_size
        if name not in documents:
            xml_size += z.getinfo(name).file_size
            if len(documents) >= 64 or xml_size > MAX_XML:
                raise Unsupported("3MFのメッシュがプレビューの上限を超えています。")
            model = xml(z, name, MAX_XML)
            unit = UNITS.get(model.get("unit", "millimeter"))
            if unit is None:
                raise Unsupported("3MFの寸法単位に対応していません。")
            nodes = model.findall("{*}resources/{*}object")
            objects = {obj.attrib["id"]: obj for obj in nodes}
            if len(objects) != len(nodes):
                raise ValueError("Duplicate 3MF object")
            documents[name] = model, unit, objects
        return documents[name]

    model, unit, _ = load(root)
    items = model.findall("{*}build/{*}item")
    if not items:
        return None
    if (model.find("{*}resources/{*}object/{*}mesh") is None
            and not any(name != root and name.lower().endswith(".model") for name in z.namelist())):
        return None
    if ambiguous:
        raise Unsupported("3MF内で対象プレートの部品を特定できません。")
    if instances is not None:
        by_object = {}
        for item in items:
            by_object.setdefault(item.attrib["objectid"], []).append(item)
        selection = {(i["object_id"], int(i.get("instance_id") or 0)) for i in instances}
        if len(selection) != len(instances):
            raise ValueError("Duplicate plate instance")
        if any(index < 0 for _, index in selection):
            raise ValueError("Negative plate instance")
        items = [by_object[obj][index] for obj, index in sorted(selection)]

    vertices, faces = array("f"), array("I")
    parts = visits = 0

    def visit(name, obj_id, matrices, active):
        nonlocal parts, visits
        identifier = (name, obj_id)
        visits += 1
        if identifier in active or len(active) >= 32 or visits > 10_000:
            raise Unsupported("3MFの部品構造がプレビューの上限を超えています。")
        _, obj_unit, objects = load(name)
        obj = objects[obj_id]
        mesh = obj.find("{*}mesh")
        if mesh is not None:
            points = mesh.findall("{*}vertices/{*}vertex")
            triangles = mesh.findall("{*}triangles/{*}triangle")
            if not points and not triangles:
                raise Unsupported("選択プレートに空のメッシュが含まれています。")
            if not points or not triangles:
                raise ValueError("Incomplete 3MF mesh")
            base = len(vertices) // 3
            if base + len(points) > MAX_VERTICES or len(faces) // 3 + len(triangles) > MAX_TRIANGLES:
                raise Unsupported("3MFの頂点数または三角形数がプレビューの上限を超えています。")
            for node in points:
                point = tuple(coordinate(node.attrib[axis]) * obj_unit for axis in "xyz")
                for matrix in reversed(matrices):
                    point = apply(matrix, point)
                vertices.extend(map(coordinate, point))
            for node in triangles:
                indices = [int(node.attrib[key]) for key in ("v1", "v2", "v3")]
                if min(indices) < 0 or max(indices) >= len(points):
                    raise ValueError("3MF triangle index")
                faces.extend(base + i for i in indices)
            parts += 1
            return
        components = obj.findall("{*}components/{*}component")
        if not components:
            raise Unsupported("選択プレートの部品の形状に対応していません。")
        for component in components:
            path = component.get(PRODUCTION_PATH)
            target = model_path(path) if path else name
            visit(target, component.attrib["objectid"],
                  (*matrices, transform(component, obj_unit)), active | {identifier})

    for item in items:
        if item.get("printable") in ("0", "false"):
            continue
        path = item.get(PRODUCTION_PATH)
        target = model_path(path) if path else root
        visit(target, item.attrib["objectid"], (transform(item, unit),), set())

    if faces:
        return dict(kind="mesh", vertices=encoded(vertices), indices=encoded(faces), parts=parts)
    return None


def arc(start, end, words, clockwise):
    x, y, z = start
    nx, ny, nz = end
    sign = -1 if clockwise else 1
    if b"I" in words or b"J" in words:
        cx, cy = x + words.get(b"I", 0), y + words.get(b"J", 0)
    elif b"R" in words:
        radius = words[b"R"]
        dx, dy = nx - x, ny - y
        chord = math.hypot(dx, dy)
        if not chord or chord > 2 * abs(radius) + 0.01:
            raise ValueError("G-code arc radius")
        height = math.sqrt(max(0, radius**2 - (chord / 2)**2))
        offset = sign * math.copysign(height, radius) / chord
        cx, cy = (x + nx) / 2 - dy * offset, (y + ny) / 2 + dx * offset
    else:
        raise Unsupported("G-codeの円弧形式に対応していません。")
    radius = math.hypot(x - cx, y - cy)
    first = math.atan2(y - cy, x - cx)
    last = math.atan2(ny - cy, nx - cx)
    sweep = ((last - first) * sign) % math.tau if (x, y) != (nx, ny) else math.tau
    steps = min(256, max(1, math.ceil(sweep * radius / 0.6), math.ceil(sweep / 0.15)))
    for step in range(1, steps):
        fraction = step / steps
        angle = first + sign * sweep * fraction
        yield cx + radius * math.cos(angle), cy + radius * math.sin(angle), z + (nz - z) * fraction
    yield end


def read_path(stream):
    points = array("f")
    position, origin = [None] * 3, [0.] * 3
    scale, relative, relative_e = 1., False, False
    epos, debt, tool = 0., {}, 0
    layer, layer_z, feature, xy_plane = 0, None, b"", True
    truncated = False

    while raw := stream.readline(65537):
        if len(raw) > 65536:
            raise ValueError("G-code line length")
        line = raw.strip()
        if line in (b"; CHANGE_LAYER", b";LAYER_CHANGE"):
            layer += 1
            layer_z, feature = None, b""
        elif line.startswith(b"; Z_HEIGHT:"):
            layer_z = coordinate(line.split(b":", 1)[1])
        elif line.startswith(b"; FEATURE:"):
            feature = line.split(b":", 1)[1].strip().lower()
        elif line.startswith(b"; MACHINE_END_GCODE_START"):
            break
        command = COMMAND.match(line)
        if not command:
            continue
        cmd = command[1]
        if cmd in (b"G90", b"G91", b"M82", b"M83", b"G20", b"G21", b"G17", b"G18", b"G19"):
            if cmd in (b"G90", b"G91"):
                relative = cmd == b"G91"
            elif cmd in (b"M82", b"M83"):
                relative_e = cmd == b"M83"
            elif cmd in (b"G20", b"G21"):
                scale = 25.4 if cmd == b"G20" else 1.
            else:
                xy_plane = cmd == b"G17"
            continue
        if cmd.startswith(b"T"):
            tool = int(cmd[1:])
            continue
        if cmd not in (b"G0", b"G1", b"G2", b"G3", b"G28", b"G92"):
            continue
        arguments = line[command.end():].split(b";", 1)[0]
        words = {k: coordinate(v) * scale for k, v in WORDS.findall(arguments)}
        axes = (b"X", b"Y", b"Z")
        if cmd == b"G28":
            homed = [axis for axis in axes if axis in arguments] or axes
            for i, axis in enumerate(axes):
                if axis in homed:
                    position[i], origin[i] = None, 0.
            continue
        if cmd == b"G92":
            epos = words.get(b"E", epos)
            for i, axis in enumerate(axes):
                if axis in words:
                    origin[i] = 0. if position[i] is None else position[i] - words[axis]
            continue
        start = tuple(position)
        for i, axis in enumerate(axes):
            if axis in words:
                position[i] = ((None if position[i] is None else position[i] + words[axis])
                               if relative else words[axis] + origin[i])
        end = tuple(position)
        if b"E" not in words:
            continue
        delta = words[b"E"] if relative_e else words[b"E"] - epos
        epos += delta
        outstanding = debt.get(tool, 0.)
        debt[tool] = max(0., outstanding - delta)
        if not (layer and feature in FEATURES and delta > outstanding + 1e-8):
            continue
        if None in (*start[:2], *end[:2]):
            continue
        if start[2] is None:
            start = (*start[:2], layer_z)
        if end[2] is None:
            end = (*end[:2], layer_z)
        if start[2] is None or end[2] is None:
            continue
        curved = cmd in (b"G2", b"G3")
        if curved and not xy_plane:
            raise Unsupported("XY平面以外のG-code円弧に対応していません。")
        if start[:2] == end[:2] and not curved:
            continue
        skip_fraction = outstanding / delta
        segments = list(arc(start, end, words, cmd == b"G2")) if curved else [end]
        previous = start
        for index, point in enumerate(segments):
            remaining = skip_fraction * len(segments) - index
            if remaining < 1:
                beginning = (tuple(a + (b - a) * remaining for a, b in zip(previous, point))
                             if remaining > 0 else previous)
                if len(points) // 6 == MAX_SEGMENTS:
                    truncated = True
                    break
                points.extend(map(coordinate, (*beginning, *point)))
            previous = point
        if truncated:
            break
    if points:
        return dict(kind="path", vertices=encoded(points), truncated=truncated)
    return None


def extract(z, plate, instances, ambiguous):
    error = None
    try:
        if mesh := read_mesh(z, instances, ambiguous):
            return mesh
    except Unsupported as exc:
        error = str(exc)
    name = f"Metadata/plate_{plate}.gcode"
    if name in z.namelist():
        if z.getinfo(name).file_size > MAX_GCODE:
            raise Unsupported("G-codeがプレビューの上限を超えています。")
        with z.open(name) as stream:
            if path := read_path(stream):
                return path
    raise Unsupported(error or "選択プレートのメッシュや造形経路を表示できません。")


def preview_payload(z, plate, instances, ambiguous):
    try:
        result = extract(z, plate, instances, ambiguous)
        result["state"] = "ready"
    except Unsupported as exc:
        result = dict(state="unsupported", message=str(exc))
    except (BadZipFile, ET.ParseError, KeyError, IndexError, ValueError, OSError, RuntimeError, OverflowError):
        result = dict(state="error", message="3MFの形状または造形経路を読み込めませんでした。")
    return json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode()
