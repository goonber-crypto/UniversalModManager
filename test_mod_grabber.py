"""Offline self-checks for the mod-site installs (mod_sources, mod_installer, the web jobs). No network: the sites'
APIs are faked. Run: python test_mod_grabber.py"""
import atexit
import base64
import contextlib
import hashlib
import io
import json
import os
import runpy
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import zipfile
from pathlib import Path
from unittest import mock

# The game's own lists of mods (load_order) are found through these: the tests' own folders, never the user's.
SANDBOX = Path(tempfile.mkdtemp(prefix='wsg-test-'))
os.environ.update(LOCALAPPDATA=str(SANDBOX / 'Local'), USERPROFILE=str(SANDBOX / 'home'), APPDATA=str(SANDBOX / 'Roaming'))

import games
import mod_installer as mi
import mod_sources as ms
import packs
import mod_manager as wg

games.documents = lambda: str(SANDBOX / 'Documents')
atexit.register(shutil.rmtree, SANDBOX, True)

wg.MIGRATED.set()  # no move into staging runs in these tests: the Library's calls go ahead

SKYRIM = 'nexus:skyrimspecialedition'


def temp_db(t):
    """installed.json, backups, downloads, the staging fallback and its journal in a temp folder."""
    return [mock.patch.object(mi, 'INSTALLED_FILE', t / 'installed.json'), mock.patch.object(mi, 'BACKUPS', t / 'backups'),
            mock.patch.object(mi, 'DOWNLOADS', t / 'downloads'), mock.patch.object(mi, 'STAGING', t / 'staging'),
            mock.patch.object(mi, 'JOURNAL', t / 'staging.json')]


def files_under(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file())


def make(root, *names):
    for n in names:
        (root / n).parent.mkdir(parents=True, exist_ok=True)
        (root / n).write_text(n)


def zip_of(path, files):
    with zipfile.ZipFile(path, 'w') as z:
        for name, text in files.items():
            z.writestr(name, text)
    return path


def new_job(**extra):
    return {'id': 1, 'steps': [], 'fomod': {}, 'force': None, 'done_keys': [], 'plan': None, **extra}


# ---- links, downloads and pages ----

def test_find_links_and_downloads():
    r = ms.find('nxm://skyrimspecialedition/mods/266/files/1000?key=abc&expires=99&user_id=5',
                'https://www.nexusmods.com/skyrimspecialedition/mods/266?tab=files')
    assert r == {'source': 'nexus', 'game': 'skyrimspecialedition', 'mod': '266', 'file': '1000', 'key': 'abc', 'expires': '99'}
    r = ms.find('ror2mm://v1/install/thunderstore.io/notnotnotswipez/MoreCompany/1.9.1/',
                'https://thunderstore.io/c/lethal-company/p/notnotnotswipez/MoreCompany/')
    assert r['community'] == 'lethal-company' and r['version'] == '1.9.1'
    r = ms.find('https://edge.forgecdn.net/files/5846/880/jei.jar', 'https://www.curseforge.com/minecraft/mc-mods/jei', True)
    assert r['file'] == '5846880' and r['game'] == 'minecraft' and 'hi' not in r
    # a download from the site's own servers is the page's mod; one from elsewhere is not
    page = 'https://www.nexusmods.com/skyrimspecialedition/mods/266?tab=files&file_id=7'
    assert ms.find('https://supporter-files.nexus-cdn.com/1704/266/x.7z', page, True)['file'] == '7'
    assert ms.find('https://evil.example/x.7z', page, True) is None
    assert ms.find('https://supporter-files.nexus-cdn.com/1704/266/x.7z', page) is None  # not a download
    assert ms.page_game('https://modrinth.com/mod/sodium') == 'minecraft'
    assert ms.page_game('https://thunderstore.io/c/lethal-company/') == 'thunderstore:lethal-company'
    assert ms.page_game('https://www.curseforge.com/wow/addons/details') == 'curseforge:wow'


# ---- install rules ----

def test_rule_for_follows_like_and_types():
    r = mi.rule_for('nexus:fallout4')
    assert r['dir'] == 'Data' and '*.esp' in r['markers'] and r['name'] == 'Fallout 4'
    assert mi.rule_for('minecraft', 'resourcepack')['dir'] == 'resourcepacks'
    assert mi.rule_for('minecraft', 'modpack')['launcher']
    assert 'no install rules' in mi.rule_for('gamebanana:6460')['note']


def test_layout_finds_the_mod_top():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        make(t / 'a', 'My Mod v2/MyMod.esp', 'My Mod v2/meshes/x.nif', 'My Mod v2/readme.txt')
        files, _, found = mi.layout(t / 'a', mi.rule_for(SKYRIM), 'My Mod')
        assert sorted(rel for _, rel, _ in files) == ['Data/MyMod.esp', 'Data/meshes/x.nif', 'Data/readme.txt'] and found
        make(t / 'b', 'Option A/a.esp', 'Option B/b.esp')  # several versions: the user picks
        assert mi.layout(t / 'b', mi.rule_for(SKYRIM), 'x')[:2] == ([], ['Option A', 'Option B'])
        make(t / 'c', 'Pack/ModA/manifest.json', 'Pack/ModB/manifest.json', 'Pack/ModB/assets/i.png')
        files = mi.layout(t / 'c', mi.rule_for('nexus:stardewvalley'), 'x')[0]  # keep_folder: a folder per mod
        assert sorted(rel for _, rel, _ in files) == ['Mods/ModA/manifest.json', 'Mods/ModB/assets/i.png', 'Mods/ModB/manifest.json']
        make(t / 'd', 'cool.archive', 'readme.md')  # no marker: known types still go to their folder
        files, _, found = mi.layout(t / 'd', mi.rule_for('nexus:cyberpunk2077'), 'x')
        assert sorted(rel for _, rel, _ in files) == ['archive/pc/mod/cool.archive', 'readme.md'] and found


BEPINEX = [{'route': 'BepInEx/plugins', 'isDefaultLocation': True, 'defaultFileExtensions': ['.dll'], 'trackingMethod': 'subdir'},
           {'route': 'BepInEx/config', 'trackingMethod': 'none'},
           {'route': 'BepInEx/patchers', 'defaultFileExtensions': ['.mm.dll'], 'trackingMethod': 'subdir'}]
TS_RULE = {'type': 'thunderstore', 'name': 'Lethal Company', 'rules': BEPINEX, 'exclude': ms.TS_SKIP,
           'loaders': {'BepInEx-BepInExPack': 'BepInExPack'}}


def test_layout_thunderstore_routes_like_r2modman():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        make(t / 'm', 'manifest.json', 'icon.png', 'plugins/Foo.dll', 'config/foo.cfg', 'Bar.dll', 'Hook.mm.dll')
        out = {rel: tracked for _, rel, tracked in mi.layout_thunderstore(t / 'm', TS_RULE, {'name': 'NS-Foo'}, None)}
        assert out == {'BepInEx/plugins/NS-Foo/Foo.dll': True, 'BepInEx/config/foo.cfg': False,
                       'BepInEx/plugins/NS-Foo/Bar.dll': True, 'BepInEx/patchers/NS-Foo/Hook.mm.dll': True}
        make(t / 'l', 'manifest.json', 'BepInExPack/winhttp.dll', 'BepInExPack/BepInEx/core/BepInEx.dll')
        out = [rel for _, rel, _ in mi.layout_thunderstore(t / 'l', TS_RULE, {'name': 'BepInEx-BepInExPack'}, None)]
        assert sorted(out) == ['BepInEx/core/BepInEx.dll', 'winhttp.dll']  # the loader goes to the game folder


# ---- FOMOD installers ----

FOMOD = '''<?xml version="1.0" encoding="utf-8"?>
<config xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="ModConfig5.0.xsd">
  <moduleName>Test Mod</moduleName>
  <requiredInstallFiles><folder source="core" destination="" /></requiredInstallFiles>
  <installSteps order="Explicit">
    <installStep name="Look"><optionalFileGroups order="Explicit">
      <group name="Texture size" type="SelectExactlyOne"><plugins order="Explicit">
        <plugin name="2K"><description>Small</description><files><folder source="2k" destination="textures" /></files>
          <conditionFlags><flag name="size">2k</flag></conditionFlags><typeDescriptor><type name="Optional"/></typeDescriptor></plugin>
        <plugin name="4K"><description>Big</description><files><folder source="4k" destination="textures" /></files>
          <conditionFlags><flag name="size">4k</flag></conditionFlags><typeDescriptor><type name="Recommended"/></typeDescriptor></plugin>
      </plugins></group>
    </optionalFileGroups></installStep>
    <installStep name="Only for 2K"><visible><flagDependency flag="size" value="2k"/></visible><optionalFileGroups>
      <group name="x" type="SelectAny"><plugins><plugin name="y"><description/><typeDescriptor><type name="Optional"/></typeDescriptor></plugin></plugins></group>
    </optionalFileGroups></installStep>
  </installSteps>
  <conditionalFileInstalls><patterns><pattern>
    <dependencies operator="And"><flagDependency flag="size" value="4k"/></dependencies>
    <files><file source="extra\\big.ini" destination="" /></files>
  </pattern></patterns></conditionalFileInstalls>
</config>'''


def test_fomod_installer_asks_then_installs():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        patches = temp_db(t)
        for p in patches:
            p.start()
        try:
            archive = zip_of(t / 'mod.zip', {'Test Mod/fomod/ModuleConfig.xml': FOMOD, 'Test Mod/core/a.esp': 'a',
                                             'Test Mod/2k/t.dds': 'small', 'Test Mod/4k/t.dds': 'big', 'Test Mod/extra/big.ini': 'i'})
            game = t / 'game'
            game.mkdir()
            plan = {'game': SKYRIM, 'packages': []}
            pkg = {'key': 'nexus:skyrimspecialedition:1', 'title': 'Test Mod', 'version': '1', 'path': str(archive), 'filename': 'mod.zip'}
            job = new_job()
            ask = mi.install_package(game, plan, pkg, job, print)
            assert ask['kind'] == 'choose' and ask['step']['name'] == 'Look'
            assert ask['step']['groups'][0]['on'] == [1]  # the recommended option starts ticked
            try:
                mi.fomod_answer(job['fomod'][pkg['key']], [[0, 1]])
                raise AssertionError('two picks in a pick-one group were taken')
            except ValueError:
                pass
            assert mi.fomod_answer(job['fomod'][pkg['key']], [[1]]) is None  # "Only for 2K" is skipped
            assert mi.install_package(game, plan, pkg, job, print) is True
            assert files_under(game) == ['Data/a.esp', 'Data/big.ini', 'Data/textures/t.dds']
            assert (game / 'Data/textures/t.dds').read_text() == 'big'
            assert sorted(mi.installed(game)[pkg['key']]['files']) == ['Data/a.esp', 'Data/big.ini', 'Data/textures/t.dds']
            assert not archive.exists()  # the browser's download is used up
        finally:
            for p in patches:
                p.stop()


# ---- installed.json: clashes, backups, updates ----

def test_clash_backup_and_update():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        patches = temp_db(t)
        for p in patches:
            p.start()
        try:
            game, src = t / 'game', t / 'src'
            make(src, 'a.esp', 'old.txt', 'b.esp')
            make(game, 'Data/Skyrim.esm')
            a = {'key': 'x:a', 'title': 'A', 'version': '1', 'incompatible': ['x:c']}
            assert mi.put(game, a, [(src / 'a.esp', 'Data/a.esp', True), (src / 'old.txt', 'Data/old.txt', True)]) == 0
            b = {'key': 'x:b', 'title': 'B', 'version': '1'}
            files_b = [(src / 'b.esp', 'Data/a.esp', True), (src / 'b.esp', 'Data/Skyrim.esm', True)]
            assert mi.clashes(game, b, files_b) == [('x:a', 'B overwrites 1 file of A, like Data/a.esp')]
            assert mi.put(game, b, files_b) == 1  # the game's own Skyrim.esm is backed up first
            assert (mi.backup_dir(game) / 'Data/Skyrim.esm').read_text() == 'Data/Skyrim.esm'
            assert mi.installed(game)['x:a']['files'] == ['Data/old.txt']  # a.esp is B's now
            c = {'key': 'x:c', 'title': 'C', 'version': '1'}
            assert mi.clashes(game, c, []) == [('x:a', 'C and A do not work together, says their author')]
            a2 = {**a, 'version': '2'}
            mi.put(game, a2, [(src / 'a.esp', 'Data/new.esp', True)])  # the update has no old.txt: it goes
            assert not (game / 'Data/old.txt').exists() and (game / 'Data/new.esp').exists()
            rec = dict(mi.installed(game)['x:a'])
            assert abs(rec.pop('when') - time.time()) < 60  # when it was installed: the home page's Installed lately
            home = t / 'game.wsg-staging' / mi.safe('x:a')  # kept once, beside the game folder, and hardlinked into it
            assert (rec.pop('staged'), rec.pop('deploy')) == (str(home), 'link')
            assert rec == {'title': 'A', 'version': '2', 'files': ['Data/new.esp'], 'incompatible': ['x:c']}
            assert os.path.samefile(home / 'Data/new.esp', game / 'Data/new.esp') and files_under(home) == ['Data/new.esp']
            try:
                mi.put(game, c, [(src / 'a.esp', '../outside.txt', True)])
                raise AssertionError('a path out of the game folder was taken')
            except ValueError:
                pass
            assert not (t / 'outside.txt').exists()
        finally:
            for p in patches:
                p.stop()


def test_install_package_zip_clash_then_force():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        patches = temp_db(t)
        for p in patches:
            p.start()
        try:
            game = t / 'game'
            game.mkdir()
            plan = {'game': 'nexus:stardewvalley', 'packages': []}
            one = {'key': 'nexus:stardewvalley:1', 'title': 'One', 'version': '1', 'filename': 'one.zip',
                   'path': str(zip_of(t / 'one.zip', {'One/manifest.json': '{}', 'One/a.dll': 'a'}))}
            job = new_job()
            assert mi.install_package(game, plan, one, job, print) is True
            assert files_under(game) == ['Mods/One/a.dll', 'Mods/One/manifest.json']
            assert any('SMAPI' in s['text'] for s in job['steps'])  # the rule's note
            two = {'key': 'nexus:stardewvalley:2', 'title': 'Two', 'version': '1', 'filename': 'two.zip',
                   'path': str(zip_of(t / 'two.zip', {'One/manifest.json': '{"v": 2}'}))}
            job = new_job(id=2)
            ask = mi.install_package(game, plan, two, job, print)
            assert ask['kind'] == 'clash' and 'overwrites 1 file of One' in ask['lines'][0]
            job['force'] = two['key']
            assert mi.install_package(game, plan, two, job, print) is True
            assert (game / 'Mods/One/manifest.json').read_text() == '{"v": 2}'
        finally:
            for p in patches:
                p.stop()


def test_downloads_are_kept_for_reinstalls_when_asked():
    with tempfile.TemporaryDirectory() as t, contextlib.ExitStack() as stack:
        t, fetched = Path(t), []

        def fake_fetch(url, file, headers, progress):
            fetched.append(url)
            file.parent.mkdir(parents=True, exist_ok=True)
            zip_of(file, {f'{url.split("/")[-2]}/manifest.json': '{}', f'{url.split("/")[-2]}/a.dll': url})

        for p in temp_db(t) + [mock.patch.object(mi, 'KEPT', t / 'kept'), mock.patch.object(mi, 'fetch', fake_fetch)]:
            stack.enter_context(p)
        game, plan = t / 'game', {'game': 'nexus:stardewvalley', 'packages': []}
        game.mkdir()
        pkg = lambda n: {'key': f'nexus:stardewvalley:{n}', 'title': n, 'version': '1', 'filename': f'{n}.zip',
                         'url': f'https://x/M{n}/1'}
        again = lambda n, i: new_job(id=i, reinstall=f'nexus:stardewvalley:{n}')
        assert mi.install_package(game, plan, pkg(1), new_job(), print)
        assert fetched == ['https://x/M1/1'] and not (t / 'kept').exists()  # off unless the user turns it on
        with mock.patch.object(mi, 'KEEP_BYTES', 10 ** 9):
            assert mi.install_package(game, plan, pkg(1), again(1, 2), print)
            assert mi.install_package(game, plan, pkg(1), again(1, 3), print)
            assert fetched == ['https://x/M1/1'] * 2  # the second Reinstall used the kept file
            assert (game / 'Mods/M1/a.dll').read_text() == 'https://x/M1/1'
        one = mi.kept(pkg(1), Path('1.zip'))
        os.utime(one, (1, 1))  # used long ago
        with mock.patch.object(mi, 'KEEP_BYTES', one.stat().st_size * 3 // 2):  # room for one file
            assert mi.install_package(game, plan, pkg(2), new_job(id=4), print)
            assert not one.exists() and mi.kept(pkg(2), Path('2.zip')).is_file()  # the oldest went
        mi.trim_kept(0)  # the setting turned off
        assert list((t / 'kept').iterdir()) == []


# ---- site lookups (faked APIs) ----

def fake_api(pages):
    def api(url, headers=None, body=None):
        for end, data in pages.items():
            if url.endswith(end) or end in url:
                return data
        raise AssertionError('unexpected request ' + url)
    return api


def test_thunderstore_plan_has_dependencies_first():
    listing = [{'community': 'lethal-company'}]
    pages = {
        '/schema/dev/latest/': {'games': {'lethal-company': {'meta': {'displayName': 'Lethal Company'}, 'r2modman': [
            {'packageLoader': 'bepinex', 'installRules': BEPINEX, 'exeNames': ['Lethal Company.exe']}]}},
            'modloaderPackages': [{'packageId': 'BepInEx-BepInExPack', 'rootFolder': 'BepInExPack', 'loader': 'bepinex'}]},
        '/package/notnotnotswipez/MoreCompany/1.9.1/': {'version_number': '1.9.1', 'download_url': 'https://t/mc.zip',
                                                         'dependencies': ['BepInEx-BepInExPack-5.4.2100']},
        '/package/notnotnotswipez/MoreCompany/': {'package_url': 'https://t/mc', 'community_listings': listing, 'latest': {}},
        '/package/BepInEx/BepInExPack/': {'package_url': 'https://t/b', 'community_listings': listing, 'latest': {
            'version_number': '5.4.2100', 'download_url': 'https://t/b.zip', 'dependencies': []}},
    }
    with mock.patch.object(ms, 'api', fake_api(pages)), mock.patch.dict(ms.SCHEMA, clear=True):
        plan = ms.resolve({'source': 'thunderstore', 'ns': 'notnotnotswipez', 'name': 'MoreCompany', 'version': '1.9.1'}, {})
    assert [p['key'] for p in plan['packages']] == ['thunderstore:BepInEx-BepInExPack', 'thunderstore:notnotnotswipez-MoreCompany']
    assert plan['game'] == 'thunderstore:lethal-company' and plan['rule']['loaders'] == {'BepInEx-BepInExPack': 'BepInExPack'}
    assert 'Lethal Company.exe' in plan['rule']['pick']


def test_modrinth_plan_requires_and_incompatible():
    pages = {
        '/version/ROOT': {'project_id': 'p1', 'loaders': ['fabric'], 'game_versions': ['1.21.1'], 'version_number': '2.0',
                          'files': [{'primary': True, 'url': 'https://cdn/x.jar', 'filename': 'x.jar'}],
                          'dependencies': [{'dependency_type': 'required', 'project_id': 'api', 'version_id': None},
                                           {'dependency_type': 'incompatible', 'project_id': 'bad'},
                                           {'dependency_type': 'optional', 'project_id': 'opt'}]},
        '/project/api/version?': [{'project_id': 'api', 'version_number': '0.1', 'dependencies': [],
                                   'files': [{'primary': True, 'url': 'https://cdn/api.jar', 'filename': 'api.jar'}]}],
        '/project/p1': {'title': 'Mod', 'project_type': 'mod', 'slug': 'mod'},
        '/project/api': {'title': 'Fabric API', 'project_type': 'mod', 'slug': 'fabric-api'},
    }
    with mock.patch.object(ms, 'api', fake_api(pages)):
        plan = ms.resolve({'source': 'modrinth', 'project': 'p1', 'version': 'ROOT', 'path': 'C:/dl/x.jar'}, {})
    assert [p['key'] for p in plan['packages']] == ['modrinth:api', 'modrinth:p1']
    assert plan['packages'][-1]['incompatible'] == ['modrinth:bad'] and plan['packages'][-1]['path'] == 'C:/dl/x.jar'
    assert plan['game'] == 'minecraft'


def test_sites_needing_a_key_say_so():
    for site in ('nexus', 'modio'):
        try:
            ms.resolve({'source': site, 'game': 'g', 'mod': '1'}, {})
            raise AssertionError(site + ' went on without a key')
        except ms.NeedKey as e:
            assert e.args[0] == site
    plan = ms.resolve({'source': 'curseforge', 'game': 'sims4', 'cls': 'build-mode', 'path': 'C:/dl/m.zip'}, {})
    assert plan['game'] == 'curseforge:sims4' and plan['packages'][0]['path'] == 'C:/dl/m.zip'  # the site's download


# ---- web jobs in the app ----

def test_web_job_asks_for_key_then_folder_then_installs():
    with tempfile.TemporaryDirectory() as t, mock.patch.dict(wg.SETTINGS, {'folders': {}, 'keys': {}}), \
            mock.patch.object(wg, 'JOBS', []), mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()), \
            mock.patch.object(wg, 'FOUND', {SKYRIM: ['C:/Skyrim']}):
        job = {'id': 9, 'source': 'nexus', 'ref': {}, 'title': 'Nexus Mods', 'state': 'queued', 'msg': '', 'items': [],
               'done_keys': [], 'new': 0, 'steps': [], 'ask': None, 'plan': None, 'game': '', 'force': None, 'fomod': {}}
        wg.JOBS.append(job)
        with mock.patch.object(ms, 'resolve', side_effect=ms.NeedKey('nexus')):
            wg.run_web_job(job)
        assert job['state'] == 'key' and job['ask']['source'] == 'nexus' and job['ask']['set'] is False
        wg.retry(lambda j: True)
        plan = {'game': SKYRIM, 'title': 'Mod', 'packages': [{'key': 'nexus:skyrimspecialedition:1'}],
                'steps': [{'text': 'Requires X', 'key': 'nexus:skyrimspecialedition:1'}, {'text': 'Requires the DLC Y'},
                          {'text': 'Requires the DLC Dawnguard', 'dlc': 'Dawnguard'}]}
        with mock.patch.object(ms, 'resolve', return_value=plan):
            wg.run_web_job(job)
        assert job['state'] == 'folder' and job['ask'] == {'kind': 'folder', 'game': SKYRIM, 'found': ['C:/Skyrim']}
        assert 'SkyrimSE.exe' in job['msg']
        wg.SETTINGS['folders'][SKYRIM] = t
        (Path(t) / 'Data').mkdir()
        (Path(t) / 'Data' / 'Dawnguard.esm').write_text('')  # the game has that DLC
        wg.retry(lambda j: j['state'] == 'folder')
        with mock.patch.object(mi, 'install_package', return_value=True), \
                mock.patch.object(mi, 'installed', return_value={'nexus:skyrimspecialedition:1': {}}):
            wg.run_web_job(job)
        assert job['state'] == 'done' and job['msg'] == f'Installed in {t}'
        assert job['steps'] == [{'text': 'Requires the DLC Y'}]  # the requirement got installed, and the game has Dawnguard
        view = wg.job_view(job)
        assert view['done'] == view['total'] == 1 and view['site'] == 'Nexus Mods'


MC_PAGES = {  # a Modrinth mod whose file clicked is for 1.21 NeoForge; its 2.5 is for 1.20.1 Fabric and needs an API
    '/version/ROOT': {'id': 'ROOT', 'project_id': 'p1', 'loaders': ['neoforge'], 'game_versions': ['1.21'],
                      'version_number': '3.0', 'dependencies': [],
                      'files': [{'primary': True, 'url': 'https://cdn/x-3.0.jar', 'filename': 'x-3.0.jar'}]},
    '/project/p1/version?': [{'id': 'FIT', 'project_id': 'p1', 'loaders': ['fabric'], 'game_versions': ['1.20.1'],
                              'version_number': '2.5', 'files': [{'primary': True, 'url': 'https://cdn/x-2.5.jar',
                                                                  'filename': 'x-2.5.jar'}],
                              'dependencies': [{'dependency_type': 'required', 'project_id': 'api', 'version_id': None}]}],
    '/project/api/version?': [{'id': 'API', 'project_id': 'api', 'version_number': '0.92', 'dependencies': [],
                               'files': [{'primary': True, 'url': 'https://cdn/api.jar', 'filename': 'api.jar'}]}],
    '/project/p1': {'title': 'Sodium', 'project_type': 'mod', 'slug': 'sodium'},
    '/project/api': {'title': 'Fabric API', 'project_type': 'mod', 'slug': 'fabric-api'},
}


def test_minecraft_installs_ask_which_instance_and_get_the_file_that_fits():
    from test_games import minecraft_pc
    asked, api = [], fake_api(MC_PAGES)

    def site(url, headers=None, body=None):
        asked.append(url)
        return api(url, headers, body)
    with tempfile.TemporaryDirectory() as t, minecraft_pc(t) as mc, mock.patch.object(ms, 'api', site), \
            mock.patch.dict(wg.SETTINGS, {'folders': {}, 'keys': {}, 'names': {}}), mock.patch.object(wg, 'JOBS', []), \
            mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()), mock.patch.object(wg, 'save_settings', lambda: None), \
            mock.patch.object(wg, 'on_site', return_value='modrinth'), \
            mock.patch.object(mi, 'install_package', return_value=1) as install:
        wg.SETTINGS.pop('mc', None)
        wg.web_job({'source': 'modrinth', 'project': 'p1', 'version': 'ROOT'})
        job = wg.JOBS[0]
        wg.run_web_job(job)  # five Minecraft folders: which one?
        assert job['state'] == 'folder' and job['ask']['found'] == [str(mc[k]) for k in ('dot', 'fo', 'old', 'cf', 'mr')]
        assert job['ask']['labels'][:2] == ['.minecraft (Minecraft Launcher): 1.21.4 Fabric',
                                            'Fabulously Optimized (Prism Launcher): 1.20.1 Fabric']
        assert wg.Api().use_folder('minecraft', str(mc['fo'])) == {'ok': True}
        fo = 'minecraft:prism:FO'
        assert wg.SETTINGS['folders'] == {fo: str(mc['fo'])} and wg.SETTINGS['mc'] == fo and job['state'] == 'queued'
        assert wg.game_name(fo) == 'Minecraft: Fabulously Optimized (Prism Launcher)'
        wg.run_web_job(job)  # the file clicked is for another version and loader
        assert job['state'] == 'confirm' and job['ask'] == {'kind': 'fit', 'text': 'This file is for 1.21 NeoForge, your '
                                                            'instance is 1.20.1 Fabric. Install the version that fits?'}
        assert wg.Api().answer(job['id'], 'yes') == {'ok': True}
        wg.run_web_job(job)
        assert job['state'] == 'done' and job['game'] == fo
        plan, pkgs = install.call_args.args[1], [c.args[2] for c in install.call_args_list]
        assert plan['game'] == fo and [(p['key'], p['version']) for p in pkgs] == [('modrinth:api', '0.92'), ('modrinth:p1', '2.5')]
        assert pkgs[-1]['ref']['loaders'] == ['fabric'] and pkgs[-1]['ref']['game_versions'] == ['1.20.1']  # update checks
        assert any('loaders=%5B%22fabric%22%5D' in u and '1.20.1' in u for u in asked if '/project/api/version?' in u)
        assert wg.Api().status([], '', 'https://modrinth.com/mod/sodium')['app'] == fo  # the panel shows the instance

        install.reset_mock()  # one Minecraft folder, in use: no question about which; Install this file: as clicked
        with mock.patch.object(games, 'minecraft_folders', return_value=[str(mc['fo'])]):
            wg.web_job({'source': 'modrinth', 'project': 'p1', 'version': 'ROOT', 'path': str(Path(t) / 'x-3.0.jar')})
            job = wg.JOBS[1]
            wg.run_web_job(job)
            assert job['state'] == 'confirm' and job['ask']['kind'] == 'fit'
            assert wg.Api().answer(job['id'], 'anyway') == {'ok': True}
            wg.run_web_job(job)
        assert job['state'] == 'done' and install.call_args.args[2]['version'] == '3.0'
        assert install.call_args.args[2]['path'] == str(Path(t) / 'x-3.0.jar')  # the file the site's download gave


def test_check_this_game_finds_minecraft_mods_for_another_version():
    from test_games import minecraft_pc
    with tempfile.TemporaryDirectory() as t, minecraft_pc(Path(t) / 'pc') as mc:
        t, fo, folder = Path(t), 'minecraft:prism:FO', mc['fo']
        make(t, 'src')
        with library_db(t, folders={fo: str(folder)}), mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()):
            ref = {'source': 'modrinth', 'project': 'p1', 'version': 'ROOT', 'loaders': ['neoforge'], 'game_versions': ['1.21'],
                   'channel': 'release'}
            mi.put(folder, {'key': 'modrinth:p1', 'title': 'Sodium', 'version': '3.0', 'ref': ref}, [(t / 'src', 'mods/x.jar', True)])
            fits = {**ref, 'project': 'api', 'loaders': ['fabric'], 'game_versions': ['1.20', '1.20.1']}
            mi.put(folder, {'key': 'modrinth:api', 'title': 'Fabric API', 'version': '1', 'ref': fits},
                   [(t / 'src', 'mods/api.jar', True)])
            assert wg.health(fo, folder) == [{'text': 'Sodium is for 1.21 NeoForge, this instance is 1.20.1 Fabric.', 'fix': [
                ['Install the version that fits', 'fit', ['modrinth:p1']], ['Turn off', 'off', ['modrinth:p1']]]}]
            assert wg.Api().lib_reinstall(wg.TOKEN, fo, 'modrinth:p1', True) == {'steps': 0}
            job = wg.JOBS[-1]  # into this instance, the version for it: no question
            assert job['mc'] == fo and job['reinstall'] == 'modrinth:p1'
            assert job['want'] == {'version': '1.20.1', 'loader': 'fabric', 'refit': True}


# ---- modpacks and profiles: .mrpack, CurseForge's zip, .r2z and profile codes ----

def sha(data, algo):
    return hashlib.new(algo, data).hexdigest()


def test_mrpack_import_checks_hashes_and_puts_files_where_the_pack_says():
    from test_games import minecraft_pc
    jar, tool = b'sodium jar', b'tool jar'
    mr_url, gh_url = 'https://cdn.modrinth.com/data/AANobbMI/versions/OihdIimA/sodium.jar', 'https://github.com/a/b/releases/t.jar'
    index = {'formatVersion': 1, 'game': 'minecraft', 'versionId': '1.0', 'name': 'Cozy Pack',
             'dependencies': {'minecraft': '1.20.1', 'fabric-loader': '0.15.11'}, 'files': [
                 {'path': 'mods/sodium.jar', 'hashes': {'sha1': sha(jar, 'sha1'), 'sha512': sha(jar, 'sha512')},
                  'downloads': [mr_url], 'fileSize': len(jar)},
                 {'path': 'mods/tool.jar', 'hashes': {'sha1': sha(tool, 'sha1')}, 'downloads': [gh_url]},
                 {'path': 'mods/server.jar', 'env': {'client': 'unsupported', 'server': 'required'},
                  'hashes': {'sha1': '0' * 40}, 'downloads': ['https://cdn.modrinth.com/data/s/versions/v/s.jar']},
                 {'path': 'mods/elsewhere.jar', 'hashes': {'sha1': '1' * 40}, 'downloads': ['https://example.com/e.jar']}]}
    downloads = {mr_url: jar, gh_url: tool, 'https://cdn.modrinth.com/data/x/versions/y/x.jar': b'x'}

    def fetch(url, dest, headers, progress):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(downloads[url])
    modrinth = fake_api({'/projects?ids=': [{'id': 'AANobbMI', 'title': 'Sodium', 'slug': 'sodium', 'project_type': 'mod'}],
                         '/versions?ids=': [{'id': 'OihdIimA', 'project_id': 'AANobbMI', 'version_number': '0.5.11'}]})
    with tempfile.TemporaryDirectory() as t, minecraft_pc(Path(t) / 'pc') as mc:
        t, fo, folder = Path(t), 'minecraft:prism:FO', mc['fo']
        pack = zip_of(t / 'Cozy.mrpack', {'modrinth.index.json': json.dumps(index), 'overrides/config/sodium.json': '{}',
                                           'overrides/options.txt': 'fov:90', 'client-overrides/run.exe': 'MZ'})
        with library_db(t, folders={fo: str(folder)}), mock.patch.object(ms, 'api', modrinth), \
                mock.patch.object(mi, 'fetch', fetch), mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()):
            r = wg.import_file(pack, fo)
            assert r['pack'] == 'Cozy Pack' and r['note'] == ''  # the instance is 1.20.1 Fabric too
            assert [(x['title'], x['version'], x['state']) for x in r['rows']] == [
                ('Sodium', '0.5.11', 'new'), ('tool', sha(tool, 'sha1')[:8], 'new'), ('mods/elsewhere.jar', '', 'cannot')]
            assert wg.Api().lib_import_go(wg.TOKEN) == {'ok': True, 'steps': 0}
            job = wg.JOBS[-1]
            wg.run_web_job(job)
            assert job['state'] == 'done', job['msg']
            assert files_under(folder) == ['config/sodium.json', 'mods/sodium.jar', 'mods/tool.jar', 'options.txt']
            rec = mi.installed(folder)['modrinth:AANobbMI']  # update checks look for 1.20.1 Fabric versions
            assert rec['version'] == '0.5.11' and rec['ref']['loaders'] == ['fabric'] and rec['ref']['game_versions'] == ['1.20.1']
            bad = {'key': 'modrinth:x', 'title': 'X', 'version': '1', 'url': 'https://cdn.modrinth.com/data/x/versions/y/x.jar',
                   'filename': 'x.jar', 'place': 'mods/x.jar', 'sha1': '0' * 40}
            try:  # not the file the pack lists: nothing goes in
                mi.install_package(folder, {'game': fo}, bad, new_job(id=7), lambda m: None)
                raise AssertionError('a file with another hash went in')
            except RuntimeError as e:
                assert 'sha1 differs' in str(e) and not (folder / 'mods/x.jar').exists()
            sneaky = zip_of(t / 'Sneaky.mrpack', {'modrinth.index.json': json.dumps(
                {**index, 'files': [{**index['files'][0], 'path': '../../evil.jar'}]})})
            try:
                wg.import_file(sneaky, fo)
                raise AssertionError('a path outside the instance got through')
            except wg.Refused as e:
                assert 'unsafe path' in str(e)
            try:  # a pack goes into a Minecraft instance
                wg.import_file(pack, 'nexus:skyrimspecialedition')
                raise AssertionError('a modpack went into another game')
            except wg.Refused as e:
                assert 'Minecraft modpack' in str(e)


def test_curseforge_packs_and_r2modman_profiles_and_codes():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        manifest = {'manifestType': 'minecraftModpack', 'name': 'CF Pack', 'overrides': 'overrides',
                    'minecraft': {'version': '1.20.1', 'modLoaders': [{'id': 'forge-47.2.0', 'primary': True}]},
                    'files': [{'projectID': 238222, 'fileID': 4712866, 'required': True},
                              {'projectID': 1, 'fileID': 2, 'required': False}]}
        cf = zip_of(t / 'cf.zip', {'manifest.json': json.dumps(manifest), 'overrides/config/jei.toml': 'x'})
        try:
            packs.read(cf, {})
            raise AssertionError('a CurseForge pack went on without a key')
        except ms.NeedKey as e:
            assert e.args[0] == 'curseforge'
        pages = {'/mods/files': {'data': [{'id': 4712866, 'modId': 238222, 'displayName': 'jei-15.2.0.27', 'fileName': 'jei.jar',
                                           'fileLength': 10, 'downloadUrl': 'https://edge.forgecdn.net/files/4712/866/jei.jar',
                                           'hashes': [{'value': 'AB' * 20, 'algo': 1}, {'value': 'cd' * 16, 'algo': 2}]}]},
                 '/mods': {'data': [{'id': 238222, 'name': 'Just Enough Items', 'classId': 6,
                                     'links': {'websiteUrl': 'https://www.curseforge.com/minecraft/mc-mods/jei'}}]}}
        with mock.patch.object(ms, 'api', fake_api(pages)):
            pack = packs.read(cf, {'curseforge': 'k'})
        pkg = pack['mods'][0]['pkg']
        assert (pack['name'], pack['mc'], pack['loader'], pack['files']) == ('CF Pack', '1.20.1', 'forge', 1)
        assert (pkg['key'], pkg['title'], pkg['sha1'], pkg['headers']) == ('curseforge:238222', 'Just Enough Items', 'ab' * 20,
                                                                           {'x-api-key': 'k'})
        assert pkg['ref']['versions'] == ['1.20.1'] and pkg['ref']['loader'] == 1 and len(pack['mods']) == 1  # required only

        r2x = ('profileName: Lethal Fun\nmods:\n  - name: BepInEx-BepInExPack\n    version:\n      major: 5\n      minor: 4\n'
               '      patch: 2100\n    enabled: true\n  - name: notnotnotswipez-MoreCompany\n    version:\n      major: 1\n'
               '      minor: 9\n      patch: 1\n    enabled: false\n')  # as r2modman writes it
        mods = [{'name': 'BepInEx-BepInExPack', 'enabled': True, 'version': '5.4.2100'},
                {'name': 'notnotnotswipez-MoreCompany', 'enabled': False, 'version': '1.9.1'}]
        assert packs.r2x_read(r2x) == ('Lethal Fun', mods)
        make(t, 'cfg/BepInEx.cfg')
        data = packs.r2z('Lethal Fun', [(m['name'], m['version'], m['enabled']) for m in mods], t / 'cfg')
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            assert sorted(z.namelist()) == ['config/BepInEx.cfg', 'export.r2x']
            assert packs.r2x_read(z.read('export.r2x').decode()) == ('Lethal Fun', mods)
        code = '0a1b2c3d-1111-2222-3333-444455556666'
        with mock.patch.object(ms, 'http', return_value=json.dumps({'key': code})) as h:
            assert packs.share(data) == code
        url, headers, body = h.call_args.args
        assert url == 'https://thunderstore.io/api/experimental/legacyprofile/create/'
        assert body.startswith(b'#r2modman\n') and base64.b64decode(body[10:]) == data
        with mock.patch.object(ms, 'http', return_value='#r2modman\n' + base64.b64encode(data).decode()) as h:
            assert packs.fetch_code(code) == data
        assert h.call_args.args[0] == f'https://thunderstore.io/api/experimental/legacyprofile/get/{code}/'

        game, folder = 'thunderstore:lethal-company', t / 'LC'
        folder.mkdir()
        ts = {game: {'loader': 'bepinex', 'profile': 'Default'}}
        with library_db(t, folders={game: str(folder)}, ts=ts), mock.patch.object(wg, 'PROFILES', t / 'profiles'), \
                mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()), \
                mock.patch.object(ms, 'http', return_value='#r2modman\n' + base64.b64encode(data).decode()):
            r = wg.Api().lib_import_code(wg.TOKEN, game, code)
            assert r['pack'] == 'Lethal Fun' and r['note'] == 'It goes into a new profile, Lethal Fun, used from now on.'
            assert [x['state'] for x in r['rows']] == ['new', 'disabled']
            assert wg.Api().lib_import_go(wg.TOKEN) == {'ok': True, 'steps': 0}
            assert wg.SETTINGS['ts'][game]['profile'] == 'Lethal Fun'
            mod_job, files_job = wg.JOBS
            assert mod_job['ref'] == {'source': 'thunderstore', 'ns': 'BepInEx', 'name': 'BepInExPack', 'version': '5.4.2100',
                                      'community': 'lethal-company'}
            wg.run_web_job(files_job)
            assert files_job['state'] == 'done', files_job['msg']
            assert files_under(t / 'profiles/lethal-company/Lethal Fun') == ['BepInEx/config/BepInEx.cfg']
            assert 'letters, digits' in wg.Api().lib_import_code(wg.TOKEN, game, 'not a code!')['error']


def test_mrpack_export_lists_what_it_cannot_share():
    from test_games import minecraft_pc
    with tempfile.TemporaryDirectory() as t, minecraft_pc(Path(t) / 'pc') as mc:
        t, fo, folder = Path(t), 'minecraft:prism:FO', mc['fo']
        make(t, 'src')
        with library_db(t, folders={fo: str(folder)}, keys={'curseforge': 'k'}):
            mi.put(folder, {'key': 'modrinth:AANobbMI', 'title': 'Sodium', 'version': '0.5.11', 'ref': {
                'source': 'modrinth', 'project': 'AANobbMI', 'version': 'OihdIimA'}}, [(t / 'src', 'mods/sodium.jar', True)])
            mi.put(folder, {'key': 'curseforge:1', 'title': 'Shared', 'version': '1', 'ref': {'source': 'curseforge', 'mod': '1'}},
                   [(t / 'src', 'mods/shared.jar', True)])
            mi.put(folder, {'key': 'curseforge:2', 'title': 'Kept', 'version': '1', 'ref': {'source': 'curseforge', 'mod': '2'}},
                   [(t / 'src', 'mods/kept.jar', True)])
            pages = {'/versions?ids=': [{'id': 'OihdIimA', 'files': [{'primary': True, 'url': 'https://cdn.modrinth.com/s.jar',
                                                                      'filename': 'sodium.jar', 'size': 3,
                                                                      'hashes': {'sha1': '1' * 40, 'sha512': '5' * 128}}]}],
                     '/mods': {'data': [{'id': 1, 'allowModDistribution': True}, {'id': 2, 'allowModDistribution': False}]}}
            with mock.patch.object(ms, 'api', fake_api(pages)):
                r = wg.export_mrpack(fo, folder, t / 'FO.mrpack')
            assert r == {'ok': True, 'count': 2, 'missing': ['Kept']}
            with zipfile.ZipFile(t / 'FO.mrpack') as z:
                index = json.loads(z.read('modrinth.index.json'))
                assert sorted(z.namelist()) == ['modrinth.index.json', 'overrides/mods/shared.jar']
            assert index['dependencies'] == {'minecraft': '1.20.1', 'fabric-loader': '0.15.11'} and index['name'] == 'FO'
            assert index['files'] == [{'path': 'mods/sodium.jar', 'hashes': {'sha1': '1' * 40, 'sha512': '5' * 128},
                                       'downloads': ['https://cdn.modrinth.com/s.jar'], 'fileSize': 3,
                                       'env': {'client': 'required', 'server': 'required'}}]
            assert packs.read(t / 'FO.mrpack', {})['mods'][0]['key'] == 'mrpack:mods/sodium.jar'  # it reads back


# ---- Find mods: one search on the sites that have the game ----

def fake_quick(pages, calls):
    def quick(url, headers=None):
        calls.append((url, headers))
        for part, data in pages.items():
            if part in url:
                if isinstance(data, Exception):
                    raise data
                return data
        raise AssertionError('unexpected request ' + url)
    return quick


def query_of(calls, part):
    url, headers = next((u, h) for u, h in calls if part in u)
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}, headers


def test_find_mods_searches_each_site_that_has_the_game():
    schema = {'games': {'lethal-company': {'meta': {'displayName': 'Lethal Company'},
                                           'distributions': [{'platform': 'steam', 'identifier': '1966720'}]}}}
    pages = {'/cyberstorm/listing/lethal-company/': {'results': [
                 {'namespace': 'notnotnotswipez', 'name': 'MoreCompany', 'description': 'More players', 'download_count': 27230607,
                  'icon_url': 'https://gcdn.thunderstore.io/i.png'}]},
             '_sModelName=Game': {'_aRecords': [{'_idRow': 6280, '_sName': 'Lethal League'}, {'_idRow': 19344, '_sName': 'Lethal Company'}]},
             '_sModelName=Mod': {'_aRecords': [{'_idRow': 5, '_sName': 'Suit', '_sProfileUrl': 'https://gamebanana.com/mods/5',
                                                '_nViewCount': 9908, '_bHasFiles': True, '_aSubmitter': {'_sName': 'Cy'}},
                                               {'_idRow': 6, '_sName': 'Only a page', '_bHasFiles': False}]}}
    calls = []
    with tempfile.TemporaryDirectory() as t, library_db(Path(t), names={'1966720': 'Lethal Company'}), \
            mock.patch.dict(ms.SCHEMA, schema, clear=True), mock.patch.dict(ms.FIND_IDS, clear=True), \
            mock.patch.object(ms, 'quick', fake_quick(pages, calls)), mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()):
        r = wg.Api().lib_find(wg.TOKEN, '1966720', '  more   company ')  # a Steam game: the sites that know it by name
        ts, gb = r['groups']  # CurseForge and mod.io need keys to tell whether they have it: left out
        assert (ts['name'], gb['name'], r['fits']) == ('Thunderstore', 'GameBanana', '')
        assert ts['results'] == [{'key': 'thunderstore:notnotnotswipez-MoreCompany', 'title': 'MoreCompany', 'author': 'notnotnotswipez',
                                  'summary': 'More players', 'stat': '27,230,607 downloads', 'icon': 'https://gcdn.thunderstore.io/i.png',
                                  'page': 'https://thunderstore.io/c/lethal-company/p/notnotnotswipez/MoreCompany/',
                                  'installed': False}]
        assert [(x['title'], x['stat']) for x in gb['results']] == [('Suit', '9,908 views')]  # one with files only
        assert query_of(calls, '_sModelName=Mod')[0]['_idGameRow'] == '19344'
        assert query_of(calls, 'cyberstorm')[0]['q'] == 'more company'
        assert wg.Api().lib_find_get(wg.TOKEN, '1966720', 'thunderstore', 'thunderstore:notnotnotswipez-MoreCompany') == {'ok': True}
        assert wg.JOBS[-1]['ref'] == {'source': 'thunderstore', 'ns': 'notnotnotswipez', 'name': 'MoreCompany',
                                      'community': 'lethal-company'}
        assert 'Search again' in wg.Api().lib_find_get(wg.TOKEN, '1966720', 'gamebanana', 'gamebanana:6')['error']
        assert 'two letters' in wg.Api().lib_find(wg.TOKEN, '1966720', 'm')['error']
        n = len(calls)  # the game's ids on other sites are looked up once
        wg.Api().lib_find(wg.TOKEN, '1966720', 'suit')
        assert len(calls) == n + 2
        assert ms.search('x', 'curseforge:sims4', 'The Sims 4', {}) == [  # its own site: the key it needs
            {'site': 'curseforge', 'error': 'Set your CurseForge API key (on a CurseForge page, in the panel) to search it too.'}]


def test_find_mods_for_a_minecraft_instance_gets_what_fits():
    from test_games import minecraft_pc
    pages = {'/v2/search?': {'hits': [
                 {'project_id': 'AANobbMI', 'slug': 'sodium', 'title': 'Sodium', 'author': 'jellysquid3', 'description': 'Fast',
                  'downloads': 5, 'icon_url': 'https://cdn.modrinth.com/i.webp', 'project_type': 'mod'},
                 {'project_id': 'gvQqBUqZ', 'slug': 'lithium', 'title': 'Lithium', 'project_type': 'mod', 'downloads': 0}]},
             '/mods/search?': {'data': [{'id': 238222, 'name': 'Just Enough Items', 'summary': 'View items', 'downloadCount': 3,
                                         'authors': [{'name': 'mezz'}], 'logo': {'thumbnailUrl': 'https://media.forgecdn.net/j.png'},
                                         'links': {'websiteUrl': 'https://www.curseforge.com/minecraft/mc-mods/jei'}}]}}
    calls = []
    with tempfile.TemporaryDirectory() as t, minecraft_pc(Path(t) / 'pc') as mc:
        t, fo, folder = Path(t), 'minecraft:prism:FO', mc['fo']
        make(t, 'src')
        with library_db(t, folders={fo: str(folder)}, keys={'curseforge': 'k'}), mock.patch.object(ms, 'quick', fake_quick(pages, calls)), \
                mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()):
            mi.put(folder, {'key': 'modrinth:AANobbMI', 'title': 'Sodium', 'version': '1'}, [(t / 'src', 'mods/sodium.jar', True)])
            r = wg.Api().lib_find(wg.TOKEN, fo, 'perf')
            assert r['fits'] == '1.20.1 Fabric'
            assert [(g['name'], [(x['title'], x['installed']) for x in g['results']]) for g in r['groups']] == [
                ('Modrinth', [('Sodium', True), ('Lithium', False)]), ('CurseForge', [('Just Enough Items', False)])]
            assert r['groups'][0]['results'][1]['page'] == 'https://modrinth.com/mod/lithium'
            assert json.loads(query_of(calls, '/v2/search')[0]['facets']) == [['project_type:mod'], ['versions:1.20.1'],
                                                                               ['categories:fabric']]
            q, headers = query_of(calls, '/mods/search')
            assert (q['gameId'], q['classId'], q['gameVersion'], q['modLoaderType'], headers) == ('432', '6', '1.20.1', '4',
                                                                                                  {'x-api-key': 'k'})
            assert wg.Api().lib_find_get(wg.TOKEN, fo, 'curseforge', 'curseforge:238222') == {'ok': True}
            job, seen = wg.JOBS[-1], []
            assert (job['ref'], job['mc']) == ({'source': 'curseforge', 'mod': '238222'}, fo)  # no question which instance

            def resolve(ref, keys, want=None):
                seen.append(want)
                if want:
                    raise RuntimeError('planned with the instance')
                return {'game': 'minecraft', 'game_name': 'Minecraft', 'title': 'JEI', 'steps': [],
                        'packages': [{'key': 'curseforge:238222', 'kind': 'mod'}]}
            with mock.patch.object(ms, 'resolve', resolve):
                try:
                    wg.run_web_job(job)
                except RuntimeError:
                    pass
            assert seen == [None, {'version': '1.20.1', 'loader': 'fabric', 'refit': True}]  # a search names no file: what fits
            wg.SETTINGS['keys'].clear()
            pages['/v2/search?'] = OSError('timed out')
            groups = wg.Api().lib_find(wg.TOKEN, fo, 'perf')['groups']
            assert groups == [{'site': 'modrinth', 'error': 'Modrinth did not answer: timed out', 'name': 'Modrinth'},
                              {'site': 'curseforge', 'name': 'CurseForge',
                               'error': 'Set your CurseForge API key (on a CurseForge page, in the panel) to search it too.'}]


# ---- Nexus Mods collections ----

COLLECTION = {'data': {'collectionRevision': {
    'collection': {'name': 'Great Cities', 'game': {'domainName': 'skyrimspecialedition', 'name': 'Skyrim Special Edition'}},
    'externalResources': [{'name': 'SKSE', 'optional': False, 'resourceUrl': 'https://skse.silverlock.org/'},
                          {'name': 'A guide', 'optional': True, 'resourceUrl': 'https://example.com/'}],
    'modFiles': [{'optional': False, 'file': {'fileId': 232153, 'version': '2.1', 'uri': 'Karthwasten-37471-2-1.7z',
                                              'sizeInBytes': '3609261', 'mod': {'modId': 37471, 'name': 'Karthwasten',
                                                                                'game': {'domainName': 'skyrimspecialedition'}}}},
                 {'optional': True, 'file': {'fileId': 1, 'version': '1', 'uri': 'x.7z', 'sizeInBytes': '1',
                                             'mod': {'modId': 2, 'name': 'Optional', 'game': {'domainName': 'skyrimspecialedition'}}}},
                 {'optional': False, 'file': {'fileId': 232146, 'version': '', 'uri': 'Mixwater-37414.7z', 'sizeInBytes': None,
                                              'mod': {'modId': 37414, 'name': 'Mixwater', 'game': {'domainName': 'skyrimspecialedition'}}}}]}}}


def test_nexus_collections_download_for_premium_and_list_steps_for_free():
    link = ms.find('nxm://skyrimspecialedition/collections/rqhcxy/revisions/3')
    assert link == {'source': 'nexus', 'game': 'skyrimspecialedition', 'collection': 'rqhcxy', 'revision': '3', 'key': '',
                    'expires': ''}
    page = 'https://www.nexusmods.com/games/skyrimspecialedition/collections/rqhcxy'
    assert ms.match(ms.PAGES, page) == {'source': 'nexus', 'game': 'skyrimspecialedition', 'collection': 'rqhcxy'}
    assert ms.find('nxm://skyrimspecialedition/mods/37471/files/232153?key=a&expires=1', page)['mod'] == '37471'  # one mod
    pages = {'/v1/users/validate.json': {'is_premium': True}, '/v2/graphql': COLLECTION,
             'download_link.json': [{'URI': 'https://cf-files.nexus-cdn.com/x.7z'}]}
    with mock.patch.object(ms, 'api', fake_api(pages)) as api, mock.patch.dict(ms.PREMIUM, clear=True):
        plan = ms.resolve(link, {'nexus': 'k'})
    assert (plan['game'], plan['title'], plan['collection']) == ('nexus:skyrimspecialedition', 'Great Cities (collection)', True)
    assert [(p['key'], p['version'], p['size'], p['ref']['file']) for p in plan['packages']] == [
        ('nexus:skyrimspecialedition:37471', '2.1', 3609261, '232153'), ('nexus:skyrimspecialedition:37414', '232146', 0, '232146')]
    assert plan['steps'] == [{'text': 'The collection needs SKSE (not on Nexus Mods)', 'url': 'https://skse.silverlock.org/'}]
    pages['/v1/users/validate.json'] = {'is_premium': False}
    with tempfile.TemporaryDirectory() as t, mock.patch.object(ms, 'api', fake_api(pages)), mock.patch.dict(ms.PREMIUM, clear=True):
        t = Path(t)
        (t / 'game').mkdir()
        with library_db(t, folders={'nexus:skyrimspecialedition': str(t / 'game')}, keys={'nexus': 'k'}), \
                mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()):
            wg.web_job(link)
            job = wg.JOBS[-1]
            wg.run_web_job(job)
            wg.keep(job)
            assert (job['state'], job['msg'], job['plan']['packages']) == ('done', 'Nothing installed: see the steps below', [])
            assert [(s['text'], s['url'], s.get('key')) for s in wg.TODO['nexus:skyrimspecialedition']] == [
                ('Karthwasten, from the collection: on its page, click "Mod manager download"',
                 'https://www.nexusmods.com/skyrimspecialedition/mods/37471?tab=files&file_id=232153', 'nexus:skyrimspecialedition:37471'),
                ('Mixwater, from the collection: on its page, click "Mod manager download"',
                 'https://www.nexusmods.com/skyrimspecialedition/mods/37414?tab=files&file_id=232146', 'nexus:skyrimspecialedition:37414'),
                ('The collection needs SKSE (not on Nexus Mods)', 'https://skse.silverlock.org/', None)]
            pages['/v1/users/validate.json'] = {'is_premium': True}
            ms.PREMIUM.clear()
            installed = []
            with mock.patch.object(mi, 'install_package', lambda folder, plan, pkg, job, say: installed.append(pkg) or True):
                wg.web_job(link)
                job = wg.JOBS[-1]
                wg.run_web_job(job)
            assert job['state'] == 'done' and [p['title'] for p in installed] == ['Karthwasten', 'Mixwater']
            assert not any('required_by' in p for p in installed)  # a collection's mods are not each other's requirements


# ---- the Library: remove, files taken from other mods, required mods, turn off and on, update checks ----

def fake_recycle(paths):
    """The Recycle Bin, faked: a file whose name starts with locked is in use."""
    failed = {}
    for p in paths:
        if Path(p).name.startswith('locked'):
            failed[p] = 'it is in use'
        elif Path(p).is_dir():
            shutil.rmtree(p)
        else:
            Path(p).unlink()
    return failed


@contextlib.contextmanager
def library_db(t, **settings):
    """temp_db, the turned-off folder, a fake Recycle Bin and the app's settings and lists: the user's are untouched."""
    with contextlib.ExitStack() as stack:
        for p in temp_db(t) + [mock.patch.object(mi, 'OFF', t / 'off'), mock.patch.object(mi, 'recycle', fake_recycle),
                               mock.patch.object(wg, 'JOBS', []), mock.patch.object(wg, 'TODO', {}),
                               mock.patch.object(wg, 'TODO_FILE', t / 'todo.json'),
                               mock.patch.object(wg, 'CHECK', {'game': '', 'done': 0, 'total': 0}),
                               mock.patch.object(wg, 'save_settings', lambda: None),
                               mock.patch.object(wg, 'CHECKED', {}),
                               mock.patch.object(wg, 'check_soon', lambda game, folder: None),
                               mock.patch.dict(wg.SETTINGS, {'folders': {}, 'keys': {}, 'names': {}, **settings})]:
            stack.enter_context(p)
        yield


def test_remove_puts_game_files_back_and_leaves_other_mods():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        with library_db(t):
            game, src = t / 'game', t / 'src'
            make(src, 'a', 'b', 'c')
            make(game, 'Data/Skyrim.esm')
            mi.put(game, {'key': 'x:a', 'title': 'A', 'version': '1'},
                   [(src / 'a', 'Data/Skyrim.esm', True), (src / 'a', 'Data/A/deep/a.esp', True)])
            mi.put(game, {'key': 'x:b', 'title': 'B', 'version': '1'}, [(src / 'b', 'Data/b.esp', True)])
            assert mi.remove(game, ['x:nope']) == {'removed': 0, 'restored': 0, 'failed': []}  # no such mod there
            assert mi.remove(game, ['x:a']) == {'removed': 2, 'restored': 1, 'failed': []}
            assert (game / 'Data/Skyrim.esm').read_text() == 'Data/Skyrim.esm'  # the game's own file is back
            assert files_under(game) == ['Data/Skyrim.esm', 'Data/b.esp']  # Data/A/deep went, Data stays
            assert list(mi.installed(game)) == ['x:b'] and files_under(t / 'game.wsg-staging') == ['x_b/Data/b.esp']
            mi.put(game, {'key': 'x:c', 'title': 'C', 'version': '1'},
                   [(src / 'c', 'Data/c.dll', True), (src / 'c', 'Data/c.esp', True)])
            with open(game / 'Data/c.esp'):  # the running game holds c.esp
                r = mi.remove(game, ['x:c'])
            assert r == {'removed': 0, 'restored': 0, 'failed': [('C', 'Data/c.esp is in use (is the game running?)')]}
            assert files_under(game) == ['Data/Skyrim.esm', 'Data/b.esp', 'Data/c.dll', 'Data/c.esp']  # all or nothing
            assert os.path.samefile(game / 'Data/c.dll', t / 'game.wsg-staging/x_c/Data/c.dll')  # linked in again
            assert mi.remove(game, ['x:c'])['removed'] == 2 and list(mi.installed(game)) == ['x:b']  # a later Remove


def test_a_mod_installed_over_another_gives_its_files_back():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        with library_db(t):
            game, src = t / 'game', t / 'src'
            make(src, 'a', 'b')
            mi.put(game, {'key': 'x:b', 'title': 'B', 'version': '1'},
                   [(src / 'b', 'Data/b.esp', True), (src / 'b', 'Data/shared.esp', True)])
            a, files = {'key': 'x:a', 'title': 'A', 'version': '1'}, [(src / 'a', 'Data/shared.esp', True)]
            mi.put(game, a, files, over=[k for k, _ in mi.clashes(game, a, files)])  # the user's "Install anyway"
            rec = mi.installed(game)
            assert rec['x:a']['took'] == {'Data/shared.esp': 'x:b'} and rec['x:a']['over'] == ['x:b']
            assert mi.installed(game) is rec  # read once, until the file changes
            rows = {r['key']: r for r in wg.site_rows(SKYRIM, game)}
            assert 'Replaces files of B' in rows['x:a']['notes'] and 'Some files replaced by A' in rows['x:b']['notes']
            assert rows['x:b']['status'] == 'replaced'
            mi.remove(game, ['x:a'])
            assert 'Data/shared.esp' in mi.installed(game)['x:b']['files']  # B has its own copy back, from staging
            assert (game / 'Data/shared.esp').read_text() == 'b' and wg.site_rows(SKYRIM, game)[0]['status'] == 'ok'


def test_required_mods_remember_every_mod_that_needs_them():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / 'mc').mkdir()

        def jar(key, **extra):  # a Modrinth package whose file the site's own download fetched
            name = key.split(':')[1] + '.jar'
            make(t / 'dl', name)
            return {'key': key, 'title': name, 'version': '1', 'filename': name, 'kind': 'mod',
                    'path': str(t / 'dl' / name), **extra}

        with library_db(t, folders={'minecraft': str(t / 'mc')}):
            for n, pkgs in enumerate(([jar('modrinth:api'), jar('modrinth:lib'), jar('modrinth:one')],
                                      [jar('modrinth:api', path=None, url='https://cdn/api.jar'), jar('modrinth:two')])):
                plan = {'game': 'minecraft', 'game_name': 'Minecraft', 'title': 'x', 'steps': [], 'packages': pkgs}
                job = new_job(id=n, source='modrinth', ref={}, title='', state='queued', msg='', items=[], new=0,
                              ask=None, game='')
                with mock.patch.object(ms, 'resolve', return_value=plan):
                    wg.run_web_job(job)
                assert job['state'] == 'done', job['msg']
            mods = mi.installed(t / 'mc')
            assert mods['modrinth:lib']['required_by'] == ['modrinth:one'] and 'required_by' not in mods['modrinth:one']
            assert mods['modrinth:api']['required_by'] == ['modrinth:one', 'modrinth:two']  # installed once, needed twice


def test_plugins_go_on_in_the_games_own_list():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        game, key = t / 'Skyrim', f'{SKYRIM}:1'
        listed = Path(os.environ['LOCALAPPDATA'], 'Skyrim Special Edition', 'plugins.txt')
        listed.unlink(missing_ok=True)  # another test's
        with library_db(t, folders={SKYRIM: str(game)}), mock.patch.object(wg, 'JOBS', []):
            make(game, 'SkyrimSE.exe', 'Data/Skyrim.esm')

            def install(n, files):
                plan = {'game': SKYRIM, 'title': n, 'steps': [], 'packages': [
                    {'key': f'{SKYRIM}:{n}', 'title': n, 'version': '1', 'filename': f'{n}.zip',
                     'path': str(zip_of(t / f'{n}.zip', files))}]}
                job = {'id': n, 'source': 'nexus', 'ref': {}, 'title': n, 'state': 'queued', 'msg': '', 'items': [],
                       'done_keys': [], 'new': 0, 'steps': [], 'ask': None, 'plan': plan, 'game': SKYRIM, 'force': None,
                       'fomod': {}}
                wg.run_web_job(job)
                assert job['state'] == 'done', job['msg']

            install(1, {'A.esp': 'a', 'A - Textures.bsa': 't'})
            [step] = wg.todo(SKYRIM)  # no list yet: the step to do it by hand waits, and says why
            assert 'has not made its list of mods yet' in step['text'] and step['pending'] == {'A.esp': True}
            listed.parent.mkdir(parents=True)
            listed.write_bytes(b'# a comment\r\n*Theirs.esp\r\n')
            assert wg.library(SKYRIM)['todo'] == []  # the game made it: the Library adds the mod
            assert listed.read_bytes() == b'# a comment\r\n*Theirs.esp\r\n*A.esp\r\n'
            wg.turn(SKYRIM, game, [key], False)  # off: listed without its star
            assert listed.read_bytes() == b'# a comment\r\n*Theirs.esp\r\nA.esp\r\n'
            listed.write_bytes(b'*A.esp\r\n# the user moved it up\r\n*Theirs.esp\r\n')
            wg.turn(SKYRIM, game, [key], True)
            assert listed.read_bytes() == b'*A.esp\r\n# the user moved it up\r\n*Theirs.esp\r\n'  # its place kept
            install(2, {'B.esp': 'b'})
            assert listed.read_bytes().endswith(b'*Theirs.esp\r\n*B.esp\r\n')
            install(2, {'B.esp': 'b', 'C.esp': 'c'})  # an update with one more plugin
            assert listed.read_bytes().endswith(b'*Theirs.esp\r\n*B.esp\r\n*C.esp\r\n')
            wg.Api().lib_remove(wg.TOKEN, SKYRIM, [key, f'{SKYRIM}:2'])
            assert listed.read_bytes() == b'# the user moved it up\r\n*Theirs.esp\r\n'
            assert [p.read_bytes() for p in (t / 'backups' / 'lists').iterdir()] == [b'# a comment\r\n*Theirs.esp\r\n']
            (game / 'Data' / '__folder_managed_by_vortex').write_text('')
            install(3, {'D.esp': 'd'})
            [step] = wg.todo(SKYRIM)
            assert step['text'].endswith('The app could not do it: Vortex manages this game, so its list of mods is in Vortex.')
            assert listed.read_bytes() == b'# the user moved it up\r\n*Theirs.esp\r\n'


def test_fomod_conditions_read_the_game():
    with tempfile.TemporaryDirectory() as t:
        game = Path(t) / 'game'
        make(game, 'Data/Dawnguard.esm', 'Data/On.esp', 'Data/Off.esp', 'Data/SKSE/x.dll')
        listed = Path(os.environ['LOCALAPPDATA'], 'Skyrim Special Edition', 'plugins.txt')
        listed.unlink(missing_ok=True)  # another test's
        fomod = {'base': game / 'Data', 'folder': game, 'rule': mi.rule_for(SKYRIM)}
        seen = mi.Seen(fomod)
        assert seen.file('On.esp', 'Active') and seen.file('On.esp', 'Inactive')  # no list yet: taken as met, noted
        assert fomod['unknown'] == ['whether On.esp is active', 'whether On.esp is inactive']
        listed.parent.mkdir(parents=True, exist_ok=True)
        listed.write_bytes(b'*On.esp\r\nOff.esp\r\n')
        seen, fomod['unknown'] = mi.Seen(fomod), []
        assert seen.file('On.esp', 'Active') and not seen.file('On.esp', 'Inactive')
        assert seen.file('Off.esp', 'Inactive') and not seen.file('off.ESP', 'Active')
        assert seen.file('Dawnguard.esm', 'Active')  # the game turns it on by itself
        assert seen.file('Gone.esp', 'Missing') and not seen.file('Gone.esp', 'Active') and not seen.file('On.esp', 'Missing')
        assert seen.file('SKSE\\x.dll', 'Active') and not seen.file('SKSE/x.dll', 'Inactive')  # not a plugin: there is on
        assert fomod['unknown'] == []
        v = mi.file_version(sys.executable)  # python.exe has a file version
        assert v and v[:2] == sys.version_info[:2] and mi.file_version(Path(t) / 'none.exe') is None
        shutil.copy(sys.executable, game / 'SkyrimSE.exe')
        assert seen.version('game', '3.0') and not seen.version('game', f'{v[0]}.{v[1] + 1}')
        assert seen.version('se', '2.0.20') and fomod['unknown'] == ["the script extender's version"]  # no loader
        shutil.copy(sys.executable, game / 'skse64_loader.exe')
        assert not mi.Seen(fomod).version('se', '99') and mi.Seen(fomod).version('se', '1.5')
        cond = mi._cond(mi.ET.fromstring('<dependencies><fileDependency file="Off.esp" state="Active"/>'
                                         '<gameDependency version="1.0"/><fommDependency version="9.0"/></dependencies>'))
        assert not mi.met(cond, {}, seen) and mi.met(cond, {}, lambda rel: True)  # a plain check: plugins count as on
        listed.unlink()


def test_turn_off_puts_game_files_back_and_on_asks_about_new_clashes():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        with library_db(t):
            game, src, parked = t / 'game', t / 'src', t / 'game.wsg-staging' / mi.safe('x:a')
            make(src, 'a', 'b')
            make(game, 'Data/Skyrim.esm')
            mi.put(game, {'key': 'x:a', 'title': 'A', 'version': '1'},
                   [(src / 'a', 'Data/Skyrim.esm', True), (src / 'a', 'Data/A/a.esp', True)])
            (game / 'Data/A/a.esp').unlink()
            (game / 'Data/A/a.esp').write_text('the user changed it')  # a new file, not the staged one: it is binned
            with mock.patch.object(mi, 'recycle', side_effect=fake_recycle) as binned:
                assert mi.turn_off(game, ['x:a']) == []
            assert binned.call_args.args[0] == [game / 'Data/A/a.esp']
            assert files_under(game) == ['Data/Skyrim.esm'] and (game / 'Data/Skyrim.esm').read_text() == 'Data/Skyrim.esm'
            assert files_under(parked) == ['Data/A/a.esp', 'Data/Skyrim.esm']  # beside the game folder, out of its sight
            assert (parked / 'Data/A/a.esp').read_text() == 'a'  # the mod's own copy is kept
            mi.put(game, {'key': 'x:b', 'title': 'B', 'version': '1'}, [(src / 'b', 'Data/A/a.esp', True)])  # meanwhile
            assert mi.turn_on(game, ['x:a']) == {'asks': ['A overwrites 1 file of B, like Data/A/a.esp'], 'failed': []}
            assert mi.installed(game)['x:a']['off']  # it asked first: still off
            assert mi.turn_on(game, ['x:a'], force=True) == {'asks': [], 'failed': []}
            assert (game / 'Data/A/a.esp').read_text() == 'a' and (game / 'Data/Skyrim.esm').read_text() == 'a'
            assert (mi.backup_dir(game) / 'Data/Skyrim.esm').read_text() == 'Data/Skyrim.esm'  # backed up again
            rec = mi.installed(game)['x:a']
            assert 'off' not in rec and rec['files'] == ['Data/A/a.esp', 'Data/Skyrim.esm']
            assert rec['took'] == {'Data/A/a.esp': 'x:b'} and os.path.samefile(parked / 'Data/A/a.esp', game / 'Data/A/a.esp')
            mc = t / 'mc'  # Minecraft: a jar is turned off by its name, as the Modrinth App does
            mi.put(mc, {'key': 'modrinth:m', 'title': 'M', 'version': '1'}, [(src / 'a', 'mods/m.jar', True)])
            mi.turn_off(mc, ['modrinth:m'], 'minecraft')
            assert files_under(mc) == ['mods/m.jar.disabled']
            mi.turn_on(mc, ['modrinth:m'])
            assert files_under(mc) == ['mods/m.jar']


def test_a_mod_is_copied_where_a_hardlink_cannot_go():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        with library_db(t), mock.patch.object(os, 'link', side_effect=OSError('another drive, or FAT32')):
            game, src, home = t / 'game', t / 'src', t / 'game.wsg-staging' / 'x_a'
            make(src, 'a')
            mi.put(game, {'key': 'x:a', 'title': 'A', 'version': '1'}, [(src / 'a', 'Data/a.esp', True)])
            assert mi.installed(game)['x:a']['deploy'] == 'copy' and (game / 'Data/a.esp').read_text() == 'a'
            assert not os.path.samefile(home / 'Data/a.esp', game / 'Data/a.esp')
            with mock.patch.object(mi, 'recycle', side_effect=fake_recycle) as binned:
                assert mi.turn_off(game, ['x:a']) == []
            assert binned.call_args.args[0] == [] and files_under(game) == []  # its own copy: deleted, not binned
            assert mi.turn_on(game, ['x:a'])['failed'] == [] and (game / 'Data/a.esp').read_text() == 'a'


def test_a_crash_while_moving_into_staging_is_finished_at_the_next_start():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        with library_db(t):
            game, home, real, moved = t / 'game', t / 'game.wsg-staging' / 'x_a', mi.move_to, []
            make(game, 'Data/a.esp', 'Data/b.esp')
            mi.write_json(mi.INSTALLED_FILE, {mi.fkey(game): {'x:a': {  # installed before staging
                'title': 'A', 'version': '1', 'files': ['Data/a.esp', 'Data/b.esp']}}})

            def killed(src, dst):  # the app is killed after the first move: its journal is left on the drive
                if moved:
                    shutil.copy(mi.JOURNAL, t / 'left.json')
                    raise SystemExit
                moved.append(dst)
                real(src, dst)

            with mock.patch.object(mi, 'move_to', killed):
                try:
                    mi.stage_all(game)
                except SystemExit:
                    pass
            shutil.copy(t / 'left.json', mi.JOURNAL)  # the drive as the app left it
            assert files_under(home) == ['Data/a.esp'] and files_under(game) == ['Data/b.esp']
            assert 'staged' not in mi.installed(game)['x:a']
            mi.replay()  # the next start
            assert not mi.JOURNAL.exists() and files_under(home) == files_under(game) == ['Data/a.esp', 'Data/b.esp']
            assert all(os.path.samefile(home / f, game / f) for f in ('Data/a.esp', 'Data/b.esp'))
            rec = mi.installed(game)['x:a']
            assert (rec['staged'], rec['deploy']) == (str(home), 'link') and 'off' not in rec


def test_a_file_changed_outside_the_app_shows_and_redeploy_puts_it_back():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        game, src, home = t / 'game', t / 'src', t / 'game.wsg-staging' / 'x_a'
        with library_db(t, folders={SKYRIM: str(game)}):
            make(src, 'a', 'b')
            mi.put(game, {'key': 'x:a', 'title': 'A', 'version': '1'},
                   [(src / 'a', 'Data/a.esp', True), (src / 'b', 'Data/b.esp', True)])
            assert wg.check_files(SKYRIM, game) == 0 and wg.site_rows(SKYRIM, game)[0]['status'] == 'ok'
            (game / 'Data/a.esp').unlink()
            (game / 'Data/a.esp').write_text('from a game update')  # as Verify integrity of game files would
            assert wg.check_files(SKYRIM, game) == 1
            row = wg.site_rows(SKYRIM, game)[0]
            assert row['status'] == 'changed' and row['redeploy'] and row['notes'][-1].startswith('1 file changed')
            api = wg.Api()
            with mock.patch.object(mi, 'recycle', side_effect=fake_recycle) as binned:
                assert api.lib_redeploy(wg.TOKEN, SKYRIM, 'x:a') == {'files': 1}
            assert binned.call_args.args[0] == [game / 'Data/a.esp']  # to the Recycle Bin, never deleted
            assert os.path.samefile(home / 'Data/a.esp', game / 'Data/a.esp') and wg.site_rows(SKYRIM, game)[0]['status'] == 'ok'
            (game / 'Data/b.esp').unlink()
            row = wg.site_rows(SKYRIM, game)[0]
            assert row['status'] == 'missing' and row['redeploy'] and 'Redeploy puts them back' in row['notes'][-1]
            assert api.lib_redeploy(wg.TOKEN, SKYRIM, 'x:a') == {'files': 1} and (game / 'Data/b.esp').read_text() == 'b'
            (game / 'Data/a.esp').unlink()
            (game / 'Data/a.esp').write_text('again')
            wg.check_files(SKYRIM, game)
            mi.turn_off(game, ['x:a'])  # what was checked is stale once the mod's files are laid out anew
            assert api.lib_turn(wg.TOKEN, SKYRIM, ['x:a'], True)['failed'] == []
            assert wg.site_rows(SKYRIM, game)[0]['status'] == 'ok'


def test_the_user_picks_which_mod_wins_a_clash():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        game, src = t / 'game', t / 'src'
        with library_db(t, folders={SKYRIM: str(game)}):
            make(src, 'a', 'b')
            a, b = {'key': 'x:a', 'title': 'A', 'version': '1'}, {'key': 'x:b', 'title': 'B', 'version': '1'}
            files_a = [(src / 'a', 'Data/one.esp', True), (src / 'a', 'Data/two.esp', True)]
            files_b = [(src / 'b', 'Data/one.esp', True), (src / 'b', 'Data/two.esp', True)]
            mi.put(game, a, files_a)
            mi.put(game, b, files_b, over=['x:a'])  # B was installed over A: the game uses B's files
            api = wg.Api()
            assert api.lib_clashes(wg.TOKEN, SKYRIM, 'x:a')['files'] == [
                {'other': 'x:b', 'title': 'B', 'rel': f'Data/{n}.esp', 'winner': 'x:b'} for n in ('one', 'two')]
            assert api.lib_prefer(wg.TOKEN, SKYRIM, 'x:a', 'x:b', ['Data/one.esp']) == {'files': 1}  # one file
            assert [(game / f'Data/{n}.esp').read_text() for n in ('one', 'two')] == ['a', 'b']
            assert all(r['clash'] for r in wg.site_rows(SKYRIM, game))
            assert api.lib_prefer(wg.TOKEN, SKYRIM, 'x:a', 'x:b') == {'files': 1}  # the rest of the pair
            assert (game / 'Data/two.esp').read_text() == 'a' and mi.installed(game)['x:b']['files'] == []
            b2 = {**b, 'version': '2'}
            assert mi.clashes(game, b2, files_b) == []  # the user picked A's version: no question
            mi.put(game, b2, files_b)  # an update of B keeps the choice, and its files wait in staging
            assert [(game / f'Data/{n}.esp').read_text() for n in ('one', 'two')] == ['a', 'a']
            assert files_under(t / 'game.wsg-staging' / 'x_b') == ['Data/one.esp', 'Data/two.esp']
            assert api.lib_prefer(wg.TOKEN, SKYRIM, 'x:b', 'x:a') == {'files': 2}  # swapped back
            assert [(game / f'Data/{n}.esp').read_text() for n in ('one', 'two')] == ['b', 'b']
            assert mi.installed(game)['x:a']['files'] == [] and 'keep' not in mi.installed(game)['x:a']
            assert mi.clashes(game, {**a, 'version': '2'}, files_a) == []
            mi.put(game, {**a, 'version': '2'}, files_a)  # now an update of A keeps B's version
            assert [(game / f'Data/{n}.esp').read_text() for n in ('one', 'two')] == ['b', 'b']
            mi.remove(game, ['x:b'])  # A's own copies come back from its staging folder
            assert [(game / f'Data/{n}.esp').read_text() for n in ('one', 'two')] == ['a', 'a']
            assert 'error' in api.lib_prefer(wg.TOKEN, SKYRIM, 'x:a', 'x:a')


def test_update_check_skips_betas_for_a_release_install():
    pages = {'/project/p1/version?': [{'id': 'B3', 'version_number': '3.0-beta', 'version_type': 'beta'},  # newest first
                                      {'id': 'R2', 'version_number': '2.0', 'version_type': 'release'}]}
    ref = {'source': 'modrinth', 'project': 'p1', 'version': 'R1', 'loaders': ['fabric'], 'game_versions': ['1.21.1'],
           'channel': 'release'}
    with mock.patch.object(ms, 'api', fake_api(pages)):
        assert ms.latest(ref, {}) == {'version': '2.0', 'ref': {**ref, 'version': 'R2', 'channel': 'release'}}
        assert ms.latest({**ref, 'channel': 'beta'}, {})['version'] == '3.0-beta'


def test_update_check_without_a_key_marks_the_mod():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        game, key = t / 'mc', 'curseforge:minecraft'
        make(t, 'src')
        with library_db(t, folders={key: str(game)}):
            ref = {'source': 'curseforge', 'mod': '1', 'file': '2', 'versions': [], 'loader': None, 'channel': 'release'}
            mi.put(game, {'key': 'curseforge:1', 'title': 'JEI', 'version': '1', 'ref': ref}, [(t / 'src', 'mods/a.jar', True)])
            mi.put(game, {'key': 'curseforge:b.jar', 'title': 'B', 'version': ''}, [(t / 'src', 'mods/b.jar', True)])
            assert wg.begin_check(key)
            wg.check_updates(key)  # no CurseForge key: no request is made
            rows = {r['key']: r for r in wg.site_rows(key, game)}
            assert rows['curseforge:1']['notes'] == ['Set your CurseForge API key to check for updates']
            assert rows['curseforge:b.jar']['notes'][0].startswith("Can't check for updates")
            assert rows['curseforge:1']['status'] == 'ok' and wg.CHECK['game'] == ''


# ---- quick wins: the app names itself, keys are checked, disk space, backups, modpacks ----

class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def test_requests_name_the_app_and_nexus_gets_its_headers():
    seen = []

    def urlopen(req, timeout=None, context=None):
        seen.append(dict(req.header_items()))  # urllib writes header names as User-agent, Application-name
        return FakeResponse(b'{}')
    with mock.patch('urllib.request.urlopen', urlopen):
        ms.http('https://api.nexusmods.com/v1/users/validate.json')
        ms.http('https://api.modrinth.com/v2/project/x')
    nexus, modrinth = seen
    assert nexus['User-agent'] == modrinth['User-agent'] == ms.USER_AGENT and ms.APP_VERSION in ms.USER_AGENT
    assert nexus['Application-name'] == 'Universal Mod Manager' and nexus['Application-version'] == ms.APP_VERSION
    assert not any(k.startswith('Application') for k in modrinth)


def test_keys_are_checked_when_saved():
    api = wg.Api()
    with mock.patch.object(wg, 'on_site', return_value='nexus'), mock.patch.object(wg, 'save_settings', lambda: None), \
            mock.patch.dict(wg.SETTINGS, {'keys': {}, 'api_key': ''}), mock.patch.object(wg, 'JOBS', []):
        good = 'a' * 40
        with mock.patch.object(ms, 'http', return_value='{}') as h:
            assert api.set_key(good, 'nexus') == {'ok': True, 'note': ''}
        assert h.call_args.args[1] == {'apikey': good} and wg.SETTINGS['keys']['nexus'] == good
        with mock.patch.object(ms, 'http', side_effect=urllib.error.HTTPError('u', 401, 'Unauthorized', {}, None)):
            r = api.set_key('b' * 40, 'nexus')
        assert 'wrong' in r['error'] and wg.SETTINGS['keys']['nexus'] == good  # a wrong key is not saved
        with mock.patch.object(ms, 'http', side_effect=urllib.error.URLError('offline')):
            r = api.set_key('c' * 40, 'nexus')
        assert r['ok'] and 'not checked' in r['note'] and wg.SETTINGS['keys']['nexus'] == 'c' * 40
        with mock.patch.object(ms, 'http', return_value='{}') as h:  # Steam: one details call
            assert api.set_key('0123456789abcdef' * 2, 'steam')['ok'] and wg.SETTINGS['api_key']
        assert 'key=0123456789abcdef' in h.call_args.args[0]


def test_endorse_a_nexus_mod_with_the_users_key():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        game, folder = 'nexus:skyrimspecialedition', t / 'sse'
        make(t, 'src')
        with library_db(t, folders={game: str(folder)}):
            ref = {'source': 'nexus', 'game': 'skyrimspecialedition', 'mod': '266', 'file': '1'}
            mi.put(folder, {'key': 'nexus:skyrimspecialedition:266', 'title': 'SKSE', 'version': '2.2', 'ref': ref},
                   [(t / 'src', 'Data/a.esp', True)])
            mi.put(folder, {'key': 'gamebanana:1', 'title': 'GB', 'version': '1', 'ref': {'source': 'gamebanana'}},
                   [(t / 'src', 'Data/b.esp', True)])
            rows = {r['key']: r for r in wg.site_rows(game, folder)}
            assert rows['nexus:skyrimspecialedition:266']['endorse'] and not rows['gamebanana:1']['endorse']
            api, nx = wg.Api(), 'nexus:skyrimspecialedition:266'
            assert 'API key' in api.lib_endorse(wg.TOKEN, game, nx)['error']  # no key set yet
            assert 'Only Nexus Mods' in api.lib_endorse(wg.TOKEN, game, 'gamebanana:1')['error']
            wg.SETTINGS['keys']['nexus'] = 'k' * 40
            with mock.patch.object(ms, 'http', return_value='{"message": "Updated to: Endorsed", "status": "Endorsed"}') as h:
                assert api.lib_endorse(wg.TOKEN, game, nx) == {'status': 'Endorsed'}
            url, headers, data = h.call_args.args
            assert url == ms.NX + '/v1/games/skyrimspecialedition/mods/266/endorse.json'
            assert headers == {'apikey': 'k' * 40} and data == b'version=2.2'
            refused = urllib.error.HTTPError(url, 403, 'Forbidden', {}, io.BytesIO(b'{"message": "TOO_SOON_AFTER_DOWNLOAD"}'))
            with mock.patch.object(ms, 'http', side_effect=refused):
                assert '15 minutes' in api.lib_endorse(wg.TOKEN, game, nx)['error']
            with mock.patch.object(ms, 'http', side_effect=urllib.error.URLError('offline')):
                assert 'did not answer' in api.lib_endorse(wg.TOKEN, game, nx)['error']


def test_web_job_waits_when_the_drive_is_short_of_room():
    with tempfile.TemporaryDirectory() as t, mock.patch.dict(wg.SETTINGS, {'folders': {SKYRIM: t}, 'keys': {}}), \
            mock.patch.object(wg, 'JOBS', []), mock.patch.object(wg, 'WEB_QUEUE', mock.Mock()), \
            mock.patch('shutil.disk_usage', return_value=mock.Mock(free=10)):
        job = new_job(id=9, source='nexus', ref={}, title='Nexus Mods', state='queued', msg='', items=[], new=0, ask=None,
                      game='')
        wg.JOBS.append(job)
        plan = {'game': SKYRIM, 'title': 'Mod', 'steps': [], 'packages': [
            {'key': 'nexus:skyrimspecialedition:1', 'size': 30}, {'key': 'nexus:skyrimspecialedition:2', 'size': 0},
            {'key': 'nexus:skyrimspecialedition:3', 'size': 50, 'path': 'C:/dl/x.zip'}]}  # downloaded already
        with mock.patch.object(ms, 'resolve', return_value=plan), \
                mock.patch.object(mi, 'install_package', return_value=True) as inst, \
                mock.patch.object(mi, 'installed', return_value={}):
            wg.run_web_job(job)
            assert job['state'] == 'space' and job['ask']['need'] == 30 and job['ask']['free'] == 10
            assert not inst.called
            with mock.patch.object(wg, 'on_site', return_value='nexus'):
                assert wg.Api().answer(9, 'yes') == {'ok': True}
            assert job['state'] == 'queued' and wg.WEB_QUEUE.put.call_args.args[0] is job
            wg.run_web_job(job)
        assert job['state'] == 'done' and inst.call_count == 3


def test_backups_restore_one_file_and_recycle_another():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        game = t / 'game'
        make(t, 'src/a', 'src/b')
        make(game, 'Data/a.esp', 'Data/b.esp')  # the game's own files
        with library_db(t, folders={SKYRIM: str(game)}), mock.patch.object(wg, 'LIB_LOCK', mock.MagicMock()):
            mi.put(game, {'key': 'nexus:1', 'title': 'Mod', 'version': '1'},
                   [(t / 'src/a', 'Data/a.esp', True), (t / 'src/b', 'Data/b.esp', True)])
            api, tok = wg.Api(), wg.TOKEN
            rows = {r['rel']: r for r in api.lib_backups(tok, SKYRIM)['rows']}
            assert set(rows) == {'Data/a.esp', 'Data/b.esp'} and rows['Data/a.esp']['owner'] == 'Mod'
            assert api.lib_backups(tok, SKYRIM, 'restore', ['Data/x.esp'])['error'].startswith('Some of those files')
            r = api.lib_backups(tok, SKYRIM, 'restore', ['Data/a.esp'])
            assert r['failed'] == [] and [b['rel'] for b in r['rows']] == ['Data/b.esp']
            assert (game / 'Data/a.esp').read_text() == 'Data/a.esp'  # the game's own copy is back
            assert mi.installed(game)['nexus:1']['files'] == ['Data/b.esp']  # removing the mod leaves it alone now
            r = api.lib_backups(tok, SKYRIM, 'recycle', ['Data/b.esp'])
            assert r['rows'] == [] and not (mi.backup_dir(game) / 'Data/b.esp').exists()
            assert (game / 'Data/b.esp').read_text() == 'src/b'  # the mod's file stays


def test_modpacks_go_to_the_launcher_or_become_a_step():
    with tempfile.TemporaryDirectory() as t, mock.patch.object(mi, 'MODPACKS', Path(t) / 'modpacks'), \
            mock.patch.object(mi, 'fetch', lambda url, dest, headers, progress: (
                dest.parent.mkdir(parents=True, exist_ok=True), dest.write_text('pack'))):
        plan = {'game': 'minecraft', 'packages': []}
        with mock.patch('os.startfile') as start:
            job = new_job()
            pkg = {'key': 'modrinth:p', 'title': 'Pack', 'kind': 'modpack', 'url': 'https://cdn/p.mrpack', 'filename': 'p.mrpack'}
            assert mi.install_package(Path(t) / 'mc', plan, pkg, job, lambda m: None) is False
            assert start.call_args.args[0] == Path(t) / 'modpacks' / 'p.mrpack'
            assert job['steps'] == [{'text': 'Pack: opened in your Minecraft launcher. Finish the install there.'}]
        job = new_job()  # a CurseForge pack: a zip no launcher opens by itself
        pkg = {'key': 'curseforge:p', 'title': 'Pack', 'kind': 'modpack', 'url': 'https://cdn/p.zip', 'filename': 'p.zip'}
        assert mi.install_package(Path(t) / 'mc', plan, pkg, job, lambda m: None) is False
        assert job['steps'][0]['folder'] == str(Path(t) / 'modpacks') and 'import this file' in job['steps'][0]['text']
        assert not (Path(t) / 'mc').exists()  # nothing went into the game folder


def test_the_build_reads_its_files_inside_and_keeps_data_next_to_the_exe():
    exe = Path('C:/Apps/UniversalModManager/UniversalModManager.exe')  # build.py's one-folder build, as PyInstaller starts it
    with mock.patch.object(sys, 'frozen', True, create=True), \
            mock.patch.object(sys, '_MEIPASS', str(exe.parent / '_internal'), create=True), \
            mock.patch.object(sys, 'executable', str(exe)):
        built = runpy.run_path(mi.__file__)  # the module as the exe loads it; the imported one stays as it is
    assert built['RULES_FILE'] == exe.parent / '_internal/game_rules.json'
    assert (built['INSTALLED_FILE'], built['BACKUPS']) == (exe.parent / 'installed.json', exe.parent / 'backups')
    here = Path(mi.__file__).resolve().parent  # python mod_manager.py: both next to the scripts
    assert mi.APP_DIR == mi.DATA_DIR == here and wg.APP_DIR == here and wg.SETTINGS_FILE == here / 'settings.json'


if __name__ == '__main__':
    for name, test in list(globals().items()):
        if name.startswith('test_'):
            test()
            print('ok', name)
