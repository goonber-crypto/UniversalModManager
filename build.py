"""Builds the app for people without Python: dist\\UniversalModManager\\UniversalModManager.exe with its _internal\\ folder,
zipped as dist\\UniversalModManager-<version>.zip, and the zip's SHA-256 sum in dist\\SHA256SUMS.txt (for the download
page). The built app keeps its data next to the exe (DATA_DIR in mod_installer.py). python mod_manager.py keeps
working without a build. Needs PyInstaller: pip install pyinstaller. Run: python build.py"""
import hashlib
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from mod_sources import APP_VERSION

HERE = Path(__file__).resolve().parent
NAME = 'UniversalModManager'
DIST, WORK = HERE / 'dist', HERE / 'build'
# read by the app from APP_DIR (the _internal folder): file or folder, where it goes there
SHIPPED = (('inject.js', '.'), ('game_rules.json', '.'), ('icon.ico', '.'), ('home', 'home'))
BESIDE = ('README.txt', 'THIRD-PARTY.txt', 'LICENSE.txt')  # next to the exe, for people to read
# shortcut: a hand-kept list of what the build ships, checked against THIRD-PARTY.txt only; add a new dependency here
LIBRARIES = ('pywebview', 'pythonnet', 'clr_loader', 'cffi', 'pycparser', 'bottle', 'proxy_tools',
             'typing_extensions', 'certifi', 'pyinstaller')
# The exe's Properties > Details (PyInstaller's version file format)
VERSION_INFO = '''VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0,
                    date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
          StringStruct('FileDescription', 'Universal Mod Manager'), StringStruct('FileVersion', '{s}'),
          StringStruct('InternalName', '{n}'), StringStruct('OriginalFilename', '{n}.exe'),
          StringStruct('ProductName', 'Universal Mod Manager'), StringStruct('ProductVersion', '{s}')])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])])])
'''


def copy_licenses(folder):
    """Python's license file and every shipped library's, into folder."""
    folder.mkdir(exist_ok=True)
    shutil.copy2(Path(sys.base_prefix) / 'LICENSE.txt', folder / 'Python-LICENSE.txt')
    for name in LIBRARIES:
        for f in importlib.metadata.distribution(name).files or ():
            if re.search(r'LICEN|COPYING|NOTICE', f.name, re.I):
                shutil.copy2(f.locate(), folder / f'{name}-{f.name}')


def main():
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        sys.exit('PyInstaller is missing: pip install pyinstaller')
    notices = (HERE / 'THIRD-PARTY.txt').read_text('utf-8').lower()
    if missing := [n for n in LIBRARIES if n not in notices]:
        sys.exit(f'THIRD-PARTY.txt does not name {", ".join(missing)}: add them before sharing a build')
    WORK.mkdir(exist_ok=True)
    numbers = (tuple(int(p) for p in APP_VERSION.split('.')) + (0, 0, 0, 0))[:4]
    version_file = WORK / 'version_info.txt'
    version_file.write_text(VERSION_INFO.format(v=numbers, s=APP_VERSION, n=NAME), 'utf-8')
    # One folder, not one file: it starts faster and antivirus programs flag it less often.
    args = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--windowed', '--onedir', '--name', NAME,
            '--distpath', str(DIST), '--workpath', str(WORK), '--specpath', str(WORK),
            '--version-file', str(version_file),
            '--collect-data', 'webview',  # pywebview's js\ files: its PyInstaller hook takes only its lib\ folder
            # never used: logging's Windows event log handler (it would bring pywin32), setuptools (cffi's compiler)
            '--exclude-module', 'win32evtlogutil', '--exclude-module', 'win32evtlog', '--exclude-module', 'setuptools']
    for f, to in SHIPPED:
        if (HERE / f).exists():
            args += ['--add-data', f'{HERE / f}{os.pathsep}{to}']
    if (HERE / 'icon.ico').exists():
        args += ['--icon', str(HERE / 'icon.ico')]
    subprocess.run(args + [str(HERE / 'mod_manager.py')], check=True, cwd=HERE)
    app = DIST / NAME
    for f in BESIDE:
        if (HERE / f).exists():
            shutil.copy2(HERE / f, app / f)
    copy_licenses(app / 'licenses')
    zip_path = Path(shutil.make_archive(str(DIST / f'{NAME}-{APP_VERSION}'), 'zip', DIST, NAME))
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (DIST / 'SHA256SUMS.txt').write_text(f'{digest}  {zip_path.name}\n', 'utf-8')
    print(f'{zip_path}\nSHA-256: {digest}')


if __name__ == '__main__':
    main()
