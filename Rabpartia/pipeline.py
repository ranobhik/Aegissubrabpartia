"""Offline media operations. Run in worker threads; never overwrite source material."""
import json
import os
from pathlib import Path
from functools import lru_cache
import re
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile

import av
from media import open_local

from project import read_json

ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / 'engines'
ANIME = ROOT / 'anime.json'


def presets(path):
    data = read_json(path)
    def flatten(items):
        for item in items:
            if item.get('Folder'):
                yield from flatten(item['ChildrenArray'])
            elif 'VideoEncoder' in item:
                if not isinstance(item.get('PresetName'), str) or not isinstance(item['VideoEncoder'], str):
                    raise ValueError('Повреждено имя или кодек пресета HandBrake.')
                yield item
    items = list(flatten(data['PresetList']))
    if not items:
        raise ValueError('Нет пресетов HandBrake в JSON.')
    return data, items


def duration(path):
    with open_local(path) as src:
        return (src.duration or 0) / av.time_base


@lru_cache(maxsize=4)
def executable(name):
    if name == 'ffmpeg':
        import imageio_ffmpeg
        # Portable releases must use the packaged binary, never a PATH fallback.
        if os.name != 'nt':
            return imageio_ffmpeg.get_ffmpeg_exe()
        binaries = Path(imageio_ffmpeg.__file__).parent / 'binaries'
        matches = list(binaries.glob('ffmpeg*.exe'))
        if len(matches) != 1 or not matches[0].is_file():
            raise FileNotFoundError('Проверьте комплектность runtime: нужен штатный FFmpeg.')
        return str(matches[0])
    folder = 'hb' if name == 'HandBrakeCLI' else 'mkvtoolnix'
    path = TOOLS / folder / (name + '.exe')
    if not path.is_file():
        raise FileNotFoundError(f'Не найден {path}. Распакуйте архив целиком.')
    return str(path)


def run(tool, args, tick, cwd=None, progress_seconds=0):
    # Log to a temporary file: HandBrake emits carriage returns, mkvmerge -J JSON.
    tick(-1)
    if tool == 'ffmpeg':
        args = ['-nostdin', '-protocol_whitelist', 'file,pipe', *args]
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
            # Keep only the diagnostic tail of long transcodes. Only -J needs all stdout.
            if proc.returncode and not (tool.startswith('mkv') and proc.returncode == 1):
                tails = []
                for stream in (log, err):
                    stream.seek(max(0, os.fstat(stream.fileno()).st_size - 1600))
                    tails.append(stream.read().decode('utf8', 'replace'))
                raise RuntimeError(tool + ': ' + '\n'.join(tails))
            if tool == 'mkvmerge' and '-J' in args:
                log.seek(0)
                return log.read().decode('utf-8-sig', 'replace')
            return ''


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
    if os.name == 'nt':
        src.rename(dst)  # Windows refuses existing destinations atomically.
    else:
        os.link(src, dst)
        src.unlink()


def extract(path, folder, selection, tick):
    with TemporaryDirectory(dir=folder) as tmp:
        pairs = []
        args = [path]
        for mode in ('tracks', 'attachments'):
            specs = []
            for _, kind, index, suffix in selection:
                if kind != mode:
                    continue
                if not suffix or any(c in suffix for c in '/\\:\0'):
                    raise ValueError('Недопустимое имя дорожки.')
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
            if not part.is_file() or not part.stat().st_size:
                raise ValueError(f'Пустая дорожка: {dest.name}. Снимите её отметку и повторите.')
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


def _ass_filter(work, settings):
    filt = 'ass=captions.ass'
    if settings.get('fonts_dir'):
        import shutil
        (work / 'fonts').mkdir()
        for f in Path(settings['fonts_dir']).iterdir():
            if f.suffix.lower() in ('.ttf', '.otf', '.ttc'):
                shutil.copy(f, work / 'fonts')
        filt += ':fontsdir=fonts'
    return filt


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
            args += [source, '--no-video', '--no-subtitles', '--no-attachments', '--no-chapters', '--language', '0:' + settings['lang'], '--track-name', '0:' + settings['name'],
                     '--default-track-flag', '0:yes', '--sync', f"0:{settings['delay']}", settings['audio']]
            run('mkvmerge', args, tick)
        elif ass and settings.get('libass'):
            filt = _ass_filter(work, settings)
            run('ffmpeg', ['-i', source, '-map', '0:V:0', '-map', '0:a:0?', '-vf', filt,
                           '-c:v', 'libx264', '-crf', '18', '-c:a', 'aac', '-b:a', '192k', out], tick, work, progress_seconds=duration(source))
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
        with open_local(out) as check:
            if not check.streams.video or (settings.get('mux') and len(check.streams.audio) != 1):
                raise ValueError('Не удалось проверить дорожки результата.')
        publish(out, dest)
    return dest


def mp4_copy(source, dest, mode, tick):
    """Copy video unchanged. Never silently reduce PCM precision in lossless mode."""
    with open_local(source) as movie:
        audio = movie.streams.audio[0].name if movie.streams.audio else None
    if not audio:
        encoding = ['-an']
    elif audio == 'aac' or (mode == 'lossless' and audio in ('alac', 'mp3')):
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
        run('ffmpeg', ['-v', 'error', '-i', source, '-map', '0:V:0', '-map', '0:a:0?',
                       '-map_chapters', '0', '-c:v', 'copy', *encoding, '-movflags', '+faststart', out], tick,
            progress_seconds=duration(source))
        tick(99)
        with open_local(out) as result:
            if not result.streams.video or len(result.streams.audio) != int(bool(audio)):
                raise ValueError('Не удалось проверить дорожки MP4.')
        publish(out, dest)


def _video(movie):
    stream = next((s for s in movie.streams.video if not s.disposition & av.stream.Disposition.attached_pic), None)
    if not stream:
        raise ValueError('Не найдена видеодорожка: ' + str(movie.name))
    return stream


def _intro_length(path, tick):
    # Container duration can include a longer audio tail. Use the picture,
    # including the last frame, as the cut point for both tracks.
    with open_local(path) as movie:
        video = _video(movie)
        if not movie.streams.audio:
            raise ValueError('Выберите заставку со звуковой дорожкой.')
        if video.duration:
            return float(video.duration * video.time_base)
        first = last = None
        for i, packet in enumerate(movie.demux(video)):
            if i % 256 == 0:
                tick(0)
            if packet.pts is None:
                continue
            start = float(packet.pts * video.time_base)
            end = start + (float(packet.duration * video.time_base) if packet.duration else 1 / float(video.average_rate or 25))
            first = start if first is None else min(start, first)
            last = end if last is None else max(end, last)
        if first is None or last <= first:
            raise ValueError('Не удалось определить длительность заставки.')
        return last - first


def _join_intro(source, dest, settings, tick, ass):
    intro = Path(settings['intro'])
    if intro.samefile(source):
        raise ValueError('Заставка и основное видео должны быть разными файлами.')
    seconds = _intro_length(intro, tick)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        work = Path(tmp)
        main = source
        if ass and not settings.get('libass'):
            # HandBrake owns its preset and subtitle renderer. Keep the temporary
            # render private and add the intro only after rendering the episode.
            main = work / 'episode.mkv'
            render(source, main, settings, lambda n: tick(max(0,n)//2), ass)
        with open_local(main) as movie:
            video = _video(movie)
            rate = video.average_rate or video.guessed_rate or 25
            if not 1 <= rate <= 240:
                rate = 25
            w = 2 * round(video.width * float(video.sample_aspect_ratio or 1) / 2)
            h = video.height + video.height % 2
            if not 2 <= w <= 16384 or not 2 <= h <= 16384:
                raise ValueError('Не удалось определить размер основного видео.')
            if not settings.get('audio') and not movie.streams.audio:
                raise ValueError('У серии нет звука. Выберите файл озвучки для сборки MKV.')
        frames = max(1, round(seconds * rate))
        cut = frames / float(rate)
        samples = round(cut * 48000)
        shift = round(cut * 1000)
        args = ['-v', 'error', '-i', intro, '-i', main]
        audio = '1:a:0'
        delay = ''
        if settings.get('audio'):
            args += ['-i', settings['audio']]
            audio = '2:a:0'
            ms = settings['delay']
            if ms > 0:
                delay = f',adelay={ms}:all=1'
            elif ms < 0:
                delay = f',atrim=start_sample={-ms*48},asetpts=PTS-STARTPTS'
        subtitles = ''
        if ass and settings.get('libass'):
            (work/'captions.ass').write_bytes(ass)
            subtitles = ',' + _ass_filter(work, settings)
        # Scale only the intro to fit; no stretching. Preserve episode PTS
        # spacing, including VFR. Audio padding/trimming never touches the dub.
        sound = 'aresample=48000:first_pts=0,aformat=channel_layouts=stereo'
        graph = (
            f'[0:V:0]setpts=PTS-STARTPTS,fps={rate},scale={w}:{h}:force_original_aspect_ratio=decrease:'
            f'force_divisible_by=2:reset_sar=1,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p,'
            f'tpad=stop_mode=clone:stop=2,trim=end_frame={frames}[iv];'
            f'[1:V:0]setpts=PTS-STARTPTS{subtitles},scale={w}:{h},setsar=1,format=yuv420p[mv];'
            f'[0:a:0]{sound},apad=whole_len={samples},atrim=end_sample={samples},asetpts=PTS-STARTPTS[ia];'
            f'[{audio}]{sound}{delay}[ma];'
            '[iv][ia][mv][ma]concat=n=2:v=1:a=1[v][a]')
        joined = work/'joined.mkv'
        args += ['-filter_complex', graph, '-map', '[v]', '-map', '[a]', '-map_chapters', '-1',
                 '-map_metadata', '-1', '-fps_mode', 'vfr', '-enc_time_base:v', 'filter',
                 '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18', '-c:a', 'pcm_s24le', joined]
        offset = 50 if main != source else 0
        run('ffmpeg', args, lambda n: tick(offset + max(n,0)*(94-offset)//100), work,
            progress_seconds=cut + duration(main))
        tick(94)
        result = joined
        if settings.get('mux'):
            # Import only the requested extras from the episode. No original
            # soundtrack or intro metadata is allowed to leak into the result.
            result = work/'result.mkv'
            args = ['-o', result, '--language', '1:' + settings['lang'], '--track-name', '1:' + settings['name'], joined]
            if any(settings[k] for k in ('subs','fonts','chapters')):
                args += ['--no-video', '--no-audio', '--sync', f'-1:{shift}', '--chapter-sync', shift]
                for key, flag in [('subs','--no-subtitles'), ('fonts','--no-attachments'), ('chapters','--no-chapters')]:
                    if not settings[key]:
                        args.append(flag)
                args.append(source)
            run('mkvmerge', args, lambda n: tick(94 + max(0,n)//20))
        with open_local(result) as movie:
            if not movie.streams.video or len(movie.streams.audio) != 1 or duration(result) <= cut:
                raise ValueError('Не удалось проверить склейку заставки с серией.')
        tick(99)
        publish(result, dest)
    return dest


def assemble(source, dest, settings, tick, ass=None):
    def build(progress):
        if settings.get('intro'):
            if dest.exists():
                raise FileExistsError(str(dest))
            return _join_intro(source, dest, settings, progress, ass)
        return render(source, dest, settings, progress, ass)

    mode = settings.get('mp4')
    if not mode:
        return build(tick)
    mp4 = dest.with_suffix('.mp4')
    if mp4.exists():
        raise FileExistsError('Выберите другое имя: уже существует ' + str(mp4))
    def stage(offset):
        return lambda n: tick(-1 if n < 0 else offset + n // 2)
    build(stage(0))
    try:
        tick(50)
        mp4_copy(dest, mp4, mode, stage(50))
    except InterruptedError:
        raise InterruptedError(f'MP4 отменён. MKV сохранён: {dest}') from None
    except Exception as exc:
        raise RuntimeError(f'MKV сохранён: {dest}\nMP4 не создан. Проверьте совместимость кодеков с MP4. '
                           f'При создании MP4 видео не перекодировалось.\n{exc}') from exc
    return f'{dest}  +  {mp4.name}'
