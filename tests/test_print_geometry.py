from base64 import b64decode
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch

from a1_mini_monitor import model_reference as ref
from a1_mini_monitor import print_geometry as geometry
from tests.test_model_reference import archive, SLICED


PART = """<object id="10"><mesh><vertices>
<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="1"/>
</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>"""
ROOT = """<model unit="inch" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">
<resources><object id="1"><components>
<component p:path="/3D/Objects/part.model" objectid="10" transform="1 0 0 0 1 0 0 0 1 1 0 0"/>
<component p:path="/3D/Objects/part.model" objectid="10" transform="1 0 0 0 1 0 0 0 1 2 0 0"/>
</components></object></resources>
<build>
<item objectid="1"/>
<item objectid="1" transform="0 1 0 -1 0 0 0 0 1 4 3 0"/>
<item objectid="1" printable="0"/>
</build></model>"""
CONFIG = """<config>
<plate><metadata key="plater_id" value="1"/><model_instance>
<metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/>
</model_instance></plate>
<plate><metadata key="plater_id" value="2"/><model_instance>
<metadata key="object_id" value="1"/><metadata key="instance_id" value="1"/>
</model_instance></plate></config>"""


def numbers(value, kind="f"):
    return [row[0] for row in struct.iter_unpack("<" + kind, b64decode(value))]


class PrintGeometryTests(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.progress = dict(state="RUNNING", subtask_name="印刷", gcode_file="Metadata/plate_2.gcode",
                             layer=1, total=2)

    def view(self, **progress):
        return json.loads(ref.dashboard_preview(self.output, self.progress | progress))

    def test_mesh_priority_plate_instance_parts_and_transforms(self):
        ref.register(self.output, archive({
            "3D/3dmodel.model": ROOT,
            "3D/Objects/part.model": f'<model unit="inch"><resources>{PART}</resources></model>',
            "Metadata/model_settings.config": CONFIG,
            "Metadata/plate_2.gcode": SLICED,
        }), "印刷", 2)
        result = self.view()
        self.assertEqual((result["state"], result["kind"], result["parts"]), ("ready", "mesh", 2))
        self.assertEqual(numbers(result["indices"], "I"), list(range(6)))
        self.assertEqual([round(v, 2) for v in numbers(result["vertices"])], [
            101.6, 101.6, 0., 101.6, 127., 0., 76.2, 101.6, 25.4,
            101.6, 127., 0., 101.6, 152.4, 0., 76.2, 127., 25.4,
        ])
        for change in (dict(subtask_name="別ジョブ"), dict(gcode_file="Metadata/plate_1.gcode"),
                       dict(gcode_file="印刷.3mf"), dict(total=3), dict(layer=0), dict(state="IDLE")):
            self.assertEqual(self.view(**change), {"state": "mismatch"})

    def test_path_uses_selected_plate_and_omits_travel_and_end(self):
        ref.register(self.output, archive({"Metadata/plate_1.gcode": SLICED.replace(b"X50", b"X99"),
                                           "Metadata/plate_2.gcode": SLICED}), "印刷", 2)
        result = self.view()
        self.assertEqual(result["kind"], "path")
        self.assertEqual([round(v, 2) for v in numbers(result["vertices"])],
                         [10, 10, .2, 50, 10, .2, 50, 50, .4, 60, 50, .4])

    def test_path_tracks_retractions_offsets_and_arc_motion(self):
        result = geometry.read_path(io.BytesIO(b"""
G90
M82
G1 X0 Y0 Z0.2 E2
; CHANGE_LAYER
; FEATURE: Outer wall
G1 E1
G1 X10 E1.5
G1 X20 E2.5
G92 X0 E0
G91
G1 X5 Z0.2 E1
G3 X0 Y4 I0 J2 E2
; MACHINE_END_GCODE_START
G1 X50 E3
"""))
        points = numbers(result["vertices"])
        self.assertEqual([round(v, 2) for v in points[:12]],
                         [15, 0, .2, 20, 0, .2, 20, 0, .2, 25, 0, .4])
        self.assertAlmostEqual(min(points[12::3]), 25, places=5)
        self.assertAlmostEqual(max(points[12::3]), 27, delta=0.01)
        self.assertEqual([round(v, 2) for v in points[-3:]], [25, 4, .4])

    def test_segment_limits_are_visible(self):
        with patch.object(geometry, "MAX_SEGMENTS", 1):
            result = geometry.read_path(io.BytesIO(SLICED))
        self.assertTrue(result["truncated"])
        self.assertEqual(len(numbers(result["vertices"])), 6)

    def test_missing_legacy_unsupported_and_malformed(self):
        self.assertEqual(self.view()["state"], "unregistered")
        ref.register(self.output, archive({"Metadata/plate_2.gcode": SLICED,
                                           "3D/3dmodel.model": "<!DOCTYPE model><model/>"}), "印刷", 2)
        self.assertEqual(self.view()["state"], "error")
        with closing(sqlite3.connect(self.output / ref.DB)) as db, db:
            db.execute("drop table preview")
        self.assertEqual(self.view()["state"], "legacy")
        ref.register(self.output, archive({"3D/3dmodel.model": '<model><build><item objectid="1"/></build></model>'}),
                     "印刷", 1)
        self.assertEqual(self.view(gcode_file="Metadata/plate_1.gcode")["state"], "unsupported")

    def test_identity_changes_with_run_plate_and_registration(self):
        first = ref.preview_identity(self.output, self.progress)
        for change in (dict(_reference_run="new"), dict(layer=0), dict(gcode_file="Metadata/plate_1.gcode")):
            self.assertNotEqual(first, ref.preview_identity(self.output, self.progress | change))
        self.assertEqual(first, ref.preview_identity(self.output, self.progress | dict(layer=2, state="PAUSE")))
        ref.register(self.output, archive({"Metadata/plate_2.gcode": SLICED}), "印刷", 2)
        self.assertNotEqual(first, ref.preview_identity(self.output, self.progress))
