from typing import Literal
import av, threading, time, numpy, warnings
from av.filter import Graph, filters_available
from av.audio.fifo import AudioFifo 
from queue import Full, Queue, Empty, SimpleQueue
from ._ass import styled_header
from .exception import MediaFileError
from .lib import StopWatch
from .picture import _fit_size
from .subtitle import decode_cues, read_subtitle_file, validate_text_stream

def toImage(frame, bounds=None, *, allow_upscale=True):
    timestamp = frame.time
    if bounds is not None:
        size = _fit_size((frame.width, frame.height), bounds,
                         allow_upscale=allow_upscale)
        if size != (frame.width, frame.height):
            frame = frame.reformat(width=size[0], height=size[1], format="rgb24")
    try:
        return (timestamp, frame.to_image())
    except:
        return (timestamp, frame.to_rgb().to_image())
def toSdArray(frame, layout:Literal["mono", "stereo", "5.1", "7.1"]="stereo"):
    # Normalize packed/planar and integer/float input, and downmix using the
    # channel layout so that center and surround audio reach stereo output.
    resampler = av.AudioResampler(format="flt", layout=layout, rate=frame.sample_rate)
    converted = resampler.resample(frame)[0]
    channels = len(converted.layout.channels)
    return (frame.time, converted.to_ndarray().reshape(-1, channels).copy(order='C'))

class _FilterFrames(list):
    """Internal marker for a processor that may produce zero or more frames."""


class _FilterGraph:
    """Shared sequential-filter handling for the public audio/video wrappers."""

    sink_name = None

    def __init__(self):
        self.filter = None
        self.src = None
        self.sink = None
        self._filter_specs = []
        self._nodes = []
        self._started = False
        self._flushed = False
        self._lock = threading.RLock()
        self._build_graph()

    def _add_source(self):
        raise NotImplementedError

    def _build_graph(self):
        self.filter = Graph()
        self.src = self._add_source()
        self.sink = None
        self._nodes = []
        previous = self.src
        for filter_name, args, kwargs in self._filter_specs:
            node = self.filter.add(filter_name, args=args, **kwargs)
            previous.link_to(node)
            previous = node
            self._nodes.append((filter_name, node))
        if self._nodes:
            self.sink = self.filter.add(self.sink_name)
            previous.link_to(self.sink)
            self.filter.configure()
        self._started = False
        self._flushed = False

    def addFilter(self, filter, arg=None, **kwargs):
        """Append a filter to the graph and return its PyAV FilterContext.

        Filters are linked in the order in which this method is called.
        Configure the graph before registering ``Process`` with a Stream.
        """
        with self._lock:
            if self._started and not self._flushed:
                raise RuntimeError("Cannot change filters while the graph is processing. Stop or seek the stream first.")
            self._filter_specs.append((filter, arg, dict(kwargs)))
            try:
                self._build_graph()
            except Exception:
                self._filter_specs.pop()
                self._build_graph()
                raise
            return self._nodes[-1][1]

    def configure(self):
        """Configure the graph. ``addFilter`` configures it automatically."""
        with self._lock:
            if not self._nodes:
                raise ValueError("Add at least one filter before configuring the graph.")
            self.filter.configure()
            return self

    def Process(self, frame):
        """Process one input frame and return every currently available frame.

        The result is a list-like batch because a filter may delay output or
        produce more than one frame for an input frame.
        """
        with self._lock:
            if not self._nodes:
                raise RuntimeError("No filters have been added to this graph.")
            if self._flushed:
                raise RuntimeError("The filter graph reached EOF. Call reset() before processing more frames.")
            self._started = True
            self.filter.push(frame)
            return self._pull_available()

    def _pull_available(self):
        frames = _FilterFrames()
        while True:
            try:
                frames.append(self.filter.pull())
            except BlockingIOError:
                break
            except EOFError:
                self._flushed = True
                break
        return frames

    def flush(self):
        """Send EOF to the graph and return all delayed output frames."""
        with self._lock:
            if not self._nodes or self._flushed:
                return _FilterFrames()
            self.filter.push(None)
            frames = self._pull_available()
            self._flushed = True
            return frames

    def reset(self):
        """Rebuild the graph and discard buffered frames, for example after seek."""
        with self._lock:
            self._build_graph()
            return self

    def getFilter(self, name=None):
        """Return all configured contexts, or the first matching filter context."""
        with self._lock:
            if name is None:
                return [node for _, node in self._nodes]
            for filter_name, node in self._nodes:
                if name in (filter_name, node.name):
                    return node
            return None

    def availableFilters(self):
        """Return filter names available in this PyAV/FFmpeg build."""
        return filters_available


class AudioFilter(_FilterGraph):
    """Build a sequential PyAV audio filter graph for decoded AudioFrames.

    ``stream`` should be the selected PyAV AudioStream. Source parameters can
    instead be supplied explicitly with ``sample_rate``, ``format``, and
    ``layout`` or ``channels``.
    """
    sink_name = "abuffersink"

    def __init__(self, stream=None, width=None, height=None, format=None, name=None,
                 *, sample_rate=None, layout=None, channels=None, time_base=None):
        if width is not None or height is not None:
            raise ValueError("AudioFilter source parameters use sample_rate and layout, not width or height.")
        self._source_options = dict(template=stream, sample_rate=sample_rate,
                                    format=format, layout=layout, channels=channels,
                                    name=name, time_base=time_base)
        super().__init__()

    def _add_source(self):
        return self.filter.add_abuffer(**self._source_options)


class VideoFilter(_FilterGraph):
    """Build a sequential PyAV video filter graph for decoded VideoFrames.

    ``stream`` should be the selected PyAV VideoStream. Source parameters can
    instead be supplied explicitly with ``width``, ``height``, ``format``,
    and optionally ``time_base``.
    """
    sink_name = "buffersink"

    def __init__(self, stream=None, width=None, height=None, format=None, name=None,
                 *, time_base=None):
        self._source_options = dict(template=stream, width=width, height=height,
                                    format=format, name=name, time_base=time_base)
        super().__init__()

    def _add_source(self):
        return self.filter.add_buffer(**self._source_options)

class Stream():
    def __init__(self, path, mode:Literal["r", "w"]="r", **options):#TODO: write support
        self.stopwatch=StopWatch(error=False)
        self.ffmpeg = av.open(path, mode=mode, **options)
        self.info = {
            "codec_name" : self.ffmpeg.format.name.split(","),
            "codec_long" : self.ffmpeg.format.long_name,
            "mode" : mode
        }
        self.streams = self.ffmpeg.streams
        if mode == "r":
            self.info.update(bit_rate=self.ffmpeg.bit_rate)
            self.info.update(duration=self.ffmpeg.duration)
            self.info.update(size=self.ffmpeg.size)
            self.info.update(start_time=self.ffmpeg.start_time)
            def _stream_info(streams):
                def toDict(st):
                    if st.type == "subtitle":
                        codec = st.codec_context.codec
                        return {"duration": st.duration, "id": st.id, "index": st.index,
                                "lang": st.language, "meta": st.metadata,
                                "codec_name": codec.name, "codec_long": codec.long_name,
                                "time_base": st.time_base, "start_time": st.start_time}
                    if st.type == "video" or st.type == "audio":
                        codec=st.codec_context
                        o = {"duration":st.duration, "id":st.id, "index":st.index, "lang":st.language, "meta":st.metadata,
                        "frame_count":st.frames, "bit_rate":codec.bit_rate, "codec_name":codec.name, "codec_long":codec.codec.long_name,
                        "delay":codec.codec.delay, "time_base":st.time_base, "start_time":st.start_time}
                        if st.type == "audio":
                            o.update(channel=codec.channels, channel_name=codec.layout.name, sample_rate=st.sample_rate, frame_size=codec.frame_size)
                        elif st.type == "video":
                            o.update(height=codec.height,width=codec.width, fps=st.base_rate, aspect_ratio=codec.sample_aspect_ratio)
                        return o
                return [toDict(st) for st in streams]
            self.info.update(streams={
                "video" : _stream_info(self.streams.video),
                "audio" : _stream_info(self.streams.audio),
                "data" : _stream_info(self.streams.data),
                "subtitles" : _stream_info(self.streams.subtitles),
                "other" : _stream_info(self.streams.other)
            })
            self.loader={"state":"stop", "thread":None, "queue_min":100, "queue_max":300,
                         "audio_queue_min":8, "audio_queue_max":24,
                         "video_queue_min":2, "video_queue_max":4,
                         "audio":None, "video":None, "loaded":False,
                         "audio_processor":[toSdArray], "video_processor":[self._convert_video],
                         "frame_size": 0}
            self.loader["audio_layout"] = "stereo"
            self.loader["video_size"] = None
            self.loader["audio_processor"] = [self._convert_audio]
            self.loader["audio_sample_rate"] = None
            self._processed_audio_sample_rate = None
            self._loader_stop = threading.Event()
            self._buffer_ready = threading.Event()
            self._video_consumer_started = threading.Event()
            self._video_output_disabled = threading.Event()
            self._video_queue_lock = threading.Lock()
            self._loader_error = None
            self._seek_point = None
            self._subtitle_stream = None
            self._subtitleQ = None
            self._ass_header = None
            self._external_cues = ()
        elif mode == "w":
            pass
    def _convert_audio(self, frame):
        sample_rate = frame.sample_rate
        if self._processed_audio_sample_rate is None:
            self._processed_audio_sample_rate = sample_rate
            self.loader["audio_sample_rate"] = sample_rate
        elif self._processed_audio_sample_rate != sample_rate:
            raise ValueError("Audio processors changed the sample rate during playback.")
        return toSdArray(frame, layout=self.loader["audio_layout"])
    def _convert_video(self, frame):
        bounds = self.loader["video_size"]
        allow_upscale = not getattr(bounds, "no_upscale", False)
        if callable(bounds):
            bounds = bounds()
        return toImage(frame, bounds, allow_upscale=allow_upscale)

    def _reset_processors(self):
        """Reset each registered filter once after its loader thread has stopped."""
        seen = set()
        for kind in ("audio", "video"):
            for processor in tuple(self.loader[kind + "_processor"]):
                owner = getattr(processor, "__self__", None)
                if isinstance(owner, _FilterGraph) and id(owner) not in seen:
                    owner.reset()
                    seen.add(id(owner))

    def _process_frames(self, frames, processors):
        """Run the remaining processor stages while preserving filter batches."""
        frames = list(frames)
        for processor in processors:
            processed = []
            for frame in frames:
                if frame is None:
                    continue
                result = processor(frame)
                if isinstance(result, _FilterFrames):
                    processed.extend(result)
                elif result is not None:
                    processed.append(result)
            frames = processed
            if not frames:
                break
        return frames

    def _flush_processors(self, kind):
        """Flush filters in pipeline order and pass delayed frames downstream."""
        processors = tuple(self.loader[kind + "_processor"])
        for index, processor in enumerate(processors):
            owner = getattr(processor, "__self__", None)
            if not isinstance(owner, _FilterGraph):
                continue
            frames = owner.flush()
            for output in self._process_frames(frames, processors[index + 1:]):
                self._enqueue(kind, output)

    def load(self, audio=None, video=None, queue_min=None, queue_max=None, block=True,
             audio_layout:Literal["mono", "stereo", "5.1", "7.1"]="stereo", *,
             video_size=None, subtitle=None, subtitle_file=None,
             audio_queue_min=None, audio_queue_max=None,
             video_queue_min=None, video_queue_max=None):
        if audio is None and video is None:
            return
        if subtitle is not None and subtitle_file is not None:
            raise ValueError("Select either a subtitle stream or a subtitle file.")
        selected = {}
        for kind, index, streams in (("audio", audio, self.streams.audio),
                                     ("video", video, self.streams.video),
                                     ("subtitle", subtitle, self.streams.subtitles)):
            if index is not None:
                first_index = 0 if kind == "subtitle" else -len(streams)
                if not first_index <= index < len(streams):
                    raise MediaFileError(f"{kind.capitalize()} stream '{index}' does not exist.")
                selected[kind] = streams[index]
        subtitle_stream = selected.get("subtitle")
        if subtitle_stream is not None:
            validate_text_stream(subtitle_stream)
        header, external_cues = None, ()
        if subtitle_file is not None:
            header, external_cues = read_subtitle_file(subtitle_file)
        elif subtitle_stream is not None:
            header = styled_header(subtitle_stream)
        layout = av.AudioLayout(audio_layout).name
        if "generator" in self.loader:
            self.stop()
            self.clear()
        self._reset_processors()
        self.loader["audio_layout"] = layout
        self.loader["video_size"] = video_size
        legacy_queue_options = queue_min is not None or queue_max is not None
        self.loader["queue_min"] = queue_min if queue_min is not None else 100
        self.loader["queue_max"] = queue_max if queue_max is not None else 300
        legacy_min = self.loader["queue_min"] if legacy_queue_options else None
        legacy_max = self.loader["queue_max"] if legacy_queue_options else None
        queue_options = {
            "audio": (audio_queue_min, audio_queue_max, 8, 24),
            "video": (video_queue_min, video_queue_max, 2, 4),
        }
        for kind, (specific_min, specific_max, default_min, default_max) in queue_options.items():
            minimum = specific_min if specific_min is not None else (
                legacy_min if legacy_min is not None else default_min)
            maximum = specific_max if specific_max is not None else (
                legacy_max if legacy_max is not None else default_max)
            for name, value in ((f"{kind}_queue_min", minimum),
                                (f"{kind}_queue_max", maximum)):
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise ValueError(f"{name} must be a positive integer")
            if minimum > maximum and (specific_min is not None or specific_max is not None):
                raise ValueError(f"{kind}_queue_min cannot exceed {kind}_queue_max")
            self.loader[f"{kind}_queue_min"] = minimum
            self.loader[f"{kind}_queue_max"] = maximum
        self.loader["audio"]=audio
        self.loader["video"]=video
        self.loader["audio_sample_rate"] = (
            self.info["streams"]["audio"][audio]["sample_rate"] if audio is not None else None)
        self._processed_audio_sample_rate = None
        self._video_consumer_started.clear()
        self._video_output_disabled.clear()
        self._seek_point = None
        self._selected_streams = tuple(selected[kind] for kind in ("audio", "video")
                                       if kind in selected)
        self._subtitle_stream = subtitle_stream
        self._ass_header = header
        self._external_cues = external_cues
        self._subtitleQ = SimpleQueue() if subtitle is not None or subtitle_file is not None else None
        self._queue_external_cues(0)
        if self._subtitle_stream is not None:
            # Text subtitle tracks are small. Read their cues up front so the
            # short video queue does not make subtitle timing depend on how
            # quickly the decoder thread runs after play() returns.
            self._loader_stop.clear()
            self._load_active_cues(0)
            self.ffmpeg.seek(0)
        if not audio is None:
            self._audioPreQ=AudioFifo()
            self._audioQ=Queue(maxsize=self.loader["audio_queue_max"])
            self.loader["frame_size"]=self.info["streams"]["audio"][audio]["frame_size"]
        if not video is None:
            self._videoQ=Queue(maxsize=self.loader["video_queue_max"])
        self.loader["generator"] = self.ffmpeg.demux(*self._selected_streams)
        self._start_loader()
        if block:
            self._wait_loaded()
        self.stopwatch.start()
    def _start_loader(self):
        self.loader["loaded"] = False
        self._loader_error = None
        self._loader_stop.clear()
        self._buffer_ready.clear()
        self.loader["state"] = "load"
        self.loader["thread"] = threading.Thread(target=self._loader)
        self.loader["thread"].start()
    def _wait_loaded(self):
        self._buffer_ready.wait()
        if self._loader_error is not None:
            raise self._loader_error
    def _queues(self):
        return [getattr(self, "_" + kind + "Q") for kind in ("audio", "video")
                if self.loader[kind] is not None]
    def _queue_items(self):
        return [(kind, getattr(self, "_" + kind + "Q"))
                for kind in ("audio", "video") if self.loader[kind] is not None]
    def mark_video_consumer_started(self):
        self._video_consumer_started.set()

    def disable_video_output(self):
        """Stop creating video images after the destination widget is gone."""
        with self._video_queue_lock:
            self._video_output_disabled.set()
            self._video_consumer_started.set()
            if self.loader["video"] is None:
                return
            queue = self._videoQ
            while True:
                try:
                    item = queue.get_nowait()
                except Empty:
                    break
                self._release_video_frame(item)
    def _update_loaded(self):
        queues = self._queue_items()
        # Audio backpressure must allow startup even when another selected
        # stream has not reached its minimum prebuffer yet. Video can drop
        # stale frames only after its renderer has consumed the first frame.
        if queues and (all(q.qsize() >= self.loader[f"{kind}_queue_min"]
                           for kind, q in queues)
                       or any(kind == "audio" and q.full() for kind, q in queues)
                       or any(kind == "video" and q.full()
                              and not self._video_consumer_started.is_set()
                              for kind, q in queues)):
            self.loader["loaded"] = True
            self._buffer_ready.set()

    @staticmethod
    def _release_video_frame(item):
        if item is None:
            return
        image = item[1]
        close = getattr(image, "close", None)
        if close is not None:
            close()

    def _enqueue(self, kind, frame):
        queue = getattr(self, "_" + kind + "Q")
        if kind == "video":
            while not self._loader_stop.is_set():
                with self._video_queue_lock:
                    if self._video_output_disabled.is_set():
                        self._release_video_frame(frame)
                        return
                    try:
                        queue.put_nowait(frame)
                        self._update_loaded()
                        return
                    except Full:
                        if self._video_consumer_started.is_set():
                            try:
                                stale = queue.get_nowait()
                            except Empty:
                                continue
                            self._release_video_frame(stale)
                            continue
                self._loader_stop.wait(0.001)
            self._release_video_frame(frame)
            return
        while not self._loader_stop.is_set():
            try:
                queue.put_nowait(frame)
                self._update_loaded()
                return
            except Full:
                # Audio is lossless. Wait for the sounddevice callback to
                # consume buffered samples before demuxing more packets.
                self._loader_stop.wait(0.001)
    def _loader(self):
        reached_eof = False
        try:
            if self._seek_point is not None and self._subtitle_stream is not None:
                self._load_active_cues(self._seek_point)
                if self._loader_stop.is_set():
                    return
                self._seek_demux(self._seek_point)
            generator = self.loader["generator"]
            while not self._loader_stop.is_set():
                if (self.loader["state"] == "pause"
                        or any(kind == "audio" and queue.full()
                               for kind, queue in self._queue_items())):
                    self._loader_stop.wait(0.001)
                    continue
                try:
                    item = next(generator)
                except StopIteration:
                    reached_eof = True
                    break
                if item.stream.type == "subtitle":
                    for cue in decode_cues(item, bool(self._ass_header)):
                        if self._seek_point is None or cue[0] > self._seek_point:
                            self._subtitleQ.put(cue)
                    continue
                for frame in item.decode():
                    if self._loader_stop.is_set():
                        return
                    # Seeking lands on a preceding keyframe. Decode from it,
                    # but only enqueue frames at or after the requested time.
                    if (self._seek_point is not None and frame.time is not None
                            and frame.time < self._seek_point):
                        continue
                    if isinstance(frame, av.AudioFrame):
                        kind = "audio"
                    elif isinstance(frame, av.VideoFrame):
                        kind = "video"
                        if self._video_output_disabled.is_set():
                            continue
                        # Avoid spending image-conversion time on video the
                        # renderer would discard. Leave 400 ms of the renderer's
                        # lateness allowance for conversion and Tk drawing.
                        if (self.loader["loaded"] and not self.stopwatch.isStop
                                and frame.time is not None
                                and self.stopwatch.getTime() - frame.time > 0.1):
                            continue
                    else:
                        warnings.warn("Unknown frame type.", Warning)
                        continue
                    processors = tuple(self.loader[kind + "_processor"])
                    for output in self._process_frames([frame], processors):
                        self._enqueue(kind, output)
            if reached_eof and not self._loader_stop.is_set():
                for kind in ("audio", "video"):
                    if self.loader[kind] is not None:
                        self._flush_processors(kind)
        except Exception as error:
            self._loader_error = error
        finally:
            self.loader["state"] = "stop"
            if not self._loader_stop.is_set():
                self.loader["loaded"] = any(not q.empty() for q in self._queues())
            # EOF (including an empty tail) and decoding errors also end a
            # blocking load/seek; neither may leave the caller waiting forever.
            self._buffer_ready.set()
    def seek(self, point, block=True):
        # The container and its iterator must not be used by the old worker
        # while we seek or clear its queues.
        self.stop()
        self.clear()
        if self._subtitle_stream is None:
            self._seek_demux(point)
        self._queue_external_cues(point)
        self._seek_point = point
        self._video_consumer_started.clear()
        self.stopwatch.setTime(point)
        self._start_loader()
        if block:
            self._wait_loaded()
        self.stopwatch.start()

    def _seek_demux(self, point):
        self.ffmpeg.seek(int(point * av.time_base))
        self.loader["generator"] = self.ffmpeg.demux(*self._selected_streams)

    def _queue_external_cues(self, point):
        for cue in self._external_cues:
            if cue[1] > point:
                self._subtitleQ.put(cue)

    def _load_active_cues(self, point):
        # Preload the remaining text cues. Subtitle streams are small and this
        # keeps display timing independent from video queue backpressure.
        self.ffmpeg.seek(min(0, self.ffmpeg.start_time or 0))
        packets = self.ffmpeg.demux(self._subtitle_stream)
        try:
            for packet in packets:
                if self._loader_stop.is_set():
                    break
                for cue in decode_cues(packet, bool(self._ass_header)):
                    if cue[1] > point:
                        self._subtitleQ.put(cue)
        finally:
            packets.close()

    def clear(self):
        generator = self.loader.pop("generator", None)
        if generator is not None:
            generator.close()
        if hasattr(self, "_audioPreQ"):
            self._audioPreQ = AudioFifo()
        for kind, queue in self._queue_items():
            while True:
                try:
                    item = queue.get_nowait()
                except Empty:
                    break
                if kind == "video":
                    self._release_video_frame(item)
        if self._subtitleQ is not None:
            queue = self._subtitleQ
            while True:
                try:
                    queue.get_nowait()
                except Empty:
                    break
    def pause(self):
        self.loader["state"]="pause"
        self.stopwatch.stop()
    def resume(self):
        self.loader["state"]="load"
        self.stopwatch.start()
    def stop(self, block=True):
        self.loader["state"]="stop"
        self._loader_stop.set()
        if block and self.loader["thread"] is not None:
            self.loader["thread"].join()
        if block:
            self.clear()
            self._reset_processors()
            self.loader["loaded"] = False
        self.stopwatch.stop()
    def close(self):
        self.stop()
        self.ffmpeg.close()
