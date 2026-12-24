Tkinter media playback and still-image display for Python 3.11 and later.
The package is installed as `tkmedia` and imported as `media`.

## Installation

```sh
pip install tkmedia
```

The examples on this page describe the current repository. For features
that are newer than the published package, install from GitHub.

```sh
pip install git+https://github.com/Marusoftware/tkmedia3.git
```

Python must include Tkinter, and audio playback requires PortAudio. On
Debian and Ubuntu, install the system dependencies with
`sudo apt install python3-tk libportaudio2`.

Styled ASS/SSA subtitles also use the optional system libass shared library
(`libass9` on Debian and Ubuntu). Without it, subtitles display as plain
text. The renderer uses installed system fonts, so install fonts covering
the subtitle's language. Fonts attached to an MKV are currently unused.

## Play a video

This complete example opens a file, selects its first video and audio
tracks when present, and releases playback resources when the window closes.

```python
import tkinter as tk
from tkinter import filedialog

from media import Media

root = tk.Tk()
root.title("tkmedia")
path = filedialog.askopenfilename(parent=root)
if not path:
    root.destroy()
else:
    player = Media(path)
    label = tk.Label(root)
    label.pack(fill="both", expand=True)

    def close():
        player.close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    streams = player.info["streams"]
    player.play(
        video=0 if streams["video"] else None,
        audio=0 if streams["audio"] else None,
        videoFrame=label,
        video_size="auto",
    )
    root.mainloop()
```

The snippets below reuse `player` and `label`. Apply playback options to
the example's existing `play()` call, and configure widgets before entering
`root.mainloop()`.

Call `media.Media.play` once to start playback. Both `video` and `audio`
default to `None`, so select the tracks you want to play explicitly. A
video needs a Tkinter Label or Canvas. Audio-only playback can use
`player.play(audio=0)` without a video widget.

Tkinter's main loop must run for video to update. Create the player and
call its playback controls on the Tkinter thread. Opening a file,
buffering playback, and seeking can block that thread briefly.

### Playback controls

After starting playback, bind buttons or other application controls to
these methods.

| Operation | Call | Required state |
| --- | --- | --- |
| Pause | `player.pause()` | Playing |
| Resume | `player.resume()` | Paused after starting playback |
| Seek to 12.5 seconds | `player.seek(12.5)` | Playing |
| Stop playback | `player.stop()` | An open player |
| Release resources | `player.close()` | Call when finished, before destroying the window |

Seeking resumes playback at the requested position. To seek from a paused
state, resume first, seek, then pause again if needed. A seek discards
buffered audio and video and restores subtitles active at the target.
Use `player.stopwatch.getTime()` to read the current position in seconds.

`player.status` reflects the last playback control (`"play"`, `"pause"`,
`"stop"`, or `"close"`). It does not signal end of file. To replay a stopped
or exhausted file, close the player and create a new `media.Media` instance.
The capitalized controls (`Play`, `Pause`, `Resume`, `Seek`, `Stop`, `Close`)
are compatibility aliases for the lowercase methods.

## Select tracks and audio output

Inspect `player.info["streams"]` before selecting tracks. Each of its
`"video"`, `"audio"`, and `"subtitles"` entries is a list of dictionaries.
Track selectors use a zero-based position within the corresponding list.
The `"index"` value inside a dictionary is the container-wide stream index.

### `Media.info` structure

`player.info` is a dictionary. Its keys depend on the opening mode. The
container fields are available in both modes, while the media properties
and `"streams"` are added in read mode (`mode="r"`).

| Key | Python type | Description |
| --- | --- | --- |
| `codec_name` | `list[str]` | Container format names. A comma-separated PyAV value is split into a list. |
| `codec_long` | `str` | Human-readable container format name. |
| `mode` | `Literal["r", "w"]` | Mode passed to `Media`. |
| `bit_rate` | `int \| None` | Container bit rate. Read mode only. |
| `duration` | `int \| None` | Container duration in microseconds. Read mode only. |
| `size` | `int \| None` | Container size in bytes. Read mode only. |
| `start_time` | `int \| None` | Container start time in microseconds. Read mode only. |
| `streams` | `dict[Literal["video", "audio", "data", "subtitles", "other"], list[dict \| None]]` | Stream information grouped by stream type. Read mode only. |

The `"streams"` dictionary always has the keys `"video"`, `"audio"`,
`"data"`, `"subtitles"`, and `"other"`. Each value is a list, which is
empty when the container has no stream of that type. Video, audio, and
subtitle entries are dictionaries with the following fields.

| Field | Python type | Description |
| --- | --- | --- |
| `duration` | `int \| None` | Stream duration in the stream's time base. |
| `id` | `int` | Stream ID reported by the container. |
| `index` | `int` | Container-wide stream index. |
| `lang` | `str \| None` | Language metadata, when available. |
| `meta` | `dict[str, str]` | Metadata attached to the stream. |
| `codec_name` | `str` | Codec name. |
| `codec_long` | `str` | Human-readable codec name. |
| `time_base` | `fractions.Fraction \| None` | Time base used by stream timestamps, when available. |
| `start_time` | `int \| None` | Stream start timestamp in its time base. |

Video and audio entries also contain these fields.

| Field | Python type | Description |
| --- | --- | --- |
| `frame_count` | `int` | Number of frames reported by the stream. |
| `bit_rate` | `int \| None` | Codec bit rate, when available. |
| `delay` | `int` | Codec delay. |

Audio entries add `channel: int`, `channel_name: str`, `sample_rate: int`,
and `frame_size: int`. Video entries add `width: int`, `height: int`,
`fps: fractions.Fraction | None`, and
`aspect_ratio: fractions.Fraction | None`.

Subtitle entries contain the common fields above, without `frame_count`,
`bit_rate`, or `delay`. At present, entries in the `"data"` and `"other"`
lists are `None` because those stream types do not have a dictionary
representation in this implementation.

Values provided by PyAV may be `None` when the container or codec does not
report that information. A missing stream is represented by an empty list.

```python
for number, track in enumerate(player.info["streams"]["audio"]):
    print(number, track["codec_name"], track["lang"], track["channel_name"])
```

Video entries include `width`, `height`, and `fps`. Audio entries include
`sample_rate`, `channel`, and `channel_name`. Subtitle entries include
`codec_name`, `lang`, and `meta`. Language and duration information can be
missing. The container's `player.info["duration"]` is in microseconds.
Stream-level durations use each stream's `time_base`.

The default audio output is stereo. The decoder downmixes multichannel
input using its channel layout. Select an output device and layout when
starting playback.

```python
from media.audio import getDevices

print(getDevices())
player.play(audio=0, audioDevice=None, audio_layout="stereo")
```

`audioDevice=None` uses the sounddevice default output device. An integer
selects a device by its sounddevice index. Supported output layouts are
`"mono"`, `"stereo"`, `"5.1"`, and `"7.1"`; the selected device must support
the requested channel count.

### Playback buffers

Audio and video use independent bounded queues. The defaults are 8 to 24
audio batches and 2 to 4 video frames. An audio batch is one decoded audio
frame, commonly around 1024 samples per channel. At 48 kHz, 8 such batches
represent about 170 ms and 24 represent about 512 ms. The actual duration
depends on the source codec and sample rate. Video queue counts are frames,
so 2 to 4 frames represent about 67 to 133 ms at 30 fps.

Pass queue limits to `play()` to tune startup buffering and memory use.

```python
player.play(
    video=0,
    audio=0,
    videoFrame=label,
    audio_queue_min=12,
    audio_queue_max=36,
    video_queue_min=2,
    video_queue_max=6,
)
```

Each `*_queue_min` value is the target number of decoded items to prebuffer
before playback. Each `*_queue_max` value is the maximum number of items
retained. Values must be positive integers, and the minimum cannot exceed
the maximum. Playback can also start when a queue reaches its limit, so a
slower selected track cannot hold up startup indefinitely. Audio waits for
space when its queue is full so samples are preserved. Video keeps its first
frames until the renderer consumes one, then drops the oldest queued frame
when full so the renderer can catch up. Frame timestamps remain attached to
queued items, so presentation continues against the shared playback clock.
Seeking, stopping, and closing stop the decoder before clearing buffers.

## Audio and video filters

`media.AudioFilter` and `media.VideoFilter` wrap a PyAV Filter Graph. Add
filters in the order they should run. The graph connects the source, each
filter, and the matching buffer sink automatically.

Create and configure the filter wrappers, then register them with
`Media.add_audio_filter()` or `Media.add_video_filter()` before calling
`Media.play()`. Media places each graph before the normal audio-array or
video-image conversion, so applications do not need to access the internal
processor lists.

### Video example

```python
from media import Media, VideoFilter

player = Media("input.mp4")
video_filter = VideoFilter(stream=player.ffmpegs.video[0])
video_filter.addFilter("scale", "1280:720")

# The eq filter may be missing from some FFmpeg builds.
if "eq" in video_filter.availableFilters():
    video_filter.addFilter("eq", "brightness=0.05:contrast=1.1")

player.add_video_filter(video_filter)
player.play(video=0, videoFrame=label)
```

`scale` changes the decoded frame dimensions. `eq` adjusts brightness and
contrast when that filter is available. Both are applied in the order added.
Omit the `eq` step when it is unavailable.

### Audio example

```python
from media import AudioFilter, Media

player = Media("input.mp4")
audio_filter = AudioFilter(stream=player.ffmpegs.audio[0])
audio_filter.addFilter("volume", "0.8")
audio_filter.addFilter("aresample", "44100")

player.add_audio_filter(audio_filter)
player.play(audio=0)
```

`volume` adjusts the signal level. `aresample` changes the sample rate. The
resulting sample rate is also used to open the audio output device.

### Combining audio and video filters

Add multiple filters to one graph to build a sequential chain. Audio and
video graphs are independent, and both can be registered for one player.

```python
video_filter = VideoFilter(stream=player.ffmpegs.video[0])
video_filter.addFilter("scale", "1280:720")
if "eq" in video_filter.availableFilters():
    video_filter.addFilter("eq", "brightness=0.05:contrast=1.1")

audio_filter = AudioFilter(stream=player.ffmpegs.audio[0])
audio_filter.addFilter("volume", "0.8")
audio_filter.addFilter("aresample", "44100")

player.add_video_filter(video_filter)
player.add_audio_filter(audio_filter)
player.play(video=0, audio=0, videoFrame=label)
```

The `eq` step in this combined example also requires that filter to be
available in the installed FFmpeg build. When multiple graphs of the same
type are registered, they run in registration order.

When no filter is registered, decoded video and audio continue to be
converted to Pillow images and NumPy arrays as before. The `Process` method
returns a list-like batch of zero, one, or multiple frames. Media expands
that batch before passing frames to the normal output conversion. A filter
that buffers input can return an empty batch temporarily, so no invalid
value is passed to the conversion step.

### Filter API and lifecycle

Both wrappers accept the selected PyAV stream as `stream`. Video source
parameters can instead be supplied with `width`, `height`, `format`, and
`time_base`. Audio source parameters can be supplied with `sample_rate`,
`format`, `layout` or `channels`, and `time_base`.

| Method | Description |
| --- | --- |
| `Media.add_audio_filter(graph)` | Register an `AudioFilter` before playback. It runs before conversion to NumPy arrays. |
| `Media.add_video_filter(graph)` | Register a `VideoFilter` before playback. It runs before conversion to Pillow images. |
| `addFilter(name, args=None, **options)` | Append and connect one FFmpeg filter. Each call rebuilds and configures the sequential graph. |
| `Process(frame)` | Push one frame and return all output currently available. Media calls this automatically for registered graphs. |
| `flush()` | Send EOF and return delayed output frames. Media calls this automatically at natural EOF. |
| `reset()` | Rebuild the graph and discard buffered frames. Media does this after a seek and when stopping. |
| `getFilter()` | Return the configured PyAV filter contexts. `getFilter(name)` returns the first context matching its filter name or node name. |
| `availableFilters()` | Return the set of filter names available in the active PyAV/FFmpeg build. |

Filter availability depends on the FFmpeg libraries bundled with or linked
by the installed PyAV package. Check `availableFilters()` before adding an
optional filter. Invalid names, arguments, incompatible frame formats, and
graph configuration errors are raised to the caller and also reported by a
blocking `Media.play()` or seek operation when they occur in the loader.

Filter graphs add CPU and memory work to decoding. Some filters buffer many
frames or produce delayed output. Natural end of file sends EOF to each
registered graph and routes the remaining frames through the processors
that follow it. `stop()` and `close()` discard pending graph output. `seek()`
stops the decoder, clears queued frames, and rebuilds the graphs so output
from the previous position cannot appear after the seek.

Build and register graphs before the first call to `Media.play()`; registering
another graph after playback has started raises `RuntimeError`. A graph that
is already registered can be reconfigured after stopping playback, because
Media resets it when stopping. Changing a graph while it is actively
processing raises `RuntimeError`. For advanced use, the PyAV graph and source
are exposed as `filter` and `src`, and the configured sink is available as
`sink`. Direct PyAV graph operations must follow PyAV's graph lifecycle and
must not race with Media processing.

## Fit video to a widget

Use `video_size="auto"` to scale decoded frames to the current size of the
`videoFrame` widget. The size follows `<Configure>` events automatically.
Tk dimensions are read on the Tkinter thread and cached for the decoder
thread. The image keeps its aspect ratio and is never enlarged beyond the
source resolution. Until Tk has assigned a usable geometry, the initial
decode bound is 640 by 360 pixels.

```python
player.play(video=0, videoFrame=label, video_size="auto")
```

A fixed `video_size=(640, 360)` still fits frames inside those pixel bounds
while preserving their aspect ratio. A callable can still supply custom
bounds, but it runs on the decoder thread and must not access Tk widgets.
Omit `video_size` to keep the source dimensions. Temporary widget sizes of
zero or one pixel are ignored until a usable size is reported. The automatic
size listener is removed when playback stops or the widget is destroyed.

For Canvas output, pass `videoFrame=canvas, frame_type="canvas"`.
Images are drawn at `(0, 0)` with a northwest anchor. The Canvas image item
is reused between frames. The caller controls the widget dimensions.

## Display a still image

```python
from media import Picture

picture = Picture("photo.jpg")
picture.show(label, size=(640, 360))
# Or display in a Canvas
# picture.show(canvas, frame_type="canvas", size=(640, 360))
```

`media.Picture` accepts a path, a binary file object, or a Pillow image.
It loads its own image copy and applies EXIF orientation. Keep the
`Picture` instance while its image is visible. A supplied file object or
Pillow image remains owned by the caller.

The optional `size` fits the image inside positive pixel bounds while
preserving its aspect ratio. `media.Picture.show` can update the size or move
the image to another widget. A picture displays in one widget at a time.
Call `media.Picture.hide` to remove it while retaining the loaded image, or
`media.Picture.close` to also release the image. All display methods run on
the Tkinter thread. Animated images display their initially selected frame.

## Display subtitles

Select an embedded subtitle track when starting video playback.

```python
print(player.info["streams"]["subtitles"])
player.play(video=0, audio=0, videoFrame=label, subtitle=0)
```

For an external subtitle file, pass `subtitle_file` instead.

```python
player.play(video=0, videoFrame=label, subtitle_file="captions.srt")
```

Select at most one source. Subtitles require video output and follow the
playback clock during pause, resume, and seek. Both Label and Canvas
output support subtitles. External files use their first subtitle track
and are loaded into memory before playback.

| Subtitle format | Display |
| --- | --- |
| Text subtitles decoded by PyAV, including SRT and MP4 timed text | Plain text overlay at the bottom of the widget |
| ASS/SSA with system libass | Styles, positioning, and timed effects composited onto the video |
| ASS/SSA without libass | Plain text overlay |
| Blu-ray PGS and DVD/VobSub bitmap subtitles | Unsupported; selecting a track raises `media.exception.MediaFileError` |

Styled ASS/SSA uses the script's layout and system fonts. Font substitution
can change appearance. Text overlays wrap to the widget's width.

## API reference

Use `media.Media` for playback and `media.Picture` for still images.
The classes `media.Audio` and `media.Video` expose the lower-level playback
components used by `Media`. Audio device queries are in `media.audio`,
and playback exceptions are in `media.exception`.

`media.AudioFilter` and `media.VideoFilter` provide sequential PyAV Filter
Graphs for decoded audio and video. See [Audio and video filters](#audio-and-video-filters)
for setup, processor registration, examples, and lifecycle details.
Recording and writing media are still unfinished. The supported examples
use read mode and playback output.

## Build the documentation

From a checkout with the project dependencies installed, run the same
pdoc3 command used by GitHub Pages.

```sh
python -m pip install -r docs/requirements.txt
python -m pdoc --html --force --template-dir docs/templates --output-dir build/docs media
python -m http.server --directory build/docs/media 8000
```

Open [the local documentation](http://localhost:8000/).
Edit this guide in `docs/guide.md` and API descriptions in the corresponding
Python docstrings. pdoc3 includes this guide in the package's landing page.
