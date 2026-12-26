"""Copy a standard Windows x64 CPython installation, then install binary wheels.

No compiler, installer or global site-packages are needed on the target machine.
"""
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

HERE = Path(__file__).resolve().parent
DEST = HERE.parent / 'out' / 'Rabpartia'


def build():
    if sys.platform != 'win32' or sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32:
        raise SystemExit('Use standard CPython 3.12 for Windows x64')
    base = Path(sys.base_prefix)
    runtime = DEST / 'runtime'
    runtime.mkdir(parents=True)
    for name in ('python.exe', 'python3.dll', 'python312.dll', 'LICENSE.txt'):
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
    for name in ('Start.cmd', 'main.py', 'theme.qss', 'logo.png', 'media.py', 'timeline.py', 'subtitles.py',
                 'presets.py', 'find_replace.py', 'README.md', 'requirements.txt'):
        shutil.copy2(HERE / name, DEST)
    shutil.copy2(HERE.parent / 'LICENCE', DEST)
    # Run tests against the copies and isolated interpreter, not the build machine.
    subprocess.run([str(runtime / 'python.exe'), '-B', str(HERE / 'test_editor.py')],
                   cwd=DEST, check=True, timeout=120)
    archive = shutil.make_archive(str(DEST.parent / 'Rabpartia-Windows-x64'), 'zip',
                                  root_dir=DEST.parent, base_dir=DEST.name)
    print(archive)
    # The existing 1-1 runtime is compatible while the dependency pins match.
    with zipfile.ZipFile(DEST.parent / 'Rabpartia-Update.zip', 'w', zipfile.ZIP_DEFLATED) as update:
        for item in sorted(DEST.iterdir()):
            if item.is_file():
                update.write(item, f'Rabpartia/{item.name}')


if __name__ == '__main__':
    build()
