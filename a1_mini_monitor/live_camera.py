"""One native-rate camera stream shared by viewers, inspections and completion photos."""
import threading
import time
from contextlib import closing, contextmanager
from uuid import uuid4


VIEW_LEASE = 6
CAPTURE_TIMEOUT = 35
VIEW_STATUS_PATH = "/status?camera=1"
SETTINGS_PATH = "/builtin-camera"
PRINT_STATES = ("PREPARE", "RUNNING", "PAUSE")
IDLE_STATES = ("FINISH", "IDLE")


class LiveCamera:
    def __init__(self, enabled=None):
        self.condition = threading.Condition()
        self.enabled = enabled
        self.printer_state = None
        self.view_until = 0
        self.finish_capture = None
        self.photo_revision = 0
        self.inspection_run = None
        self.paused_run = None
        self.closed = False
        self.url = None
        self.photo = None
        self.sequence = 0
        self.received_at = None
        self.frame_time = None
        self.error = ""

    @property
    def running(self):
        return self.url is not None

    def _view_requested(self):
        return not self.closed and self.enabled is not False and (
            self.printer_state in PRINT_STATES or
            (self.enabled is True and self.printer_state in IDLE_STATES
             and time.monotonic() < self.view_until))

    def _refresh(self):
        running = self._view_requested() or (
            not self.closed and self.enabled is not False and self.finish_capture is not None
            and self.printer_state in IDLE_STATES)
        if self.running != running:
            self.url = "/camera/" + uuid4().hex if running else None
            self.photo = None
            self.received_at = None
            self.frame_time = None
            self.error = ""
            self.condition.notify_all()

    def request_view(self):
        # A visible dashboard renews the idle stream through its status polls.
        with self.condition:
            if self.enabled is True:
                self._refresh()
                self.view_until = time.monotonic() + VIEW_LEASE
                self._refresh()

    def view_active(self, url):
        with self.condition:
            self._refresh()
            return self.url == url and self._view_requested()

    def set_enabled(self, enabled):
        with self.condition:
            if enabled == self.enabled:
                return
            self.enabled = enabled
            if not enabled:
                self.view_until = 0
                self.finish_capture = None
                self.photo_revision += 1
            self._refresh()
            self.condition.notify_all()

    def finish_photo_revision(self):
        with self.condition:
            return None if self.enabled is False else self.photo_revision

    def set_printer_state(self, state):
        with self.condition:
            if self.closed:
                return
            self.printer_state = state
            if state not in IDLE_STATES:
                self.finish_capture = None
            if state is None:
                self.view_until = 0
            # A pause ends an inspection burst without disconnecting live viewers.
            sampling = state in ("PREPARE", "RUNNING")
            if (self.inspection_run is not None) != sampling:
                self.inspection_run = object() if sampling else None
                self.condition.notify_all()
            if (self.paused_run is not None) != (state == "PAUSE"):
                self.paused_run = object() if state == "PAUSE" else None
                self.condition.notify_all()
            self._refresh()

    def close(self):
        with self.condition:
            self.closed = True
            self._refresh()
            self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            self._refresh()
            if self.enabled is False:
                return {"state": "off"}
            if not self._view_requested():
                return {"state": "offline" if self.enabled is True and self.printer_state is None
                        and not self.closed else "waiting"}
            if self.photo is not None:
                return {"state": "ready", "url": self.url, "time": self.received_at}
            if self.error:
                return {"state": "error", "error": self.error}
            return {"state": "connecting"}

    def run(self, open_frames):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.running or self.closed)
                if self.closed:
                    return
                url = self.url
            def cancelled():
                with self.condition:
                    self._refresh()
                    return self.url != url
            try:
                if cancelled():
                    continue
                with closing(open_frames(cancelled)) as frames:
                    for frame in frames:
                        with self.condition:
                            if cancelled():
                                break
                            self.photo = frame
                            self.received_at = round(time.time() * 1000)
                            self.frame_time = time.monotonic()
                            self.sequence += 1
                            self.error = ""
                            self.condition.notify_all()
                error = "カメラ接続が終了しました。再接続しています。"
            except (OSError, EOFError, ValueError, RuntimeError) as err:
                error = str(err)
            with self.condition:
                if self.url == url:
                    self.photo = None
                    self.error = error
                    self.condition.notify_all()
                    self.condition.wait_for(lambda: self.url != url, timeout=1)

    def wake_samples(self):
        with self.condition:
            self.condition.notify_all()

    def frames(self, url, *, limit=None, deadline=None, after=-1, inspection_run=None, paused=False,
               cancelled=lambda: False, timestamped=False):
        count = 0
        while limit is None or count < limit:
            with self.condition:
                timeout = None if deadline is None else max(0, deadline - time.monotonic())
                def ended():
                    run = self.paused_run if paused else self.inspection_run
                    return cancelled() or self.url != url or self.closed or (
                        inspection_run is not None and inspection_run is not run)
                changed = self.condition.wait_for(lambda: ended() or
                        (self.photo is not None and self.sequence > after), timeout)
                if not changed or ended():
                    return
                frame, after = self.photo, self.sequence
                received_at = self.frame_time
            count += 1
            yield (frame, received_at) if timestamped else frame

    def sample(self, limit, *, paused=False, cancelled=lambda: False, timestamped=False):
        # Collect distinct new frames inside this inspection's capture window.
        deadline = time.monotonic() + CAPTURE_TIMEOUT
        with self.condition:
            self.condition.wait_for(lambda: self.running or self.closed or self.enabled is False
                                    or cancelled(), timeout=CAPTURE_TIMEOUT)
            run = self.paused_run if paused else self.inspection_run
            if run is None or not self.running or self.enabled is False or cancelled():
                return
            url, after = self.url, self.sequence
        yield from self.frames(url, limit=limit, deadline=deadline, after=after,
                               inspection_run=run, paused=paused, cancelled=cancelled, timestamped=timestamped)

    @contextmanager
    def finish_frames(self, cancelled):
        with self.condition:
            if self.enabled is False or self.closed or self.printer_state not in IDLE_STATES or cancelled():
                raise OSError("完了写真を取得できる状態ではありません。")
            capture = self.finish_capture = object()
            self._refresh()
            url, after = self.url, self.sequence
        try:
            yield self.frames(url, deadline=time.monotonic() + CAPTURE_TIMEOUT, after=after,
                              cancelled=lambda: self.finish_capture is not capture or cancelled())
        finally:
            with self.condition:
                if self.finish_capture is capture:
                    self.finish_capture = None
                    self._refresh()
