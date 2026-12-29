"""FFmpeg tools. Snapshot a queue before starting it; publish completed outputs only."""
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from pipeline import duration, publish, run

VIDEOS = ('.mp4', '.mkv', '.m4v', '.avi', '.mov', '.webm', '.ts', '.m2ts', '.mpg', '.mpeg', '.wmv')
AUDIO = ('.wav', '.mp3', '.flac', '.aac', '.ogg', '.wma', '.m4a', '.weba', '.opus', '.ac3', '.mka', '.aiff')
AUDIO_FORMATS = ('WAV', 'MP3', 'FLAC', 'AAC', 'M4A', 'OGG', 'WMA', 'Исходная дорожка (MKA)')
ACTIONS = {
    'mp4': 'В MP4 · видео без перекодирования',
    'mkv': 'В MKV · копировать видео и аудио',
    'audio': 'Извлечь или конвертировать звук',
    'mute': 'Убрать звук · копировать видео в MKV',
    'compress': 'Сжать в MP4 · H.264 + AAC',
    'frames': 'Разбить на кадры',
    'gif': 'Сделать GIF',
}


@dataclass(frozen=True)
class Options:
    action: str
    audio: str = 'WAV'
    track: int = 1
    bitrate: int = 320
    quality: int = 22
    start: float = 0
    length: float = 5
    image: str = 'png'
    fps: int = 15
    width: int = 640
    copy_audio: bool = False

    def filename(self, src):
        if self.action == 'frames':
            return src.stem + ' — кадры'
        if self.action == 'audio':
            ext = self.audio.lower() if self.audio in AUDIO_FORMATS[:-1] else 'mka'
            tag = f'{self.bitrate}k' if ext == 'mp3' else f'звук {self.track}'
            return f'{src.stem} — {tag}.{ext}'
        suffix = {'mp4': '.mp4', 'mkv': '.mkv', 'mute': ' — без звука.mkv',
                  'compress': ' — сжато.mp4', 'gif': '.gif'}[self.action]
        return src.stem + suffix

    def args(self, src, out):
        args = ['-v', 'error', '-nostdin', '-n']
        if self.action in ('frames', 'gif') and self.start:
            args += ['-ss', str(self.start)]
        if self.action == 'gif':
            # Limit decoding before palette generation.
            args += ['-t', str(self.length)]
        args += ['-i', src]
        if self.action == 'audio':
            codecs = {'WAV': ['pcm_s16le'], 'FLAC': ['flac'],
                      'MP3': ['libmp3lame','-b:a',f'{self.bitrate}k','-id3v2_version','3'],
                      'OGG': ['libvorbis','-q:a','5'], 'WMA': ['wmav2','-b:a','192k','-ar','44100','-ac','2'],
                      'AAC': ['aac','-b:a','192k'], 'M4A': ['aac','-b:a','192k'], AUDIO_FORMATS[-1]: ['copy']}
            return args + ['-map', f'0:a:{self.track-1}', '-map_metadata', '0', '-c:a', *codecs[self.audio], out]
        args += ['-map', '0:V:0']
        if self.action in ('frames', 'gif'):
            if self.length and self.action == 'frames':
                args += ['-t', str(self.length)]
            if self.action == 'frames':
                if self.image == 'jpg':
                    args += ['-q:v', '4']
                return args + ['-fps_mode', 'passthrough', out / f'frame_%06d.{self.image}']
            graph = (f'fps={self.fps},scale=min(iw\\,{self.width}):-1:flags=lanczos,split[a][b];'
                     '[a]palettegen[p];[b][p]paletteuse')
            return args + ['-vf', graph, '-loop', '0', out]
        if self.action == 'mute':
            return args + ['-c:v', 'copy', '-an', out]
        if self.action == 'mkv':
            return args + ['-map', '0:a?', '-c', 'copy', out]
        args += ['-map', f'0:a:{self.track-1}?' if self.track == 1 else f'0:a:{self.track-1}']
        if self.action == 'compress':
            args += ['-c:v','libx264','-preset','veryfast','-crf',str(self.quality),
                     '-pix_fmt','yuv420p','-c:a','aac','-b:a','160k']
        else:
            args += ['-c:v','copy']
            args += ['-c:a','copy'] if self.copy_audio else ['-c:a','aac','-b:a','320k']
        return args + ['-movflags', '+faststart', out]


def plan(paths, folder, options):
    if not paths:
        raise ValueError('Добавьте файлы в очередь.')
    if folder and not folder.is_dir():
        raise ValueError('Выберите существующую папку для результата.')
    jobs = []
    reserved = set(paths)
    for src in paths:
        if not src.is_file():
            raise FileNotFoundError(str(src))
        if options.action != 'audio' and src.suffix.lower() not in VIDEOS:
            raise ValueError(f'{src.name}: для этой операции нужно видео.')
        target = (folder or src.parent) / options.filename(src)
        dest = target
        i = 2
        while dest.exists() or dest in reserved:
            if options.action == 'frames':
                dest = target.with_name(f'{target.name} ({i})')
            else:
                dest = target.with_name(f'{target.stem} ({i}){target.suffix}')
            i += 1
        reserved.add(dest)
        jobs.append((src, dest))
    return jobs


def convert(jobs, options, tick):
    for i, (src, dest) in enumerate(jobs):
        def progress(percent):
            tick((i * 100 + percent) // len(jobs) if percent >= 0 else -1)
        progress(0)
        try:
            with TemporaryDirectory(dir=dest.parent) as tmp:
                frames = options.action == 'frames'
                out = Path(tmp) / ('frames' if frames else 'result' + dest.suffix)
                if frames:
                    out.mkdir()
                seconds = duration(src)
                if options.action in ('frames', 'gif'):
                    seconds = max(0, seconds - options.start)
                    if options.length:
                        seconds = min(seconds, options.length) if seconds else options.length
                run('ffmpeg', options.args(src, out), progress, progress_seconds=seconds)
                progress(99)
                if frames:
                    if not any(out.iterdir()):
                        raise ValueError('Нет кадров. Проверьте начало и длину фрагмента.')
                    if dest.exists():
                        raise FileExistsError(str(dest))
                    out.rename(dest)
                else:
                    publish(out, dest)
        except InterruptedError:
            raise
        except Exception as exc:
            raise RuntimeError(f'{src.name} · завершено {i} из {len(jobs)}\n{exc}') from exc
    return jobs[0][1] if len(jobs) == 1 else f'Обработано файлов: {len(jobs)}'
