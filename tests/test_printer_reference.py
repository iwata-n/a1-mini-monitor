from contextlib import closing
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from a1_mini_monitor import model_reference
from a1_mini_monitor.printer_reference import AutomaticReference, Target, download_reference
from tests.test_model_reference import SLICED, archive


class PrinterReferenceTests(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target = Target("1" * 32, "ケース", "ケース.3mf", 2)
        self.progress = {"_reference_run": self.target.run, "gcode_file": self.target.filename,
                         "subtask_name": self.target.job, "state": "RUNNING", "layer": 2, "total": 2}

    def printer(self, files):
        ftp = Mock()
        ftp.names.return_value = list(files)

        def read(name, stream, budget, cancelled):
            data = files[name]
            self.assertLessEqual(len(data), budget)
            stream.write(data)
            stream.seek(0)
            return len(data)

        ftp.read_file.side_effect = read
        return ftp

    def test_archive_selects_unique_plate_and_reuses_reference_for_the_same_run(self):
        printer = self.printer({
            "ケース.3mf": archive({"Metadata/plate_1.gcode": SLICED.replace(b"number: 2", b"number: 10"),
                                "Metadata/plate_3.gcode": SLICED}),
            "別ケース.3mf": b"unrelated",
        })
        worker = AutomaticReference(self.output, "host", "serial", "code", None, threading.Event())
        worker.observe(self.progress)
        with patch("a1_mini_monitor.printer_reference.PrinterFiles", return_value=printer):
            worker.prepare(self.target)
            worker.prepare(self.target)
        printer.cwd.assert_called_once_with("/cache")
        self.assertEqual(printer.read_file.call_count, 1)
        view = model_reference.dashboard_view(self.output, self.progress)
        self.assertEqual((view["info"]["source"], view["info"]["plate"], view["layer"]), ("printer", 3, 2))
        self.assertIn("image_url", view)
        self.assertNotIn("run", view["info"])
        self.assertIsNone(model_reference.dashboard_view(self.output, {**self.progress, "_reference_run": "2" * 32}))
        self.assertIsNone(model_reference.dashboard_view(self.output, {**self.progress, "total": 20}))
        detail, image, source = model_reference.lookup(
            self.output, {"gcode_state": "RUNNING", "gcode_file": self.target.filename, "_reference_run": self.target.run,
                          "layer_num": 2, "total_layer_num": 2}, include_source=True)
        self.assertIn("0.4mm", detail)
        self.assertTrue(image.startswith(b"\x89PNG"))
        self.assertEqual(source, "G-code参照")

    def test_ambiguous_archive_needs_a_plate_number(self):
        ftp = self.printer({"ケース.3mf": archive({f"Metadata/plate_{p}.gcode": SLICED for p in (1, 2)})})
        with closing(download_reference(ftp, self.output, self.target, lambda: False)) as selected:
            with self.assertRaisesRegex(ValueError, "複数"):
                next(selected)
        exact = replace(self.target, filename="Metadata/plate_2.gcode")
        with closing(download_reference(ftp, self.output, exact, lambda: False)) as selected:
            self.assertEqual(next(selected)[1], 2)

    def test_project_without_gcode_falls_back_to_the_printers_extracted_plate(self):
        ftp = self.printer({"ケース.3mf": archive({"3D/3dmodel.model": b"<model/>"}),
                            "ケース_plate_1.gcode": SLICED.replace(b"number: 2", b"number: 10"),
                            "ケース_plate_3.gcode": SLICED, "他のケース_plate_1.gcode": SLICED})
        with closing(download_reference(ftp, self.output, self.target, lambda: False)) as selected:
            source, plate = next(selected)
            self.assertEqual(plate, 3)
            self.assertEqual(source.read(), SLICED)
        self.assertEqual(ftp.read_file.call_count, 3)

    def test_discard_an_index_when_the_job_changes_during_download(self):
        ftp = self.printer({"ケース_plate_3.gcode": SLICED})
        worker = AutomaticReference(self.output, "host", "serial", "code", None, threading.Event())
        worker.observe(self.progress)
        read = ftp.read_file.side_effect

        def change_job(*args):
            size = read(*args)
            worker.observe({**self.progress, "_reference_run": "2" * 32})
            return size

        ftp.read_file.side_effect = change_job
        with patch("a1_mini_monitor.printer_reference.PrinterFiles", return_value=ftp), self.assertRaises(InterruptedError):
            worker.prepare(self.target)
        self.assertFalse((self.output / model_reference.AUTO_DB).exists())

    def test_reconnect_reuses_or_rebuilds_the_automatic_reference(self):
        stop = threading.Event()
        worker = AutomaticReference(self.output, "host", "serial", "code", None, stop)
        prepared = threading.Event()
        worker.prepare = Mock(side_effect=lambda *_: prepared.set())
        worker.observe(self.progress)
        thread = threading.Thread(target=worker.run, daemon=True)
        thread.start()
        try:
            self.assertTrue(prepared.wait(1))
            prepared.clear()
            worker.observe(None)
            worker.observe(self.progress)
            self.assertTrue(prepared.wait(1))
            self.assertEqual(worker.prepare.call_count, 2)
        finally:
            stop.set()
            with worker.condition:
                worker.condition.notify_all()
            thread.join(2)
