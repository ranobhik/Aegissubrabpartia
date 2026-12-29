"""Subtitle file I/O and timeline queries, independent of the GUI."""
from bisect import bisect_left, bisect_right
from dataclasses import replace
from itertools import groupby
import math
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
    if path.suffix.lower() not in ('.srt', '.ass'):
        raise ValueError('Поддерживаются файлы .ass и .srt')
    data = path.read_bytes()
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = data.decode('utf-16')
    else:
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = data.decode('cp1251')
    fmt = path.suffix[1:].lower()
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
    for style in doc.styles.values():
        sizes = (style.fontsize, style.outline, style.shadow, style.marginl, style.marginr, style.marginv)
        if not all(abs(x) < 1_000_000 and math.isfinite(x) for x in sizes):
            raise ValueError('Недопустимые размеры в стиле ASS.')
    return doc


def write(doc, path):
    """Atomically replace the destination only after a complete UTF-8 write."""
    path = Path(path)
    fmt = path.suffix.lower().lstrip('.')
    if fmt not in ('ass', 'srt'):
        raise ValueError('Выберите расширение .ass или .srt')
    if fmt == 'ass':
        validate_ass(doc)
    contents = doc.to_string(fmt).encode('utf-8-sig')
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(contents)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def validate_ass(doc):
    for row, e in enumerate(doc.events, 1):
        if any(c in e.name for c in ',\r\n'):
            raise ValueError(f'Проверьте имя актёра в строке {row}.')
        if not 0 <= e.start <= e.end <= MAX_MS:
            raise ValueError(f'Проверьте границы строки {row}.')
        if e.start < e.end and (e.start + 5) // 10 == (e.end + 5) // 10:
            raise ValueError(f'Строка {row} слишком короткая для ASS (шаг 10 мс).')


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
    BLOCK = 32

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
        # Prefix maxima give a tight range in ordinary dialogue. For long overlays
        # also index maxima of 32-row blocks to skip entire expired subtrees.
        width = self.BLOCK
        self.levels = []
        if len(lines) > width:
            maxima = [max(lines[i].end for i in self.rows[a:a+width])
                      for a in range(0, len(lines), width)]
            self.levels.append(maxima)
            while len(maxima) > 1:
                maxima = [max(maxima[i:i+2]) for i in range(0, len(maxima), 2)]
                self.levels.append(maxima)

    def between(self, start, end):
        a = bisect_right(self.ends, start)
        b = bisect_left(self.starts, end)
        if b - a <= self.BLOCK * 2:
            return [i for i in self.rows[a:b] if self.lines[i].end > start]
        result = []
        stack = [(len(self.levels)-1, 0)]
        while stack:
            level, node = stack.pop()
            width = self.BLOCK << level
            lo = node * width
            if lo >= b or lo + width <= a or self.levels[level][node] <= start:
                continue
            if level:
                stack.extend(((level-1, node*2+1), (level-1, node*2)))
            else:
                result.extend(i for i in self.rows[max(lo,a):min(lo+width,b)] if self.lines[i].end > start)
        return result

    def caption(self, ms):
        rows = sorted(self.between(ms, ms + 1), key=lambda i: self.lines[i].layer)
        return '\n'.join(self.lines[i].plaintext for i in rows if self.lines[i].is_text)


def actor_names(lines):
    return sorted({line.name for line in lines if line.name.strip()}, key=str.casefold)


def style_edit(doc, original, name, preset, apply_rows):
    """Plan a style update without mutating any objects held by undo history."""
    name = name.strip()
    if not name or any(c in name for c in ',\r\n{}\\'):
        raise ValueError('Укажите название без запятых, скобок { } и обратной косой черты.')
    if not preset.fontname.strip() or any(c in preset.fontname for c in ',\r\n'):
        raise ValueError('Укажите шрифт без запятых и переносов строки.')
    occupied = set(doc.styles) | {e.style for e in doc.events}
    if any(key != original and key.casefold() == name.casefold() for key in occupied):
        raise ValueError('Такой стиль уже существует. Выберите другое название.')
    styles = dict(doc.styles)
    rename = original is not None and original != name
    if rename:
        styles.pop(original, None)
        reset = re.compile(r'\\r' + re.escape(original) + r'(?=\\|})')
    styles[name] = preset
    changes = {}
    selected = set(apply_rows)
    for row, line in enumerate(doc.events):
        style = name if row in selected or (rename and line.style == original) else line.style
        text = line.text
        if rename and r'\r' in text:
            # Only rewrite explicit style resets inside ASS override blocks.
            text = re.sub(r'\{[^}]*\}', lambda block: reset.sub(lambda _: r'\r' + name, block[0]), text)
        if style != line.style or text != line.text:
            changes[row] = replace(line, style=style, text=text)
    return styles, changes


# Treat ASS commands and forced line breaks as protected spans in plain text mode.
_ASS_CODE = re.compile(r'\{[^}]*\}|\\[Nnh]')


def matches(lines, rows, field, query, case=False, exact=False, raw=False):
    """Literal matches as (row, start, end), using offsets in the original ASS field."""
    if not query:
        return []
    pattern = re.escape(query)
    if exact:
        pattern = (r'\A' + pattern + r'\Z' if field == 'name'
                   else r'(?<!\w)' + pattern + r'(?!\w)')
    pattern = re.compile(pattern, 0 if case else re.IGNORECASE)
    found = []
    for row in rows:
        line = lines[row]
        value = getattr(line, field)
        start = 0
        if field == 'text' and not raw:
            if line.is_drawing:
                continue
            for code in _ASS_CODE.finditer(value):
                for m in pattern.finditer(value[start:code.start()]):
                    found.append((row, start + m.start(), start + m.end()))
                start = code.end()
        for m in pattern.finditer(value[start:]):
            found.append((row, start + m.start(), start + m.end()))
    return found


def replacements(lines, hits, field, replacement):
    """Build a sparse edit for ordered, non-overlapping hits; never re-scan new text."""
    if field == 'name' and any(c in replacement for c in ',\r\n'):
        raise ValueError('В имени актёра нельзя использовать запятую или перенос строки.')
    changes = {}
    for row, group in groupby(hits, key=lambda hit: hit[0]):
        old = getattr(lines[row], field)
        parts = []
        pos = 0
        for _, start, end in group:
            parts.extend((old[pos:start], replacement))
            pos = end
        value = ''.join(parts) + old[pos:]
        if old != value:
            changes[row] = replace(lines[row], **{field: value})
    return changes


def sort_order(lines, rows, field, reverse=False):
    """Stable permutation of the given slots. Unassigned actors always go last."""
    order = list(range(len(lines)))
    slots = sorted(rows)
    if field == 'name':
        names = {i: lines[i].name.strip().casefold().replace('ё', 'е\u0308') for i in slots}
        ranked = sorted(slots, key=names.get, reverse=reverse)
        ranked.sort(key=lambda i: not names[i])
    else:
        ranked = sorted(slots, key=lambda i: getattr(lines[i], field), reverse=reverse)
    for slot, original in zip(slots, ranked):
        order[slot] = original
    return order
