"""Lifecycle, scheduling and settings of a single printer monitoring session."""
import ipaddress
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import asdict, replace
from datetime import datetime

from . import android_camera, anomalies, live_camera, model_reference
from .lan_codes import resolve
from .openai_inspection import api_key
from .private_files import save_json
from .preferences import Preferences, model_names, slack_url
from .print_events import PrintStart
from .printers import UNKNOWN, select
from .printer_link import PrinterLink
from .printer_reference import AutomaticReference
from .telemetry_history import TelemetryHistory


def inspection_delay(result, interval, elapsed, *, login_failed=False, recheck=None, now=None):
    """Rechecks keep their deadline. Start checks and transient failures retry sooner."""
    if recheck is not None:
        return max(0, recheck.due - (time.monotonic() if now is None else now))
    event = result["event"]
    if result.get("startup_check") or (event == "startup_wait" and not result.get("waiting_for_extrusion")):
        return 30
    if event == "quality_skip":
        return 600
    if login_failed or event in ("idle", "printer_error", "job_changed"):
        return 30
    return max(0, interval - elapsed)


class MonitorSession:
    def __init__(self, args, run_check, make_tls, check_login, interval, watch=None, camera=None, burst_size=8, *, additional=False):
        self.args = args
        self.run_check = run_check
        self.make_tls = make_tls
        self.check_login = check_login
        self.webhook = None
        self.prefs = Preferences(minutes=interval // 60, ai_enabled=not additional)
        self.models = model_names()
        self.next_check = None
        self.recheck_pending = False
        self.camera = camera
        self.burst_size = burst_size
        self.watch = watch
        self.event_status = ""
        self.live = None
        self.print_progress = None
        self.auto_reference = None
        self.settings_path = args.output / "printer.json"
        self.android_camera = android_camera.AndroidCamera(
            args.output, interface=os.getenv("A1_ANDROID_CAMERA_INTERFACE"))
        self.host = "" if additional else os.getenv("BAMBU_IP", "")
        self.serial = "" if additional else os.getenv("BAMBU_SERIAL", "")
        self.enabled = False
        if self.settings_path.exists():
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            self.host, self.serial = saved["host"], saved["serial"]
            self.enabled = saved.get("enabled", True)
            stored = saved.get("preferences", {})
            if "slack_transport" not in stored and (stored.get("slack_normal") or stored.get("slack_anomaly")):
                stored["slack_transport"] = "webhook"
            self.prefs = Preferences.parse(stored)
        # Validate the saved binding before letting another printer share the dashboard.
        if not isinstance(self.serial, str) or (self.serial and not re.fullmatch(r"[A-Za-z0-9]{1,64}", self.serial)):
            raise ValueError("保存済みプリンターのシリアル番号を確認してください。")
        select(self.serial, self.prefs.printer_model)
        self.lock = threading.Lock()
        self.history = TelemetryHistory(self.args.output, self.serial)
        self.history_views_lock = threading.Lock()
        self.history_views = {}
        self.history_log_version = None
        self.phase = "stopped"
        self.last = None
        self.error = ""
        self.stop_requested = threading.Event()
        self.wake_check = threading.Event()
        self.inspection_revision = 0

    @property
    def printer(self):
        return select(self.serial, self.prefs.printer_model)

    def summary(self, slot):
        with self.lock:
            job = self.print_progress or {}
            return {"slot": slot, "model": self.printer.name, "phase": self.phase,
                    "state": job.get("state"), "percent": job.get("percent")}

    def snapshot(self, *, view_camera=False):
        with self.lock:
            if view_camera and self.live:
                self.live.request_view()
            progress = self.print_progress
            public_progress = {k: v for k, v in progress.items() if k != "_reference_run"} if progress else None
            state = {
                "printer_model": self.printer.name,
                "camera_protocol": self.printer.camera,
                "monitor_only": self.printer.monitor_only,
                "print_progress": public_progress,
                "event_status": self.event_status,
                "phase": self.phase,
                "last": self.last,
                "error": self.error,
                "preview": self.live.snapshot() if self.live else None,
                "preferences": asdict(self.prefs),
                "next_check": self.next_check,
                "recheck_pending": self.recheck_pending,
                "auto_reference": self.auto_reference.snapshot() if self.auto_reference else None,
                "builtin_camera_configurable": self.settings_path.exists(),
            }
            if self.phase == "stopped":
                state.update(host=self.host, serial=self.serial, models=self.models)
            history = self.history
        state["preview_key"] = model_reference.preview_identity(self.args.output, progress)
        job = state["print_progress"] or {}
        now = int(time.time())
        state["history_id"] = history.id
        state["print_history"] = self.history_with_views(history.events(now))
        if not job.get("telemetry"):
            series = history.snapshot(now)
            latest = max((points[-1][0] for points in series.values() if points), default=None)
            if latest is not None:
                state["print_progress"] = {**job, "telemetry": {"historical": True, "updated_at": latest,
                                                               "history_end": now, "history": series}}
        if history.error:
            state["event_status"] = history.error
        return state

    def history_with_views(self, events):
        """Only cache visible photo IDs and invalidate misses when the log changes."""
        keys = {event["inspection"] for event in events if "inspection" in event}
        with self.history_views_lock:
            views = {key: self.history_views[key] for key in keys if key in self.history_views}
            try:
                if keys:
                    stat = (self.args.output / "checks.jsonl").stat()
                    version = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
                    if version != self.history_log_version:
                        views.clear()
                    missing = keys - views.keys()
                    if missing:
                        for record in anomalies.check_reports(self.args.output):
                            key = anomalies.inspection_photo_name(record)
                            if key in missing:
                                views[key] = anomalies.inspection_views(record)
                                missing.remove(key)
                                if not missing:
                                    break
                        views.update({key: [] for key in missing})
                    self.history_log_version = version
            except OSError:
                # A missing log must not hide or block the rest of the history.
                views.clear()
            self.history_views = views
        for event in events:
            if cameras := views.get(event.get("inspection")):
                event["camera_views"] = cameras
        return events

    def save_settings(self, host, serial, prefs, enabled):
        save_json(self.settings_path, {"host": host, "serial": serial,
                                       "preferences": asdict(prefs), "enabled": enabled})
        self.enabled = enabled

    def update_ai_detection(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("AI異常検知の設定を確認してください。")
        with self.lock:
            if self.phase in ("stopped", "stopping"):
                raise RuntimeError("監視中にAI異常検知を切り替えてください。")
            if enabled == self.prefs.ai_enabled:
                return
            prefs = replace(self.prefs, ai_enabled=enabled)
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs = prefs
            self.inspection_revision += 1
            self.next_check = None
            self.recheck_pending = False
            if not enabled:
                self.phase = "waiting"
                self.live.wake_samples()
            self.wake_check.set()

    def update_builtin_camera(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("内蔵カメラの設定を確認してください。")
        with self.lock:
            if not self.settings_path.exists():
                raise ValueError("先にプリンターの接続設定を保存してください。")
            previous = self.prefs.builtin_camera_enabled
            if previous == enabled:
                return
            prefs = replace(self.prefs, builtin_camera_enabled=enabled)
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs = prefs
            if self.live:
                self.live.set_enabled(enabled)
            if previous is False or not enabled:
                self.inspection_revision += 1
                self.next_check = None
                self.recheck_pending = False
                if self.phase == "checking" and not enabled:
                    self.phase = "waiting"
                self.wake_check.set()

    def notification_settings(self):
        with self.lock:
            return self.prefs, self.webhook

    def update_ai_settings(self, data):
        fields = ("minutes", "model", "blurry", "anomaly", "ai_provider", "api_model")
        with self.lock:
            if self.phase != "stopped":
                raise RuntimeError("画像判定の設定を変更するには、監視を停止してください。")
            prefs = Preferences.parse({**asdict(self.prefs), **{key: data[key] for key in fields if key in data}})
            if prefs.ai_provider == "openai" and (prefs.ai_enabled or data.get("api_key")):
                api_key(data.get("api_key", ""))
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs = prefs

    def update_slack_delivery(self, data):
        fields = ("slack_transport", "cool_bed_c")
        with self.lock:
            if self.phase != "stopped":
                raise RuntimeError("Slackの投稿方法や通知温度を変更するには、監視を停止してください。")
            prefs = Preferences.parse({**asdict(self.prefs), **{key: data[key] for key in fields if key in data}})
            entered = data.get("webhook", "")
            webhook = None
            if prefs.slack_transport == "webhook":
                serial = data.get("serial") or self.serial
                if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", serial):
                    raise ValueError("プリンター接続のシリアル番号を半角英数字で入力してください。")
                saved_url = slack_url(serial, entered)
                if serial.upper() == self.serial.upper():
                    webhook = saved_url
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs, self.webhook = prefs, webhook

    def update_notifications(self, selected):
        with self.lock:
            if not self.settings_path.exists() or not (self.host and self.serial):
                raise ValueError("監視画面で先にプリンター設定を保存してください。")
            prefs = Preferences.parse({**asdict(self.prefs), "notifications": selected})
            webhook = self.webhook
            if prefs.slack_transport == "webhook" and prefs.notifications and not webhook:
                webhook = slack_url(self.serial, "")
            self.save_settings(self.host, self.serial, prefs, self.enabled)
            self.prefs, self.webhook = prefs, webhook
            return prefs.notifications

    def maintain(self, shutdown):
        while not shutdown.is_set():
            with self.lock:
                resume = self.enabled and self.phase == "stopped"
                offline_history = self.history if self.phase == "stopped" else None
                data = {"host": self.host, "serial": self.serial, "code": ""}
            if offline_history is not None:
                offline_history.expire_saved()
            if resume:
                try:
                    self.start(data, automatic=True)
                except (OSError, RuntimeError, ValueError) as err:
                    with self.lock:
                        if self.phase == "stopped" and self.enabled:
                            self.error = str(err)
            shutdown.wait(30)

    def start(self, data, automatic=False):
        if not isinstance(data, dict):
            raise ValueError("接続情報を入力してください。")
        host, serial, code = (data.get(key) for key in ("host", "serial", "code"))
        try:
            host = str(ipaddress.ip_address(host.strip()))
        except (ValueError, AttributeError):
            raise ValueError("有効なIPアドレスを入力してください。") from None
        if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", serial.strip()):
            raise ValueError("シリアル番号を半角英数字で入力してください。")
        serial = serial.strip()
        with self.lock:
            if automatic and (not self.enabled or self.phase != "stopped"
                              or (host, serial) != (self.host, self.serial)):
                return
            if self.phase != "stopped":
                raise RuntimeError("監視がすでに動作しています。")
            prefs = data.get("preferences", asdict(self.prefs))
            if not isinstance(prefs, dict):
                raise ValueError("監視設定を確認してください。")
            prefs = Preferences.parse({"ai_enabled": self.prefs.ai_enabled, **prefs,
                                       "builtin_camera_enabled": self.prefs.builtin_camera_enabled})
            serial = serial.upper()
            previous = self.prefs.printer_model if serial == self.serial.upper() else ""
            printer = select(serial, data.get("printer_model", previous))
            prefs = replace(prefs, printer_model=printer.name if printer != UNKNOWN else "")
            webhook = None
            if prefs.slack_transport == "webhook" and prefs.notifications:
                webhook = slack_url(serial, data.get("webhook", ""))
            code = resolve(serial, code)
            if prefs.ai_provider == "openai" and (data.get("api_key") or
                    (prefs.ai_enabled and prefs.builtin_camera_enabled is not False)):
                api_key(data.get("api_key", ""))
            if not automatic:
                self.save_settings(host, serial, prefs, True)
            self.host, self.serial, self.prefs, self.webhook = host, serial, prefs, webhook
            if serial.upper() != self.history.printer:
                self.history = TelemetryHistory(self.args.output, serial)
            self.last, self.error, self.event_status = None, "", ""
            self.stop_requested.clear()
            self.phase = "checking"
            self.print_progress = None
            self.live = live_camera.LiveCamera(prefs.builtin_camera_enabled)
            threading.Thread(target=self._run, args=(host, serial, code, webhook), daemon=True).start()

    def stop(self, remember=True):
        with self.lock:
            if remember and self.enabled:
                self.save_settings(self.host, self.serial, self.prefs, False)
            if self.phase != "stopped":
                self.phase = "stopping"
                self.stop_requested.set()
                self.live.close()
                self.wake_check.set()

    def _run(self, host, serial, code, webhook):
        workers = []
        live = self.live
        link = PrinterLink() if self.watch else None
        guard = PrintStart()
        def set_progress(value):
            nonlocal guard
            with self.lock:
                previous = self.print_progress or {}
                current = value or {}
                previous_run = previous.get("_reference_run")
                current_run = current.get("_reference_run")
                if (current.get("state") in ("PREPARE", "RUNNING") and
                        (previous.get("state") in ("FINISH", "IDLE", "FAILED")
                         or previous_run and current_run and previous_run != current_run)):
                    guard = PrintStart()
                    self.wake_check.set()
                elif previous.get("layer") == 0 and (current.get("layer") or 0) > 0:
                    self.wake_check.set()
                elif guard.recheck and previous.get("state") == "PAUSE" and current.get("state") != "PAUSE":
                    self.wake_check.set()
                self.print_progress = value
                if self.auto_reference is not None:
                    self.auto_reference.observe(value)

        def event_status(message):
            with self.lock:
                self.event_status = message
        try:
            tls = self.make_tls()
            if self.camera:
                def open_frames(cancelled):
                    return self.camera(host, serial, code, tls, continuous=True, cancelled=cancelled,
                                       printer_model=self.prefs.printer_model)
                workers.append(threading.Thread(target=live.run, args=(open_frames,), daemon=True))
            if self.watch:
                automatic = AutomaticReference(self.args.output, host, serial, code, tls, self.stop_requested,
                                               bed_mm=self.printer.bed_mm)
                with self.lock:
                    self.auto_reference = automatic
                workers.append(threading.Thread(target=automatic.run, daemon=True))
                workers.append(threading.Thread(target=self.watch, args=(host, serial, code, tls, self.args.output,
                               self.prefs, webhook, self.stop_requested, event_status, live, set_progress, self.notification_settings, link, self.history), daemon=True))
            for worker in workers:
                worker.start()
            if self.stop_requested.is_set():
                return
            verify_codex = not getattr(self.args, "service", False) and self.prefs.ai_provider == "codex"
            while not self.stop_requested.is_set():
                start = time.monotonic()
                with self.lock:
                    if self.stop_requested.is_set():
                        break
                    prefs = self.prefs
                    revision = self.inspection_revision
                    inspect = prefs.ai_enabled and prefs.builtin_camera_enabled is not False
                    self.phase = "checking" if inspect else "waiting"
                    self.next_check = None
                    self.wake_check.clear()
                    current_guard = guard
                if not inspect:
                    self.wake_check.wait()
                    continue

                def inactive():
                    return (self.stop_requested.is_set() or current_guard is not guard
                            or revision != self.inspection_revision)

                login_error = None
                if verify_codex and not inactive():
                    try:
                        self.check_login()
                        verify_codex = False
                    except (OSError, RuntimeError, subprocess.SubprocessError) as err:
                        login_error = str(err)
                if inactive():
                    continue
                if login_error is not None:
                    result = {"time": datetime.now().astimezone().isoformat(timespec="seconds"),
                              "event": "analysis_error", "error": login_error}
                else:
                    result = self.run_check(host, serial, code, tls, self.args, prefs, webhook,
                                            inactive, frames=lambda: live.sample(self.burst_size, cancelled=inactive, timestamped=True),
                                            notification_settings=self.notification_settings, start_guard=current_guard, printer_link=link,
                                            paused_frames=lambda: live.sample(self.burst_size, paused=True, cancelled=inactive,
                                                                              timestamped=True),
                                            history=self.history, commit_lock=self.lock, android=self.android_camera)
                delay = inspection_delay(result, prefs.minutes * 60, time.monotonic() - start,
                                         login_failed=login_error is not None, recheck=current_guard.recheck)
                with self.lock:
                    if revision != self.inspection_revision or current_guard is not guard:
                        continue
                    if result["event"] != "recheck_wait":
                        self.last = result
                    self.recheck_pending = current_guard.recheck is not None
                    if not self.stop_requested.is_set():
                        self.phase = "waiting"
                        self.next_check = time.time() + delay
                self.wake_check.wait(delay)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
            with self.lock:
                self.error = str(err)
        finally:
            self.stop_requested.set()
            live.close()
            for worker in workers:
                worker.join()
            with self.lock:
                self.phase = "stopped"
                self.print_progress = None
                self.auto_reference = None
                self.next_check = None
                self.recheck_pending = False
