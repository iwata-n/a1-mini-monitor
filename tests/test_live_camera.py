import queue
import threading
import unittest

from a1_mini_monitor.live_camera import LiveCamera


class LiveCameraTests(unittest.TestCase):
    def test_shared_feed_continues_between_samples_and_closes_on_finish(self):
        camera = LiveCamera()
        source = queue.Queue()
        opened = threading.Event()
        released = threading.Event()
        opens = []
        def stream(cancelled):
            opens.append(True)
            opened.set()
            try:
                while not cancelled():
                    try:
                        yield source.get(timeout=0.05)
                    except queue.Empty:
                        pass
            finally:
                released.set()
        worker = threading.Thread(target=camera.run, args=(stream,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(camera.close)
        self.assertFalse(opened.is_set())
        camera.set_printer_state("RUNNING")
        self.assertTrue(opened.wait(1))
        path = camera.url
        a, b = camera.frames(path), camera.frames(path)
        for i in range(1, 12):
            if i == 3:
                camera.set_printer_state("PAUSE")
                self.assertEqual(list(camera.sample(1)), [])
            if i == 8:
                camera.set_printer_state("RUNNING")
            source.put(bytes([i]))
            with camera.condition:
                self.assertTrue(camera.condition.wait_for(lambda: camera.sequence == i, 1))
            self.assertEqual(next(a), bytes([i]))
        self.assertEqual(next(b), bytes([11]))  # Slow viewers get the latest frame.
        self.assertEqual(len(opens), 1)
        camera.set_printer_state("FINISH")
        self.assertTrue(released.wait(1))
        self.assertEqual(camera.snapshot(), {"state":"waiting"})
        self.assertEqual(list(a), [])
        self.assertEqual(list(b), [])
        camera.set_printer_state("PAUSE")
        self.assertTrue(camera.running)
        self.assertNotEqual(camera.url, path)

    def test_ai_sample_uses_only_fresh_frames_and_has_a_limit(self):
        camera = LiveCamera()
        camera.set_printer_state("RUNNING")
        with camera.condition:
            camera.photo, camera.sequence = b"old", 1
        # Publish a new frame after the sampler enters the condition wait.
        waiting = threading.Event()
        original = camera.condition.wait
        def wait(timeout=None):
            waiting.set()
            return original(timeout)
        camera.condition.wait = wait
        result = []
        reader = threading.Thread(target=lambda: result.extend(camera.sample(1)), daemon=True)
        reader.start()
        try:
            self.assertTrue(waiting.wait(1))
            with camera.condition:
                camera.photo, camera.sequence = b"fresh", 2
                camera.condition.notify_all()
            reader.join(1)
            self.assertEqual(result, [b"fresh"])
        finally:
            camera.close()

    def test_paused_sample_does_not_reuse_frames_or_cross_resume(self):
        camera = LiveCamera()
        camera.set_printer_state("PAUSE")
        with camera.condition:
            camera.photo, camera.sequence = b"before-recheck", 1
        waiting = threading.Event()
        original = camera.condition.wait

        def wait(timeout=None):
            waiting.set()
            return original(timeout)

        camera.condition.wait = wait
        frames = []
        reader = threading.Thread(target=lambda: frames.extend(camera.sample(2, paused=True)), daemon=True)
        reader.start()
        try:
            self.assertTrue(waiting.wait(1))
            waiting.clear()
            with camera.condition:
                camera.photo, camera.sequence = b"after-recheck", 2
                camera.condition.notify_all()
            self.assertTrue(waiting.wait(1))
            camera.set_printer_state("RUNNING")
            reader.join(1)
            self.assertEqual(frames, [b"after-recheck"])
        finally:
            camera.close()
