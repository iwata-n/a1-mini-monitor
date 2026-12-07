import json
from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from a1_mini_monitor.anomalies import evidence, find_inspection, gallery, inspection_file


class EvidenceTests(unittest.TestCase):
    def test_inspection_details_use_photo_id_or_unambiguous_legacy_event(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            check = {"time": "2026-12-06T08:00:00+09:00", "event": "inspection", "verdict": "unclear",
                     "recheck": True, "photo": "20261206-080002-000001.jpg", "reason": "ヘッドで見えない"}
            later = {**check, "time": "2026-12-06T08:10:00+09:00", "photo": "20261206-081002-000001.jpg",
                     "reason": "暗くて見えない"}
            log = output / "checks.jsonl"
            log.write_text("\n".join(map(json.dumps, (check, later))) + "\n")
            t = int(datetime.fromisoformat(check["time"]).timestamp())
            self.assertEqual(find_inspection(output, {"kind": "recheck_unclear", "time": t + 24}), check)
            self.assertIsNone(find_inspection(output, {"kind": "anomaly", "time": t + 24}))
            self.assertEqual(find_inspection(output, {"kind": "recheck_unclear", "time": t + 24,
                                                      "inspection": check["photo"]}), check)
            with log.open("a") as stream:
                print(json.dumps({**check, "time": "2026-12-06T08:00:00+09:00",
                                  "photo": "20261206-080003-000001.jpg"}), file=stream)
            self.assertIsNone(find_inspection(output, {"kind": "recheck_unclear", "time": t + 24}))
            self.assertIsNone(inspection_file(output, {**check, "photo": "../" + check["photo"]}))

    def test_archive_includes_new_and_legacy_detections_only(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            self.assertIn("まだありません", gallery(output))
            archive = output / "anomalies"
            archive.mkdir()
            names = [f"20261125-09000{i}-123456.jpg" for i in range(4)]
            for parent, name in zip([output, output, archive, archive], names):
                (parent / name).write_bytes(b"frame")
            records = [
                {"event": "inspection", "verdict": "suspect", "photo": names[0], "reason": "<legacy>"},
                {"event": "inspection", "verdict": "ok", "photo": names[1]},
                {"event": "inspection", "verdict": "suspect", "photo": "anomalies/" + names[2]},
                {"event": "inspection", "verdict": "suspect", "photo": "../" + names[1]},
            ]
            (output / "checks.jsonl").write_text("\n".join(map(json.dumps, records)) + "\n{")
            self.assertEqual(set(evidence(output)), {names[0], names[2], names[3]})
            page = gallery(output)
            self.assertNotIn(names[1], page)
            self.assertIn("&lt;legacy&gt;", page)
            self.assertLess(page.index(names[3]), page.index(names[0]))
