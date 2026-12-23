"""Queue configuration and saturation tests without Tk or audio devices."""
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from queue import Queue

from media._ffmpeg import Stream


class TrackedImage:
    def __init__(self, timestamp):
        self.timestamp = timestamp
        self.closed = False

    def close(self):
        self.closed = True


class QueueConfigurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise unittest.SkipTest("ffmpeg is required to generate test media")
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.path = Path(cls.directory.name) / "queues.mp4"
        subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=32x32:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "3", "-c:v", "mpeg4", "-g", "10",
            "-c:a", "aac", "-ac", "2", str(cls.path),
        ], check=True, timeout=20)

    def make_stream(self):
        stream = Stream(str(self.path))
        self.addCleanup(stream.close)
        return stream

    def test_default_and_explicit_queue_capacities(self):
        defaults = self.make_stream()
        defaults.load(audio=0, video=0, block=False)
        self.assertEqual(defaults.loader["audio_queue_min"], 8)
        self.assertEqual(defaults.loader["audio_queue_max"], 24)
        self.assertEqual(defaults.loader["video_queue_min"], 2)
        self.assertEqual(defaults.loader["video_queue_max"], 4)
        self.assertEqual(defaults._audioQ.maxsize, 24)
        self.assertEqual(defaults._videoQ.maxsize, 4)

        custom = self.make_stream()
        custom.load(audio=0, video=0, block=False,
                    audio_queue_min=3, audio_queue_max=7,
                    video_queue_min=1, video_queue_max=2)
        self.assertEqual(custom.loader["audio_queue_min"], 3)
        self.assertEqual(custom._audioQ.maxsize, 7)
        self.assertEqual(custom.loader["video_queue_min"], 1)
        self.assertEqual(custom._videoQ.maxsize, 2)

    def test_legacy_queue_options_still_apply_to_both_tracks(self):
        stream = self.make_stream()
        stream.load(audio=0, video=0, queue_min=1, queue_max=2, block=False)
        self.assertEqual((stream.loader["audio_queue_min"], stream._audioQ.maxsize), (1, 2))
        self.assertEqual((stream.loader["video_queue_min"], stream._videoQ.maxsize), (1, 2))

    def test_partial_legacy_queue_options_keep_the_old_companion_defaults(self):
        min_only = self.make_stream()
        min_only.load(video=0, queue_min=10, block=False)
        self.assertEqual(min_only.loader["video_queue_min"], 10)
        self.assertEqual(min_only._videoQ.maxsize, 300)

        max_only = self.make_stream()
        max_only.load(video=0, queue_max=2, block=False)
        self.assertTrue(max_only._buffer_ready.wait(3))
        self.assertEqual(max_only.loader["video_queue_min"], 100)
        self.assertEqual(max_only._videoQ.maxsize, 2)
        self.assertTrue(max_only.loader["loaded"])

    def test_full_video_queue_can_release_av_startup_before_audio_minimum(self):
        stream = self.make_stream()
        stream.load(audio=0, video=0, audio_queue_min=24, audio_queue_max=24,
                    video_queue_min=1, video_queue_max=1)
        self.assertTrue(stream.loader["loaded"])
        self.assertEqual(stream._videoQ.qsize(), 1)
        self.assertLess(stream._audioQ.qsize(), 24)

    def test_queue_limits_require_positive_values_and_valid_ranges(self):
        for options in (
            {"video_queue_min": 0},
            {"audio_queue_max": -1},
            {"video_queue_min": 5, "video_queue_max": 4},
        ):
            with self.subTest(options=options):
                stream = self.make_stream()
                with self.assertRaises(ValueError):
                    stream.load(video=0, block=False, **options)

    def test_video_queue_drops_oldest_only_after_renderer_starts(self):
        stream = self.make_stream()
        images = []

        def convert(frame):
            image = TrackedImage(frame.time)
            images.append(image)
            return frame.time, image

        stream.loader["video_processor"] = [convert]
        stream.load(video=0, queue_min=1, queue_max=2)
        queue = stream._videoQ
        deadline = time.monotonic() + 3
        while not queue.full() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(queue.full(), "video decoder did not reach its bounded queue")
        first_items = list(queue.queue)
        self.assertEqual([item[0] for item in first_items], [0.0, 0.1])
        self.assertFalse(any(image.closed for image in images[:2]))

        stream.mark_video_consumer_started()
        stream.loader["thread"].join(5)
        self.assertFalse(stream.loader["thread"].is_alive())
        remaining = list(queue.queue)
        self.assertEqual(len(remaining), 2)
        self.assertGreater(remaining[0][0], first_items[0][0])
        self.assertTrue(all(image.closed for image in images[:-2]))
        self.assertTrue(all(not image.closed for image in images[-2:]))

    def test_audio_queue_backpressures_without_dropping_samples(self):
        stream = self.make_stream()
        stream.loader["audio"] = 0
        stream.loader["audio_queue_min"] = 1
        stream.loader["audio_queue_max"] = 1
        stream._audioQ = Queue(maxsize=1)
        first = (0.0, "first")
        second = (1.0, "second")
        stream._audioQ.put_nowait(first)

        worker = threading.Thread(target=stream._enqueue, args=("audio", second))
        worker.start()
        time.sleep(0.02)
        self.assertTrue(worker.is_alive())
        self.assertEqual(stream._audioQ.get_nowait(), first)
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(stream._audioQ.get_nowait(), second)

    def test_stop_unblocks_a_producer_waiting_on_a_full_audio_queue(self):
        stream = self.make_stream()
        stream.loader["audio"] = 0
        stream.loader["audio_queue_min"] = 1
        stream.loader["audio_queue_max"] = 1
        stream._audioQ = Queue(maxsize=1)
        stream._audioQ.put_nowait((0.0, "buffered"))
        worker = threading.Thread(
            target=stream._enqueue, args=("audio", (1.0, "waiting")))
        worker.start()
        time.sleep(0.02)
        self.assertTrue(worker.is_alive())

        stream.stop()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(stream._audioQ.empty())

    def test_close_releases_images_still_waiting_in_video_queue(self):
        stream = Stream(str(self.path))
        images = [TrackedImage(index) for index in range(3)]
        stream.loader["video"] = 0
        stream._videoQ = Queue(maxsize=4)
        for image in images:
            stream._videoQ.put_nowait((image.timestamp, image))
        stream.close()
        self.assertTrue(stream._videoQ.empty())
        self.assertTrue(all(image.closed for image in images))

    def test_disabling_video_output_releases_queue_and_future_frames(self):
        stream = self.make_stream()
        stream.loader["video"] = 0
        stream._videoQ = Queue(maxsize=2)
        queued = TrackedImage(0)
        incoming = TrackedImage(1)
        stream._videoQ.put_nowait((0, queued))

        stream.disable_video_output()
        stream._enqueue("video", (1, incoming))

        self.assertTrue(queued.closed)
        self.assertTrue(incoming.closed)
        self.assertTrue(stream._videoQ.empty())


if __name__ == "__main__":
    unittest.main()
