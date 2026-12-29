"""Copy a standard Windows x64 CPython installation, then install binary wheels.

No compiler, installer or global site-packages are needed on the target machine.
"""
from pathlib import Path
import hashlib
import shutil
import tempfile
import time
import urllib.request
import subprocess
import sys
import zipfile

HERE = Path(__file__).resolve().parent
DEST = HERE.parent / 'out' / 'Rabpartia'


def download(url, sha, path):
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'Rabpartia-Builder',
                                             'Accept': 'application/vnd.github.raw+json'})
            with urllib.request.urlopen(request, timeout=90) as response, path.open('wb') as f:
                shutil.copyfileobj(response, f)
            with path.open('rb') as archive:
                digest = hashlib.file_digest(archive, 'sha256').hexdigest()
            if digest != sha:
                raise ValueError('Digest mismatch')
            return
        except Exception as error:
            if attempt == 2:
                print(f'::error::{url}: {error}')
                raise
            time.sleep(3)


def engines():
    tools = DEST / 'engines'
    tools.mkdir()
    download('https://api.github.com/repos/stasberkov/YamnetRealtime/git/blobs/de066fa8cce3dbdcec6981e076dfe6223c35b3da',
             '04e27fca08e7a3aea2630d1a63a51e6b437c803e0ff6e26399f80870ac251dda', tools / 'yamnet.onnx')
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / 'tools.zip'
        download('https://github.com/HandBrake/HandBrake/releases/download/1.12.0/HandBrakeCLI-1.12.0-win-x86_64.zip',
                 '1b2e6b7dbd78e434d681a5171f779358ea0b4b73392fc182804c146bd37af4b7', archive)
        with zipfile.ZipFile(archive) as z:
            z.extractall(tools / 'hb')
        download('https://mkvtoolnix.download/windows/releases/99.0/mkvtoolnix-64-bit-99.0.zip',
                 '9929554403e1ed920baa708a0f77967816f5f1c02de0b44ae320d6f8c367e876', archive)
        with zipfile.ZipFile(archive) as z:
            z.extractall(tools)


def build():
    if sys.platform != 'win32' or sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32:
        raise SystemExit('Use standard CPython 3.12 for Windows x64')
    base = Path(sys.base_prefix)
    runtime = DEST / 'runtime'
    runtime.mkdir(parents=True)
    for name in ('python.exe', 'pythonw.exe', 'python3.dll', 'python312.dll', 'LICENSE.txt'):
        shutil.copy2(base / name, runtime)
    for dll in base.glob('vcruntime*.dll'):
        shutil.copy2(dll, runtime)
    shutil.copytree(base / 'DLLs', runtime / 'DLLs', ignore=shutil.ignore_patterns('*.pdb', '*.lib'))
    shutil.copytree(base / 'Lib', runtime / 'Lib', ignore=shutil.ignore_patterns(
        '__pycache__', 'site-packages', 'idlelib', 'test', 'tests', 'tkinter', 'ensurepip'))
    # Resolve paths relative to the interpreter even after moving the directory.
    (runtime / 'python312._pth').write_text('.\nDLLs\nLib\nLib/site-packages\n..\nimport site\n', encoding='ascii')
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--only-binary=:all:', '--no-compile',
                    '--target', str(runtime / 'Lib/site-packages'), '-r', str(HERE / 'requirements.txt')], check=True)
    engines()
    for name in ('project.py', 'converter.py', 'association.py', 'anime.json', 'studio.py', 'pipeline.py', 'sounds.py', 'Start.cmd', 'main.py', 'theme.qss', 'logo.png', 'media.py', 'timeline.py', 'subtitles.py',
                 'presets.py', 'find_replace.py', 'README.md', 'requirements.txt'):
        shutil.copy2(HERE / name, DEST)
    shutil.copy2(HERE.parent / 'LICENCE', DEST)
    # Run tests against the copies and isolated interpreter, not the build machine.
    tests = subprocess.run([str(runtime / 'python.exe'), '-X', 'utf8', '-B', str(HERE / 'test_editor.py')],
                           cwd=DEST, capture_output=True, encoding='utf-8', errors='replace', timeout=240)
    sys.stdout.reconfigure(encoding='utf-8')
    print(tests.stdout, tests.stderr)
    if tests.returncode:
        detail = tests.stderr[-3000:].replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
        print('::error::' + detail)
        tests.check_returncode()
    archive = shutil.make_archive(str(DEST.parent / 'Rabpartia-Windows-x64'), 'zip',
                                  root_dir=DEST.parent, base_dir=DEST.name)
    print(archive)
    # Older runtimes need the windowed launcher for file associations.
    with zipfile.ZipFile(DEST.parent / 'Rabpartia-Update.zip', 'w', zipfile.ZIP_DEFLATED) as update:
        update.write(runtime / 'pythonw.exe', 'Rabpartia/runtime/pythonw.exe')
        for item in sorted(DEST.iterdir()):
            if item.is_file():
                update.write(item, item.relative_to(DEST.parent))


if __name__ == '__main__':
    build()
