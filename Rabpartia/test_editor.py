"""Run directly to test core logic and the actual GUI with Qt's offscreen plugin."""
import os
from pathlib import Path
import tempfile
import time
import unittest
import wave

import av
import numpy as np
import pysubs2
from media import FrameReader, envelope
from subtitles import (TimeIndex, actor_names, matches, read, replacements,
                       split_line, style_edit, write)


def make_movie(path):
    # A seekable H.264 Matroska fixture: red, then green, then blue.
    with av.open(str(path), 'w') as movie:
        stream = movie.add_stream('libx264', rate=10)
        stream.width, stream.height = 160, 90
        stream.pix_fmt = 'yuv420p'
        stream.gop_size = 12
        for i in range(30):
            pixels = np.zeros((90, 160, 3), dtype=np.uint8)
            pixels[:, :, i // 10] = 240
            frame = av.VideoFrame.from_ndarray(pixels, format='rgb24')
            for packet in stream.encode(frame):
                movie.mux(packet)
        for packet in stream.encode():
            movie.mux(packet)


class Core(unittest.TestCase):
    def test_index_against_scan(self):
        import random
        rng = random.Random(123)
        for size in (0, 31, 32, 64, 65, 257, 2001):
            lines = [pysubs2.SSAEvent(start=i*100, end=i*100+rng.randrange(1, 900)) for i in range(size)]
            lines.append(pysubs2.SSAEvent(start=0, end=300000))
            rng.shuffle(lines)
            index = TimeIndex(lines)
            for _ in range(80):
                a = rng.randrange(0, (size+1)*100)
                b = a + rng.randrange(1, 20000)
                expected = [i for i in index.rows if lines[i].start < b and lines[i].end > a]
                self.assertEqual(index.between(a, b), expected)

    def test_dialogue_filter(self):
        from sounds import detect, REVIEW_COLUMNS
        scores = np.zeros((600, 521), dtype='f')
        scores[1::3, 13] = .95
        rms = np.zeros(600*24, dtype='f')
        rms[40::72] = 1
        hits = detect((scores,rms,288000), ['смех'], .3, 500, [], 50)
        self.assertEqual(len(hits), 200)
        intervals = [(i, i+160) for i in range(0,288000,420)]
        # Duplicate and nested intervals must not count the same milliseconds twice.
        expected = [hit for hit in hits if sum(max(0,min(b,hit[1])-max(a,hit[0]))
                    for a,b in intervals)*2 < hit[1]-hit[0]]
        intervals.extend([(a,b-10) for a,b in intervals])
        compact = scores[:,:REVIEW_COLUMNS].copy()
        self.assertEqual(detect((compact,rms,288000), ['смех'], .3, 500, intervals, 50), expected)

    def test_publish_and_cancel(self):
        from unittest.mock import patch
        import pipeline as m
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            dest, src = root/'dest.mkv', root/'src.mkv'
            src.write_bytes(b'new')
            dest.write_bytes(b'old')
            with self.assertRaises(FileExistsError):
                m.publish(src, dest)
            self.assertEqual(dest.read_bytes(), b'old')
            with self.assertRaises(ValueError):
                m.extract(src, root, [('name','tracks',1,'../bad.ass')], lambda n: None)
            def cancel(n):
                raise InterruptedError()
            with patch('pipeline.subprocess.Popen') as proc, self.assertRaises(InterruptedError):
                m.run('ffmpeg', ['-version'], cancel)
            proc.assert_not_called()
            self.assertEqual(set(root.iterdir()), {src, dest})

    def test_atomic_save_failure(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)/'test.ass'
            doc = pysubs2.SSAFile()
            doc.events.append(pysubs2.SSAEvent(text='До'))
            write(doc, dest)
            doc[0].text = 'После'
            with patch('subtitles.os.replace', side_effect=PermissionError), self.assertRaises(PermissionError):
                write(doc, dest)
            self.assertEqual(read(dest)[0].text, 'До')
            self.assertEqual(list(Path(folder).iterdir()), [dest])

    def test_ffmpeg_tools(self):
        import converter as c
        import pipeline as m
        def tick(n):
            pass
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / 'Видео 1.mkv'
            wav = root / 'Звук.wav'
            src = root / 'Фильм & серия 1.mkv'
            make_movie(video)
            with wave.open(str(wav), 'wb') as f:
                f.setparams((1,2,44100,0,'NONE','NONE'))
                f.writeframes(bytes(44100*2*3))
            m.run('ffmpeg',['-i',video,'-i',wav,'-c','copy',src],tick)
            def process(opts, path=src):
                return c.convert(c.plan([path],None,opts),opts,tick)
            mp4 = process(c.Options('mp4'))
            with av.open(str(mp4)) as file:
                self.assertEqual(file.streams.audio[0].name,'aac')
            converted = process(c.Options('mkv'),mp4)
            self.assertNotEqual(converted,src)
            with av.open(str(process(c.Options('mute')))) as file:
                self.assertFalse(file.streams.audio)
            self.assertTrue(process(c.Options('compress')).stat().st_size)
            frames = process(c.Options('frames',length=.4,start=1))
            self.assertEqual(len(list(frames.glob('*.png'))),4)
            gif = process(c.Options('gif',length=1))
            self.assertTrue(gif.read_bytes().startswith(b'GIF'))
            for fmt in c.AUDIO_FORMATS:
                with self.subTest(fmt=fmt):
                    out = process(c.Options('audio',audio=fmt),wav if fmt=='MP3' else src)
                    with av.open(str(out)) as file:
                        self.assertEqual(len(file.streams.audio),1)
                        self.assertFalse(file.streams.video)
            opts = c.Options('audio',audio='MP3',bitrate=128)
            jobs = c.plan([src,mp4],root,opts)
            self.assertNotEqual(jobs[0][1],jobs[1][1])
            c.convert(jobs,opts,tick)
            self.assertTrue(all(p.exists() for _,p in jobs))
            with self.assertRaises(ValueError):
                c.plan([wav],None,c.Options('gif'))

    def test_intro(self):
        import pipeline as m
        tick = lambda n: None
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            intro, main = root/'Заставка 1.mp4', root/'Серия.mkv'
            for path, color, size, rate, hz, length in [(intro,'white','96x96',24,880,1),
                                                       (main,'red','160x90',10,220,3)]:
                m.run('ffmpeg', ['-f','lavfi','-i',f'color=c={color}:s={size}:r={rate}:d={length}',
                                 '-f','lavfi','-i',f'sine=f={hz}:sample_rate=44100:d={length}',
                                 '-c:v','libx264','-c:a','aac',path],tick)
            with tempfile.TemporaryDirectory(dir=root) as work:
                prepared = m._compatible_intro(main,intro,Path(work),tick)
                self.assertNotEqual(prepared, intro)
                self.assertEqual(m._video_spec(prepared), m._video_spec(main))
            dest = root/'Готово.mkv'
            opts = dict(intro=intro, mp4='lossless', intro_quality='18')
            m.assemble(main,dest,opts,tick)
            for path in (dest,dest.with_suffix('.mp4')):
                self.assertAlmostEqual(m.duration(path),4,delta=.1)
                with av.open(str(path)) as movie:
                    reader = FrameReader(movie)
                    self.assertGreater(reader.at(400)[45,80].min(),200)
                    self.assertLess(reader.at(600)[45,4].max(),30)
                    self.assertEqual(reader.at(1300)[45,80].argmax(),0)
                with av.open(str(path)) as movie:
                    resample = av.AudioResampler(format='fltp',layout='mono',rate=48000)
                    samples = np.concatenate([f.to_ndarray().ravel() for x in movie.decode(audio=0)
                                              for f in resample.resample(x)])
                    for pos,hz in [(12000,880),(60000,220)]:
                        peak = np.abs(np.fft.rfft(samples[pos:pos+24000])).argmax()*2
                        self.assertAlmostEqual(peak,hz,delta=2)
            dub = root/'дубляж.wav'
            m.run('ffmpeg',['-f','lavfi','-i','sine=f=440:sample_rate=48000:d=3',dub],tick)
            doc = pysubs2.SSAFile()
            doc.info.update(PlayResX='160',PlayResY='90')
            doc.styles['Default'].fontsize = 24
            doc.events.append(pysubs2.SSAEvent(start=0,end=800,text='TEST'))
            burned = root/'прожиг.mkv'
            m.assemble(main,burned,dict(intro=intro,audio=dub,delay=200,libass=True),tick,
                       doc.to_string('ass').encode('utf-8-sig'))
            with av.open(str(burned)) as movie:
                self.assertTrue((FrameReader(movie).at(1400).min(axis=2)>160).any())
            with av.open(str(burned)) as movie:
                samples = np.concatenate([f.to_ndarray().ravel() for f in movie.decode(audio=0)])[::2]
                self.assertEqual(np.count_nonzero(samples[49000:56000]),0)
                self.assertEqual(np.abs(np.fft.rfft(samples[60000:84000])).argmax()*2,440)
            with self.assertRaises(FileExistsError):
                m.assemble(main,dest,opts,tick)
            make_movie(root/'silent.mkv')
            with self.assertRaisesRegex(ValueError,'звуковой дорожкой'):
                m.assemble(main,root/'bad.mkv',dict(intro=root/'silent.mkv'),tick)
            self.assertFalse((root/'bad.mkv').exists())

    def test_video_preservation(self):
        from unittest.mock import patch
        import pipeline as m
        tick = lambda n: None
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, intro = root/'source.mkv', root/'intro.mkv'
            make_movie(source)
            m.run('ffmpeg',['-f','lavfi','-i','color=white:s=96x96:d=1','-f','lavfi','-i',
                            'sine=d=1','-c:v','libx264','-c:a','pcm_s16le',intro],tick)
            with self.assertRaises(ValueError):
                m._verify_copy([intro],source,tick)
            dest = root/'final.mkv'
            with patch.object(m,'_compatible_intro',side_effect=ValueError('Несовместимо')), \
                    self.assertRaisesRegex(ValueError,'Несовместимо'):
                m.assemble(source,dest,dict(intro=intro,mp4='lossless',mux=True),tick)
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_suffix('.mp4').exists())
            m._verify_copy([source],source,tick)

    def test_mp4_copy(self):
        from unittest.mock import patch
        import pipeline as m
        tick = lambda n: None
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / 'Серия 1.mkv'
            audio = root / 'дубляж.wav'
            src = root / 'монтаж.mkv'
            make_movie(video)
            samples = np.arange(48000, dtype=np.int16)
            with wave.open(str(audio),'wb') as f:
                f.setparams((1,2,16000,0,'NONE','NONE'))
                f.writeframes(samples.tobytes())
            m.run('ffmpeg', ['-i', video, '-i', audio, '-c', 'copy', src], tick)
            def frames(path):
                with av.open(str(path)) as file:
                    return [bytes(pkt) for pkt in file.demux(video=0) if pkt.size]
            for mode, codec in [('lossless','alac'), ('aac','aac')]:
                dest = root / (mode+'.mp4')
                m.mp4_copy(src, dest, mode, tick)
                self.assertEqual(frames(src), frames(dest))
                with av.open(str(dest)) as file:
                    self.assertEqual(file.streams.audio[0].name,codec)
                    if mode == 'lossless':
                        decoded = np.concatenate([f.to_ndarray().ravel() for f in file.decode(audio=0)])
                        np.testing.assert_array_equal(decoded,samples)
                with self.assertRaises(FileExistsError):
                    m.assemble(video, dest.with_suffix('.mkv'), dict(mp4=mode), tick)
            with patch.object(m, 'render', return_value=src), patch.object(m,'mp4_copy',side_effect=ValueError()):
                with self.assertRaisesRegex(RuntimeError,'MKV сохранён'):
                    m.assemble(video, src, dict(mp4='lossless'), tick)
                self.assertTrue(src.is_file())

    def test_ass_handler(self):
        from association import entries
        root = Path('Программы с пробелами') / 'Rabpartia'
        values = entries(root)
        commands = [value for path, _, value in values if path.endswith('command')]
        self.assertEqual(commands, [f'"{root / "runtime" / "pythonw.exe"}" -B "{root / "main.py"}" "%1"'])
        self.assertFalse(any('UserChoice' in path for path, _, _ in values))

    def test_stable_sort(self):
        from subtitles import sort_order
        lines = [pysubs2.SSAEvent(name=n, start=i*100, end=1000-i*100)
                 for i,n in enumerate(['Яна', 'анна', '', 'Анна', 'Борис'])]
        rows = range(len(lines))
        self.assertEqual(sort_order(lines, rows, 'name'), [1,3,4,0,2])
        self.assertEqual(sort_order(lines, rows, 'name', True), [0,4,1,3,2])
        self.assertEqual(sort_order(lines, [0,2,4], 'end'), [4,1,2,3,0])
        self.assertEqual(sort_order(lines, rows, 'start', True), [4,3,2,1,0])

    def test_pipeline(self):
        import pipeline as m
        from sounds import detect
        self.assertEqual(m.presets(m.ANIME)[1][0]['PresetName'], 'Аниме 1080')
        self.assertEqual(m.bitrate(100, 1000, 160), 624)
        with self.assertRaises(ValueError):
            m.bitrate(1, 3600, 160)
        scores = np.zeros((6, 521))
        scores[1,13] = .9
        scores[2,15] = .6
        scores[5,0] = .95
        scores[5,13] = .4
        rms = np.zeros(144)
        rms[42:65] = 1
        analysis = (scores,rms,2880)
        hits = detect(analysis, ['смех','хихиканье'], .3, 500, [], 50)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][2], 'смех')
        self.assertFalse(detect(analysis, ['смех'], .3, 500, [(0,1900)], 50))

    @unittest.skipUnless((Path.cwd() / 'engines').exists(), 'Windows release')
    def test_engines(self):
        import pipeline as m
        from sounds import analyse
        tick = lambda n: None
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'Тест с пробелами'
            root.mkdir()
            src, wav, ass = root/'Серия.mkv', root/'Озвучка.wav', root/'текст.ass'
            make_movie(src)
            with wave.open(str(wav),'wb') as f:
                f.setparams((1,2,16000,0,'NONE','NONE'))
                f.writeframes(bytes(32000*3))
            doc = pysubs2.SSAFile()
            doc.info.update(PlayResX='160', PlayResY='90')
            doc.styles['Default'].fontsize = 24
            doc.events.append(pysubs2.SSAEvent(start=100,end=2700,text='TEST'))
            write(doc, ass)
            # Open an ASS path via the bundled windowed interpreter without touching user defaults.
            import subprocess
            subprocess.run([str(m.ROOT / 'runtime' / 'pythonw.exe'), '-B', '-c',
                            'import os,sys; os.environ["QT_QPA_PLATFORM"]="offscreen"; '
                            'from main import QApplication,Editor,Path; app=QApplication([]); '
                            'ui=Editor(); ui.open_path(Path(sys.argv[1])); '
                            'assert ui.lines[0].text=="TEST"; ui.close()', ass],
                           cwd=root, check=True, timeout=30)
            raw = root/'Оригинал.mkv'
            m.run('mkvmerge', ['-o',raw,src,wav,'--language','0:rus',ass],tick)
            info = m.identify(raw,tick)
            extracted = m.extract(raw,root,m.track_files(info),tick)
            self.assertEqual(read(extracted[0])[0].text,'TEST')
            scores,_,_ = analyse(raw,0,tick)
            self.assertEqual(scores.shape[1],521)
            compact, _, _ = analyse(raw,0,tick,compact=True)
            self.assertEqual(compact.shape[1],55)
            np.testing.assert_allclose(scores[:,:55], compact, atol=1e-6)
            intro = root/'Заставка.mkv'
            m.run('ffmpeg', ['-i',raw,'-t','1','-map','0:v:0','-map','0:a:0','-c:v','libx264',
                             '-c:a','pcm_s16le',intro],tick)
            joined = root/'С заставкой.mkv'
            opts = dict(mux=True,intro=intro,intro_quality='14',mp4='aac',lang='rus',name='Дубляж',audio=wav,
                        delay=125,fonts=True,subs=True,chapters=True)
            m.assemble(raw,joined,opts,tick)
            with av.open(str(joined)) as movie:
                self.assertEqual(len(movie.streams.audio),1)
                self.assertEqual(len(movie.streams.subtitles),1)
                sub = movie.streams.subtitles[0]
                packet = next(pkt for pkt in movie.demux(sub) if pkt.pts is not None)
                self.assertAlmostEqual(float(packet.pts*packet.time_base),1.1,delta=.04)
            self.assertAlmostEqual(m.duration(joined.with_suffix('.mp4')),4.125,delta=.12)
            import shutil
            matching = root/'Совместимая.mkv'
            shutil.copyfile(raw, matching)
            opts.pop('intro_quality')
            opts.update(intro=matching, mp4='lossless', delay=0)
            strict = root/'Оригинал с заставкой.mkv'
            m.assemble(raw,strict,opts,tick)
            for result in (strict, strict.with_suffix('.mp4')):
                m._verify_copy([matching, raw], result, tick, cut=3)
                self.assertAlmostEqual(m.duration(result),6,delta=.1)
            profile = dict(preset=m.ANIME,index=0)
            mp4 = m.render(raw, root/'Работа.mp4',profile,tick)
            for i,path in enumerate((raw, mp4)):
                result = root/f'финал{i}.mkv'
                m.assemble(path,result,dict(mux=True,mp4='lossless',lang='rus',name='Дубляж',
                                  audio=wav,delay=0,fonts=True,subs=False,chapters=True),tick)
                with av.open(str(result.with_suffix('.mp4'))) as movie:
                    self.assertEqual(movie.streams.audio[0].name,'alac')
                with av.open(str(result)) as movie:
                    self.assertEqual(movie.streams.audio[0].name,'pcm_s16le')
                    self.assertEqual(len(movie.streams.subtitles),0)
                burned = m.render(path, root/f'burn{i}.mp4',dict(profile,libass=bool(i)),tick,ass.read_bytes())
                with av.open(str(burned)) as movie:
                    self.assertEqual(len(movie.streams.subtitles),0)
                    self.assertTrue(any((frame.to_ndarray(format='rgb24').min(axis=2)>150).any()
                                        for frame in movie.decode(video=0)), f'No burned text: engine {i}')

    def test_mkv_frames(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'Тест [1080].mkv'
            make_movie(path)
            with av.open(str(path)) as movie:
                reader = FrameReader(movie)
                for pos in (0, 2450, 720, 1050, 1570, 0, 2980):
                    rgb = reader.at(pos)
                    self.assertEqual(int(rgb[40, 60].argmax()), pos // 1000)
                self.assertIsNone(reader.at(0, lambda: True))

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            srt = Path(folder) / 'Сцена 01.srt'
            srt.write_bytes('1\n00:00:01,000 --> 00:00:02,200\nПривет,\nмир!\n\n'.encode('cp1251'))
            doc = read(srt)
            self.assertEqual(doc[0].plaintext, 'Привет,\nмир!')
            doc[0].name = 'Алёна'
            doc[0].text = r'{\i1}Привет,\Nмир!'
            doc[0].layer = 4
            doc.append(pysubs2.SSAEvent(start=3000, end=4000, type='Comment', text='Дубль'))
            ass = srt.with_suffix('.ass')
            write(doc, ass)
            saved = read(ass)
            self.assertEqual(saved[0].as_dict(), doc[0].as_dict())
            self.assertTrue(saved[1].is_comment)
            write(saved, srt)
            self.assertEqual(len(read(srt)), 1)
            self.assertEqual(read(srt)[0].plaintext, 'Привет,\nмир!')
            original = ass.read_bytes()
            saved[0].name = 'А,Б'
            with self.assertRaises(ValueError):
                write(saved, ass)
            self.assertEqual(ass.read_bytes(), original)

    def test_intervals(self):
        doc = [pysubs2.SSAEvent(start=a, end=b, text=str(i))
               for i, (a, b) in enumerate([(2000, 3000), (0, 8000), (5000, 5100), (8000, 8900)])]
        index = TimeIndex(doc)
        self.assertEqual(index.overlaps, {0, 1, 2})
        self.assertEqual(index.caption(8000), '3')
        self.assertEqual(index.caption(2000), '1\n0')
        self.assertEqual(index.between(3000, 5000), [1])
        with self.assertRaises(ValueError):
            split_line(doc[0], 3000, 0)

    def test_replace_fields(self):
        events = [pysubs2.SSAEvent(name=n, text=r'Анна, {\rАнна}АННА\NАннабелла')
                  for n in ('Анна', 'Аннабелла', 'Анна', '')]
        self.assertEqual(actor_names(events), ['Анна', 'Аннабелла'])
        hits = matches(events, range(4), 'name', 'анна', exact=True)
        changes = replacements(events, hits, 'name', 'Маша')
        self.assertEqual(list(changes), [0, 2])
        self.assertEqual(changes[0].text, events[0].text)
        self.assertRaises(ValueError, replacements, events, hits, 'name', 'Маша, Оля')
        hits = matches(events, [1], 'text', 'Анна', exact=True)
        self.assertEqual(len(hits), 2)
        edited = replacements(events, hits, 'text', 'Мария')[1]
        self.assertEqual(edited.text, r'Мария, {\rАнна}Мария\NАннабелла')
        self.assertEqual(edited.name, 'Аннабелла')
        self.assertEqual(len(matches(events, [1], 'text', 'Анна', case=True, raw=True)), 3)

    def test_styles(self):
        doc = pysubs2.SSAFile()
        doc.events = [pysubs2.SSAEvent(text=r'{\rDefault\i1}Привет'), pysubs2.SSAEvent()]
        accent = pysubs2.SSAStyle(fontname='Arial', bold=True, fontsize=50, marginv=25,
                                  primarycolor=pysubs2.Color(250, 23, 45, 65))
        styles, changed = style_edit(doc, None, 'Акцент', accent, [1])
        self.assertEqual(list(changed), [1])
        self.assertNotIn('Акцент', doc.styles)
        self.assertEqual(doc[1].style, 'Default')
        doc.styles, doc.events[1] = styles, changed[1]
        with self.assertRaises(ValueError):
            style_edit(doc, 'Default', 'Акцент', accent, [])
        styles, changed = style_edit(doc, 'Default', 'Речь', doc.styles['Default'], [])
        self.assertEqual(changed[0].style, 'Речь')
        self.assertEqual(changed[0].text, r'{\rРечь\i1}Привет')
        doc.styles, doc.events[0] = styles, changed[0]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'styles.ass'
            write(doc, path)
            result = read(path)
            self.assertEqual(result.styles['Акцент'], accent)
            self.assertEqual([line.style for line in result.events], ['Речь', 'Акцент'])

    def test_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'трек.wav'
            samples = np.zeros(48000, dtype='<i2')
            samples[12000:24000] = 16384
            with wave.open(str(path), 'wb') as stream:
                stream.setparams((1, 2, 48000, 0, 'NONE', 'NONE'))
                stream.writeframes(samples.tobytes())
            peaks = envelope(path)
            self.assertEqual(len(peaks), 100)
            self.assertAlmostEqual(peaks[30], .5, places=3)
            self.assertEqual(peaks[80], 0)
            self.assertIsNone(envelope(path, lambda: True))


class Desktop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from PySide6.QtWidgets import QApplication
        from main import HERE
        cls.app = QApplication([])
        cls.app.setStyle('Fusion')
        cls.app.setStyleSheet((HERE / 'theme.qss').read_text(encoding='utf8'))
        if (Path.cwd() / 'runtime').is_dir():
            assert HERE == Path.cwd(), 'Test the packaged editor, not the source checkout'

    def test_backup_and_reload(self):
        from main import Editor, QMessageBox
        from unittest.mock import patch
        import json
        ui = Editor()
        s = ui.studio
        try:
            with tempfile.TemporaryDirectory() as folder, patch('main.HERE', Path(folder)):
                root = Path(folder)
                for number in ('one','two'):
                    path = root/number/'Серия.ass'
                    path.parent.mkdir()
                    doc = pysubs2.SSAFile()
                    doc.events.append(pysubs2.SSAEvent(text='Текст'))
                    ui.set_document(doc, path)
                    ui.text.setPlainText(number)
                    ui.backup()
                    with patch('main.write') as save:
                        ui.backup()
                        save.assert_not_called()
                    ui.text.setPlainText(number+'!')
                    ui.backup()
                    self.assertTrue(ui.save())
                saves = (root/'data').glob('*.autosave.ass')
                self.assertEqual(sorted(read(p)[0].text for p in saves), ['one!', 'two!'])
                project = root/'тест.rabpartia'
                s.profile.advanced.setChecked(True)
                ui.seek(600)
                with patch('studio.QFileDialog.getSaveFileName', return_value=(str(project),'')):
                    s.save_project()
                ui.text.setPlainText('Новая версия')
                with patch('main.QMessageBox.question', return_value=QMessageBox.StandardButton.Save):
                    s.open_project(project)
                self.assertEqual(ui.lines[0].text, 'Новая версия')
                self.assertEqual(ui.wave.position, 600)
                self.assertTrue(s.profile.advanced.isChecked())
                before = ui.model.doc
                bad = json.loads(project.read_text(encoding='utf8'))
                bad['profiles'][0]['changes']['VideoQualitySlider'] = 'bad'
                project.write_text(json.dumps(bad), encoding='utf8')
                with patch('studio.QMessageBox.warning') as warn:
                    s.open_project(project)
                    warn.assert_called_once()
                self.assertIs(before, ui.model.doc)
                bad['profiles'][0]['changes']['VideoQualitySlider'] = 24
                bad['raw'] = '//example.invalid/share/test.mkv'
                project.write_text(json.dumps(bad), encoding='utf8')
                with patch('studio.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as confirm:
                    s.open_project(project)
                    confirm.assert_called_once()
                self.assertIs(before, ui.model.doc)
        finally:
            ui.history.setClean()
            ui.close()

    def test_duration_probe(self):
        from main import Editor
        from unittest.mock import patch
        from PySide6.QtTest import QTest
        ui = Editor()
        s = ui.studio
        try:
            with tempfile.TemporaryDirectory() as folder, patch('studio.media.duration',
                    side_effect=lambda path: float(path.stem)):
                for name in ('1.mkv','2.wav','3.wav'):
                    (Path(folder)/name).touch()
                s.video.setText(str(Path(folder)/'1.mkv'))
                s.audio.setText(str(Path(folder)/'2.wav'))
                s.probe_timer.stop()
                s.probe_durations()
                s.audio.setText(str(Path(folder)/'3.wav'))
                deadline = time.monotonic() + 5
                while s.diff is None and time.monotonic() < deadline:
                    QTest.qWait(20)
                    time.sleep(.002)
                self.assertEqual(s.diff, 2000)
                s.audio.clear()
                self.assertIsNone(s.diff)
        finally:
            ui.close()

    def test_sorting(self):
        from main import Editor
        from PySide6.QtCore import QItemSelectionModel
        ui = Editor()
        try:
            doc = pysubs2.SSAFile()
            doc.events = [pysubs2.SSAEvent(start=t, end=t+100, name=n, text=n)
                          for t,n in [(500,'Аня'), (100,'Вика'), (300,'Борис')]]
            ui.set_document(doc, None)
            header = ui.table.horizontalHeader()
            header.sectionClicked.emit(1)
            self.assertEqual([e.start for e in doc], [100,300,500])
            self.assertEqual(ui.row, 2)
            self.assertEqual(ui.wave.index.between(520,530), [2])
            header.sectionClicked.emit(1)
            self.assertEqual([e.start for e in doc], [500,300,100])
            ui.history.undo()
            flags = QItemSelectionModel.SelectionFlag
            ui.table.selectionModel().select(ui.model.index(0,0), flags.Select | flags.Rows)
            ui.sort_lines(4, selected=True)
            self.assertEqual([e.name for e in doc], ['Аня','Борис','Вика'])
            self.assertEqual(ui.selected_rows(), [0,2])
            ui.history.undo()
            ui.history.undo()
            self.assertTrue(ui.history.isClean())
            self.assertEqual([e.start for e in doc], [500,100,300])
        finally:
            ui.history.setClean()
            ui.close()

    def test_dropped_files(self):
        from main import Editor
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent
        from unittest.mock import patch
        ui = Editor()
        studio = ui.studio
        def drop(*paths):
            data = QMimeData()
            data.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
            event = QDropEvent(QPointF(5,5),Qt.DropAction.CopyAction,data,
                               Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier)
            ui.dropEvent(event)
            self.assertTrue(event.isAccepted())
        try:
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                video, audio, sub = root/'Тест.MKV',root/'дубляж.wav',root/'реплики.srt'
                video.touch()
                audio.touch()
                sub.write_text('1\n00:00:01,000 --> 00:00:02,000\nТекст\n',encoding='utf8')
                studio.tabs.setCurrentIndex(0)
                with patch.object(studio,'set_raw') as load:
                    drop(video)
                    load.assert_called_once_with(video)
                studio.tabs.setCurrentIndex(1)
                self.assertFalse(ui.text.acceptDrops())
                with patch.object(studio,'edit_video') as load:
                    drop(video,sub)
                    load.assert_called_once_with(video)
                    self.assertEqual(ui.lines[0].text,'Текст')
                studio.tabs.setCurrentIndex(2)
                drop(sub,audio,video)
                self.assertEqual([w.text() for w in (studio.sub,studio.audio,studio.video)],
                                 list(map(str,[sub,audio,video])))
                self.assertFalse(studio.current.isChecked())
                studio.tabs.setCurrentIndex(3)
                drop(audio)
                drop(video,audio)
                self.assertEqual(studio.tool_paths(),[audio,video])
                self.assertIn('звук', studio.operation.currentText())
                studio.remove_tools(True)
                self.assertFalse(studio.tool_paths())
        finally:
            ui.history.setClean()
            ui.close()

    def test_project_tabs(self):
        from main import Editor
        from studio import Review
        from unittest.mock import patch
        ui = Editor()
        s = ui.studio
        try:
            self.assertEqual(s.tabs.count(),4)
            self.assertEqual(s.profile.settings()['index'],0)
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder)/'test.rabpartia'
                ui.set_document(pysubs2.SSAFile(),None)
                ui.add_sounds([pysubs2.SSAEvent(start=120,end=900,text='*звук*',style='Sounds')])
                self.assertIn('Sounds',ui.model.doc.styles)
                ui.history.undo()
                self.assertNotIn('Sounds',ui.model.doc.styles)
                self.assertFalse(ui.lines)
                ui.history.redo()
                ui.path = path.with_suffix('.ass')
                ui.save()
                self.assertTrue(s.make_mp4.isChecked())
                self.assertEqual(s.format.currentText(), 'MKV')
                intro = path.with_suffix('.mkv')
                intro.touch()
                s.intro.setText(str(intro))
                self.assertEqual(s.final_options({})['intro'],intro.resolve())
                self.assertEqual(s.final_options(dict(mux=True))['intro_quality'],'copy')
                s.intro_quality.setCurrentIndex(1)
                s.mp4_audio.setCurrentIndex(1)
                s.delay.setValue(123)
                with patch('studio.QFileDialog.getSaveFileName', return_value=(str(path),'')):
                    s.save_project()
                ui.new()
                s.intro.clear()
                self.assertNotIn('intro',s.final_options({}))
                s.make_mp4.setChecked(False)
                s.mp4_audio.setCurrentIndex(0)
                s.delay.setValue(0)
                s.open_project(path)
                self.assertTrue(s.make_mp4.isChecked())
                self.assertEqual(s.intro.text(),str(intro))
                self.assertEqual(s.intro_quality.currentIndex(),0)
                self.assertEqual(s.mp4_audio.currentIndex(),1)
                self.assertEqual(s.delay.value(),123)
                self.assertEqual(ui.lines[0].text,'*звук*')
        finally:
            ui.history.setClean()
            ui.close()

    def test_paused_video(self):
        from main import Editor
        from PySide6.QtCore import QUrl
        from PySide6.QtTest import QTest
        with tempfile.TemporaryDirectory() as folder:
            movie = Path(folder) / 'Сцена [AVC].mkv'
            make_movie(movie)
            ui = Editor()
            ui.show()
            try:
                self.assertFalse(ui.windowIcon().isNull())
                ui.open_media(movie)
                for pos, channel in ((0, 0), (2380, 2), (1200, 1)):
                    if pos:
                        ui.seek(pos)
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        QTest.qWait(25)
                        image = ui.preview.image
                        if not image.isNull() and image.pixelColor(50, 40).getRgb()[channel] > 200:
                            break
                    else:
                        self.fail(f'No paused video frame at {pos} ms')
                    self.assertFalse(ui.player.isPlaying())
            finally:
                ui.player.setSource(QUrl())
                ui.close()
                self.app.processEvents()

    def test_actor_styles_and_replace(self):
        from PySide6.QtCore import QItemSelectionModel
        from main import Editor, ReplaceDialog, StyleDialog
        doc = pysubs2.SSAFile()
        doc.events = [pysubs2.SSAEvent(start=i * 1000, end=i * 1000 + 900, name=n, text='Да да')
                      for i, n in enumerate(['Анна', 'Аннабелла', 'Анна'])]
        ui = Editor()
        ui.set_document(doc, None)
        ui.show()
        self.app.processEvents()
        try:
            self.assertEqual(ui.actor.count(), 2)
            ui.actor.textActivated.emit('Аннабелла')
            self.assertEqual(doc[0].name, 'Аннабелла')
            ui.history.undo()
            self.assertEqual(ui.actor.currentText(), 'Анна')
            ui.actor.lineEdit().textEdited.emit('Оля')
            ui.choose_row(1)
            self.assertGreaterEqual(ui.actor.findText('Оля'), 0)
            ui.history.undo()
            ui.choose_row(0)
            flags = QItemSelectionModel.SelectionFlag
            ui.table.selectionModel().select(ui.model.index(2, 0), flags.Select | flags.Rows)
            self.assertEqual(ui.selected_rows(), [0, 2])
            style = StyleDialog(ui, doc, 'Default', ui.selected_rows())
            style.mode.setCurrentIndex(1)
            style.name.setText('Речь')
            style.flags['bold'].setChecked(True)
            self.assertFalse(style.sample.grab().isNull())
            style.save()
            ui.batch('Стили', style.edits, style.styles)
            self.assertEqual([line.style for line in doc], ['Речь', 'Default', 'Речь'])
            self.assertTrue(ui.preview.captions[0][1].bold)
            self.assertFalse(ui.preview.grab().isNull())
            ui.history.undo()
            self.assertNotIn('Речь', doc.styles)
            self.assertEqual(doc[2].style, 'Default')
            ui.history.redo()
            ui.style_box.textActivated.emit('Default')
            self.assertEqual(doc[2].style, 'Default')
            dlg = ReplaceDialog(ui)
            dlg.field.setCurrentIndex(1)
            dlg.query.setEditText('Анна')
            dlg.new.setEditText('Аня')
            dlg.replace_all()
            self.assertEqual([line.name for line in doc], ['Аня', 'Аннабелла', 'Аня'])
            ui.history.undo()
            self.assertEqual([line.name for line in doc], ['Анна', 'Аннабелла', 'Анна'])
            dlg.field.setCurrentIndex(0)
            dlg.selection.setChecked(True)
            dlg.query.setEditText('да')
            dlg.new.setEditText('нет')
            dlg.next_hit()
            dlg.replace_one()
            self.assertEqual(doc[0].text, 'нет да')
            dlg.replace_all()
            self.assertEqual([line.text for line in doc], ['нет нет', 'Да да', 'нет нет'])
        finally:
            ui.history.setClean()
            ui.close()
            self.app.processEvents()

    def test_workflow(self):
        from main import Editor
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        ui = Editor()
        ui.show()
        self.app.processEvents()
        timeline = ui.wave
        timeline.peaks = np.ones(1200, dtype=np.float32) * .5
        timeline.cached = None
        self.assertFalse(timeline.grab().isNull())

        def drag(a, b):
            QTest.mousePress(timeline, Qt.MouseButton.LeftButton, pos=QPoint(a, 58))
            QTest.mouseMove(timeline, QPoint(b, 58))
            QTest.mouseRelease(timeline, Qt.MouseButton.LeftButton, pos=QPoint(b, 58))
            self.app.processEvents()

        drag(290, 100)
        self.assertEqual(timeline.preview, (1000, 2900))
        self.assertTrue(timeline.create.isVisible())
        QTest.keyClick(timeline, Qt.Key.Key_Escape)
        self.assertEqual(len(ui.lines), 0)
        drag(100, 300)
        timeline.create.click()
        self.assertEqual((ui.lines[0].start, ui.lines[0].end), (1000, 3000))
        # A prior selected clip must not turn the preview into a solid rectangle.
        drag(150, 240)
        self.assertLess(timeline.create.geometry().bottom(), timeline.ruler)
        image = timeline.grab().toImage()
        middle = (timeline.ruler + timeline.height() - timeline.track) // 2
        self.assertGreater(image.pixelColor(175, middle).red(),
                           image.pixelColor(175, timeline.ruler + 4).red() + 80)
        timeline.cancel()
        ui.text.setPlainText('Два слова')
        ui.edit_field('name', 'Оля')
        drag(300, 330)
        self.assertEqual(ui.lines[0].end, 3300)
        ui.seek(2100)
        c = ui.text.textCursor()
        c.setPosition(3)
        ui.text.setTextCursor(c)
        ui.split()
        self.assertEqual([e.text for e in ui.lines], ['Два', 'слова'])
        self.assertEqual(ui.lines[1].name, 'Оля')
        ui.choose_row(0)
        ui.choose_row(1)
        self.assertEqual(ui.lines[1].end, 3300)
        ui.history.undo()
        self.assertEqual(len(ui.lines), 1)
        ui.history.redo()
        self.assertEqual(len(ui.lines), 2)
        ui.delete()
        ui.delete()
        self.assertEqual(ui.row, -1)
        ui.history.setClean()
        ui.close()
        self.app.processEvents()


if __name__ == '__main__':
    if os.getenv('GITHUB_ACTIONS'):
        from PySide6.QtWidgets import QMessageBox
        def unexpected(parent, title, text, *args):
            print(f'::error::{title}: {text}',flush=True)
            raise AssertionError(text)
        QMessageBox.warning = unexpected
        QMessageBox.question = unexpected

    class Report(unittest.TextTestResult):
        def report(self, test, err):
            import traceback
            location = traceback.extract_tb(err[2])[-1]
            message = f'{test} ({Path(location.filename).name}:{location.lineno}): {err[1]}'
            print('::error::' + message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A'), flush=True)

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err:
                self.report(subtest, err)

        def addError(self, test, err):
            super().addError(test, err)
            self.report(test, err)

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self.report(test, err)

    unittest.main(testRunner=unittest.TextTestRunner(verbosity=2, resultclass=Report))
