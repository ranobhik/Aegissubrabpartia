"""Opt-in Explorer integration. Windows, not the application, sets UserChoice."""
from pathlib import Path

PROG_ID = 'Rabpartia.AssSubtitle'
CAPABILITIES = r'Software\Rabpartia\Capabilities'


def entries(root):
    exe = root / 'runtime' / 'pythonw.exe'
    script = root / 'main.py'
    handler = 'Software\\Classes\\' + PROG_ID
    return [
        (handler, '', 'Субтитры ASS — Rabpartia'),
        (handler + r'\Application', 'ApplicationName', 'Rabpartia'),
        (handler + r'\shell\open\command', '', f'"{exe}" -B "{script}" "%1"'),
        (r'Software\Classes\.ass\OpenWithProgids', PROG_ID, None),
        (CAPABILITIES, 'ApplicationName', 'Rabpartia'),
        (CAPABILITIES, 'ApplicationDescription', 'Редактор субтитров ASS'),
        (CAPABILITIES + r'\FileAssociations', '.ass', PROG_ID),
        (r'Software\RegisteredApplications', 'Rabpartia', CAPABILITIES),
    ]


def configure(enable):
    import ctypes
    import winreg
    root = Path(__file__).resolve().parent
    if enable and not (root / 'runtime' / 'pythonw.exe').is_file():
        raise FileNotFoundError('Не найден runtime\\pythonw.exe. Распакуйте обновление целиком.')
    values = entries(root)
    for path, name, value in values if enable else reversed(values):
        if enable:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
                kind = winreg.REG_NONE if value is None else winreg.REG_SZ
                winreg.SetValueEx(key, name, 0, kind, value)
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
                    winreg.DeleteValue(key, name)
            except FileNotFoundError:
                pass
    ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
