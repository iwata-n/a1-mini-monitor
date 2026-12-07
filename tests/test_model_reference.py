import io
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from PIL import Image
from a1_mini_monitor import model_reference as ref


def archive(files):
    data = io.BytesIO()
    with ZipFile(data, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return data.getvalue()


SLICED = b"""; total layer number: 2
G90
M83
M73 P1 R12
G0 X10 Y10
; CHANGE_LAYER
; Z_HEIGHT: 0.2
; FEATURE: Outer wall
G1 X50 Y10 E1
G1 X50 Y50
M73 P50 R5
; CHANGE_LAYER
; Z_HEIGHT: 0.4
; FEATURE: Outer wall
G1 X60 Y50 E1
; MACHINE_END_GCODE_START
G1 X5 Y5 E1
"""


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.report = dict(gcode_state="RUNNING", subtask_name="印刷", gcode_file="Metadata/plate_2.gcode",
                           layer_num=2, total_layer_num=2)

    def test_real_layer_time_and_paths(self):
        ref.register(self.output, archive({"Metadata/plate_2.gcode": SLICED}), "印刷", 2)
        description, image = ref.lookup(self.output, self.report)
        self.assertIn("0.4mm", description)
        self.assertIn("約5分", description)
        with Image.open(io.BytesIO(image)) as im:
            self.assertEqual(im.getpixel((60, 339)), (175, 186, 193))  # printed previously
            self.assertEqual(im.getpixel((110, 259)), (0, 120, 99))  # planned now
            self.assertEqual(im.getpixel((100, 299)), (255, 255, 255))  # travel
        for mismatch in [dict(subtask_name="別名"), dict(gcode_file="Metadata/plate_1.gcode"),
                         dict(total_layer_num=3), dict(layer_num=0), dict(gcode_state="PREPARE")]:
            self.assertIsNone(ref.lookup(self.output, self.report | mismatch))

    def test_dashboard_displays_only_the_matching_layers(self):
        ref.register(self.output, archive({"Metadata/plate_2.gcode": SLICED}), "印刷", 2)
        progress = dict(subtask_name="印刷", gcode_file="Metadata/plate_2.gcode", state="RUNNING", layer=2, total=2)
        view = ref.dashboard_view(self.output, progress)
        self.assertTrue(view["image_url"].startswith("data:image/png;base64,"))
        self.assertEqual((view["info"]["job"], view["layer"], view["z"]), ("印刷", 2, 0.4))
        self.assertNotEqual(view["image_url"], ref.dashboard_view(self.output, dict(progress, layer=1))["image_url"])
        self.assertTrue(ref.dashboard_view(self.output, dict(progress, state="PAUSE"))["matched"])
        for change in ({"subtask_name": "別名"}, {"gcode_file": "plate_1.gcode"}, {"total": 3}, {"state": "IDLE"}):
            view = ref.dashboard_view(self.output, progress | change)
            self.assertFalse(view["matched"])
            self.assertNotIn("image_url", view)

    def test_project_and_failed_replacement(self):
        core = '<model><build><item objectid="2"/><item objectid="2" transform="1 0 0 0 1 0 0 0 1 25 0 0"/></build></model>'
        ref.register(self.output, archive({"3D/3dmodel.model": core}), "印刷", 1)
        with self.assertRaises(ValueError):
            ref.register(self.output, b"invalid", "bad", 1)
        info = ref.lookup(self.output)
        self.assertEqual((info["job"], info["objects"], info["layers"]), ("印刷", 2, 0))
        detail, image = ref.lookup(self.output, self.report | {"gcode_file": "印刷.3mf"})
        self.assertIn("配置原点", detail)
        self.assertTrue(image.startswith(b"\x89PNG"))

    def test_multiple_plates_need_identification(self):
        ref.register(self.output, archive({f"Metadata/plate_{n}.gcode": SLICED for n in (1, 2)}), "印刷", 2)
        self.assertIsNone(ref.lookup(self.output, self.report | {"gcode_file": "印刷.3mf"}))
        self.assertIsNotNone(ref.lookup(self.output, self.report))
