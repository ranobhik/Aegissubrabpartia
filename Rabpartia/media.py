"""Stream the first audio track into a compact peak envelope (100 values/s)."""
import av
import numpy as np

from subtitles import MAX_MS


def open_local(path):
    # Keep PyAV from following network protocols embedded in local playlists.
    return av.open(str(path), options={'protocol_whitelist': 'file'})


def envelope(path, cancelled=lambda: False):
    rate, block = 12000, 120
    peaks = np.zeros(6000, dtype=np.float32)
    used = 0
    with open_local(path) as media:
        if not media.streams.audio:
            return peaks[:0]
        stream = media.streams.audio[0]
        origin = (media.start_time or 0) / av.time_base
        resample = av.AudioResampler(format='fltp', layout='mono', rate=rate)
        position = 0

        def samples():
            for decoded in media.decode(stream):
                if cancelled():
                    return
                yield from resample.resample(decoded)
            yield from resample.resample(None)

        for frame in samples():
            if cancelled():
                return None
            if frame.pts is not None:
                position = round((frame.time - origin) * rate)
            data = np.abs(frame.to_ndarray().ravel())
            start = max(0, position)
            data = data[start - position:]
            position += frame.samples
            if not len(data):
                continue
            first = start // block
            end = (start + len(data) + block - 1) // block
            if end > MAX_MS // 10 + 1:
                raise ValueError('Аудиодорожка длиннее 10 часов.')
            if end > len(peaks):
                peaks.resize(max(end, 2 * len(peaks)), refcheck=False)
            # Preserve peaks crossing decoder frame boundaries, as well as PTS gaps.
            offsets = np.arange(end - first) * block - start % block
            offsets[0] = 0
            np.maximum(peaks[first:end], np.maximum.reduceat(data, offsets), out=peaks[first:end])
            used = max(used, end)
    if cancelled():
        return None
    peaks = peaks[:used]
    np.nan_to_num(peaks, copy=False, nan=0., posinf=1.)
    return np.minimum(peaks, 1.0, out=peaks)


class FrameReader:
    """Read still frames without relying on Qt playback having started.

    Owned by a single worker. Keep a lookahead frame to select by timestamp
    rather than assuming a constant frame rate or seeking on every mouse move.
    """
    def __init__(self, media):
        self.media = media
        self.stream = media.streams.video[0]
        self.origin = (media.start_time or 0) / av.time_base
        self.frames = iter(media.decode(self.stream))
        self.current = self.following = None
        self.last_target = self.origin

    def at(self, ms, cancelled=lambda: False):
        target = self.origin + ms / 1000
        backwards = self.current is not None and target < self.current.time - 1e-7
        if backwards or target > self.last_target + .75:
            # Seek backwards to a keyframe, then decode up to the requested PTS.
            self.media.seek(int(target / self.stream.time_base), stream=self.stream, backward=True)
            self.frames = iter(self.media.decode(self.stream))
            self.current = self.following = None
        self.last_target = target
        while not cancelled():
            if self.following is None:
                self.following = next(self.frames, None)
                if self.following is None:
                    break
                if self.following.time is None:
                    self.following = None
                    continue
            if self.current is not None and self.following.time > target + 1e-7:
                break
            self.current, self.following = self.following, None
        if cancelled() or self.current is None:
            return None
        # Cap conversion cost for 4K sources; the editor only displays a preview.
        scale = min(1., 1920 / max(self.current.width, self.current.height))
        width = max(1, round(self.current.width * scale))
        height = max(1, round(self.current.height * scale))
        rgb = self.current.reformat(width=width, height=height, format='rgb24')
        return np.ascontiguousarray(rgb.to_ndarray())
