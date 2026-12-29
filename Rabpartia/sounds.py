"""Local YAMNet inference and timestamp refinement, independent of Qt."""
from bisect import bisect_right
from collections import Counter
from itertools import chain

import av
from media import open_local
import numpy as np

from pipeline import TOOLS
from subtitles import MAX_MS, snap

CATEGORIES = {
    'визг': [11], 'крик': [6, 7, 8, 9, 10], 'смех': [13, 17], 'хихиканье': [14, 15],
    'усмешка': [16], 'смешок': [18], 'плач': [19, 20], 'всхлип': [21], 'стон': [22, 33],
    'вздох': [23], 'резкий вдох': [39], 'кряхтение': [34], 'тяжёлое дыхание': [40],
    'фырканье': [41], 'кашель': [42], 'откашливание': [43], 'чихание': [44],
    'шмыганье': [45], 'дыхание': [36, 37], 'икота': [54], 'мычание': [32],
    'свист': [35], 'храп': [38],
}
FAMILY = {'визг':'крик', 'хихиканье':'смех', 'усмешка':'смех', 'смешок':'смех', 'всхлип':'плач'}
REVIEW_COLUMNS = 1 + max(max(labels) for labels in CATEGORIES.values())
HOP, WINDOW = 7680, 15600


def analyse(path, track, tick, model=TOOLS / 'yamnet.onnx', *, compact=False):
    import onnxruntime as ort
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    session = ort.InferenceSession(str(model), opts, providers=['CPUExecutionProvider'])
    rows, levels = [], []
    # Keep 30 s plus the overlap. Keep only RMS and class scores between batches.
    step = HOP * 62
    buf = np.zeros(step + WINDOW - HOP, dtype='f')
    base = used = 0

    def infer(n, final=False):
        count = (n + HOP - 1) // HOP if final else step // HOP
        if not count:
            return
        samples = np.pad(buf[:n], (0, (count-1)*HOP + WINDOW - n))
        scores, = session.run(['output_0'], {'waveform': samples})
        # Interactive review only needs the listed human sounds and speech.
        rows.append(scores[:count, :REVIEW_COLUMNS].copy() if compact else scores[:count])
        energy = samples[:count*HOP].reshape(-1, 320)
        levels.append(np.sqrt((energy**2).mean(axis=1)))

    with open_local(path) as media:
        stream = media.streams.audio[track]
        origin = (media.start_time or 0) / av.time_base
        resampler = av.AudioResampler(format='fltp', layout='mono', rate=16000)
        seconds = (media.duration or 0) / av.time_base
        for decoded in chain(media.decode(stream), [None]):
            for frame in resampler.resample(decoded):
                pos = round((frame.time - origin) * 16000) if frame.pts is not None else base + used
                if pos + frame.samples > MAX_MS * 16:
                    raise ValueError('Дорожка длиннее 10 часов.')
                data = frame.to_ndarray().ravel()
                end = pos + len(data)
                while end > base + used:
                    left = max(base + used, pos)
                    right = min(base + len(buf), end)
                    if right > left:
                        buf[left-base:right-base] = data[left-pos:right-pos]
                    used = right - base
                    if used < len(buf):
                        break
                    tick(min(98, int(base / 160 / seconds)) if seconds else -1)
                    infer(used)
                    base += step
                    buf[:used-step] = buf[step:]
                    used -= step
                    buf[used:] = 0
        infer(used, True)
    if not rows:
        raise ValueError('Нет звука для анализа.')
    tick(99)
    return np.concatenate(rows), np.concatenate(levels), (base + used) // 16


def detect(analysis, enabled, threshold, minimum, intervals, exclude, speech_limit=.8):
    scores, rms, length = analysis
    if not enabled:
        return []
    speech = scores[:, [0, 1, 2, 3, 4, 12]].max(axis=1)
    values = np.stack([scores[:, CATEGORIES[k]].max(axis=1) for k in enabled], axis=1)
    groups = []
    for i, best in enumerate(values.argmax(axis=1)):
        score = float(values[i, best])
        if score < threshold + (.25 if speech[i] > speech_limit else 0):
            continue
        name = enabled[best]
        family = FAMILY.get(name, name)
        if not groups or groups[-1][0] != family or i - groups[-1][2] > 2:
            groups.append([family, i, i, Counter(), 0])
        g = groups[-1]
        g[2] = i
        g[3][name] += score
        g[4] = max(g[4], score)
    merged = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    # Integral of the union of dialogue intervals. Two binary searches per hit
    # instead of scanning every line for each candidate.
    starts = []
    prefix = [0]
    for a, b in merged:
        starts.append(a)
        prefix.append(prefix[-1] + b - a)

    def covered(ms):
        i = bisect_right(starts, ms)
        return prefix[i] - max(0, merged[i-1][1] - ms) if i else 0

    events = []
    for _, first, last, counts, score in groups:
        # 20 ms windows, bridge gaps up to 60 ms around the loudest point.
        lo, hi = first*24 + 12, min(len(rms), last*24 + 37)
        peak = lo + int(rms[lo:hi].argmax())
        limit = max(.0001, rms[peak]*.25)
        a = b = peak
        while a > max(0, lo-23) and rms[max(a-3, 0):a].max() >= limit:
            a -= 1
        while b < min(len(rms)-1, hi+22) and rms[b+1:b+4].max() >= limit:
            b += 1
        start, end = a*20, min(length, (b+1)*20)
        if end-start < minimum:
            start = max(0, (start + end - minimum)//2)
            end = min(length, start + minimum)
        start, end = snap(start), snap(end)
        if end <= start:
            continue
        if exclude < 100:
            overlap = covered(end) - covered(start)
            if overlap * 100 >= max(1, exclude) * (end-start):
                continue
        events.append((start, end, counts.most_common(1)[0][0], score))
    result = []
    for event in sorted(events):
        while result and result[-1][1] > event[0] + 50 and result[-1][3] < event[3]:
            result.pop()
        if not result or result[-1][1] <= event[0] + 50:
            result.append(event)
    return result
