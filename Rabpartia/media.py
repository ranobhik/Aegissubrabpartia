"""Stream the first audio track into a compact peak envelope (100 values/s)."""
import av
import numpy as np

from subtitles import MAX_MS


def envelope(path, cancelled=lambda: False):
    rate, block = 12000, 120
    peaks = np.zeros(6000, dtype=np.float32)
    used = 0
    with av.open(str(path)) as media:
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
    return np.minimum(peaks[:used], 1.0)
