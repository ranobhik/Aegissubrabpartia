"""Validate the saved UI state before replacing any part of an open project."""
import json
from pathlib import Path

from subtitles import MAX_MS

FIELDS = ('raw', 'video', 'out', 'proxy', 'audio', 'name', 'sub', 'fonts_dir', 'intro')


def read_json(path):
    # Both project and preset files contain settings only, not media.
    with Path(path).open('rb') as stream:
        content = stream.read(8 * 1024 * 1024 + 1)
    if len(content) > 8 * 1024 * 1024:
        raise ValueError('Файл настроек больше 8 МБ.')
    return json.loads(content.decode('utf-8-sig'))


def _require(ok, key):
    if not ok:
        raise ValueError(f'Проверьте поле «{key}» в файле проекта.')


def _text(value, key):
    _require(isinstance(value, str) and len(value) <= 32767 and not any(c in value for c in '\0\r\n'), key)


def _number(value, key, lo, hi):
    _require(type(value) is int and lo <= value <= hi, key)


def load_project(path):
    data = read_json(path)
    _require(isinstance(data, dict), 'version')
    _number(data.get('version'), 'version', 1, 1)
    data.setdefault('intro', '')
    for key in (*FIELDS, 'media', 'subtitles', 'language'):
        _text(data.get(key), key)
    if data['subtitles']:
        _require(Path(data['subtitles']).suffix.lower() in ('.ass', '.srt'), 'subtitles')
    data.setdefault('make_mp4', False)
    data.setdefault('mp4_audio', 0)
    for key, lo, hi in [('position', 0, MAX_MS), ('tab', 0, 3), ('engine', 0, 1), ('fmt', 0, 1),
                        ('delay', -3600000, 3600000), ('track', -1, 65535), ('mp4_audio', 0, 1)]:
        _number(data.get(key), key, lo, hi)
    _require(isinstance(data.get('keep'), list) and len(data['keep']) == 3, 'keep')
    for flag in [*data['keep'], data.get('current'), data['make_mp4']]:
        _require(isinstance(flag, bool), 'параметры вывода')
    _require(isinstance(data.get('profiles'), list) and len(data['profiles']) == 2, 'profiles')
    for opts in data['profiles']:
        _require(isinstance(opts, dict), 'profiles')
        _text(opts.get('preset'), 'preset')
        _number(opts.get('index'), 'index', 0, 65535)
        if 'changes' in opts:
            changes = opts['changes']
            _require(isinstance(changes, dict), 'changes')
            for key in ('VideoEncoder', 'VideoFramerateMode', 'VideoFramerate'):
                _text(changes.get(key), key)
            for key, hi in [('PictureHeight', 4320), ('PictureCropMode', 3), ('VideoQualitySlider', 63)]:
                _number(changes.get(key), key, 0, hi)
            _number(opts.get('mb'), 'mb', 0, 100000)
            _number(opts.get('kbps'), 'kbps', 32, 512)
    return data
