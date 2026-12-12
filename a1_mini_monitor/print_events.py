"""Track one printer's print completion, cooling and active AMS slot."""
import http.client
import json
import math
import os
import re
import time
from datetime import datetime, timedelta
from uuid import uuid4

from .preferences import post_text
from .printers import select
from .printer_telemetry import (AMS_3P_BASE, AMS_3P_ID, AMS_3P_SLOTS, PrinterTelemetry, colour_name,
                                integer, mapping, objects)
from .slack_bot import deliver_bot


def source(report):
    tray = integer(mapping(report.get("ams")).get("tray_now"))
    if tray in range(AMS_3P_BASE, AMS_3P_BASE + AMS_3P_SLOTS):
        return f"スロット{tray - AMS_3P_BASE + 1}"
    if tray is not None and 0 <= tray < 4:
        return f"スロット{tray + 1}"
    if tray == 254:
        return "外部スプール"
    return None


def filament_info(report):
    ams = mapping(report.get("ams"))
    active = integer(ams.get("tray_now"))
    if active == 254:
        tray = mapping(report.get("vt_tray"))
    elif active in range(AMS_3P_BASE, AMS_3P_BASE + AMS_3P_SLOTS):
        tray = next((t for unit in objects(ams.get("ams")) if integer(unit.get("id")) == AMS_3P_ID
                     for t in objects(unit.get("tray")) if integer(t.get("id")) == active - AMS_3P_BASE), {})
    elif active in range(4):
        tray = next((t for unit in objects(ams.get("ams")) if integer(unit.get("id", 0)) == 0
                     for t in objects(unit.get("tray")) if integer(t.get("id")) == active), {})
    else:
        return {}
    return {k: v for k, v in (("colour", colour_name(tray.get("tray_color"))),
                              ("material", tray.get("tray_type"))) if isinstance(v, str) and v.strip()}


def progress(report, last_source=None, filament=None, *, feeder_label="AMS Lite"):
    layer = integer(report.get("layer_num"))
    total = integer(report.get("total_layer_num"))
    minutes = integer(report.get("mc_remaining_time"))
    remaining = "不明" if minutes is None else f"{minutes}分"
    if minutes == 0 and report.get("gcode_state") == "RUNNING":
        remaining = "1分未満"
    feeder = source(report)
    if last_source:
        feeder = "最終使用 " + last_source
    if not feeder:
        feeder = "未装填" if integer(mapping(report.get("ams")).get("tray_now")) == 255 else "不明"
    if filament is None:
        filament = filament_info(report)
    description = " ".join(filament[k] for k in ("colour", "material") if filament.get(k))
    if description:
        feeder += "（" + description + "）"
    filename = str(report.get("gcode_file") or "").rsplit("/", 1)[-1]
    name = " ".join(str(report.get("subtask_name") or filename or "不明").split())
    percent = integer(report.get("mc_percent"))
    percent_text = f"{percent}%" if percent is not None and percent <= 100 else "不明"
    return f"ジョブ {name} · 進捗 {percent_text}\n層 {layer if layer is not None else '不明'}／{total or '不明'} · 残り {remaining} · {feeder_label} {feeder}"


def temperature(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and 0 < number <= 130 else None
    except (TypeError, ValueError):
        return None


def job_fields(report):
    fields = ("subtask_id", "task_id", "gcode_start_time", "subtask_name", "gcode_file")
    return {k: str(report[k]) for k in fields if str(report.get(k) or "") not in ("", "0", "-1")}


def changed_job(previous, current):
    # FINISH can omit IDs or clear the filename while retaining the same task.
    for key in ("subtask_id", "task_id", "gcode_start_time", "subtask_name", "gcode_file"):
        if key in previous and key in current and previous[key] != current[key]:
            return True
    return False


def before_layers(report):
    layer = integer(report.get("layer_num"))
    return (report.get("gcode_state") == "PREPARE"
            or (report.get("gcode_state") == "RUNNING" and layer == 0))


class PrintRunTracker:
    """Identify each run before its telemetry fans out to inspection and event workers."""
    def __init__(self, output, serial):
        self.directory = output / "slack-threads"
        self.path = self.directory / (serial.upper() + ".json")
        self.state = None

    def observe(self, patch):
        if self.state is None:
            saved = json.loads(self.path.read_text()) if self.path.exists() else {}
            if not isinstance(saved, dict) or (saved and (
                    not re.fullmatch(r"[0-9a-f]{32}", str(saved.get("id")))
                    or not isinstance(saved.get("job"), dict) or not isinstance(saved.get("ended"), bool))):
                raise ValueError("保存した印刷ジョブの形式が不正です。")
            self.state = saved
        previous = self.state
        mode = patch.get("gcode_state")
        active = mode in ("RUNNING", "PREPARE", "PAUSE")
        terminal = mode in ("FINISH", "IDLE", "FAILED")
        fields = job_fields(patch)
        if not previous and not (active or terminal):
            return None
        in_print = active or (mode is None and previous and not previous["ended"])
        if not previous or (active and previous["ended"]) or (in_print and changed_job(previous["job"], fields)):
            state = {"id": uuid4().hex, "job": fields, "ended": terminal}
        else:
            state = {**previous, "job": previous["job"] | fields, "ended": terminal or previous["ended"]}
        if state != previous:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            tmp.replace(self.path)
            self.state = state
        return self.directory / (state["id"] + ".ts")


class PrintStart:
    """Keep startup observations within one monitored print, including across a pause."""
    def __init__(self):
        self.job = {}
        self.clear = self.deposited = self.stop_sent = False
        self.entered_layers = False
        self.recheck = None

    def observe(self, report):
        state = report["gcode_state"]
        job = job_fields(report)
        finished = state in ("IDLE", "FINISH", "FAILED")
        if finished or changed_job(self.job, job):
            self.job.clear()
            self.clear = self.deposited = self.stop_sent = self.entered_layers = False
        if finished:
            return
        self.job.update(job)
        if state == "RUNNING" and (integer(report.get("layer_num")) or 0) > 0:
            self.entered_layers = True


class PrintProgress:
    """Merge MQTT deltas for the current job, keeping the ETA tied to a time report."""
    def __init__(self, history=None, *, rack=False):
        self.job = {}
        self.values = {}
        self.instruments = PrinterTelemetry(history, rack=rack)
        self.reported_mode = None
        self.has_run = self.paused = False

    def update(self, patch, received):
        job = job_fields(patch)
        previous = self.values.copy()
        old_state = self.values.get("state")
        state = patch.get("gcode_state", old_state)
        switched = changed_job(self.job, job)
        if switched or (old_state in ("IDLE", "FAILED", "FINISH") and state in ("PREPARE", "RUNNING", "PAUSE")):
            self.job = {}
            self.values = {}
        self.job.update(job)
        self.values["state"] = state
        if state in ("IDLE", "FAILED"):
            self.values = {"state": state}
        else:
            if "mc_percent" in patch:
                percent = integer(patch["mc_percent"])
                self.values["percent"] = percent if percent in range(101) else None
            for field in ("subtask_name", "gcode_file"):
                if field in self.job:
                    self.values[field] = self.job[field]
            for field, key in (("layer_num", "layer"), ("total_layer_num", "total")):
                if field in patch:
                    value = integer(patch[field])
                    self.values[key] = value if key == "layer" else value or None
            if state != "RUNNING":
                self.values.pop("eta", None)
                self.values.pop("remaining_minutes", None)
            elif "mc_remaining_time" in patch:
                minutes = integer(patch["mc_remaining_time"])
                eta = None
                if minutes is not None:
                    try:
                        eta = (received + timedelta(minutes=minutes)).isoformat(timespec="seconds")
                    except OverflowError:
                        minutes = None
                self.values.update(remaining_minutes=minutes, eta=eta)
        result = self.values.copy()
        kind = self._event(patch.get("gcode_state"), switched)
        if kind:
            details = result if switched else previous | result
            self.instruments.history.record_event(int(received.timestamp()), kind, details.get("layer"), details.get("total"))
        telemetry = self.instruments.update(patch, received)
        if telemetry is not None:
            result["telemetry"] = telemetry
        return result

    def _event(self, mode, switched):
        if switched:
            self.has_run = self.paused = False
        if mode not in ("PREPARE", "RUNNING", "PAUSE", "FINISH", "FAILED", "IDLE"):
            return None
        previous, self.reported_mode = self.reported_mode, mode
        if mode == "PAUSE":
            kind = "pause" if previous in ("PREPARE", "RUNNING") and not (self.paused or switched) else None
            self.paused = True
            return kind
        if mode == "RUNNING":
            kind = None
            if self.paused:
                kind = "resume"
            elif previous is not None and not self.has_run:
                kind = "start"
            self.has_run, self.paused = True, False
            return kind
        if mode in ("FINISH", "FAILED", "IDLE"):
            self.has_run = self.paused = False
            if previous in ("PREPARE", "RUNNING", "PAUSE") and not switched:
                return {"FINISH": "finish", "FAILED": "failed", "IDLE": "idle"}[mode]
        return None


class PrintEvents:
    def __init__(self, output, serial, prefs, webhook, capture, cancelled, status, *, photo_revision=lambda: 0):
        self.output = output
        self.path = output / ("events-" + serial.upper() + ".json")
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.printer = select(serial, prefs.printer_model)
        self.prefs, self.webhook = prefs, webhook
        self.capture, self.cancelled, self.status = capture, cancelled, status
        self.photo_revision = photo_revision
        self.retry_after = 0
        self.thread_file = None

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False))
        os.replace(tmp, self.path)

    def notify(self, title, stamp, body, photo=None, photo_cancelled=lambda: False):
        if photo is not None and photo_cancelled():
            photo = None
        message = f"{self.printer.name} · {title}\n{stamp}\n{body}"
        entry = {"event": title, "time": stamp, "body": body}
        try:
            if self.prefs.slack_transport == "bot":
                entry["permalink"] = deliver_bot(message, photo, self.cancelled, thread_file=self.thread_file,
                                                  photo_cancelled=photo_cancelled)
            else:
                post_text(self.webhook, message)
            self.status(title + "をSlackに投稿しました。")
        except (OSError, http.client.HTTPException, RuntimeError, ValueError) as err:
            entry["error"] = str(err)
            self.status(title + "のSlack投稿を確認できませんでした。" + str(err))
        if photo is not None and not photo_cancelled():
            entry["photo"] = photo.name
        with (self.output / "events.jsonl").open("a") as log:
            print(json.dumps(entry, ensure_ascii=False), file=log)

    def observe(self, report, stamp=None):
        if self.cancelled():
            return
        stamp = stamp or datetime.now().astimezone().isoformat(timespec="seconds")
        self.thread_file = report.get("_slack_thread")
        mode = report.get("gcode_state")
        identity = job_fields(report)
        s = self.state
        previous = s.get("job", {})
        if isinstance(previous, str):
            key, _, value = previous.partition("=")
            previous = {key: value} if value else {}
        different = changed_job(previous, identity)
        if mode in ("RUNNING", "PAUSE", "PREPARE"):
            if not s or s.get("finished") or different:
                self.state = s = {"job": identity, "slot": None, "finished": False}
                self.retry_after = 0
                self.save()
            elif previous | identity != previous:
                s["job"] = previous | identity
                self.save()
            slot = source(report)
            if slot:
                switched = slot != s["slot"]
                event = "slot_change" if s["slot"] else "slot_first"
                info = ({} if switched else s.get("filament", {})) | filament_info(report)
                if switched or info != s.get("filament", {}):
                    s.update(slot=slot, filament=info)
                    self.save()
                if switched and event in self.prefs.notifications:
                    self.notify("フィラメント使用先", stamp, progress(report, filament=info, feeder_label=self.printer.feeder_label))
            return
        if not s:
            return
        if (mode in ("FAILED", "IDLE") and not s["finished"]) or (mode == "FINISH" and different):
            self.state = {}
            self.save()
            return
        if mode == "FINISH" and not s["finished"]:
            finish_report = {**report, **previous, **identity}
            s.update(finished=True, finish_time=stamp, details=progress(
                         finish_report, s["slot"], s.get("filament"), feeder_label=self.printer.feeder_label),
                     finish_attempted="finish" not in self.prefs.notifications,
                     photo="finish-" + uuid4().hex + ".jpg")
            self.save()
        if not s["finished"] or mode not in ("FINISH", "IDLE"):
            return
        if not s.get("finish_attempted") and "finish" not in self.prefs.notifications:
            s["finish_attempted"] = True
            self.save()
        if not s.get("finish_attempted"):
            self.notify_finish(s)
        bed = temperature(report.get("bed_temper"))
        target = report.get("bed_target_temper")
        if (not s.get("cool_attempted") and bed is not None and bed <= self.prefs.cool_bed_c
                and isinstance(target, (int, float)) and 0 <= target <= self.prefs.cool_bed_c
                and not self.cancelled()):
            s["cool_attempted"] = True
            self.save()
            if "cool" in self.prefs.notifications:
                self.notify("ベッド冷却完了", stamp, f"ベッド実測 {bed:.1f}°C（通知設定 {self.prefs.cool_bed_c}°C）\n" + s["details"])

    def notify_finish(self, state):
        revision = self.photo_revision()

        def photo_cancelled():
            return self.photo_revision() != revision

        photo = None
        if revision is not None and self.prefs.slack_transport == "bot":
            if time.monotonic() < self.retry_after:
                return
            path = self.output / state["photo"]
            try:
                if not path.exists():
                    blob = self.capture(photo_cancelled)
                    if not photo_cancelled() and not self.cancelled():
                        temp = path.with_suffix(".tmp")
                        temp.write_bytes(blob)
                        os.replace(temp, path)
                photo = path
            except (OSError, RuntimeError, EOFError, ValueError) as err:
                if not photo_cancelled():
                    self.retry_after = time.monotonic() + 15
                    self.status("完了写真を再取得します。" + str(err))
                    return
        if self.cancelled():
            return
        # Mark before contacting Slack; an ambiguous response must not duplicate the post.
        state["finish_attempted"] = True
        self.save()
        self.notify("印刷完了", state["finish_time"], state["details"], photo, photo_cancelled)
