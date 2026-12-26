"""Build the timeline edition with the maintained Aegisub Windows toolchain."""
import argparse
import hashlib
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BASE = '19b90f69f6021ea6885271d18edd834e173d8224'
UPSTREAM = 'b8896988512daa1cc4577182c9d1732afbf0d628'
EXPORT_PATCH = Path(__file__).with_name('windows-timeline.diff')
FILES = ['audio_display.cpp', 'audio_display.h', 'audio_renderer_waveform.cpp',
         'audio_renderer_waveform.h', 'frame_main.cpp', 'frame_main.h',
         'text_selection_controller.cpp', 'text_selection_controller.h',
         'libresrc/default_config.json']


def changes():
    # GitHub's Download ZIP and shallow clones have no base commit. Never
    # diff an enclosing checkout if the downloaded folder is inside one.
    if not (ROOT / '.git').exists() or subprocess.run(
            ['git', 'cat-file', '-e', BASE + '^{commit}'], cwd=ROOT,
            stderr=subprocess.DEVNULL).returncode:
        return EXPORT_PATCH.read_bytes()
    return local_changes()


def local_changes():
    # Include local edits too. Never silently build an unmodified upstream binary.
    patch = subprocess.check_output([
        'git', 'diff', '--no-ext-diff', '--no-color', '-U1', BASE, '--',
        'po/ru.po', *['src/' + name for name in FILES]], cwd=ROOT)
    if patch.count(b'diff --git ') != len(FILES) + 1:
        raise RuntimeError('Incomplete timeline changes')
    # Newer Aegisub distinguishes window zoom from viewport zoom.
    return patch.replace(b'->GetZoom(', b'->GetWindowZoom(').replace(
        b'->SetZoom(', b'->SetWindowZoom(')


def gettext_tools(source):
    if shutil.which('msgfmt'):
        return
    dest = source / 'gettext-tools'
    archive = source / 'gettext.zip'
    if not (dest / 'bin/msgfmt.exe').exists():
        urllib.request.urlretrieve(
            'https://github.com/mlocati/gettext-iconv-windows/releases/download/'
            'v1.0-v1.19/gettext1.0-iconv1.19-static-64.zip', archive)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != \
                '2b999bc37b56fa052ff98578e9cb188152009f634e3a66aa8ff263a016e9c466':
            raise RuntimeError('Unexpected gettext archive')
        with zipfile.ZipFile(archive) as package:
            package.extractall(dest)
    os.environ['PATH'] = str(dest / 'bin') + os.pathsep + os.environ['PATH']


def build(source):
    gettext_tools(source)
    os.environ['AEGISUB_BUILD_BRANCH'] = 'timeline'

    def run(*command):
        subprocess.run(command, cwd=source, check=True)

    run('meson', 'setup', 'build', '--buildtype=release', '-Ddefault_library=static',
        '--force-fallback-for=zlib,harfbuzz,freetype2,fribidi', '-Dfallback_nasm=true',
        '-Dfreetype2:harfbuzz=disabled', '-Dharfbuzz:freetype=disabled',
        '-Dharfbuzz:cairo=disabled', '-Dharfbuzz:glib=disabled',
        '-Dharfbuzz:gobject=disabled', '-Dharfbuzz:tests=disabled',
        '-Dharfbuzz:docs=disabled', '-Dfribidi:tests=false', '-Dfribidi:docs=false',
        '-Dlibass:fontconfig=disabled')
    run('meson', 'compile', '-C', 'build')
    # Stage the same dictionaries, runtime and VSFilter as the installer, but
    # stop before the Inno Setup steps: portable builds don't need an installer.
    run('meson', 'compile', '-C', 'build', 'aegisub-gmo')
    setup = (source / 'tools/win-installer-setup.ps1').read_text(encoding='utf8')
    stage, _ = setup.split('# Installer localization')
    (source / 'build/stage.ps1').write_text(stage, encoding='utf-8-sig')
    run('powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
        'build/stage.ps1', str(source / 'build'), str(source), 'x64')
    run('ninja', '-C', 'build', 'win-portable')
    archive, = (source / 'build').glob('Aegisub-*-portable.zip')
    install_portable(archive, source.parent)


def install_portable(archive, destination):
    # Keep the source build disposable and never overwrite a user's settings.
    portable = destination / 'aegisub-portable'
    output = destination / 'Aegisub-Timeline-Windows-x64.zip'
    shutil.copy2(archive, output)
    with zipfile.ZipFile(output, 'a') as package:
        tools = Path(__file__).resolve().parent
        package.write(tools / 'Start.cmd', 'aegisub-portable/Start.cmd')
        licence = tools / 'LICENCE' if (tools / 'LICENCE').exists() else ROOT / 'LICENCE'
        package.write(licence, 'aegisub-portable/LICENCE')
    with zipfile.ZipFile(output) as package:
        exe, = [name for name in package.namelist() if name.endswith('/aegisub.exe')]
        if exe != 'aegisub-portable/aegisub.exe':
            raise RuntimeError('Unexpected archive layout')
        folder = 'aegisub-portable/'
        for path in ('config.json', 'automation/autoload/kara-templater.lua'):
            package.getinfo(folder + path)
        if package.testzip() is not None:
            raise RuntimeError('Damaged portable package')
        if not portable.exists():
            with tempfile.TemporaryDirectory(dir=destination) as stage:
                package.extractall(stage)
                (Path(stage) / portable.name).rename(portable)
        else:
            print('Existing portable folder preserved. Extract the new ZIP separately.')
    print(output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', nargs='?', type=Path, help='Windows build directory')
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--kit', type=Path, help='Export a standalone local build kit')
    parser.add_argument('--refresh-export', action='store_true',
                        help='Update the patch shipped in GitHub source ZIPs from a full clone')
    args = parser.parse_args()
    if args.refresh_export:
        EXPORT_PATCH.write_bytes(local_changes())
        parser.exit()
    if args.kit:
        with zipfile.ZipFile(args.kit, 'w', zipfile.ZIP_DEFLATED) as kit:
            for name in ('Start.cmd', 'Build.cmd', 'portable_windows.py', 'WINDOWS-RU.md'):
                kit.write(Path(__file__).with_name(name), name)
            kit.writestr('timeline.diff', changes())
            kit.write(ROOT / 'LICENCE', 'LICENCE')
        parser.exit()
    if not args.source:
        parser.error('Specify a directory for the Windows build')
    bundled = Path(__file__).with_name('timeline.diff')
    patch = bundled.read_bytes() if bundled.exists() else changes()
    source = args.source.resolve()
    marker = source / '.git/timeline-version'
    version = UPSTREAM + ':' + hashlib.sha256(patch).hexdigest()
    if source.exists():
        if not marker.is_file() or marker.read_text() != version:
            parser.error('Choose a new build directory for this version')
    else:
        subprocess.run(['git', 'clone', '--no-checkout',
                        'https://github.com/TypesettingTools/Aegisub.git', source], check=True)
        subprocess.run(['git', 'checkout', '--detach', UPSTREAM], cwd=source, check=True)
        subprocess.run(['git', 'apply', '--whitespace=error', '-'], cwd=source,
                       input=patch, check=True)
        marker.write_text(version)
    if not args.prepare_only:
        build(source)
