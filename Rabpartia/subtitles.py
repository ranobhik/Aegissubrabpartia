"""Subtitle file I/O and timeline queries, independent of the GUI."""
from bisect import bisect_left, bisect_right
from dataclasses import replace
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import pysubs2

MAX_MS = 35_999_990  # ASS 9:59:59.99


def clock(ms):
    seconds, fraction = divmod(max(0, int(ms)), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02}.{fraction:03}'


def snap(ms):
    return max(0, min(MAX_MS, round(ms / 10) * 10))


def read(path):
    path = Path(path)
    data = path.read_bytes()
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = data.decode('utf-16')
    else:
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = data.decode('cp1251')
    fmt = path.suffix[1:].lower()
    if fmt not in ('srt', 'ass'):
        raise ValueError('Поддерживаются файлы .ass и .srt')
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    doc = pysubs2.SSAFile.from_string(text, format_=fmt, keep_unknown_html_tags=True)
    if not doc.events and (fmt != 'ass' or '[Events]' not in text):
        raise ValueError('В файле не найдены субтитры.')
    if fmt == 'ass':
        count = len(re.findall(r'(?im)^(?:Dialogue|Comment):', text))
        if count != len(doc.events):
            raise ValueError('Не все строки ASS удалось прочитать.')
    if any(e.start < 0 or e.end > MAX_MS or e.start > e.end for e in doc.events):
        raise ValueError('Проверьте границы реплик. Допустимый диапазон: 0–9:59:59.990.')
    return doc


def write(doc, path):
    """Atomically replace the destination only after a complete UTF-8 write."""
    path = Path(path)
    fmt = path.suffix.lower().lstrip('.')
    if fmt not in ('ass', 'srt'):
        raise ValueError('Выберите расширение .ass или .srt')
    if fmt == 'ass':
        for row, e in enumerate(doc.events, 1):
            if ',' in e.name or '\n' in e.name:
                raise ValueError(f'Проверьте имя актёра в строке {row}.')
            if e.start < e.end and (e.start + 5) // 10 == (e.end + 5) // 10:
                raise ValueError(f'Строка {row} слишком короткая для ASS (шаг 10 мс).')
    contents = doc.to_string(fmt).encode('utf-8-sig')
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(contents)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def split_line(line, ms, cursor):
    ms = snap(ms)
    if not line.start < ms < line.end:
        raise ValueError('Для разделения поставьте курсор внутри реплики.')
    text = line.text.replace(r'\N', '\n')
    if 0 < cursor < len(text):
        if text[:cursor].rfind('{') > text[:cursor].rfind('}'):
            raise ValueError('Перенесите курсор за пределы тега ASS.')
        left, right = text[:cursor].rstrip(), text[cursor:].lstrip()
    else:
        left, right = text, ''
    return [replace(line, end=ms, text=left.replace('\n', r'\N')),
            replace(line, start=ms, text=right.replace('\n', r'\N'))]


class TimeIndex:
    """Keep original ASS row order. Only search the visible time interval."""
    def __init__(self, lines):
        self.lines = lines
        self.rows = sorted(range(len(lines)), key=lambda i: lines[i].start)
        self.starts = []
        self.ends = []
        self.overlaps = set()
        last = -1
        for row in self.rows:
            e = lines[row]
            self.starts.append(e.start)
            self.ends.append(max(self.ends[-1] if self.ends else 0, e.end))
            if e.is_comment:
                continue
            if last != -1 and e.start < lines[last].end:
                self.overlaps.update((last, row))
            if last == -1 or e.end > lines[last].end:
                last = row
        self.duration = self.ends[-1] if self.ends else 0

    def between(self, start, end):
        a = bisect_right(self.ends, start)
        b = bisect_left(self.starts, end)
        return [i for i in self.rows[a:b] if self.lines[i].end > start]

    def caption(self, ms):
        rows = sorted(self.between(ms, ms + 1), key=lambda i: self.lines[i].layer)
        return '\n'.join(self.lines[i].plaintext for i in rows if self.lines[i].is_text)
