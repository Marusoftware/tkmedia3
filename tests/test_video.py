import unittest
import threading
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from media import Media
from media._ffmpeg import Stream, toImage
from media.video import Video, WidgetSizeTracker


class Widget:
    """A controllable Tk timer queue; tests advance the playback clock explicitly."""
    def __init__(self):
        self.callbacks = {}
        self.serial = 0
        self.configure = Mock()

    def after(self, delay, callback):
        self.serial += 1
        self.callbacks[self.serial] = (delay, callback)
        return self.serial

    def after_cancel(self, identifier):
        del self.callbacks[identifier]

    def tick(self):
        identifier = next(iter(self.callbacks))
        _, callback = self.callbacks.pop(identifier)
        callback()


class SizeWidget(Widget):
    def __init__(self, width=640, height=360):
        super().__init__()
        self.width = width
        self.height = height
        self.bindings = {}
        self.unbound = []
        self.tk_call_threads = []

    def bind(self, sequence, callback, add=None):
        identifier = f"{sequence}-{len(self.bindings)}"
        self.bindings[identifier] = (sequence, callback)
        return identifier

    def unbind(self, sequence, identifier):
        self.unbound.append((sequence, identifier))
        self.bindings.pop(identifier, None)

    def winfo_width(self):
        self.tk_call_threads.append(threading.get_ident())
        return self.width

    def winfo_height(self):
        self.tk_call_threads.append(threading.get_ident())
        return self.height

    def winfo_reqwidth(self):
        self.tk_call_threads.append(threading.get_ident())
        return self.width

    def winfo_reqheight(self):
        self.tk_call_threads.append(threading.get_ident())
        return self.height

    def emit(self, sequence, **values):
        event = SimpleNamespace(widget=self, **values)
        for bound_sequence, callback in tuple(self.bindings.values()):
            if bound_sequence == sequence:
                callback(event)


class SizeTrackingTests(unittest.TestCase):
    def test_configure_events_update_thread_safe_cached_dimensions(self):
        widget = SizeWidget()
        main_thread = threading.get_ident()
        tracker = WidgetSizeTracker(widget)
        self.assertEqual(tracker(), (640, 360))

        widget.emit("<Configure>", width=800, height=450)
        self.assertEqual(tracker(), (800, 450))
        widget.emit("<Configure>", width=0, height=0)
        self.assertEqual(tracker(), (800, 450))
        widget.emit("<Configure>", width=800, height=450)
        self.assertEqual(tracker(), (800, 450))

        result = []
        worker = threading.Thread(target=lambda: result.append(tracker()))
        worker.start()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [(800, 450)])
        self.assertTrue(widget.tk_call_threads)
        self.assertEqual(set(widget.tk_call_threads), {main_thread})
        tracker.close()
        self.assertEqual({sequence for sequence, _ in widget.unbound},
                         {"<Configure>", "<Destroy>"})

    def test_unrealized_widget_uses_conservative_initial_bound(self):
        widget = SizeWidget(1, 1)
        tracker = WidgetSizeTracker(widget)
        self.assertEqual(tracker(), (640, 360))
        tracker.close()

    def test_destroy_clears_cached_size_and_notifies_renderer(self):
        widget = SizeWidget()
        tracker = WidgetSizeTracker(widget)
        callback = Mock()
        tracker.add_destroy_callback(callback)
        widget.emit("<Destroy>")
        self.assertIsNone(tracker())
        self.assertFalse(tracker.alive)
        callback.assert_called_once_with()
        tracker.close()
        self.assertFalse(widget.unbound)

    def test_auto_video_size_api_passes_tracker_and_keeps_existing_callable_api(self):
        widget = SizeWidget(320, 180)
        player = Media.__new__(Media)
        player.ffmpeg = SimpleNamespace(load=Mock())
        player.status = "pause"
        with patch("media.Video") as video_class:
            player.play(video=0, videoFrame=widget, video_size="auto",
                        audio_queue_min=3, audio_queue_max=6,
                        video_queue_min=1, video_queue_max=2)
            tracker = player.ffmpeg.load.call_args.kwargs["video_size"]
            self.assertEqual(tracker(), (320, 180))
            self.assertEqual(player.ffmpeg.load.call_args.kwargs["audio_queue_min"], 3)
            self.assertEqual(player.ffmpeg.load.call_args.kwargs["audio_queue_max"], 6)
            self.assertEqual(player.ffmpeg.load.call_args.kwargs["video_queue_min"], 1)
            self.assertEqual(player.ffmpeg.load.call_args.kwargs["video_queue_max"], 2)
            video_class.assert_called_once_with(
                player.ffmpeg, mode="w", widget_size_tracker=tracker)
            widget.emit("<Configure>", width=1280, height=720)
            self.assertEqual(tracker(), (1280, 720))
            video_class.return_value.stop.assert_not_called()
            widget.emit("<Destroy>")
            self.assertIsNone(player.play_options["videoFrame"])

        custom = lambda: (640, 360)
        player = Media.__new__(Media)
        player.ffmpeg = SimpleNamespace(load=Mock())
        player.status = "pause"
        with patch("media.Video"):
            player.play(video=0, videoFrame=widget, video_size=custom)
        self.assertIs(player.ffmpeg.load.call_args.kwargs["video_size"], custom)

    def test_widget_destroy_releases_renderer_frames_and_timer(self):
        widget = SizeWidget()
        stream = SimpleNamespace(
            stopwatch=Mock(), _videoQ=Queue(),
            loader={"loaded": True, "video": 0},
            info={"streams": {"video": [{"fps": 25, "start_time": 0}]}},
            disable_video_output=Mock(),
        )
        tracker = WidgetSizeTracker(widget)
        video = Video(stream, widget_size_tracker=tracker)
        video.play(widget, "label")
        current = Mock()
        pending = Mock()
        video.old_frame = current
        video._pending_frame = (1, pending)
        widget.emit("<Destroy>")
        self.assertEqual(video.state, "stop")
        self.assertIsNone(video.frame)
        current.close.assert_called_once_with()
        pending.close.assert_called_once_with()
        stream.disable_video_output.assert_called_once_with()
        self.assertFalse(widget.callbacks)

    def test_automatic_scaling_does_not_upscale_source_frames(self):
        frame = Mock(width=320, height=180, time=0)
        frame.to_image.return_value = "image"
        _, image = toImage(frame, (640, 360), allow_upscale=False)
        self.assertEqual(image, "image")
        frame.reformat.assert_not_called()

        frame.reformat.return_value = frame
        toImage(frame, (160, 90))
        frame.reformat.assert_called_once_with(width=160, height=90, format="rgb24")

    def test_decoder_reads_latest_cached_widget_size(self):
        widget = SizeWidget(320, 180)
        tracker = WidgetSizeTracker(widget)
        stream = SimpleNamespace(loader={"video_size": tracker})

        first = Mock(width=1920, height=1080, time=0)
        first.reformat.return_value = first
        Stream._convert_video(stream, first)
        first.reformat.assert_called_once_with(width=320, height=180, format="rgb24")

        widget.emit("<Configure>", width=800, height=450)
        second = Mock(width=1920, height=1080, time=1)
        second.reformat.return_value = second
        Stream._convert_video(stream, second)
        second.reformat.assert_called_once_with(width=800, height=450, format="rgb24")
        tracker.close()


class VideoTimingTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock()
        self.clock.getTime.return_value = 0
        self.stream = SimpleNamespace(
            stopwatch=self.clock, _videoQ=Queue(),
            loader={"loaded": True, "video": 0},
            info={"streams": {"video": [{"fps": 25, "start_time": 0}]}},
            pause=Mock(), resume=Mock(), seek=Mock(),
        )
        self.widget = Widget()
        self.video = Video(self.stream)
        self.photo = patch('media.video.ImageTk.PhotoImage', side_effect=lambda image, **kw: image)
        self.photo.start()
        self.addCleanup(self.photo.stop)
        self.video.play(self.widget, "label")

    def test_future_frame_waits_without_consuming_more_frames(self):
        first, second = Mock(), Mock()
        self.stream._videoQ.put((1, first))
        self.stream._videoQ.put((2, second))
        self.widget.tick()
        self.assertEqual(self.stream._videoQ.qsize(), 1)
        self.assertEqual(next(iter(self.widget.callbacks.values()))[0], 1000)
        self.widget.configure.assert_not_called()
        self.clock.getTime.return_value = 0.9
        self.widget.tick()
        self.assertEqual(self.stream._videoQ.qsize(), 1)
        self.clock.getTime.return_value = 1
        self.widget.tick()
        self.widget.configure.assert_called_once_with(image=first)
        first.close.assert_not_called()

    def test_late_frame_is_dropped_and_current_frame_is_displayed(self):
        late, current = Mock(), Mock()
        self.stream._videoQ.put((0, late))
        self.stream._videoQ.put((1, current))
        self.clock.getTime.return_value = 1
        self.widget.tick()
        late.close.assert_called_once()
        self.widget.configure.assert_called_once_with(image=current)

    def test_pause_retains_frame_and_resume_has_one_callback(self):
        image = Mock()
        self.stream._videoQ.put((1, image))
        self.widget.tick()
        self.video.pause()
        self.assertFalse(self.widget.callbacks)
        image.close.assert_not_called()
        self.video.resume()
        self.video.resume()
        self.assertEqual(len(self.widget.callbacks), 1)
        self.clock.getTime.return_value = 1
        self.widget.tick()
        self.widget.configure.assert_called_once_with(image=image)

    def test_late_display_does_not_wait_another_frame_interval(self):
        image = Mock()
        self.stream._videoQ.put((1, image))
        self.clock.getTime.return_value = 1.2
        self.widget.tick()
        self.widget.configure.assert_called_once_with(image=image)
        self.assertEqual(next(iter(self.widget.callbacks.values()))[0], 1)

    def test_draw_time_is_included_in_next_presentation_deadline(self):
        image = Mock()
        self.stream._videoQ.put((1, image))
        self.clock.getTime.return_value = 1

        def slow_draw(image, **kwargs):
            self.clock.getTime.return_value = 1.03
            return image

        with patch('media.video.ImageTk.PhotoImage', side_effect=slow_draw):
            self.widget.tick()
        delay = next(iter(self.widget.callbacks.values()))[0]
        self.assertGreaterEqual(delay, 9)
        self.assertLessEqual(delay, 10)

    def test_media_seek_discards_old_pending_frame_and_timer(self):
        old, new = Mock(), Mock()
        self.stream._videoQ.put((8, old))
        self.widget.tick()
        media = Media.__new__(Media)
        media.ffmpeg = self.stream
        media.video = self.video
        media.status = "play"

        def seek(target):
            self.clock.getTime.return_value = target
            self.stream._videoQ.put((target, new))

        self.stream.seek.side_effect = seek
        media.seek(2)
        old.close.assert_called_once()
        self.assertEqual(len(self.widget.callbacks), 1)
        self.widget.tick()
        self.widget.configure.assert_called_once_with(image=new)
        self.assertEqual(media.status, "play")

    def test_stop_cancels_pending_frame_and_timer(self):
        image = Mock()
        self.stream._videoQ.put((8, image))
        self.widget.tick()
        self.video.stop()
        self.assertFalse(self.widget.callbacks)
        image.close.assert_called_once()
        self.assertIsNone(self.video._pending_frame)


if __name__ == '__main__':
    unittest.main()
