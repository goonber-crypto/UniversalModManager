"""Offline self-checks for the app's own updates (updater.py). No network: GitHub is faked.
Run: python test_updater.py"""
import contextlib
import hashlib
import io
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

import mod_installer
import mod_sources
import updater


def release_zip(number):
    """A release zip as build.py makes it: one UniversalModManager\\ folder with the exe and _internal\\."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('UniversalModManager/UniversalModManager.exe', f'exe {number}')
        z.writestr('UniversalModManager/_internal/base_library.zip', f'lib {number}')
        z.writestr('UniversalModManager/README.txt', 'read me')
    return buf.getvalue()


def fake_github(t, number, data, sums_of=None):
    """Patches for a GitHub whose latest release is number, with data as its zip."""
    zip_name = f'UniversalModManager-{number}.zip'
    digest = hashlib.sha256(sums_of if sums_of is not None else data).hexdigest()
    release = {'tag_name': f'v{number}', 'assets': [
        {'name': zip_name, 'browser_download_url': 'https://github.com/x/zip'},
        {'name': 'SHA256SUMS.txt', 'browser_download_url': 'https://github.com/x/sums'}]}

    def http(url, headers=None, tries=6):
        return json.dumps(release) if 'api.github.com' in url else f'{digest}  {zip_name}\n'

    def fetch(url, dest, headers, progress):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    update = Path(t) / 'update'
    return (mock.patch.object(sys, 'frozen', True, create=True), mock.patch.object(mod_sources, 'http', http),
            mock.patch.object(mod_installer, 'fetch', fetch), mock.patch.object(mod_sources, 'APP_VERSION', '3.0'),
            mock.patch.multiple(updater, UPDATE=update, NEW=update / 'UniversalModManager', READY=update / 'ready'))


def patched(patches):
    stack = contextlib.ExitStack()
    for p in patches:
        stack.enter_context(p)
    return stack


def test_versions_compare_as_numbers():
    assert updater.version('v3.10') > updater.version('3.9') > updater.version('3')
    assert updater.version('3.0.0') == updater.version('3.0') == (3,)
    assert updater.version('beta') is None and updater.version('') is None
    with mock.patch.object(mod_sources, 'APP_VERSION', '3.0'):
        assert updater.newer('v3.1') and not updater.newer('v3.0') and not updater.newer('nightly')


def test_a_newer_release_is_downloaded_checked_and_left_ready():
    with tempfile.TemporaryDirectory() as t, patched(fake_github(t, '3.1', release_zip('3.1'))):
        assert updater.check() == '3.1'
        assert updater.staged() == '3.1' and (Path(t) / 'update/ready').read_text() == '3.1'
        assert (Path(t) / 'update/UniversalModManager/UniversalModManager.exe').read_text() == 'exe 3.1'
        assert not list((Path(t) / 'update').glob('*.zip'))  # unpacked, then deleted
        assert '3.1' in mod_sources.STATUS['notice']
        assert updater.check() == '3.1'  # a start that finds it waiting keeps it


def test_a_zip_that_does_not_match_its_sum_is_refused():
    with tempfile.TemporaryDirectory() as t, patched(fake_github(t, '3.1', release_zip('3.1'), sums_of=b'other')):
        assert updater.check() is None and updater.staged() is None
        assert not (Path(t) / 'update/UniversalModManager').exists()


def test_the_same_or_an_older_release_changes_nothing_and_old_files_go():
    with tempfile.TemporaryDirectory() as t, patched(fake_github(t, '3.0', release_zip('3.0'))):
        (Path(t) / 'update/old').mkdir(parents=True)  # the last update's old files
        assert updater.check() is None and not (Path(t) / 'update').exists()


def test_running_from_the_source_never_updates():
    with tempfile.TemporaryDirectory() as t, patched(fake_github(t, '3.1', release_zip('3.1'))[1:]), \
            mock.patch.object(sys, 'frozen', False, create=True):
        assert updater.check() is None and not (Path(t) / 'update').exists()


def app_folder(t):
    app, new = Path(t) / 'app', Path(t) / 'app/update/UniversalModManager'
    for folder, number in ((app, '3.0'), (new, '3.1')):
        (folder / '_internal').mkdir(parents=True)
        (folder / 'UniversalModManager.exe').write_text(f'exe {number}')
        (folder / '_internal' / f'lib{number}.pyd').write_text(number)
    (app / 'settings.json').write_text('{"api_key": "mine"}')
    (app / 'webdata').mkdir()
    return app, new


def test_the_swap_puts_the_new_files_in_and_leaves_the_data():
    with tempfile.TemporaryDirectory() as t:
        app, new = app_folder(t)
        assert updater.swap(app, new)
        assert (app / 'UniversalModManager.exe').read_text() == 'exe 3.1'
        assert sorted(p.name for p in (app / '_internal').iterdir()) == ['lib3.1.pyd']  # the old version's are gone
        assert (app / 'settings.json').read_text() == '{"api_key": "mine"}' and (app / 'webdata').is_dir()
        assert (app / 'update/old/UniversalModManager.exe').read_text() == 'exe 3.0'


def test_a_swap_that_fails_puts_the_old_version_back():
    with tempfile.TemporaryDirectory() as t:
        app, new = app_folder(t)
        with mock.patch.object(shutil, 'copytree', side_effect=OSError('disk full')):
            assert not updater.swap(app, new)
        assert (app / 'UniversalModManager.exe').read_text() == 'exe 3.0'
        assert sorted(p.name for p in (app / '_internal').iterdir()) == ['lib3.0.pyd']
        assert (app / 'settings.json').exists()


def test_apply_starts_the_new_exe_only_when_one_is_ready():
    with tempfile.TemporaryDirectory() as t, patched(fake_github(t, '3.1', release_zip('3.1'))), \
            mock.patch('subprocess.Popen') as popen:
        updater.apply()
        assert not popen.called
        updater.check()
        updater.apply()
        args = popen.call_args[0][0]
        assert args[0] == str(Path(t) / 'update/UniversalModManager/UniversalModManager.exe') and args[1] == '--finish-update'


if __name__ == '__main__':
    for name, test in list(globals().items()):
        if name.startswith('test_'):
            test()
            print('ok', name)
