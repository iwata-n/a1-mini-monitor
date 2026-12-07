"""One native-rate camera stream shared by Web viewers and scheduled inspections."""
import threading
import time
from uuid import uuid4


class LiveCamera:
    def __init__(self):
        self.condition = threading.Condition()
        self.camera_access = threading.Lock()
        self.running = False
        self.inspection_run = None
        self.paused_run = None
        self.closed = False
        self.url = None
        self.photo = None
        self.sequence = 0
        self.received_at = None
        self.error = ""

    def set_printer_state(self, state):
        running = state in ("PREPARE", "RUNNING", "PAUSE")
        with self.condition:
            if self.closed:
                return
            # A pause ends an inspection burst without disconnecting live viewers.
            sampling = state in ("PREPARE", "RUNNING")
            if (self.inspection_run is not None) != sampling:
                self.inspection_run = object() if sampling else None
                self.condition.notify_all()
            if (self.paused_run is not None) != (state == "PAUSE"):
                self.paused_run = object() if state == "PAUSE" else None
                self.condition.notify_all()
            if self.running == running:
                return
            self.running = running
            self.url = "/camera/" + uuid4().hex if running else None
            self.photo = None
            self.error = ""
            self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.running = False
            self.url = self.photo = None
            self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            if self.photo is not None:
                return {"state": "ready", "url": self.url, "time": self.received_at}
            if self.error:
                return {"state": "error", "error": self.error}
            return {"state": "connecting" if self.running else "waiting"}

    def run(self, open_frames):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.running or self.closed)
                if self.closed:
                    return
                url = self.url
            def cancelled():
                with self.condition:
                    return self.url != url
            try:
                with self.camera_access:
                    if cancelled():
                        continue
                    for frame in open_frames(cancelled):
                        with self.condition:
                            if self.url != url:
                                break
                            self.photo = frame
                            self.received_at = round(time.time() * 1000)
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
               cancelled=lambda: False):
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
            count += 1
            yield frame

    def sample(self, limit, *, paused=False, cancelled=lambda: False):
        # Collect distinct new frames inside this inspection's capture window.
        deadline = time.monotonic() + 35
        with self.condition:
            self.condition.wait_for(lambda: self.running or self.closed or cancelled(), timeout=35)
            run = self.paused_run if paused else self.inspection_run
            if run is None or self.closed or cancelled():
                return
            url, after = self.url, self.sequence
        yield from self.frames(url, limit=limit, deadline=deadline, after=after,
                               inspection_run=run, paused=paused, cancelled=cancelled)
