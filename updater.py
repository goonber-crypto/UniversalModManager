"""The built app's own updates, from its GitHub releases (made by .github/workflows/release.yml).

At start the app asks GitHub for the latest release. A newer one is downloaded, checked against the release's
SHA256SUMS.txt and unpacked into update\\ beside the exe. When the app closes, it starts the new exe with
--finish-update: that one waits for the old app to exit, puts its own files (the exe, _internal\\, licenses\\, the
.txt files) in place of the old ones and exits. The next start is the new version. The data files beside the exe
(settings, Library, sign-ins, SteamCMD) are never touched. Running from the source (python mod_manager.py)
never updates."""
import ctypes
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile

import mod_installer
import mod_sources

REPO = 'goonber-crypto/UniversalModManager'  # the GitHub repository whose releases are the app's updates
NAME = 'UniversalModManager'  # build.py's NAME: the exe, the zip's top folder and the start of the zip's name
UPDATE = mod_installer.DATA_DIR / 'update'  # in the built app: beside the exe
NEW = UPDATE / NAME  # the new version, unpacked from its zip
READY = UPDATE / 'ready'  # the new version's number, written once NEW is complete


def version(text):
    """'v3.1' or '3.1' as (3, 1), trailing zeros dropped (3.0 == 3.0.0). None if text is not a version."""
    m = re.fullmatch(r'v?(\d+(?:\.\d+)*)', str(text).strip())
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split('.')]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def newer(text):
    v = version(text)
    return bool(v) and v > version(mod_sources.APP_VERSION)


def staged():
    """The version waiting in update\\ to go in when the app closes, or None."""
    try:
        number = READY.read_text('utf-8').strip()
    except OSError:
        return None
    return number if newer(number) and (NEW / f'{NAME}.exe').is_file() else None


def notice(number):
    mod_sources.STATUS['notice'] = f'Universal Mod Manager {number} is downloaded: it goes in when you close the app.'


def check():
    """In its own thread at start: a newer release goes into update\\, ready for when the app closes. Returns its
    version, or None. A failure (offline, no release yet, a bad download) only skips this start's check."""
    if not getattr(sys, 'frozen', False):
        return None
    if number := staged():  # downloaded on an earlier start that did not close normally
        notice(number)
        return number
    shutil.rmtree(UPDATE, ignore_errors=True)  # the last update's old files, or a download cut short
    try:
        release = json.loads(mod_sources.http(f'https://api.github.com/repos/{REPO}/releases/latest',
                                              {'Accept': 'application/vnd.github+json'}, tries=2))
        tag = str(release.get('tag_name', ''))
        if not newer(tag):
            return None
        number = tag.lstrip('v')
        zip_name = f'{NAME}-{number}.zip'
        assets = {a.get('name'): a.get('browser_download_url') for a in release.get('assets') or ()}
        if not assets.get(zip_name) or not assets.get('SHA256SUMS.txt'):
            logging.warning('update %s skipped: the release has no %s or SHA256SUMS.txt', number, zip_name)
            return None
        sums = dict(reversed(line.split()) for line in mod_sources.http(assets['SHA256SUMS.txt'], tries=2).splitlines()
                    if len(line.split()) == 2)  # "<sha256>  <file>" lines
        archive = UPDATE / zip_name
        mod_installer.fetch(assets[zip_name], archive, None, lambda done, total: None)
        with open(archive, 'rb') as f:
            digest = hashlib.file_digest(f, 'sha256').hexdigest()
        if digest != sums.get(zip_name, '').lower():
            logging.warning('update %s refused: the zip is not the one SHA256SUMS.txt names', number)
            return None
        with zipfile.ZipFile(archive) as z:
            z.extractall(UPDATE)  # its one folder, UniversalModManager\, becomes NEW
        archive.unlink()
        if not (NEW / f'{NAME}.exe').is_file():
            logging.warning('update %s skipped: its zip has no %s\\%s.exe', number, NAME, NAME)
            return None
        READY.write_text(number, 'utf-8')
        logging.info('update %s downloaded: it goes in when the app closes', number)
        notice(number)
        return number
    except Exception as e:  # offline most often: one line, not a traceback on every start
        logging.warning('update check failed: %r', e)
        return None


def apply():
    """As the app closes: a new version waiting in update\\ starts, to put itself in place once this one exits."""
    if getattr(sys, 'frozen', False) and staged():
        subprocess.Popen([str(NEW / f'{NAME}.exe'), '--finish-update', str(os.getpid())], cwd=NEW, close_fds=True,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


def finish(pid):
    """Run by the new exe (update\\UniversalModManager\\UniversalModManager.exe), which the old app started as it closed
    (apply): once process pid has exited, swap the app's files for this version's."""
    here = mod_installer.DATA_DIR
    app = here.parent.parent
    logging.basicConfig(filename=app / 'mod_manager.log', encoding='utf-8', level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    if here != app / 'update' / NAME or not (app / f'{NAME}.exe').is_file():
        logging.error('--finish-update needs to run from update\\%s\\ in the app folder, not %s', NAME, here)
        return
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateMutexW(None, False, 'UniversalModManager')  # held until exit: a start of the app now waits for the swap
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    process = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE. None: it has exited already
    if process:
        exited = kernel32.WaitForSingleObject(process, 120_000) == 0  # WAIT_OBJECT_0
        kernel32.CloseHandle(process)
        if not exited:
            logging.error('update not put in: the old app was still running after 2 minutes')
            return
    if swap(app, here):
        logging.info('updated to %s', mod_sources.APP_VERSION)


def swap(app, new):
    """Put each file and folder of new in place of app's, keeping the old ones in app\\update\\old\\. All or nothing:
    on a failure the old ones go back. True when done."""
    old = app / 'update' / 'old'
    shutil.rmtree(old, ignore_errors=True)
    old.mkdir(parents=True)
    names = [p.name for p in new.iterdir()]
    moved, copying = [], []
    try:
        for name in names:
            if (app / name).exists():
                for attempt in range(20):  # an antivirus may still be reading the exe the old app ran from
                    try:
                        os.replace(app / name, old / name)
                        break
                    except PermissionError:
                        if attempt == 19:
                            raise
                        time.sleep(0.5)
                moved.append(name)
        for name in names:
            copying.append(name)
            (shutil.copytree if (new / name).is_dir() else shutil.copy2)(new / name, app / name)
        return True
    except OSError:
        logging.exception('update not put in: the old version goes back')
        for name in copying:  # the new ones, the last maybe half copied
            if (app / name).is_dir():
                shutil.rmtree(app / name, ignore_errors=True)
            else:
                (app / name).unlink(missing_ok=True)
        for name in moved:
            os.replace(old / name, app / name)
        return False
