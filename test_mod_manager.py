"""Offline self-checks for mod_manager (no network, no SteamCMD). Run: python test_mod_manager.py"""
import atexit
import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from unittest import mock

# The game's own lists of mods (load_order) are found through these: the tests' own folders, never the user's.
SANDBOX = Path(tempfile.mkdtemp(prefix='wsg-test-'))
os.environ.update(LOCALAPPDATA=str(SANDBOX / 'Local'), USERPROFILE=str(SANDBOX / 'home'), APPDATA=str(SANDBOX / 'Roaming'))

import games
import mod_installer as mi
import mod_manager as wg

games.documents = lambda: str(SANDBOX / 'Documents')
atexit.register(shutil.rmtree, SANDBOX, True)

wg.MIGRATED.set()  # no move into staging runs in these tests: the Library's calls go ahead


def test_parse_downloads_handles_missing_newlines():
    out = ('Downloading item 1 ...\r\nSuccess. Downloaded item 1 to "C:\\s\\content\\294100\\1" (7830591 bytes) '
           'Unloading Steam API...OK\r\nERROR! Download item 2 failed (No match).Downloading item 3 ...\r\n'
           'ERROR! Timeout downloading item 3\r\n')
    r = wg.parse_downloads(out, ['1', '2', '3', '4'])
    assert r['1'] == Path(r'C:\s\content\294100\1')
    assert r['2'] == 'No match' and r['3'] == 'Timeout'
    assert r['4'].startswith('SteamCMD gave no result')


def test_fetch_falls_back_to_account_and_retries_timeouts():
    calls = []

    def fake_download(app, ids, login):
        calls.append((login, list(ids)))
        if login == 'anonymous':
            return {'1': Path('p1'), '2': 'Failure', '3': 'Failure'}
        return {'2': Path('p2'), '3': 'Timeout'} if len(calls) == 2 else {'3': Path('p3')}

    with mock.patch.object(wg, 'download', fake_download), mock.patch.dict(wg.SETTINGS, user='me'):
        res, needs_login = wg.fetch('294100', ['1', '2', '3'])
    assert calls == [('anonymous', ['1', '2', '3']), ('me', ['2', '3']), ('me', ['3'])]
    assert res == {'1': Path('p1'), '2': Path('p2'), '3': Path('p3')} and not needs_login


def test_fetch_without_saved_account_asks_for_login():
    with mock.patch.object(wg, 'download', lambda app, ids, login: {i: 'Failure' for i in ids}), \
            mock.patch.dict(wg.SETTINGS, user=''):
        res, needs_login = wg.fetch('107410', ['1'])
    assert needs_login and res == {'1': 'Failure'}

    def expired(app, ids, login):
        if login != 'anonymous':
            raise wg.LoginNeeded()
        return {i: 'Failure' for i in ids}

    with mock.patch.object(wg, 'download', expired), mock.patch.dict(wg.SETTINGS, user='me'):
        assert wg.fetch('107410', ['1']) == ({'1': 'Failure'}, True)


def test_dd_result_reads_depotdownloader_output():
    with tempfile.TemporaryDirectory() as t:
        out = Path(t) / '1'
        (out / 'About').mkdir(parents=True)
        (out / 'About' / 'About.xml').write_text('x')
        (out / '.DepotDownloader').mkdir()  # its own bookkeeping
        done = ['100.00% 1\\About\\About.xml', 'Depot 294100 - Downloaded 2536096 bytes (7830591 bytes uncompressed)',
                'Total downloaded: 2536096 bytes (7830591 bytes uncompressed) from 1 depots', 'Disconnected from Steam']
        assert wg.dd_result(0, done, out) == out and [p.name for p in out.iterdir()] == ['About']
        assert wg.dd_result(1, [' 50.00% 1\\About\\About.xml'], out) == 'DepotDownloader stopped (exit 1)'  # stopped
        # nothing downloaded: exit 0 alone is no success
        missing = ['Got AppInfo for 294100', 'Unable to locate manifest ID for published file 1',
                   'Disconnected from Steam']
        assert wg.dd_result(0, missing, Path(t) / 'x') == 'Unable to locate manifest ID for published file 1'
        arma = Path(t) / '2'
        (arma / '.DepotDownloader').mkdir(parents=True)
        refused = ['Got AppInfo for 107410', 'App 107410 (Arma 3) is not available from this account.', '']
        assert wg.dd_result(1, refused, arma) == 'App 107410 (Arma 3) is not available from this account.'
        refused = ['Depot 107410 is not available from this account.',
                   'Total downloaded: 0 bytes (0 bytes uncompressed) from 0 depots', 'Disconnected from Steam']
        assert wg.dd_result(0, refused, arma) == 'Depot 107410 is not available from this account.'


def test_depotdownloader_copies_fit_free_memory():
    for free, copies in ((8000, 6), (1600, 3), (900, 1), (0, 1)):
        with mock.patch.object(wg, 'free_ram_mb', return_value=free):
            assert wg.dd_copies() == copies, (free, wg.dd_copies())
    assert wg.free_ram_mb() > 0  # the real call
    with tempfile.TemporaryDirectory() as t, mock.patch('subprocess.Popen') as popen, \
            mock.patch.multiple(wg, DD_DOWNLOADS=Path(t) / 'dl', STEAMCMD_LOG=Path(t) / 'log', stop_when_stuck=lambda p: None):
        popen.return_value.stdout = [b'Unable to locate manifest ID for published file 1\r\n']
        popen.return_value.wait.return_value = 0
        assert wg.dd_download('294100', '1') == 'Unable to locate manifest ID for published file 1'
    kw = popen.call_args.kwargs
    assert kw['env']['DOTNET_GCgen0size'] == '0x1000000' and 'PATH' in kw['env']  # a smaller first heap
    assert kw['creationflags'] & subprocess.BELOW_NORMAL_PRIORITY_CLASS  # the window gets the CPU first


def test_run_job_gives_steamcmd_what_depotdownloader_could_not_download():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)

        def folder(name):
            (t / name).mkdir(parents=True)
            (t / name / 'mod.txt').write_text(name)
            return t / name

        dd_calls, fetch_calls = [], []

        def fake_dd(app, i):
            dd_calls.append((app, i))
            if i == '1':
                return folder('dd/1')
            return {'2': 'Unable to locate manifest ID for published file 2',
                    '3': 'App 107410 (Arma 3) is not available from this account.'}[i]

        def fake_fetch(app, ids):
            fetch_calls.append((app, ids))
            return {i: folder(f'cmd/{i}') for i in ids}, False

        items = {i: {'state': 'queued', 'title': f'Item {i}', 'app': app, 'msg': ''}
                 for i, app in (('1', '294100'), ('2', '294100'), ('3', '107410'), ('4', '107410'))}
        job = {'roots': ['1'], 'app': '294100', 'items': list(items), 'state': 'queued', 'msg': ''}
        refused = set()
        with mock.patch.multiple(wg, depotdownloader=lambda: True, ensure_steamcmd=lambda: None,
                                 reset_workshop=lambda: None, dd_download=fake_dd, fetch=fake_fetch, PARALLEL=1,
                                 DD_REFUSED=refused, ANON_OK=set(), ITEMS=items), \
                mock.patch.dict(wg.SETTINGS, folders={'294100': str(t / 'mods')}):
            wg.run_job(job)
        assert dd_calls == [('294100', '1'), ('294100', '2'), ('107410', '3')]  # not 4: Arma 3 refused 3
        assert fetch_calls == [('294100', ['2']), ('107410', ['3', '4'])]
        assert refused == {'107410'} and job['state'] == 'done'
        assert all(d['state'] == 'done' for d in items.values())
        assert sorted(p.name for p in (t / 'mods').iterdir()) == ['1', '2', '3', '4']


def test_a_steam_job_skips_only_items_on_and_up_to_date():
    with tempfile.TemporaryDirectory() as t:
        t, now = Path(t), time.time()
        mods = t / 'Mods'
        with library_env(t, folders={'294100': str(mods)}):
            for i in ('1', '2', '3'):
                (t / 'dl' / i).mkdir(parents=True)
                (t / 'dl' / i / 'x.txt').write_text(i)
                wg.move_in(i, t / 'dl' / i, mods)  # kept in staging, linked into Mods just now
                os.utime(t / 'Mods.wsg-staging' / i, (now - 1000, now - 1000))  # downloaded 1000 s ago
            wg.turn_items(mods, ['3'], False)
            info = {i: {'result': 1, 'time_updated': int(now) - 2000 if i == '1' else int(now) - 10} for i in '123'}
            job = {'roots': ['1', '2', '3'], 'app': '294100', 'items': [], 'state': 'queued', 'msg': ''}
            with mock.patch.object(wg, 'resolve', return_value=(['1', '2', '3'], info)), \
                    mock.patch.object(wg, 'short_of_room', return_value=True):  # stops before the downloads
                wg.run_job(job)
            # 2 was updated after its download (its link folder in Mods is newer: not its download time); 3 is off
            assert {i: wg.ITEMS[i]['state'] for i in '123'} == {'1': 'done', '2': 'queued', '3': 'queued'}


def test_workshop_items_go_where_their_game_wants_them():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)

        def item(i, files):
            for rel, text in files.items():
                (t / 'dl' / i / rel).parent.mkdir(parents=True, exist_ok=True)
                (t / 'dl' / i / rel).write_text(text)
            return t / 'dl' / i

        zomboid = Path(os.environ['USERPROFILE'], 'Zomboid', 'mods')
        stellaris = Path(games.documents(), 'Paradox Interactive', 'Stellaris', 'mod')
        cities = Path(os.environ['LOCALAPPDATA'], 'Colossal Order', 'Cities_Skylines', 'Addons', 'Mods')
        arma = t / 'Arma 3'
        for d in (zomboid, stellaris, cities, arma):
            d.mkdir(parents=True, exist_ok=True)
        folders = {'108600': str(zomboid), '281990': str(stellaris), '255710': str(cities), '107410': str(arma)}
        with library_env(t, folders=folders) as api:
            assert games.found_folders(wg.rule_of('108600'), '108600') == [str(zomboid)]
            # Project Zomboid: each mods\<name> folder of the item goes into Zomboid\mods by itself
            wg.move_in('1', item('1', {'mods/A/mod.info': 'a', 'mods/B/mod.info': 'b', 'preview.png': 'p'}), zomboid)
            assert sorted(p.name for p in zomboid.iterdir()) == ['A', 'B'] and (zomboid / 'A/mod.info').read_text() == 'a'
            wg.turn_items(zomboid, ['1'], False)
            assert list(zomboid.iterdir()) == [] and wg.workshop(zomboid)['1'][1]
            wg.turn_items(zomboid, ['1'], True)
            assert sorted(p.name for p in zomboid.iterdir()) == ['A', 'B'] and not wg.workshop(zomboid)['1'][1]
            (zomboid / 'A/mod.info').unlink()  # a link: writing to it would change the staged file too
            (zomboid / 'A/mod.info').write_text('edited')
            assert wg.check_files('108600', zomboid, every=True) == 1
            assert api.lib_redeploy(wg.TOKEN, '108600', '1') == {'files': 1}
            assert (zomboid / 'A/mod.info').read_text() == 'a'
            # Stellaris: the item keeps its folder, and the launcher finds it by ugc_<id>.mod
            wg.move_in('2', item('2', {'descriptor.mod': 'name="Two"\npath="mod/old"\nsupported_version="3.*"\n',
                                       'common/x.txt': 'x'}), stellaris)
            modfile, line = stellaris / 'ugc_2.mod', f'path="{(stellaris / "2").as_posix()}"'
            assert (stellaris / '2/common/x.txt').read_text() == 'x'
            assert modfile.read_text() == f'name="Two"\nsupported_version="3.*"\n{line}\n'
            wg.turn_items(stellaris, ['2'], False)
            assert not modfile.exists() and not (stellaris / '2').exists()
            modfile.write_text('name="Two"\npath="C:/Steam/steamapps/workshop/content/281990/2"\n')  # Steam's own
            wg.turn_items(stellaris, ['2'], True)
            assert line in modfile.read_text()  # Steam's went to the Recycle Bin first
            # Cities: Skylines: assets (.crp) into Addons\Assets, code mods into Addons\Mods
            wg.move_in('3', item('3', {'b1.crp': 'asset', 'PreviewImage.png': 'p'}), cities)
            wg.move_in('4', item('4', {'Mod.dll': 'code'}), cities)
            assert (cities.parent / 'Assets/3/b1.crp').read_text() == 'asset' and not (cities / '3').exists()
            assert (cities / '4/Mod.dll').read_text() == 'code'
            assert {i: off for i, (_, off) in wg.workshop(cities).items()} == {'3': False, '4': False}
            # Arma 3: @<its name> in the folder, and Play names the items that are on
            wg.move_in('5', item('5', {'meta.cpp': 'protocol = 1;\nname = "CBA_A3";\n', 'addons/cba.pbo': 'pbo'}), arma)
            wg.move_in('6', item('6', {'addons/x.pbo': 'x'}), arma)  # no meta.cpp: named by its ID
            assert (arma / '@CBA_A3/addons/cba.pbo').read_text() == 'pbo' and (arma / '@6').is_dir()
            assert wg.launch_args('107410') == ['-noLauncher', f'-mod={arma / "@6"};{arma / "@CBA_A3"}']
            wg.move_in('6', item('6', {'meta.cpp': 'name = "Six";', 'addons/x.pbo': 'x2'}), arma)  # renamed
            assert not (arma / '@6').exists() and (arma / '@Six/addons/x.pbo').read_text() == 'x2'
            wg.turn_items(arma, ['5', '6'], False)
            assert wg.launch_args('107410') == [] and sorted(p.name for p in arma.iterdir()) == []
            api.lib_remove(wg.TOKEN, '281990', ['2'])
            assert not modfile.exists() and not (stellaris / '2').exists() and wg.workshop(stellaris) == {}


def test_a_game_without_a_workshop_rule_gets_a_step():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / 'dl/7').mkdir(parents=True)
        (t / 'dl/7/x.txt').write_text('x')
        with library_env(t, folders={'440': str(t / 'mods')}):
            wg.ITEMS['7'] = {'state': 'queued', 'title': 'Hat', 'app': '440', 'msg': ''}
            job = {'roots': ['7'], 'app': '440', 'items': ['7'], 'fresh': ['7'], 'state': 'queued', 'msg': ''}
            with mock.patch.multiple(wg, depotdownloader=lambda: True, dd_download=lambda app, i: t / 'dl' / i,
                                     short_of_room=lambda *a: False, PARALLEL=1, DD_REFUSED=set()):
                wg.run_job(job)
            assert job['state'] == 'done' and (t / 'mods/7/x.txt').read_text() == 'x'  # its own folder, as before
            assert [s['text'].split(',')[0] for s in wg.TODO['440']] == ['The app has no install rule for Steam app 440']


def test_new_rimworld_items_go_on_in_its_own_list():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        mods = t / 'Mods'
        config = Path(os.environ['USERPROFILE'], 'AppData', 'LocalLow', 'Ludeon Studios', 'RimWorld by Ludeon Studios',
                      'Config', 'ModsConfig.xml')
        with library_env(t, folders={'294100': str(mods)}) as api:
            for i in '12':
                (t / 'dl' / i / 'About').mkdir(parents=True)
                (t / 'dl' / i / 'About' / 'About.xml').write_text(f'<ModMetaData><packageId>Me.Mod{i}</packageId></ModMetaData>')
            info = {i: {'result': 1, 'time_updated': 1, 'title': f'Mod {i}'} for i in '12'}
            job = {'roots': ['1'], 'app': '294100', 'items': [], 'state': 'queued', 'msg': ''}
            with mock.patch.object(wg, 'resolve', return_value=(['1', '2'], info)), \
                    mock.patch.object(wg, 'short_of_room', return_value=False), \
                    mock.patch.object(wg, 'depotdownloader', return_value=False), \
                    mock.patch.object(wg, 'ensure_steamcmd'), mock.patch.object(wg, 'reset_workshop'), \
                    mock.patch.object(wg, 'fetch', side_effect=lambda app, part: ({i: t / 'dl' / i for i in part}, False)):
                wg.run_job(job)
            assert job['state'] == 'done' and job['fresh'] == []
            # RimWorld has not made its list yet: the step to do it by hand waits, and says why
            [step] = api.lib_library(wg.TOKEN, '294100')['todo']
            assert step['url'] == 'https://rimsort.github.io/RimSort' and 'start the game once' in step['text']
            assert step['pending'] == {'me.mod1': True, 'me.mod2': True}
            config.parent.mkdir(parents=True)
            config.write_bytes(b'<ModsConfigData>\r\n  <activeMods>\r\n    <li>ludeon.rimworld</li>\r\n  </activeMods>\r\n</ModsConfigData>\r\n')
            assert api.lib_library(wg.TOKEN, '294100')['todo'] == []  # the game made it: the Library adds them
            active = lambda: re.findall(r'<li>(.*?)</li>', config.read_text())
            assert active() == ['ludeon.rimworld', 'me.mod1', 'me.mod2']
            api.lib_turn(wg.TOKEN, '294100', ['1'], False)
            assert active() == ['ludeon.rimworld', 'me.mod2']
            api.lib_turn(wg.TOKEN, '294100', ['1'], True)
            assert active() == ['ludeon.rimworld', 'me.mod2', 'me.mod1']
            api.lib_remove(wg.TOKEN, '294100', ['2'])
            assert active() == ['ludeon.rimworld', 'me.mod1']
            assert len(list((t / 'backups' / 'lists').iterdir())) == 1  # the list as the game wrote it
            d = api.lib_library(wg.TOKEN, '294100')
            assert d['sort'] and not d['loot']  # Sort is RimWorld's; LOOT is the Bethesda games'
            assert api.lib_sort(wg.TOKEN, '294100') == {'moved': 0, 'loop': []}


def test_thunderstore_profiles_play_one_after_the_other_with_no_files_moved():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        game, g = t / 'Lethal Company', 'thunderstore:lethal-company'
        src = t / 'src'
        for rel, text in (('v3/winhttp.dll', 'dll3'), ('v3/BepInEx/core/BepInEx.Preloader.dll', 'pre3'),
                          ('v3/doorstop_config.ini', '[UnityDoorstop]\nenabled=true\ntargetAssembly=BepInEx\\core\\BepInEx.Preloader.dll\n'),
                          ('v4/winhttp.dll', 'dll4'), ('v4/BepInEx/core/BepInEx.Preloader.dll', 'pre4'),
                          ('v4/doorstop_config.ini', '[General]\nenabled = true\ntarget_assembly = BepInEx\\core\\BepInEx.Preloader.dll\n'),
                          ('plug.dll', 'plug'), ('Lethal Company/Lethal Company.exe', '')):
            (t / ('src/' + rel if 'Company' not in rel else rel)).parent.mkdir(parents=True, exist_ok=True)
            (t / ('src/' + rel if 'Company' not in rel else rel)).write_text(text)

        def pack(folder, v):
            mi.put(folder, {'key': 'thunderstore:bbepis-BepInExPack', 'title': 'BepInExPack', 'version': v},
                   [(src / v / rel, rel, True) for rel in ('winhttp.dll', 'doorstop_config.ini', 'BepInEx/core/BepInEx.Preloader.dll')])

        with library_env(t, folders={g: str(game)}) as api, mock.patch.object(wg, 'PROFILES', t / 'profiles'), \
                mock.patch.object(wg.subprocess, 'Popen') as popen, mock.patch.object(wg.games, 'steam_dir', return_value='C:/Steam'), \
                mock.patch.object(wg.games, 'steam_games', return_value={'1966720': 'Lethal Company'}):
            pack(game, 'v3')  # mods installed before profiles: in the game folder
            mi.put(game, {'key': 'thunderstore:A-Mod', 'title': 'Mod', 'version': '1'}, [(src / 'plug.dll', 'BepInEx/plugins/A-Mod/plug.dll', True)])
            (game / 'BepInEx' / 'config').mkdir()
            (game / 'BepInEx' / 'config' / 'a.cfg').write_text('my settings')
            wg.remember_ts({'game': g, 'rule': {'type': 'thunderstore', 'loader': 'bepinex', 'exe': 'Lethal Company.exe',
                                                'steam': ['1966720']}})
            default, preloader = t / 'profiles' / 'lethal-company' / 'Default', Path('BepInEx', 'core', 'BepInEx.Preloader.dll')
            assert files_of(default) == {'winhttp.dll': 'dll3', 'doorstop_config.ini': (src / 'v3' / 'doorstop_config.ini').read_text(),
                                         'BepInEx/core/BepInEx.Preloader.dll': 'pre3', 'BepInEx/plugins/A-Mod/plug.dll': 'plug',
                                         'BepInEx/config/a.cfg': 'my settings'}  # moved into the profile Default
            assert sorted(files_of(game)) == ['BepInEx/config/a.cfg', 'Lethal Company.exe']  # the game folder is clean
            d = api.lib_library(wg.TOKEN, g)
            assert d['ts'] and d['profile'] == 'Default' and list(d['profiles']) == ['Default'] and len(d['rows']) == 2

            def play(vanilla=False):
                assert api.lib_play(wg.TOKEN, g, vanilla) == {'ok': True}
                return popen.call_args.args[0][1:]

            assert play() == ['-applaunch', '1966720', '--doorstop-enable', 'true', '--doorstop-target', str(default / preloader)]
            assert (game / 'winhttp.dll').read_text() == 'dll3' and str(default / preloader) in (game / 'doorstop_config.ini').read_text()
            assert api.lib_profile(wg.TOKEN, g, 'save', 'Two') == {'ok': True, 'failed': [], 'missing': 0}  # new and empty
            two = t / 'profiles' / 'lethal-company' / 'Two'
            assert api.lib_library(wg.TOKEN, g)['rows'] == []
            pack(two, 'v4')  # BepInEx with Doorstop 4 in this one
            kept = {p: p.stat().st_ino for p in (t / 'profiles').rglob('*') if p.is_file()}
            assert play() == ['-applaunch', '1966720', '--doorstop-enabled', 'true', '--doorstop-target-assembly', str(two / preloader)]
            assert (game / 'winhttp.dll').read_text() == 'dll4' and 'target_assembly = ' + str(two / preloader) in (game / 'doorstop_config.ini').read_text()
            api.lib_profile(wg.TOKEN, g, 'use', 'Default')
            assert play() == ['-applaunch', '1966720', '--doorstop-enable', 'true', '--doorstop-target', str(default / preloader)]
            assert play(vanilla=True) == ['-applaunch', '1966720', '--doorstop-enable', 'false']
            assert {p: p.stat().st_ino for p in (t / 'profiles').rglob('*') if p.is_file()} == kept  # no file moved
            assert 'in use' in api.lib_profile(wg.TOKEN, g, 'delete', 'Default')['error']
            assert 'error' not in api.lib_profile(wg.TOKEN, g, 'delete', 'Two')
            assert not two.exists() and list(api.lib_library(wg.TOKEN, g)['profiles']) == ['Default']


def test_steam_job_waits_when_the_drive_is_short_of_room():
    items = {'1': {'state': 'queued', 'title': 'A', 'app': '294100', 'msg': '', 'size': 700},
             '2': {'state': 'done', 'title': 'B', 'app': '294100', 'msg': '', 'size': 5000}}  # there already: not counted
    job = {'id': 4, 'source': 'steam', 'roots': ['1'], 'app': '294100', 'items': list(items), 'state': 'queued', 'msg': '',
           'title': 'A'}
    with tempfile.TemporaryDirectory() as t, mock.patch.multiple(wg, ITEMS=items, JOBS=[job], QUEUE=mock.Mock()), \
            mock.patch.dict(wg.SETTINGS, folders={'294100': t}), mock.patch('shutil.disk_usage', return_value=mock.Mock(free=600)), \
            mock.patch.object(wg, 'depotdownloader', side_effect=AssertionError('downloaded without room')):
        wg.run_job(job)
        assert job['state'] == 'space' and job['ask']['need'] == 700 and job['ask']['drive'] == Path(t).anchor
        assert wg.job_view(job)['ask']['kind'] == 'space'
        with mock.patch.object(wg, 'on_site', return_value='steam'):
            assert wg.Api().answer(4, 'cancel') == {'ok': True}
        assert job['state'] == 'cancelled' and items['1']['state'] == 'cancelled' and items['2']['state'] == 'done'
        wg.queue_items('294100', ['1'])  # a cancelled job does not keep the same items from being queued again
        assert len(wg.JOBS) == 2 and wg.QUEUE.put.call_args.args[0] is wg.JOBS[1]


def test_logs_are_cut_and_debug_info_hides_keys():
    with tempfile.TemporaryDirectory() as t:
        log = Path(t) / 'steamcmd.log'
        log.write_bytes(b''.join(b'line %d\n' % n for n in range(1000)))
        wg.trim_log(log, keep=100)
        lines = log.read_bytes().splitlines()
        assert len(log.read_bytes()) <= 100 and lines[0].startswith(b'line ') and lines[-1] == b'line 999'
        wg.trim_log(Path(t) / 'none.log')  # no log yet: nothing to do
        app_log = Path(t) / 'mod_manager.log'
        app_log.write_text('GET https://api.steampowered.com/?key=0123456789ABCDEF0123456789ABCDEF\n'
                           'Logged in as GabeN\nnexus key aaaaaaaaaaaaaaaaaaaa\n' + str(Path.home()) + '\\Games\n')
        settings = {'folders': {'294100': t}, 'api_key': '0123456789abcdef0123456789abcdef', 'user': 'gaben',
                    'keys': {'nexus': 'a' * 20}, 'names': {}}
        with mock.patch.multiple(wg, LOG_FILE=app_log, STEAMCMD_LOG=log), mock.patch.dict(wg.SETTINGS, settings):
            text = wg.Api().lib_debug(wg.TOKEN)['text']
        assert 'line 999' in text and 'Steam app 294100 (294100): ' in text and ', 0 mods' in text
        for secret in ('0123456789abcdef', 'gaben', 'a' * 20, str(Path.home())):
            assert secret.lower() not in text.lower(), secret
        assert text.count('[hidden]') == 3 and '%USERPROFILE%' in text


def test_watch_steamcmd_follows_its_log_and_downloads_folder():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        log = t / 'steamcmd' / 'logs' / 'workshop_log.txt'
        log.parent.mkdir(parents=True)
        log.write_text('[old] Download item 2 result : OK\n')  # an earlier batch: not this one
        for i, n in (('2', 250), ('3', 500)):  # SteamCMD's downloads so far
            (t / 'workshop' / 'downloads' / '294100' / i).mkdir(parents=True)
            (t / 'workshop' / 'downloads' / '294100' / i / 'a.bin').write_bytes(b'x' * n)
        items = {i: {'state': 'downloading', 'title': i, 'app': '294100', 'msg': '', 'preview': '', 'size': 1000,
                     'got': 0} for i in '123'}
        stop = threading.Event()

        def soon(check):  # the watcher looks once a second
            end = time.monotonic() + 5
            while not check() and time.monotonic() < end:
                time.sleep(0.1)
            return check()

        with mock.patch.multiple(wg, STEAMCMD=t / 'steamcmd' / 'steamcmd.exe', WORKSHOP=t / 'workshop', ITEMS=items):
            watcher = threading.Thread(target=wg.watch_steamcmd, args=('294100', ['1', '2', '3'], stop))
            watcher.start()
            time.sleep(0.2)
            with log.open('a') as f:
                f.write('[new] Download item 1 result : OK\n[new] Download item 2 res')  # SteamCMD mid-line
            assert soon(lambda: items['1']['got'] == 1 and items['2']['got'] == 0.25)
            with log.open('a') as f:
                f.write('ult : Failure (File Not Found)\n')
            assert soon(lambda: items['3']['got'] == 0.5) and items['2']['got'] == 0.25  # a failure is not 100 %
            stop.set()
            watcher.join(5)
        assert not watcher.is_alive()


def test_job_view_shows_the_running_download():
    items = {i: {'state': state, 'title': f'T{i}', 'app': '1', 'msg': msg, 'preview': f'p{i}', 'size': 1000, 'got': got}
             for i, state, got, msg in (('1', 'done', 0, ''), ('2', 'downloading', 0.5, ''),
                                        ('3', 'queued', 0.9, ''), ('4', 'failed', 0.3, 'Timeout'))}
    job = {'id': 1, 'source': 'steam', 'title': 'C', 'state': 'downloading', 'msg': '', 'items': list(items)}
    with mock.patch.object(wg, 'ITEMS', items):
        view = wg.job_view(job)
        assert (view['done'], view['total'], view['got'], view['size']) == (1, 4, 1500, 4000)  # 3 and 4: nothing yet
        assert view['now'] == [['T2', 'p2', 0.5]] and view['failed'] == ['T4: Timeout']
        assert 'now' not in wg.job_view({**job, 'state': 'done'})  # only the running job has the details


def test_install_replaces_old_copy():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / 'dl').mkdir()
        (t / 'dl' / 'new.txt').write_text('new')
        (t / 'mods' / '1').mkdir(parents=True)
        (t / 'mods' / '1' / 'old.txt').write_text('old')
        wg.install(t / 'dl', t / 'mods' / '1')
        assert [p.name for p in (t / 'mods' / '1').iterdir()] == ['new.txt']
        assert not (t / 'dl').exists() and not (t / 'mods' / '1.old').exists()


def test_install_failure_keeps_old_copy():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / 'mods' / '1').mkdir(parents=True)
        (t / 'mods' / '1' / 'old.txt').write_text('old')
        with mock.patch('shutil.move', side_effect=OSError('disk full')):
            try:
                wg.install(t / 'dl', t / 'mods' / '1')
                raise AssertionError('expected OSError')
            except OSError:
                pass
        assert (t / 'mods' / '1' / 'old.txt').read_text() == 'old'


# ---- the Library ----

SKYRIM = 'nexus:skyrimspecialedition'


def fake_recycle(paths):
    """The Recycle Bin, faked: item 999 is in use."""
    failed = {}
    for p in paths:
        if Path(p).name == '999':
            failed[p] = 'it is in use'
        elif Path(p).is_dir():
            shutil.rmtree(p)
        else:
            Path(p).unlink()
    return failed


@contextlib.contextmanager
def library_env(t, **settings):
    """The Library's files, the settings and the Recycle Bin in a temp folder: the user's own are never touched."""
    patches = [mock.patch.object(mi, 'INSTALLED_FILE', t / 'installed.json'), mock.patch.object(mi, 'BACKUPS', t / 'backups'),
               mock.patch.object(mi, 'OFF', t / 'off'), mock.patch.object(mi, 'recycle', fake_recycle),
               mock.patch.object(mi, 'STAGING', t / 'staging'), mock.patch.object(mi, 'JOURNAL', t / 'staging.json'),
               mock.patch.object(wg, 'LIBRARY_FILE', t / 'library.json'), mock.patch.object(wg, 'TODO_FILE', t / 'todo.json'),
               mock.patch.object(wg, 'LIB', {}), mock.patch.object(wg, 'TODO', {}), mock.patch.object(wg, 'JOBS', []),
               mock.patch.object(wg, 'ITEMS', {}), mock.patch.object(wg, 'save_settings', lambda: None),
               mock.patch.object(wg, 'CHECKED', {}), mock.patch.object(wg, 'check_soon', lambda game, folder: None),
               mock.patch.dict(wg.SETTINGS, {'folders': {}, 'api_key': 'k', 'keys': {}, 'names': {}, 'profiles': {},
                                             **settings})]
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        yield wg.Api()


# Saved from a live Workshop item page (December 2026): its Required items box, as Steam writes it.
REQUIRED_BOX = '''<div class="panel">
\t\t\t\t\t<div class="rightSectionTopTitle condensed">Required items</div>
\t\t\t\t\t<div class="rightSectionMinorText">This item requires all of the following other items</div>
\t\t\t\t\t<div class="requiredItemsContainer" id="RequiredItems">
\t\t\t\t\t\t\t\t\t\t\t\t\t<a href="https://steamcommunity.com/workshop/filedetails/?id={id}" target="_blank" data-subscribed="0">
\t\t\t\t\t\t\t\t<div class="requiredItem">
\t\t\t\t\t\t\t\t\tHarmony\t\t\t\t\t\t\t\t\t\t\t\t\t\t\t\t\t</div>
\t\t\t\t\t\t\t</a>
\t\t\t\t\t\t\t\t\t\t\t</div>
\t\t\t\t</div>
\t\t\t\t\t\t
\t\t<!-- created by -->
\t\t<div class="panel"><a href="https://steamcommunity.com/sharedfiles/filedetails/?id=999">Another item</a></div>'''


def fake_steam(pages):
    """Steam's keyless calls, faked: items 10 and 20 are collections (10 holds 11 and 20; 20 holds 21); pages:
    the item pages, by id."""
    seen = []

    def http(url, headers=None, data=None, tries=6):
        seen.append(url)
        form = urllib.parse.parse_qs(data.decode()) if data else {}
        ids = [form[f'publishedfileids[{k}]'][0] for k in range(len(form) - 1)]
        if url.endswith('GetPublishedFileDetails/v1/'):
            return json.dumps({'response': {'publishedfiledetails': [
                {'publishedfileid': i, 'result': 1, 'title': f'T{i}', 'file_size': '100', 'consumer_app_id': 294100,
                 'creator_app_id': 766 if i in ('10', '20') else 294100, 'time_updated': 5} for i in ids]}})
        if url.endswith('GetCollectionDetails/v1/'):
            kids = {'10': [('11', 0), ('20', 2)], '20': [('21', 0)]}
            return json.dumps({'response': {'collectiondetails': [
                {'publishedfileid': i, 'result': 1, 'children': [{'publishedfileid': k, 'sortorder': n, 'filetype': f}
                                                                 for n, (k, f) in enumerate(kids[i])]} for i in ids]}})
        return pages[url.rpartition('=')[2]]
    return http, seen


def test_items_resolve_without_a_key():
    with tempfile.TemporaryDirectory() as t, library_env(Path(t), api_key=''):
        pages = {'2': '<html>' + REQUIRED_BOX.replace('{id}', '3') + '</html>', '3': '<html>no box</html>'}
        http, seen = fake_steam(pages)
        with mock.patch.object(wg, 'http', http):
            ids, info = wg.resolve(['1'], {'1': ['2']})  # the click sent item 1's Required items box
            assert sorted(ids) == ['1', '2', '3'] and info['1']['consumer_appid'] == 294100
            assert [u for u in seen if 'filedetails' in u] == [wg.ITEM_PAGE + '2', wg.ITEM_PAGE + '3']  # not 999
            assert wg.LIB['2']['required'] == ['3'] and wg.LIB['3']['required'] == []
            seen.clear()
            ids, info = wg.resolve(['10'])  # a collection inside a collection: their items as listed, no pages
            assert sorted(ids) == ['11', '21'] and not any('filedetails' in u for u in seen)
            assert wg.LIB['10']['required'] == [] and info['20']['file_type'] == 2
            seen.clear()
            wg.get_details(['2'], lookup=())  # an update check: no page, and the required items stay known
            assert wg.LIB['2']['required'] == ['3'] and not any('filedetails' in u for u in seen)


def test_paste_installs_ids_workshop_links_and_mod_links():
    with tempfile.TemporaryDirectory() as t, library_env(Path(t), api_key='') as api:
        http, _ = fake_steam({})
        text = '\n'.join(['1', 'https://steamcommunity.com/sharedfiles/filedetails/?id=10&searchtext=', '  ',
                          'https://steamcommunity.com/workshop/filedetails/?l=english&id=1',  # the same item again
                          'https://www.nexusmods.com/skyrimspecialedition/mods/266', 'https://modrinth.com/mod/sodium',
                          'not a link', 'https://example.com/mods/1'])
        with mock.patch.object(wg, 'http', http), mock.patch.object(wg, 'on_site', return_value='steam'), \
                mock.patch.object(wg, 'queue_items') as queue, mock.patch.object(wg, 'web_job') as web:
            r = api.paste(text)
        assert r == {'ok': True, 'steam': 2, 'sites': 2, 'bad': ['not a link', 'https://example.com/mods/1']}
        assert queue.call_args.args[:2] == ('294100', ['1', '10'])  # an item and a collection, one job
        assert [(c.args[0]['source'], c.args[0].get('mod') or c.args[0].get('slug')) for c in web.call_args_list] == [
            ('nexus', '266'), ('modrinth', 'sodium')]


def test_steam_job_without_a_folder_asks_and_uses_a_found_one():
    with tempfile.TemporaryDirectory() as t, library_env(Path(t)) as api:
        mods = Path(t) / 'RimWorld' / 'Mods'
        mods.mkdir(parents=True)
        with mock.patch.object(wg, 'FOUND', {'294100': [str(mods)]}), mock.patch.object(wg, 'QUEUE', mock.Mock()), \
                mock.patch.object(wg, 'on_site', return_value='steam'):
            assert api.subscribe('1', '294100', ['2']) == {'ok': True}  # no folder picker: the panel asks
            job = wg.JOBS[0]
            assert job['required'] == {'1': ['2']}
            wg.run_job(job)
            assert job['state'] == 'folder' and job['ask']['found'] == [str(mods)]
            assert api.use_folder('294100', 'C:/elsewhere')['error']
            assert api.use_folder('294100', str(mods)) == {'ok': True}
            assert wg.SETTINGS['folders']['294100'] == str(mods) and job['state'] == 'queued'
            assert wg.QUEUE.put.call_args.args[0] is job


def test_play_starts_what_the_rules_say():
    with tempfile.TemporaryDirectory() as t, library_env(Path(t), folders={'294100': t}) as api, \
            mock.patch.object(wg.games, 'play_command', return_value=['C:/Steam/steam.exe', '-applaunch', '294100']) as play, \
            mock.patch('subprocess.Popen') as popen:
        assert api.lib_play(wg.TOKEN, '294100') == {'ok': True}
        assert popen.call_args.args[0] == ['C:/Steam/steam.exe', '-applaunch', '294100']
        assert play.call_args.args[1:3] == (t, '294100') and play.call_args.args[0]['workshop'] == {'dir': 'Mods'}
        play.return_value = None
        assert 'did not find' in api.lib_play(wg.TOKEN, '294100')['error']


def test_library_calls_need_the_token():
    with tempfile.TemporaryDirectory() as t, library_env(Path(t)) as api:
        for bad in ((), ('',), ('0' * 32,)):
            assert api.lib_library(*bad)['error'].startswith('The Library cannot do that')
        assert api.lib_remove('0' * 32, '294100', ['1'])['error'].startswith('The Library cannot do that')
        assert api.lib_library(wg.TOKEN) == {**api.lib_library(wg.TOKEN), 'rows': [], 'games': []}


def test_library_lists_workshop_items_with_their_state():
    with tempfile.TemporaryDirectory() as t:
        t, now = Path(t), time.time()
        mods = t / 'Mods'
        for name in ('111', '222', '333', 'notes'):
            (mods / name).mkdir(parents=True)
        (mods / '444').write_text('a file, not an item')
        os.utime(mods / '222', (now - 1000, now - 1000))  # downloaded before its last update
        with library_env(t, folders={'294100': str(mods)}) as api:
            wg.LIB.update({'111': {'title': 'Big mod', 'time_updated': int(now) - 100, 'required': ['222']},
                           '222': {'title': 'Harmony', 'time_updated': int(now) + 100, 'required': []},
                           '333': {'gone': True}})
            d = api.lib_library(wg.TOKEN, '294100')
            rows = {r['key']: r for r in d['rows']}
            assert sorted(rows) == ['111', '222', '333'] and d['steam']  # not "notes", not the file 444
            assert rows['222']['parents'] == ['111'] and rows['111']['parents'] == []  # it nests under Big mod
            assert [rows[i]['status'] for i in ('111', '222', '333')] == ['ok', 'update', 'gone']
            assert rows['222']['newer'] and rows['333']['title'] == 'Item 333'
            assert d['todo'] == []  # RimWorld's own list is the app's to keep now (see activate)


def test_library_lists_other_folders_to_switch_to_or_forget():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        old, new, gone, g = t / 'Old', t / 'New', t / 'Gone', 'nexus:skyrimspecialedition'
        for d in (old, new, t / 'Mods' / '123'):
            d.mkdir(parents=True)
        rec = {'title': 'A', 'version': '1', 'files': []}
        with library_env(t, folders={g: str(old), '294100': str(t / 'Mods')}) as api:
            mi.write_json(mi.INSTALLED_FILE, {mi.fkey(old): {f'{g}:1': rec},
                                              mi.fkey(gone): {f'{g}:2': rec, f'{g}:3': rec},  # no game uses it now
                                              mi.fkey(t / 'Other'): {'nexus:fallout4:4': rec}})  # another game's
            wg.set_folder(g, str(new))
            others = api.lib_library(wg.TOKEN, g)['others']
            assert [(mi.fkey(o['folder']), o['count']) for o in others] == [(mi.fkey(old), 1), (mi.fkey(gone), 2)]
            assert others[0]['folder'] == os.path.realpath(old)  # its own case, not installed.json's
            assert 'error' in api.lib_other(wg.TOKEN, g, 'switch', str(gone))  # not there any more
            assert 'error' in api.lib_other(wg.TOKEN, g, 'switch', str(t / 'Other'))  # not this game's
            assert api.lib_other(wg.TOKEN, g, 'switch', str(old)) == {'ok': True}
            assert wg.SETTINGS['folders'][g] == os.path.realpath(old)
            assert [mi.fkey(o['folder']) for o in api.lib_library(wg.TOKEN, g)['others']] == [mi.fkey(gone)]  # New: no mods
            assert api.lib_other(wg.TOKEN, g, 'forget', str(gone)) == {'ok': True}
            assert api.lib_library(wg.TOKEN, g)['others'] == [] and mi.fkey(gone) not in mi.read_json(mi.INSTALLED_FILE)
            wg.set_folder('294100', str(t / 'Mods2'))  # a Steam game's: its Workshop items count
            assert [o['count'] for o in api.lib_library(wg.TOKEN, '294100')['others']] == [1]


def files_of(root):
    """{path: text} of the files under root."""
    return {p.relative_to(root).as_posix(): p.read_text() for p in root.rglob('*') if p.is_file()}


def test_workshop_items_turn_off_on_update_and_remove():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        mods, staging = t / 'Mods', t / 'Mods.wsg-staging'
        for name in ('111', '222', '999'):
            (mods / name).mkdir(parents=True)
            (mods / name / 'x.txt').write_text(name)
        with library_env(t, folders={'294100': str(mods)}) as api:
            assert api.lib_turn(wg.TOKEN, '294100', ['111'], False) == {'asks': [], 'failed': []}
            assert not (mods / '111').exists() and (staging / '111' / 'x.txt').read_text() == '111'  # into staging
            assert api.status(['111', '222'], '294100')['items'] == {'111': 'off', '222': 'done'}  # the page's badges
            with mock.patch.object(wg, 'queue_items') as queue:
                assert api.lib_update(wg.TOKEN, '294100', ['111', '222']) == {'steps': 0, 'skipped': 1}
                api.lib_reinstall(wg.TOKEN, '294100', '222')
            assert queue.call_args_list == [mock.call('294100', ['222'], title=''),
                                            mock.call('294100', ['222'], again=['222'])]
            assert api.lib_turn(wg.TOKEN, '294100', ['111'], True)['failed'] == []
            assert os.path.samefile(mods / '111' / 'x.txt', staging / '111' / 'x.txt')  # linked in: kept once
            (mods / '111' / 'x.txt').unlink()
            (mods / '111' / 'x.txt').write_text('changed')  # replaced since: it goes to the Recycle Bin
            (mods / '111' / 'made.cfg').write_text('by the game')  # added since: it is kept with the item
            assert api.lib_check_files(wg.TOKEN, '294100') == {'changed': 1}
            rows = {r['key']: r for r in api.lib_library(wg.TOKEN, '294100')['rows']}
            assert rows['111']['status'] == 'changed' and rows['111']['redeploy'] and rows['222']['status'] == 'ok'
            assert api.lib_turn(wg.TOKEN, '294100', ['111'], False)['failed'] == []
            assert not (mods / '111').exists() and files_of(staging / '111') == {'made.cfg': 'by the game', 'x.txt': '111'}
            assert api.lib_turn(wg.TOKEN, '294100', ['111'], True)['failed'] == []
            assert files_of(mods / '111') == {'made.cfg': 'by the game', 'x.txt': '111'}
            (mods / '111' / 'x.txt').unlink()
            assert api.lib_redeploy(wg.TOKEN, '294100', '111') == {'files': 1}  # gone: linked again, no download
            assert os.path.samefile(mods / '111' / 'x.txt', staging / '111' / 'x.txt')
            assert 'error' in api.lib_redeploy(wg.TOKEN, '294100', '222')  # from before staging: Reinstall
            assert api.lib_remove(wg.TOKEN, '294100', ['555'])['error'].startswith('Some of those mods')
            wg.LIB['111'] = {'title': 'One'}
            assert api.lib_remove(wg.TOKEN, '294100', ['111', '999']) == {
                'removed': 1, 'restored': 0, 'failed': [['Item 999', 'it is in use']]}
            assert sorted(os.listdir(mods)) == ['222', '999'] and '111' not in wg.LIB and not (staging / '111').exists()
            wg.JOBS.append({'app': '294100', 'state': 'downloading'})
            assert api.lib_remove(wg.TOKEN, '294100', ['222'])['error'] == wg.WAIT


def test_mod_lists_round_trip_and_bad_files_are_refused():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        mods, game = t / 'Mods', t / 'game'
        for name in ('111', '222'):
            (mods / name).mkdir(parents=True)
        (t / 'src').write_text('x')
        with library_env(t, folders={'294100': str(mods), SKYRIM: str(game)}) as api, \
                mock.patch.object(wg, 'WINDOW', mock.Mock()) as window:
            ref = {'source': 'nexus', 'game': 'skyrimspecialedition', 'mod': '266', 'file': '1000'}
            mi.put(game, {'key': SKYRIM + ':266', 'title': 'SkyUI', 'version': '5.2', 'ref': ref,
                          'page': 'https://www.nexusmods.com/skyrimspecialedition/mods/266'}, [(t / 'src', 'Data/a', True)])
            mi.put(game, {'key': 'nexus:SkyUI.zip', 'title': 'A download', 'version': ''}, [(t / 'src', 'Data/b', True)])
            for name, key in (('steam.json', '294100'), ('skyrim.json', SKYRIM)):
                window.create_file_dialog.return_value = str(t / name)  # Save gives a path
                assert api.lib_export(wg.TOKEN, key)['count'] == 2
            data = json.loads((t / 'skyrim.json').read_text('utf-8'))
            assert data['app'] == 'Universal Mod Manager' and {m['source'] for m in data['mods']} == {'Nexus Mods'}

            def pick(name):
                window.create_file_dialog.return_value = (str(t / name),)  # Open gives a tuple
                return api.lib_import(wg.TOKEN)

            assert {r['key']: r['state'] for r in pick('skyrim.json')['rows']} == {
                SKYRIM + ':266': 'installed', 'nexus:SkyUI.zip': 'cannot'}
            shutil.rmtree(mods / '222')  # another PC: it lacks an item
            assert {r['key']: r['state'] for r in pick('steam.json')['rows']} == {'111': 'installed', '222': 'new'}
            with mock.patch.object(wg, 'queue_items') as queue:
                assert api.lib_import_go(wg.TOKEN) == {'ok': True, 'steps': 0}
            queue.assert_called_once_with('294100', ['222'], title='Mod list: 1 item')
            # saved by the app before its rename: still read
            listing = {'app': 'Workshop Grabber', 'version': 1, 'game': SKYRIM, 'workshop': [], 'mods': [
                {'key': SKYRIM + ':266', 'title': 'SkyUI', 'version': '5.1', 'ref': {'file': '999'}},
                {'key': SKYRIM + ':3863', 'title': 'SKSE', 'version': '2', 'ref': {'file': '1; del', 'url': 'x'}}]}
            (t / 'other.json').write_text(json.dumps(listing))
            assert [r['state'] for r in pick('other.json')['rows']] == ['other', 'new']
            with mock.patch.object(wg, 'again', return_value=True) as again:
                api.lib_import_go(wg.TOKEN)
            assert [c.args[3] for c in again.call_args_list] == [  # only ids the patterns allow get through
                {'source': 'nexus', 'game': 'skyrimspecialedition', 'mod': '266', 'file': '999'},
                {'source': 'nexus', 'game': 'skyrimspecialedition', 'mod': '3863'}]
            for text, why in (('not json', 'Expecting value'), (json.dumps({'app': 'Other'}), 'did not save it'),
                              (json.dumps({**listing, 'workshop': ['1; del']}), 'not a number'),
                              (json.dumps({**listing, 'game': '../x'}), 'names no game'), ('x' * (2 << 20), 'over 1 MB')):
                (t / 'bad.json').write_text(text)
                err = pick('bad.json')['error']
                assert err.startswith('That file is not a mod list') and why in err, err


def test_mods_laid_out_as_before_staging_move_into_it():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        game, mc, mods = t / 'game', t / 'mc', t / 'Mods'
        old = {'game/Data/on.esp': 'on', 'game.wsg-off/x_off/Data/off.esp': 'off', 'mc/mods/m.jar.disabled': 'm',
               'Mods/111/x.txt': '111', 'Mods.wsg-off/222/x.txt': '222'}  # the layout before staging
        for rel, text in old.items():
            (t / rel).parent.mkdir(parents=True, exist_ok=True)
            (t / rel).write_text(text)
        with library_env(t, folders={'294100': str(mods), SKYRIM: str(game), 'minecraft': str(mc)}, layout=1) as api, \
                mock.patch.dict(wg.STATUS, {'notice': ''}):
            mi.write_json(mi.INSTALLED_FILE, {
                mi.fkey(game): {'x:on': {'title': 'On', 'version': '1', 'files': ['Data/on.esp']},
                                'x:off': {'title': 'Off', 'version': '1', 'files': ['Data/off.esp'],
                                          'off': str(t / 'game.wsg-off')}},
                mi.fkey(mc): {'modrinth:m': {'title': 'M', 'version': '1', 'files': ['mods/m.jar'], 'off': '.disabled'}}})
            with open(game / 'Data/on.esp'):  # the running game holds it: that mod keeps the old layout
                wg.migrate()
            assert 'kept the old layout' in wg.STATUS['notice'] and '(On)' in wg.STATUS['notice']
            assert wg.SETTINGS['layout'] == 1 and 'staged' not in mi.installed(game)['x:on']
            wg.migrate()  # the next start
            assert wg.SETTINGS['layout'] == wg.LAYOUT and wg.STATUS['notice'] == ''
            staged = {'game.wsg-staging/x_on/Data/on.esp': 'on', 'game.wsg-staging/x_off/Data/off.esp': 'off',
                      'mc.wsg-staging/modrinth_m/mods/m.jar': 'm', 'Mods.wsg-staging/111/x.txt': '111',
                      'Mods.wsg-staging/222/x.txt': '222'}
            assert {k: v for k, v in files_of(t).items() if '.wsg-staging/' in k} == staged
            for here, kept in (('game/Data/on.esp', 'x_on/Data/on.esp'), ('mc/mods/m.jar.disabled', 'modrinth_m/mods/m.jar'),
                               ('Mods/111/x.txt', '111/x.txt')):  # those that were on, or off by name, are linked back
                assert os.path.samefile(t / here, t / (here.split('/')[0] + '.wsg-staging') / kept)
            assert not (game / 'Data/off.esp').exists() and not (mods / '222').exists()  # off ones stay off
            assert not (t / 'game.wsg-off/x_off').exists() and not (t / 'Mods.wsg-off/222').exists()
            mods_of = {k: (r['staged'], r.get('off')) for k, r in {**mi.installed(game), **mi.installed(mc)}.items()}
            assert mods_of == {'x:on': (str(t / 'game.wsg-staging/x_on'), None),
                               'x:off': (str(t / 'game.wsg-staging/x_off'), 'staged'),
                               'modrinth:m': (str(t / 'mc.wsg-staging/modrinth_m'), '.disabled')}
            assert mi.turn_on(mc, ['modrinth:m'])['failed'] == [] and files_of(mc) == {'mods/m.jar': 'm'}
            assert api.lib_turn(wg.TOKEN, '294100', ['222'], True) == {'asks': [], 'failed': []}
            assert files_of(mods / '222') == {'x.txt': '222'}


def test_profiles_turn_mods_on_and_off():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        mods = t / 'Mods'
        for name in ('1', '2', '3'):
            (mods / name).mkdir(parents=True)
        with library_env(t, folders={'294100': str(mods)}) as api:
            assert api.lib_profile(wg.TOKEN, '294100', 'save', 'All three') == {'ok': True}
            api.lib_turn(wg.TOKEN, '294100', ['2', '3'], False)
            api.lib_profile(wg.TOKEN, '294100', 'save', 'Just one')
            assert api.lib_profile(wg.TOKEN, '294100', 'use', 'All three') == {'failed': [], 'missing': 0}
            assert sorted(os.listdir(mods)) == ['1', '2', '3']
            api.lib_profile(wg.TOKEN, '294100', 'use', 'Just one')
            assert os.listdir(mods) == ['1'] and sorted(os.listdir(t / 'Mods.wsg-staging')) == ['2', '3']
            assert 'error' in api.lib_profile(wg.TOKEN, '294100', 'save', '<script>')
            assert wg.SETTINGS['profiles']['294100'] == {'All three': ['1', '2', '3'], 'Just one': ['1']}


def test_check_this_game_finds_problems_and_fixes_them():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        mods = t / 'Mods'
        config = Path(os.environ['USERPROFILE'], 'AppData', 'LocalLow', 'Ludeon Studios', 'RimWorld by Ludeon Studios',
                      'Config', 'ModsConfig.xml')
        with library_env(t, folders={'294100': str(mods)}) as api:
            for i in '13':
                (t / 'dl' / i / 'About').mkdir(parents=True)
                (t / 'dl' / i / 'About' / 'About.xml').write_text(f'<ModMetaData><packageId>Me.Mod{i}</packageId></ModMetaData>')
                (t / 'dl' / i / 'x.txt').write_text(i)
                wg.move_in(i, t / 'dl' / i, mods)
            wg.turn_items(mods, ['3'], False)
            wg.LIB.update({'1': {'title': 'One', 'required': ['2', '3']}, '2': {'title': 'Two'}, '3': {'title': 'Three'}})
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text('<ModsConfigData><activeMods><li>ludeon.rimworld</li></activeMods></ModsConfigData>')
            (mods / '1/x.txt').unlink()  # a link: writing to it would change the staged file too
            (mods / '1/x.txt').write_text('edited')

            def check():
                return [(p['text'].split(',')[0].split(':')[0], [f[1:] for f in p['fix']])
                        for p in api.lib_health(wg.TOKEN, '294100')['problems']]
            assert check() == [('One needs Two', [['install', ['2']]]), ('One needs Three', [['on', ['3']]]),
                               ('One', [['redeploy', ['1']]]), ('One', [['activate', ['1']]])]
            api.lib_redeploy(wg.TOKEN, '294100', '1')
            api.lib_turn(wg.TOKEN, '294100', ['3'], True)
            assert api.lib_activate(wg.TOKEN, '294100', ['1']) == {'ok': True}
            assert 'me.mod1' in config.read_text()
            assert check() == [('One needs Two', [['install', ['2']]])]  # Turn on put 3 in the game's list too
            with mock.patch.object(wg, 'queue_items') as queued:
                api.lib_install(wg.TOKEN, '294100', ['2'])
                assert 'error' in api.lib_install(wg.TOKEN, '294100', ['x'])
            assert queued.call_args.args == ('294100', ['2'])
        # a mod site's game: a needed mod that is off, two mods that do not work together, one mod twice
        mc = t / 'mc'
        for name, text in (('sodium-a.jar', 'JAR'), ('sodium-b.jar', 'JAR'), ('bad.jar', 'BAD')):
            (mc / 'mods').mkdir(parents=True, exist_ok=True)
            (mc / 'mods' / name).write_text(text)
        rec = lambda title, files, **more: {'title': title, 'version': '1', 'files': files, **more}
        with library_env(t, folders={'minecraft': str(mc)}) as api:
            mi.write_json(mi.INSTALLED_FILE, {mi.fkey(mc): {
                'modrinth:aaa': rec('Sodium', ['mods/sodium-a.jar']),
                'curseforge:111': rec('Sodium (Fabric)', ['mods/sodium-b.jar']),
                'modrinth:lib': rec('Lib', ['mods/lib.jar'], off='.disabled', required_by=['modrinth:aaa']),
                'modrinth:bad': rec('Bad', ['mods/bad.jar'], incompatible=['modrinth:aaa'])}})
            wg.TODO['minecraft'] = [{'text': 'Requires Fabric API', 'url': 'https://modrinth.com/mod/fabric-api',
                                     'key': 'modrinth:fabric-api'}]
            problems = api.lib_health(wg.TOKEN, 'minecraft')['problems']
            assert [p['text'] for p in problems] == [
                'Sodium needs Lib, which is off.', 'Sodium and Bad do not work together, says one of their authors.',
                'Sodium (Fabric) (CurseForge) and Sodium (Modrinth) look like one mod, installed twice.',
                'Requires Fabric API']
            assert [[f[1:] for f in p['fix']] for p in problems] == [
                [['on', ['modrinth:lib']]], [['off', ['modrinth:aaa']], ['off', ['modrinth:bad']]],
                [['off', ['curseforge:111']], ['off', ['modrinth:aaa']]], [['open', 'https://modrinth.com/mod/fabric-api']]]


def test_browser_links_go_to_the_app_and_back_to_the_program_that_had_them():
    command = r'Software\Classes\nxm\shell\open\command'
    reg = {r'Software\Classes\nxm': {'': 'URL:NXM Protocol', 'URL Protocol': ''}, command: {'': r'"C:\Vortex\Vortex.exe" -d "%1"'}}

    def fake_reg(root, path):
        return dict(reg.get(path, {})), sorted({k[len(path) + 1:].split('\\')[0] for k in reg if k.startswith(path + '\\')})

    def fake_set(path, name, value):
        values = reg.setdefault(path, {})
        values.pop(name, None) if value is None else values.__setitem__(name, value)

    def fake_drop(path):
        for k in [k for k in reg if k == path or k.startswith(path + '\\')]:
            del reg[k]

    vortex = {k: dict(v) for k, v in reg.items()}
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        with library_env(t) as api, mock.patch.multiple(games, reg=fake_reg, reg_set=fake_set, reg_drop=fake_drop), \
                mock.patch.object(wg, 'INCOMING', t / 'incoming'):
            assert api.lib_option(wg.TOKEN, 'links', True) == {'ok': True} and api.lib_library(wg.TOKEN)['links']
            assert reg[command][''] == wg.link_command() and '%1' in wg.link_command()
            assert reg[r'Software\Classes\ror2mm'] == {'': 'URL:ror2mm (Universal Mod Manager)', 'URL Protocol': ''}
            api.lib_option(wg.TOKEN, 'links', True)  # again, as at each start: Vortex's stays the one kept
            assert wg.SETTINGS['links_before']['nxm']['command'] == r'"C:\Vortex\Vortex.exe" -d "%1"'
            assert api.lib_option(wg.TOKEN, 'links', False) == {'ok': True}
            assert reg == vortex  # Vortex has its links back; the app's other keys are gone
            # a start of the app with a link hands it over; the app that is open installs it
            wg.hand_over(['--x', 'nxm://skyrimspecialedition/mods/12/files/34?key=k&expires=9', 'https://example.com'])
            assert len(list((t / 'incoming').glob('*.json'))) == 1
            with mock.patch.object(wg, 'web_job') as job:
                api.status([], '')
            ref = job.call_args.args[0]
            assert (ref['source'], ref['game'], ref['mod'], ref['file'], ref['key']) == ('nexus', 'skyrimspecialedition', '12', '34', 'k')
            assert list((t / 'incoming').glob('*.json')) == []


def test_keep_downloaded_files_is_a_setting_with_a_size():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        with library_env(t) as api, mock.patch.object(mi, 'KEPT', t / 'kept'), mock.patch.object(mi, 'KEEP_BYTES', 0):
            (t / 'kept/a').mkdir(parents=True)
            (t / 'kept/a/x.zip').write_text('x')
            assert 'error' in api.lib_option(wg.TOKEN, 'keep_gb', 7)  # not one of the sizes offered
            assert api.lib_option(wg.TOKEN, 'keep_gb', 5) == {'ok': True} and mi.KEEP_BYTES == 5 * 10 ** 9
            assert (t / 'kept/a/x.zip').exists() and wg.SETTINGS['keep_gb'] == 5
            assert api.lib_option(wg.TOKEN, 'keep_gb', 0) == {'ok': True} and not (t / 'kept/a').exists()  # off: gone
            assert not api.status([], '')['pin']  # the panel is a pill when idle, until pinned
            assert api.lib_option(wg.TOKEN, 'pin', True) == {'ok': True} and api.status([], '')['pin']


def test_todo_steps_last_until_done_or_installed():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        with library_env(t, folders={SKYRIM: str(t)}) as api:
            job = {'plan': {'game': SKYRIM, 'game_name': 'Skyrim Special Edition', 'packages': [{'key': SKYRIM + ':1'}]},
                   'steps': [{'text': 'Requires the DLC Y'}, {'text': 'Requires X', 'key': SKYRIM + ':2'},
                             {'text': 'Requires the DLC HearthFire', 'dlc': 'HearthFire'}]}
            wg.keep(job)
            wg.keep(job)  # once each
            assert len(json.loads((t / 'todo.json').read_text('utf-8'))[SKYRIM]) == 3  # kept after a restart
            assert wg.SETTINGS['names'][SKYRIM] == 'Skyrim Special Edition'
            mi.put(t, {'key': SKYRIM + ':2', 'title': 'X', 'version': '1'}, [])  # X got installed
            assert [s['text'] for s in api.lib_library(wg.TOKEN, SKYRIM)['todo']] == [
                'Requires the DLC Y', 'Requires the DLC HearthFire']
            (t / 'Data').mkdir()
            (t / 'Data/HearthFires.esm').write_text('')  # the DLC is there now: its step goes by itself
            assert [s['text'] for s in api.lib_library(wg.TOKEN, SKYRIM)['todo']] == ['Requires the DLC Y']
            api.lib_todo_done(wg.TOKEN, SKYRIM, 'Requires the DLC Y')
            assert wg.todo(SKYRIM) == []


def test_home_lists_games_found_folders_and_mods_installed_lately():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        rim, sse, src = t / 'RimWorld/Mods', t / 'Skyrim', t / 'src'
        for i, when in (('111', 1000), ('222', 3000)):  # the folder's time is the download's
            (rim / i).mkdir(parents=True)
            os.utime(rim / i, (when, when))
        sse.mkdir()
        src.mkdir()
        (src / 'a').write_text('a')
        on_pc = {'nexus:oblivion': [str(t / 'Oblivion')], 'nexus:skyrim': [str(sse)],  # Skyrim's folder is set
                 'nexus:stardewvalley': [str(t / 'Stardew')], 'curseforge:stardewvalley': [str(t / 'Stardew')]}
        with library_env(t, folders={wg.RIMWORLD: str(rim), SKYRIM: str(sse), 'nexus:fallout4': str(t / 'Gone')}) as api, \
                mock.patch.dict(wg.LIB, {'222': {'title': 'Harmony'}}), mock.patch.object(wg, 'found', lambda g: on_pc.get(g, [])):
            mi.put(sse, {'key': SKYRIM + ':1', 'title': 'SkyUI', 'version': '1'}, [(src / 'a', 'Data/SkyUI.esp', True)])
            d = api.lib_home(wg.TOKEN)
            assert [(g['name'], g['count'], g['there']) for g in d['games']] == [
                ('Fallout 4', 0, False), ('Skyrim Special Edition', 1, True), ('Steam app 294100', 2, True)]
            assert d['games'][2]['browse'] == 'https://steamcommunity.com/app/294100/workshop/'
            assert d['games'][1]['browse'] == 'https://www.nexusmods.com/'
            # one card per folder: Stardew Valley's Nexus and CurseForge rules find the same one
            assert [(f['game'], f['folder']) for f in d['found']] == [('nexus:oblivion', str(t / 'Oblivion')),
                                                                       ('nexus:stardewvalley', str(t / 'Stardew'))]
            assert [(r['title'], r['game']) for r in d['recent']] == [
                ('SkyUI', 'Skyrim Special Edition'), ('Harmony', 'Steam app 294100'), ('Item 111', 'Steam app 294100')]
            assert 'error' in api.lib_home('not the token')
            row = api.lib_library(wg.TOKEN, SKYRIM)['rows'][0]
            assert row['size'] == 1 and row['date'] > 0  # the Library's Sort by size or date, and its total
            assert [g['problems'] for g in d['games']] == [0, 0, 0]
            (sse / 'Data/SkyUI.esp').unlink()  # its file is gone: a problem the card counts
            assert [g['problems'] for g in api.lib_home(wg.TOKEN)['games']] == [0, 1, 0]


def test_home_page_is_a_site_of_the_app_and_links_every_mod_site():
    page = (wg.APP_DIR / 'home/home.html').read_text('utf-8')
    homes = {s['home'] for s in wg.mod_sources.SITES.values()}
    assert set(re.findall(r'<a href="(https://[^"]+)"', page)) == homes
    assert f"const HOME = '{wg.HOME}'" in (wg.APP_DIR / 'inject.js').read_text('utf-8')
    with mock.patch.object(wg, 'WINDOW', mock.Mock(get_current_url=lambda: wg.HOME)):
        assert wg.on_site() == 'home' and not wg.on_steam()  # the panel's keys, folders and pasted links work there
    with mock.patch.object(wg, 'WINDOW', mock.Mock(get_current_url=lambda: 'https://universalmodmanager.example.com/')):
        assert not wg.on_site()


if __name__ == '__main__':
    for name, test in list(globals().items()):
        if name.startswith('test_'):
            test()
            print('ok', name)
