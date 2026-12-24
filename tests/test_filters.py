"""Small integration checks for PyAV filter graphs and Stream processors."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import patch

import av

from media import Media
from media._ffmpeg import AudioFilter, Stream, VideoFilter
from media.audio import Audio


class FilterGraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise unittest.SkipTest("ffmpeg is required to generate test media")
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.path = Path(cls.directory.name) / "filters.mp4"
        subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=32x32:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "0.6", "-c:v", "mpeg4", "-g", "10",
            "-c:a", "aac", "-ac", "2", str(cls.path),
        ], check=True, timeout=20)

    def make_media(self):
        player = Media(str(self.path))
        self.addCleanup(player.close)
        return player

    def test_video_filters_are_chained_in_addition_order(self):
        with av.open(str(self.path)) as container:
            graph = VideoFilter(stream=container.streams.video[0])
            graph.addFilter("scale", "16:16")
            graph.addFilter("hflip")
            frames = []
            for frame in container.decode(video=0):
                frames.extend(graph.Process(frame))
            frames.extend(graph.flush())

        self.assertEqual(len(frames), 6)
        self.assertEqual({(frame.width, frame.height) for frame in frames}, {(16, 16)})
        self.assertEqual(len(graph.getFilter()), 2)
        self.assertIsNotNone(graph.getFilter("scale"))
        self.assertIn("scale", graph.availableFilters())

    def test_audio_filter_supports_volume_and_resampling(self):
        with av.open(str(self.path)) as container:
            graph = AudioFilter(stream=container.streams.audio[0])
            graph.addFilter("volume", "0.5")
            graph.addFilter("aresample", "44100")
            frames = []
            for frame in container.decode(audio=0):
                frames.extend(graph.Process(frame))
            frames.extend(graph.flush())

        self.assertTrue(frames)
        self.assertEqual({frame.sample_rate for frame in frames}, {44100})

    def test_media_add_audio_filter_runs_before_array_conversion(self):
        player = self.make_media()
        stream = player.ffmpeg
        graph = AudioFilter(stream=player.ffmpegs.audio[0])
        graph.addFilter("volume", "0.5")
        graph.addFilter("aresample", "44100")
        player.add_audio_filter(graph)

        stream.load(audio=0, queue_min=1, queue_max=100)

        self.assertEqual(stream.loader["audio_sample_rate"], 44100)
        self.assertTrue(stream._audioQ.qsize())
        timestamp, samples = stream._audioQ.queue[0]
        self.assertEqual(samples.shape[1], 2)
        self.assertIsInstance(timestamp, float)
        self.assertIsNone(stream._loader_error)

    def test_audio_output_device_uses_the_filtered_sample_rate(self):
        internal_stream = SimpleNamespace(
            loader={"loaded": True, "audio_layout": "stereo", "audio_sample_rate": 44100,
                    "audio": 0},
            info={"streams": {"audio": [{"sample_rate": 48000, "frame_size": 1024}]}},
            _audioQ=Queue(), stopwatch=object(),
        )
        audio = Audio(internal_stream)

        with patch("media.audio.Sounddevice") as sounddevice:
            audio.play()

        options = sounddevice.call_args.kwargs["streamOptions"]
        self.assertEqual(options["samplerate"], 44100)

    def test_eof_flush_returns_frames_buffered_by_reverse(self):
        with av.open(str(self.path)) as container:
            graph = VideoFilter(stream=container.streams.video[0])
            graph.addFilter("reverse")
            immediate = []
            for frame in container.decode(video=0):
                immediate.extend(graph.Process(frame))
            delayed = graph.flush()

        self.assertEqual(immediate, [])
        self.assertEqual(len(delayed), 6)
        self.assertEqual(graph.flush(), [])

    def test_media_add_video_filter_runs_before_conversion_and_resets_on_seek(self):
        player = self.make_media()
        stream = player.ffmpeg
        graph = VideoFilter(stream=player.ffmpegs.video[0])
        graph.addFilter("reverse")
        player.add_video_filter(graph)

        stream.load(video=0, queue_min=6, queue_max=6)
        first_graph = graph.filter
        first_batch = list(stream._videoQ.queue)
        self.assertEqual(len(first_batch), 6)
        self.assertTrue(all(item[1].size == (32, 32) for item in first_batch))
        self.assertIsNone(stream._loader_error)

        stream.seek(0.3)
        self.assertIsNot(graph.filter, first_graph)
        seek_batch = list(stream._videoQ.queue)
        self.assertEqual(len(seek_batch), 3)
        self.assertTrue(all(timestamp >= 0.3 for timestamp, _ in seek_batch))
        self.assertTrue(all(item[1].size == (32, 32) for item in seek_batch))
        self.assertIsNone(stream._loader_error)

    def test_default_processors_still_convert_video_without_a_filter(self):
        player = self.make_media()
        stream = player.ffmpeg
        stream.load(video=0, queue_min=6, queue_max=6)

        items = list(stream._videoQ.queue)
        self.assertEqual(len(items), 6)
        self.assertTrue(all(item[1].size == (32, 32) for item in items))
        self.assertIsNone(stream._loader_error)


if __name__ == "__main__":
    unittest.main()
