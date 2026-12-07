"""Run a fresh pushall/command exchange on the monitor's subscribed MQTT connection."""
import queue
import threading
import time

from .print_events import changed_job, job_fields


class PrinterLink:
    def __init__(self):
        self.condition = threading.Condition()
        self.client = None
        self.inbox = None
        self.mode = None
        self.revision = 0
        self.print_errors = {}
        self.job = {}

    def subscribed(self, client):
        with self.condition:
            self.client = client
            self.mode = None
            self.revision += 1
            self.print_errors.clear()
            self.job.clear()
            self.condition.notify_all()

    def receive(self, client, packet):
        with self.condition:
            if client is not self.client:
                return
            if packet.get("command") == "push_status":
                mode = packet.get("gcode_state")
                fields = job_fields(packet)
                different = changed_job(self.job, fields)
                if different or (mode and mode != self.mode):
                    self.revision += 1
                if different:
                    # Leave no valid ticket if the job changes on the expected PAUSE packet.
                    self.revision += 1
                    self.job.clear()
                self.mode = mode or self.mode
                self.job.update(fields)
                for key in ("print_error", "mc_print_error_code"):
                    if key in packet:
                        self.print_errors[key] = packet[key]
            if self.inbox is not None:
                self.inbox.put(packet)

    def disconnect(self, client):
        with self.condition:
            if client is self.client:
                self.client = None
                self.mode = None
                self.revision += 1
                if self.inbox is not None:
                    self.inbox.put(None)
                self.condition.notify_all()

    def pause_state(self, ticket):
        with self.condition:
            if self.client is None:
                return None
            if self.revision == ticket and self.mode == "PAUSE":
                return "blocked" if any(value not in (0, "0", None) for value in self.print_errors.values()) else "paused"
            if self.revision + 1 == ticket and self.mode == "RUNNING":
                return "pending"
            return None

    def publish_pause_or_resume(self, client, topic, payload, action, ticket, cancelled):
        # Inspect the latest subscribed state and queue the command under the same lock.
        with self.condition:
            if self.client is not client or cancelled():
                raise RuntimeError("監視またはプリンター接続が終了しました。")
            if action == "pause":
                if self.mode != "RUNNING":
                    raise RuntimeError("印刷中の状態を確認できません。")
                ticket = self.revision + 1
            elif self.pause_state(ticket) != "paused":
                raise RuntimeError("監視アプリが停止した状態、または本体エラーの解消を確認できません。")
            return client.publish(topic, payload, qos=1), ticket

    def exchange(self, request_report, on_packet, cancelled, timeout=20):
        deadline = time.monotonic() + timeout
        inbox = queue.Queue()
        with self.condition:
            while self.client is None:
                if cancelled():
                    raise RuntimeError("監視を終了しました。")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("MQTTの状態購読に接続できません。")
                self.condition.wait(min(remaining, 0.5))
            if self.inbox is not None:
                raise RuntimeError("別のプリンター状態確認を実行中です。")
            client = self.client
            self.inbox = inbox
        try:
            request_report(client)
            while time.monotonic() < deadline:
                if cancelled():
                    raise RuntimeError("監視を終了しました。")
                try:
                    packet = inbox.get(timeout=min(0.5, max(0, deadline - time.monotonic())))
                except queue.Empty:
                    continue
                with self.condition:
                    if packet is None or self.client is not client:
                        raise ConnectionError("MQTT接続が切れたため、応答を確認できません。")
                if on_packet(client, packet):
                    return
            raise TimeoutError("MQTTの状態または操作指示の応答を確認できません。")
        finally:
            with self.condition:
                self.inbox = None
