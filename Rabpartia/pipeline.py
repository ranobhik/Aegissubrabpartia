"""Offline media operations. Run in worker threads; never overwrite source material."""
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile

import av

ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / 'engines'
ANIME = ROOT / 'anime.json'


def presets(path):
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    def flatten(items):
        for item in items:
            if item.get('Folder'):
                yield from flatten(item['ChildrenArray'])
            elif 'VideoEncoder' in item:
                yield item
    items = list(flatten(data['PresetList']))
    if not items:
        raise ValueError('Нет пресетов HandBrake в JSON.')
    return data, items


def duration(path):
    with av.open(str(path)) as src:
        return (src.duration or 0) / av.time_base


def executable(name):
    if name == 'ffmpeg':
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    folder = 'hb' if name == 'HandBrakeCLI' else 'mkvtoolnix'
    path = TOOLS / folder / (name + '.exe')
    if not path.is_file():
        raise FileNotFoundError(f'Не найден {path}. Распакуйте архив целиком.')
    return str(path)


def run(tool, args, tick, cwd=None, progress_seconds=0):
    # Log to a temporary file: HandBrake emits carriage returns, mkvmerge -J JSON.
    if progress_seconds:
        args = ['-progress', 'pipe:1', '-nostats', *args]
    cmd = [executable(tool), *map(str, args)]
    with TemporaryDirectory() as logs, (Path(logs) / 'out').open('w+b') as log, TemporaryFile() as err:
        with subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=err,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
            try:
                while proc.poll() is None:
                    try:
                        proc.wait(.35)
                    except subprocess.TimeoutExpired:
                        percent = -1
                        if tool != 'ffmpeg' or progress_seconds:
                            with open(log.name, 'rb') as reader:
                                reader.seek(max(0, os.fstat(log.fileno()).st_size - 1500))
                                tail = reader.read()
                            if progress_seconds:
                                hits = re.findall(rb'out_time_us=(\d+)', tail)
                                if hits:
                                    percent = min(99, int(int(hits[-1]) / (progress_seconds * 10000)))
                            else:
                                hits = re.findall(rb'(\d+(?:\.\d+)?)\s*%', tail)
                                if hits:
                                    percent = min(99, int(float(hits[-1])))
                        tick(percent)
            finally:
                if proc.poll() is None:
                    proc.kill()
            log.seek(0)
            text = log.read().decode('utf-8-sig', 'replace')
            # MKVToolNix returns 1 for warnings, 2 for failure.
            if proc.returncode and not (tool.startswith('mkv') and proc.returncode == 1):
                err.seek(0)
                raise RuntimeError(tool + ': ' + (text + err.read().decode('utf8', 'replace'))[-1600:])
            return text


def identify(path, tick):
    return json.loads(run('mkvmerge', ['-J', path], tick))


def track_files(info):
    result = []
    for t in info['tracks']:
        if t['type'] != 'subtitles':
            continue
        p = t['properties']
        codec = p.get('codec_id', '')
        ext = {'S_TEXT/ASS':'ass', 'S_TEXT/SSA':'ssa', 'S_TEXT/UTF8':'srt',
               'S_HDMV/PGS':'sup', 'S_TEXT/WEBVTT':'vtt', 'S_VOBSUB':'idx'}.get(codec)
        if not ext and ('Timed Text' in t['codec'] or 'SubRip' in t['codec']):
            ext = 'srt'
        lang = p.get('language_ietf') or p.get('language', 'und')
        suffix = f"{t['id']}.{re.sub('[^a-zA-Z0-9-]', '', lang)}.{ext}" if ext else None
        label = f"#{t['id']}   {lang}   ·   {t['codec']}   {p.get('track_name', '')}"
        result.append((label, 'tracks', t['id'], suffix))
    for a in info.get('attachments', []):
        name = Path(a['file_name']).name
        if Path(name).suffix.lower() in ('.ttf', '.otf', '.ttc'):
            safe = re.sub(r'[^\w. -]', '_', name)
            result.append((name, 'attachments', a['id'], f"font.{a['id']}.{safe}"))
    return result


def publish(src, dst):
    if not src.is_file() or not src.stat().st_size:
        raise RuntimeError('Нет результата: ' + dst.name)
    if dst.exists():
        raise FileExistsError('Уже существует: ' + str(dst))
    src.rename(dst)  # same volume; Windows refuses existing destinations


def extract(path, folder, selection, tick):
    with TemporaryDirectory(dir=folder) as tmp:
        pairs = []
        args = [path]
        for mode in ('tracks', 'attachments'):
            specs = []
            for _, kind, index, suffix in selection:
                if kind != mode:
                    continue
                dest = folder / (path.stem + '.' + suffix)
                part = Path(tmp) / dest.name
                pairs.append((part, dest))
                if part.suffix == '.idx':
                    pairs.append((part.with_suffix('.sub'), dest.with_suffix('.sub')))
                specs.append(f'{index}:{part}')
            if specs:
                args.extend([mode, *specs])
        for _, dst in pairs:
            if dst.exists():
                raise FileExistsError('Уже существует: ' + str(dst))
        if path.suffix.lower() == '.mp4':
            maps = []
            for item, (part, _) in zip(selection, pairs):
                maps.extend(['-map', f'0:{item[2]}', '-c:s', 'srt', part])
            run('ffmpeg', ['-i', path, *maps], tick)
        else:
            run('mkvextract', args, tick)
        tick(99)
        for part, dest in pairs:
            publish(part, dest)
        return [dst for _, dst in pairs]


def bitrate(size, seconds, audio):
    if seconds <= 0:
        raise ValueError('Не удалось определить длительность.')
    rate = int(size * 8 * 1000 * .98 / seconds - audio)
    if rate < 100:
        raise ValueError('Укажите больший размер файла.')
    return rate


def render(source, dest, settings, tick, ass=None):
    if dest.exists():
        raise FileExistsError('Выберите новое имя: ' + str(dest))
    with TemporaryDirectory(dir=dest.parent) as tmp:
        work = Path(tmp)
        out = work / ('result' + dest.suffix)
        if ass:
            (work / 'captions.ass').write_bytes(ass)
        if settings.get('mux'):
            args = ['-o', out, '--no-audio']
            for key, flag in [('subs','--no-subtitles'), ('fonts','--no-attachments'), ('chapters','--no-chapters')]:
                if not settings[key]:
                    args.append(flag)
            args += [source, '--language', '0:' + settings['lang'], '--track-name', '0:' + settings['name'],
                     '--default-track-flag', '0:yes', '--sync', f"0:{settings['delay']}", settings['audio']]
            run('mkvmerge', args, tick)
        elif ass and settings.get('libass'):
            filt = 'ass=captions.ass'
            if settings.get('fonts_dir'):
                import shutil
                (work / 'fonts').mkdir()
                for f in Path(settings['fonts_dir']).iterdir():
                    if f.suffix.lower() in ('.ttf', '.otf', '.ttc'):
                        shutil.copy(f, work / 'fonts')
                filt += ':fontsdir=fonts'
            run('ffmpeg', ['-i', source, '-map', '0:v:0', '-map', '0:a:0?', '-vf', filt,
                           '-c:v', 'libx264', '-crf', '18', '-c:a', 'aac', '-b:a', '192k', out], tick, work)
        else:
            data, items = presets(settings['preset'])
            preset = items[settings['index']]
            preset.update(settings.get('changes', {}))
            preset.update(PresetName='RabpartiaJob', Default=False, Type=1,
                          FileFormat='av_' + dest.suffix[1:].lower())
            if ass:
                preset.update(SubtitleAddForeignAudioSearch=False, SubtitleBurnBehavior='none',
                              SubtitleTrackSelectionBehavior='none', SubtitleAddCC=False)
            if settings.get('mb'):
                rate = bitrate(settings['mb'], duration(source), settings['kbps'])
                preset.update(VideoQualityType=1, VideoAvgBitrate=rate, VideoMultiPass=True)
            data['PresetList'] = [preset]
            (work / 'job.json').write_text(json.dumps(data), encoding='utf8')
            args = ['--preset-import-file', 'job.json', '-Z', 'RabpartiaJob', '-i', source, '-o', out]
            if settings.get('track'):
                args += ['-a', settings['track']]
            if ass:
                args += ['-s', 'none', '--ssa-file', 'captions.ass', '--ssa-burn=1']
            run('HandBrakeCLI', args, tick, work)
        tick(99)
        with av.open(str(out)) as check:
            if not check.streams.video or (settings.get('mux') and len(check.streams.audio) != 1):
                raise ValueError('Не удалось проверить дорожки результата.')
        publish(out, dest)
    return dest


def mp4_copy(source, dest, mode, tick):
    """Copy video unchanged. Never silently reduce PCM precision in lossless mode."""
    with av.open(str(source)) as movie:
        audio = movie.streams.audio[0].name
    if audio == 'aac' or (mode == 'lossless' and audio in ('alac', 'mp3')):
        encoding = ['-c:a', 'copy']
    elif mode == 'aac':
        encoding = ['-c:a', 'aac', '-b:a', '320k']
    elif audio in ('pcm_s16le', 'pcm_s24le', 'pcm_s16be', 'pcm_s24be'):
        encoding = ['-c:a', 'alac']
    else:
        # Let FFmpeg reject incompatible formats instead of transcoding with loss.
        encoding = ['-c:a', 'copy']
    with TemporaryDirectory(dir=dest.parent) as tmp:
        out = Path(tmp) / 'result.mp4'
        run('ffmpeg', ['-v', 'error', '-i', source, '-map', '0:V:0', '-map', '0:a:0',
                       '-map_chapters', '0', '-c:v', 'copy', *encoding, '-movflags', '+faststart', out], tick)
        tick(99)
        with av.open(str(out)) as result:
            if not result.streams.video or len(result.streams.audio) != 1:
                raise ValueError('Не удалось проверить дорожки MP4.')
        publish(out, dest)


def assemble(source, dest, settings, tick):
    mode = settings.get('mp4')
    if not mode:
        return render(source, dest, settings, tick)
    mp4 = dest.with_suffix('.mp4')
    if mp4.exists():
        raise FileExistsError('Выберите другое имя: уже существует ' + str(mp4))
    def stage(offset):
        return lambda n: tick(-1 if n < 0 else offset + n // 2)
    render(source, dest, settings, stage(0))
    try:
        tick(50)
        mp4_copy(dest, mp4, mode, stage(50))
    except InterruptedError:
        raise InterruptedError(f'MP4 отменён. MKV сохранён: {dest}') from None
    except Exception as exc:
        raise RuntimeError(f'MKV сохранён: {dest}\nMP4 не создан. Проверьте совместимость кодеков с MP4. '
                           f'Видео не перекодировалось.\n{exc}') from exc
    return f'{dest}  +  {mp4.name}'
