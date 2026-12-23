"""Lower-level video output for an already loaded stream.

Applications normally use `media.Media.play` to construct this renderer.
"""

from threading import Lock, get_ident
from weakref import ref

from .exception import WrongOrderError
from PIL import ImageTk
from queue import Empty
from math import ceil
from tkinter import TclError
from ._ass import AssOverlay
from .picture import _set_widget_image
from .subtitle import SubtitleOverlay


class WidgetSizeTracker:
    """Cache Tk widget dimensions for safe access from the decoder thread."""

    no_upscale = True

    def __init__(self, widget):
        self._widget = ref(widget)
        self._lock = Lock()
        # Tk may report 1x1 before geometry management runs. Start with a
        # conservative bound so the initial decoder buffer is not full-size.
        self._size = (640, 360)
        self._destroyed = False
        self._closed = False
        self._destroy_callbacks = []
        self._configure_id = widget.bind("<Configure>", self._on_configure, add="+")
        self._destroy_id = widget.bind("<Destroy>", self._on_destroy, add="+")
        try:
            width, height = widget.winfo_width(), widget.winfo_height()
            if width <= 1 or height <= 1:
                width, height = widget.winfo_reqwidth(), widget.winfo_reqheight()
            self._set_size(width, height)
        except TclError:
            self._destroyed = True

    @property
    def alive(self):
        return not self._destroyed and not self._closed

    def __call__(self):
        with self._lock:
            return self._size

    def _set_size(self, width, height):
        if width <= 1 or height <= 1:
            return
        size = (int(width), int(height))
        with self._lock:
            if size != self._size:
                self._size = size

    def _on_configure(self, event):
        widget = self._widget()
        if widget is not None and event.widget is widget:
            self._set_size(event.width, event.height)

    def add_destroy_callback(self, callback):
        if self._destroyed:
            callback()
        elif not self._closed:
            self._destroy_callbacks.append(callback)

    def _on_destroy(self, event):
        widget = self._widget()
        if widget is None or event.widget is not widget:
            return
        self._destroyed = True
        with self._lock:
            self._size = None
        callbacks, self._destroy_callbacks = self._destroy_callbacks, []
        self._configure_id = None
        self._destroy_id = None
        for callback in callbacks:
            callback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        widget = self._widget()
        if widget is not None and not self._destroyed:
            for sequence, binding_id in (("<Configure>", self._configure_id),
                                         ("<Destroy>", self._destroy_id)):
                if binding_id:
                    try:
                        widget.unbind(sequence, binding_id)
                    except TclError:
                        pass
        self._configure_id = None
        self._destroy_id = None
        self._destroy_callbacks.clear()
        with self._lock:
            self._size = None

class Video():
    """Present buffered video frames using the shared playback clock.

    Use `media.Media` for source loading and coordinated playback.
    """
    def __init__(self, stream, mode="w", widget_size_tracker=None):
        """Attach to a loaded stream and its playback clock.

        `stream` is the internal stream owned by a Media instance. The supported
        output mode is `"w"`.
        """
        self.ffmpeg = stream
        self.mode=mode
        self.played=False
        self.stopwatch=self.ffmpeg.stopwatch
        self.state="stop"
        self.old_frame=None
        self.old_frame2=None
        self.tkimage=None
        self._pending_frame=None
        self._after_id=None
        self._canvas_item = None
        self._subtitles = None
        self._ass = None
        self._widget_size_tracker = widget_size_tracker
        self._widget_destroyed = False
        self._consumer_started = False
        self._photoimage_size = None
        self._photoimage_mode = None
        self._photoimage_widget = None
        self._photoimage_frame_type = None
        self._photoimage_canvas_item = None
        self._tk_thread_id = None
    def play(self, frame, frame_type):
        """Schedule drawing in `frame`, a Tkinter Label or Canvas.

        `frame_type` is `"label"` or `"canvas"`. The stream must already
        be loaded. Call on the Tkinter thread and run its main loop.
        """
        if not self.ffmpeg.loader["loaded"]: raise WrongOrderError("Stream is not loaded.")
        if frame_type not in ("label", "canvas"):
            raise ValueError("frame_type must be 'label' or 'canvas'")
        if self.played:
            self.close()
        self.frame=frame
        self.frame_type=frame_type
        if self._widget_size_tracker is not None:
            self._widget_size_tracker.add_destroy_callback(self._on_widget_destroyed)
            if not self._widget_size_tracker.alive:
                return
        self._tk_thread_id = get_ident()
        subtitle_queue = getattr(self.ffmpeg, "_subtitleQ", None)
        if subtitle_queue is not None:
            if self.ffmpeg._ass_header is not None:
                self._ass = AssOverlay(self.ffmpeg._ass_header, subtitle_queue)
            else:
                self._subtitles = SubtitleOverlay(frame, subtitle_queue)
        self.state="play"
        self._schedule(0)
        self.played=True
    def _cancel(self):
        if self._after_id is not None and self.frame is not None:
            try:
                self.frame.after_cancel(self._after_id)
            except TclError:
                pass  # The widget may already have been destroyed.
            self._after_id=None
    def _schedule(self, milliseconds):
        if self.frame is None or self._widget_destroyed:
            return
        self._cancel()
        if self._subtitles is not None or self._ass is not None:
            milliseconds = min(milliseconds, 20)
        self._after_id=self.frame.after(milliseconds, self._play)

    def _close_widget_size_tracker(self):
        tracker, self._widget_size_tracker = self._widget_size_tracker, None
        if tracker is None:
            return
        if self.ffmpeg.loader.get("video_size") is tracker:
            self.ffmpeg.loader["video_size"] = None
        tracker.close()

    def _on_widget_destroyed(self):
        self._widget_destroyed = True
        self.state = "stop"
        self._cancel()
        disable_video_output = getattr(self.ffmpeg, "disable_video_output", None)
        if disable_video_output is not None:
            disable_video_output()
        if self._pending_frame is not None:
            self._pending_frame[1].close()
            self._pending_frame = None
        if self.old_frame is not None:
            self.old_frame.close()
            self.old_frame = None
        if self._subtitles is not None:
            self._subtitles.close()
            self._subtitles = None
        if self._ass is not None:
            self._ass.close()
            self._ass = None
        self.tkimage = None
        self.old_frame2 = None
        self._canvas_item = None
        self._photoimage_size = None
        self._photoimage_mode = None
        self._photoimage_widget = None
        self._photoimage_frame_type = None
        self._photoimage_canvas_item = None
        self._tk_thread_id = None
        self.frame = None
        self._close_widget_size_tracker()

    def reset(self):
        """Discard the pending frame and callback when the timeline changes."""
        self._assert_tk_thread()
        self._cancel()
        self._consumer_started = False
        if self._subtitles is not None:
            self._subtitles.reset()
        if self._ass is not None:
            had_overlay = self._ass.image is not None
            self._ass.reset()
            if had_overlay and self.old_frame is not None:
                try:
                    self._draw_frame(self.old_frame)
                except TclError:
                    pass  # The widget may already have been destroyed.
        if self._pending_frame is not None:
            self._pending_frame[1].close()
            self._pending_frame=None

    def _assert_tk_thread(self):
        if self._tk_thread_id is not None and get_ident() != self._tk_thread_id:
            raise RuntimeError("Video drawing must run on the Tkinter thread.")

    def _photoimage_is_attached(self):
        """Return whether the cached PhotoImage is still attached to its target."""
        if (self._photoimage_widget is not self.frame
                or self._photoimage_frame_type != self.frame_type
                or self._photoimage_canvas_item != self._canvas_item):
            if self.frame_type == "canvas":
                self._canvas_item = None
            return False

        if self.frame_type == "label":
            cget = getattr(self.frame, "cget", None)
            if cget is None:
                return True
            try:
                return cget("image") == str(self.tkimage)
            except TclError:
                return False

        if self.frame_type == "canvas":
            if self._canvas_item is None:
                return False
            item_type = getattr(self.frame, "type", None)
            itemcget = getattr(self.frame, "itemcget", None)
            if item_type is None or itemcget is None:
                return True
            try:
                if item_type(self._canvas_item) != "image":
                    self._canvas_item = None
                    return False
                return itemcget(self._canvas_item, "image") == str(self.tkimage)
            except TclError:
                self._canvas_item = None
                return False

        return False

    def _draw_photoimage(self, image):
        can_reuse = self.tkimage is not None and self._photoimage_is_attached()
        if (can_reuse and self._photoimage_size == image.size
                and self._photoimage_mode == image.mode):
            try:
                self.tkimage.paste(image)
                return
            except (AttributeError, TclError, RuntimeError, ValueError):
                # Recreate the image if Tk no longer accepts updates to it.
                pass

        photo = ImageTk.PhotoImage(image, master=self.frame)
        self._canvas_item = _set_widget_image(
            self.frame, self.frame_type, photo, self._canvas_item)
        self.old_frame2 = None
        self.tkimage = photo
        self._photoimage_size = image.size
        self._photoimage_mode = image.mode
        self._photoimage_widget = self.frame
        self._photoimage_frame_type = self.frame_type
        self._photoimage_canvas_item = self._canvas_item

    def _draw_frame(self, image):
        self._assert_tk_thread()
        overlay = self._ass.image if self._ass is not None else None
        if overlay is not None:
            with image.copy() as composed:
                composed.paste(overlay, mask=overlay.getchannel("A"))
                self._draw_photoimage(composed)
        else:
            self._draw_photoimage(image)

    def _refresh_ass(self):
        if self._ass is not None and self.old_frame is not None:
            if self._ass.update(self.stopwatch.getTime(), self.old_frame.size):
                self._draw_frame(self.old_frame)

    def _play(self):
        self._after_id=None
        if self.state=="play":
            try:
                if self._subtitles is not None:
                    self._subtitles.update(self.stopwatch.getTime())
                while True:
                    if self._pending_frame is None:
                        self._pending_frame=self.ffmpeg._videoQ.get_nowait()
                        if not self._consumer_started:
                            mark_started = getattr(self.ffmpeg, "mark_video_consumer_started", None)
                            if mark_started is not None:
                                mark_started()
                            self._consumer_started = True
                    frame=self._pending_frame
                    gap=self.stopwatch.getTime()-frame[0]
                    if gap <= 0.5:
                        break
                    # Drain stale queued frames in this callback rather than
                    # scheduling a separate Tk callback for every discarded image.
                    frame[1].close()
                    self._pending_frame=None
            except Empty:
                self._refresh_ass()
                self._schedule(10)
            else:
                info=self.ffmpeg.info["streams"]["video"][self.ffmpeg.loader["video"]]
                sleep_time=1/info["fps"]
                if gap<float(0):
                    # Keep this frame until its presentation time. Taking
                    # another frame here would drain all prefetched video.
                    self._refresh_ass()
                    self._schedule(max(1, ceil(-gap*1000)))
                else:
                    if not self.old_frame is None:
                        self.old_frame.close()
                    if self._ass is not None:
                        self._ass.update(self.stopwatch.getTime(), frame[1].size)
                    self._draw_frame(frame[1])
                    self.old_frame=frame[1]
                    self._pending_frame=None
                    # Schedule against the media clock, so delayed callbacks
                    # catch up instead of adding another frame interval.
                    remaining = frame[0] + sleep_time - self.stopwatch.getTime()
                    self._schedule(max(1, int(remaining * 1000)))
    def pause(self):
        """Cancel scheduled drawing while retaining the current image."""
        self.state = "pause"
        self._cancel()
    def resume(self):
        """Schedule drawing again using the shared playback clock."""
        self.state = "play"
        self._schedule(0)
    def stop(self):
        """Cancel drawing and discard the pending frame and subtitles."""
        self.state="stop"
        self.reset()
        self._close_widget_size_tracker()
    def close(self):
        """Stop drawing and release subtitle renderers and the Canvas item."""
        self.stop()
        if self._ass is not None:
            self._ass.close()
            self._ass = None
        if self._subtitles is not None:
            self._subtitles.close()
            self._subtitles = None
        if self._canvas_item is not None:
            try:
                if self.frame is not None:
                    self.frame.delete(self._canvas_item)
            except TclError:
                pass
            self._canvas_item = None
        if self.old_frame is not None:
            self.old_frame.close()
            self.old_frame = None
        self.tkimage = None
        self.old_frame2 = None
        self._photoimage_size = None
        self._photoimage_mode = None
        self._photoimage_widget = None
        self._photoimage_frame_type = None
        self._photoimage_canvas_item = None
        self._tk_thread_id = None
        self.frame = None
