"""Offline self-checks for games.py: finding games on this PC and starting them. The registry is faked; Steam's
libraries, Epic's manifests and the game folders are made in a temp folder. Run: python test_games.py"""
import contextlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

import games

# Shaped like Steam's own files (December 2026)
LIBRARIES = '''"libraryfolders"
{
\t"0"
\t{
\t\t"path"\t\t"%s"
\t\t"label"\t\t""
\t\t"apps"
\t\t{
\t\t\t"294100"\t\t"190783083"
\t\t}
\t}
\t"1"
\t{
\t\t"path"\t\t"%s"
\t\t"apps"
\t\t{
\t\t\t"489830"\t\t"5826534382"
\t\t}
\t}
}
'''
MANIFEST = '''"AppState"
{
\t"appid"\t\t"%s"
\t"name"\t\t"%s"
\t"installdir"\t\t"%s"
\t"UserConfig"
\t{
\t\t"language"\t\t"english"
\t}
}
'''


def vdf_path(p):
    return str(p).replace('\\', '\\\\')  # Steam writes \\ for each \


@contextlib.contextmanager
def fake_pc(t):
    """Steam with two libraries (RimWorld in the first, Skyrim SE in the second), an Epic Fallout 4, a GOG Oblivion,
    and Documents moved by OneDrive. Yields the folders."""
    t = Path(t)
    steam, lib2 = t / 'Steam', t / 'SteamLibrary'
    rim, sse = steam / 'steamapps/common/RimWorld', lib2 / 'steamapps/common/Skyrim Special Edition'
    for d in (rim / 'Mods', sse / 'Data'):
        d.mkdir(parents=True)
    (sse / 'SkyrimSE.exe').write_text('')
    (steam / 'steamapps/libraryfolders.vdf').write_text(LIBRARIES % (vdf_path(steam), vdf_path(lib2)))
    (steam / 'steamapps/appmanifest_294100.acf').write_text(MANIFEST % ('294100', 'RimWorld', 'RimWorld'))
    (lib2 / 'steamapps/appmanifest_489830.acf').write_text(MANIFEST % ('489830', 'Skyrim SE', 'Skyrim Special Edition'))
    (lib2 / 'steamapps/appmanifest_1.acf').write_text(MANIFEST % ('1', 'Gone', 'NotThere'))  # its folder is gone
    epic, fo4, gog = t / 'Epic', t / 'Games/Fallout4', t / 'GOG/Oblivion'
    for d, exe in ((fo4, 'Fallout4.exe'), (gog, 'Oblivion.exe')):
        d.mkdir(parents=True)
        (d / exe).write_text('')
    manifests = t / 'ProgramData/Epic/EpicGamesLauncher/Data/Manifests'
    manifests.mkdir(parents=True)
    (manifests / 'A.item').write_text(json.dumps({'DisplayName': 'Fallout 4: Game of the Year Edition', 'AppName': 'x1',
                                                  'InstallLocation': str(fo4), 'LaunchExecutable': 'Fallout4.exe'}))
    (manifests / 'B.item').write_text('not json')
    docs = t / 'OneDrive/Documents'
    (docs / 'Electronic Arts/The Sims 4').mkdir(parents=True)
    keys = {('HKEY_CURRENT_USER', r'Software\Valve\Steam'): ({'SteamPath': str(steam).replace('\\', '/')}, []),
            ('HKEY_LOCAL_MACHINE', r'SOFTWARE\WOW6432Node\GOG.com\Games'): ({}, ['1458058109']),
            ('HKEY_LOCAL_MACHINE', r'SOFTWARE\WOW6432Node\GOG.com\Games\1458058109'): (
                {'gameName': 'The Elder Scrolls IV: Oblivion GOTY', 'path': str(gog)}, []),
            ('HKEY_CURRENT_USER', r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders'): (
                {'Personal': '%OneDriveTest%\\Documents'}, [])}
    with mock.patch.object(games, 'reg', lambda root, path: keys.get((root, path), ({}, []))), \
            mock.patch.dict(os.environ, {'PROGRAMDATA': str(t / 'ProgramData'), 'OneDriveTest': str(t / 'OneDrive')}):
        yield {'steam': steam, 'rim': rim, 'sse': sse, 'fo4': fo4, 'gog': gog, 'docs': docs}


def test_vdf_reads_valve_text():
    data = games.vdf(LIBRARIES % ('C:\\\\Program Files (x86)\\\\Steam', 'D:\\\\SteamLibrary'))
    assert data['libraryfolders']['0']['path'] == 'C:\\Program Files (x86)\\Steam'
    assert data['libraryfolders']['1']['apps'] == {'489830': '5826534382'} and data['libraryfolders']['0']['label'] == ''
    assert games.vdf('"AppState" { "name" "A \\"quoted\\" name" "x" "" }')['AppState'] == {'name': 'A "quoted" name', 'x': ''}


def test_steam_epic_and_gog_games_are_found():
    with tempfile.TemporaryDirectory() as t, fake_pc(t) as pc:
        assert games.steam_games() == {'294100': str(pc['rim']), '489830': str(pc['sse'])}  # not app 1: no folder
        assert [e[:3] for e in games.epic_games()] == [('Fallout 4: Game of the Year Edition', 'x1', str(pc['fo4']))]
        assert games.gog_games() == [('The Elder Scrolls IV: Oblivion GOTY', '1458058109', str(pc['gog']))]
        assert games.documents() == str(pc['docs'])
    with mock.patch.object(games, 'reg', lambda root, path: ({}, [])):
        assert games.steam_games() == {} and games.gog_games() == []  # no Steam, no GOG


def test_found_folders_by_rule():
    with tempfile.TemporaryDirectory() as t, fake_pc(t) as pc:
        assert games.found_folders({'name': 'Skyrim Special Edition', 'steam': '489830', 'exe': 'SkyrimSE.exe'}) == [str(pc['sse'])]
        assert games.found_folders({'name': 'Skyrim', 'steam': '72850', 'exe': 'TESV.exe'}) == []
        # the store's name differs a little: the exe proves it
        assert games.found_folders({'name': 'Fallout 4', 'steam': '377160', 'exe': 'Fallout4.exe'}) == [str(pc['fo4'])]
        assert games.found_folders({'name': 'Oblivion', 'steam': '22330', 'exe': 'Oblivion.exe'}) == [str(pc['gog'])]
        assert games.found_folders({'name': 'Oblivion', 'steam': '22330', 'exe': 'Other.exe'}) == []
        sims = {'name': 'The Sims 4', 'folder': '%DOCUMENTS%\\Electronic Arts\\The Sims 4', 'steam': '1222670'}
        assert games.found_folders(sims) == [str(pc['docs'] / 'Electronic Arts/The Sims 4')]
        rim = {'name': 'RimWorld', 'steam': '294100', 'workshop': {'dir': 'Mods'}}
        assert games.found_folders(rim, '294100') == [str(pc['rim'] / 'Mods')]
        pz = {'name': 'Project Zomboid', 'steam': '108600', 'workshop': {'folder': '%DOCUMENTS%\\Zomboid\\mods'}}
        assert games.found_folders(pz, '108600') == []  # the game makes it when it first runs
        (pc['docs'] / 'Zomboid/mods').mkdir(parents=True)
        assert games.found_folders(pz, '108600') == [str(pc['docs'] / 'Zomboid/mods')]  # not its install folder


def test_play_starts_the_exe_steam_or_a_launcher():
    with tempfile.TemporaryDirectory() as t, fake_pc(t) as pc:
        rule = {'name': 'Skyrim Special Edition', 'steam': '489830', 'exe': 'SkyrimSE.exe'}
        assert games.play_command(rule, str(pc['sse'])) == [str(pc['sse'] / 'SkyrimSE.exe')]
        assert games.play_command(rule, '') == [str(pc['steam'] / 'steam.exe'), '-applaunch', '489830']
        assert games.play_command({}, str(pc['rim']), '294100', ['-x']) == [
            str(pc['steam'] / 'steam.exe'), '-applaunch', '294100', '-x']
        launcher = Path(t) / 'Prism/prismlauncher.exe'
        launcher.parent.mkdir()
        launcher.write_text('')
        mc = {'launchers': [str(Path(t) / 'Missing/app.exe'), str(launcher)]}
        assert games.play_command(mc, str(Path(t))) == [str(launcher)]
        assert games.play_command({'name': 'Nothing'}, '') is None



@contextlib.contextmanager
def minecraft_pc(t):
    """Minecraft on this PC: .minecraft (the Minecraft Launcher), two Prism Launcher instances, a CurseForge instance
    and a Modrinth app profile, shaped like their own files. Yields the folders."""
    t = Path(t)
    appdata, home = t / 'AppData/Roaming', t / 'home'
    dot, prism = appdata / '.minecraft', appdata / 'PrismLauncher/instances'
    fo, old = prism / 'FO', prism / 'Old'
    cf, mr = home / 'curseforge/minecraft/Instances/All the Mods 9', appdata / 'ModrinthApp/profiles/Survival'
    for d in (dot / 'mods', fo / '.minecraft/mods', old / 'minecraft', prism / 'not an instance', cf / 'mods', mr / 'mods'):
        d.mkdir(parents=True)
    (dot / 'launcher_profiles.json').write_text(json.dumps({'profiles': {  # the last used one with a mod loader counts
        'a': {'lastVersionId': 'latest-release', 'lastUsed': '2026-11-30T10:00:00.000Z', 'type': 'latest-release'},
        'b': {'lastVersionId': 'fabric-loader-0.16.9-1.21.4', 'lastUsed': '2026-11-01T10:00:00.000Z', 'type': 'custom'},
        'c': {'lastVersionId': '1.20.1-forge-47.3.0', 'lastUsed': '2026-10-01T10:00:00.000Z', 'type': 'custom'}}}))
    (fo / 'mmc-pack.json').write_text(json.dumps({'formatVersion': 1, 'components': [
        {'uid': 'net.minecraft', 'version': '1.20.1'}, {'uid': 'net.fabricmc.intermediary', 'version': '1.20.1'},
        {'uid': 'net.fabricmc.fabric-loader', 'version': '0.15.11'}]}))
    (fo / 'instance.cfg').write_text('[General]\nInstanceType=OneSix\nname=Fabulously Optimized\n')
    (old / 'mmc-pack.json').write_text(json.dumps({'components': [  # no instance.cfg: named by its folder
        {'uid': 'net.minecraft', 'version': '1.12.2'}, {'uid': 'net.minecraftforge', 'version': '14.23.5.2860'}]}))
    (cf / 'minecraftinstance.json').write_text(json.dumps({'name': 'All the Mods 9', 'gameVersion': '1.20.1',
        'baseModLoader': {'name': 'neoforge-47.1.106', 'type': 6, 'minecraftVersion': '1.20.1'}}), encoding='utf-8-sig')
    with contextlib.closing(sqlite3.connect(appdata / 'ModrinthApp/app.db')) as db:
        db.execute('CREATE TABLE profiles (path TEXT NOT NULL, install_stage TEXT NOT NULL, name TEXT NOT NULL, '
                   'icon_path TEXT NULL, game_version TEXT NOT NULL, mod_loader TEXT NOT NULL, '
                   'mod_loader_version TEXT NULL, PRIMARY KEY (path))')
        db.execute("INSERT INTO profiles VALUES ('Survival', 'installed', 'Survival Island', NULL, '1.21.1', 'neoforge', '21.1.77')")
        db.commit()
    with mock.patch.dict(os.environ, {'APPDATA': str(appdata), 'USERPROFILE': str(home)}):
        yield {'dot': dot, 'fo': fo / '.minecraft', 'old': old / 'minecraft', 'cf': cf, 'mr': mr}


def test_minecraft_instances_and_their_version_and_loader():
    with tempfile.TemporaryDirectory() as t, minecraft_pc(t) as mc:
        found = games.minecraft_folders()
        assert found == [str(mc[k]) for k in ('dot', 'fo', 'old', 'cf', 'mr')]
        got = {k: games.mc_instance(mc[k]) for k in mc}
        assert got['dot'] == {'key': 'minecraft', 'name': '.minecraft (Minecraft Launcher)', 'version': '1.21.4', 'loader': 'fabric',
                              'loader_version': '0.16.9'}
        assert got['fo'] == {'key': 'minecraft:prism:FO', 'name': 'Fabulously Optimized (Prism Launcher)',
                             'version': '1.20.1', 'loader': 'fabric', 'loader_version': '0.15.11'}
        assert got['old'] == {'key': 'minecraft:prism:Old', 'name': 'Old (Prism Launcher)', 'version': '1.12.2', 'loader': 'forge',
                              'loader_version': '14.23.5.2860'}
        assert got['cf'] == {'key': 'minecraft:curseforge:All_the_Mods_9', 'name': 'All the Mods 9 (CurseForge)',
                             'version': '1.20.1', 'loader': 'neoforge', 'loader_version': '47.1.106'}
        assert got['mr'] == {'key': 'minecraft:modrinth:Survival', 'name': 'Survival Island (Modrinth App)',
                             'version': '1.21.1', 'loader': 'neoforge', 'loader_version': '21.1.77'}
        assert games.mc_instance(Path(t)) == {'key': 'minecraft', 'name': Path(t).name, 'version': '', 'loader': '',
                                              'loader_version': ''}
        (mc['cf'] / 'minecraftinstance.json').write_text('not json')  # a file the app cannot read: the key stays
        assert games.mc_instance(mc['cf']) == {**got['cf'], 'version': '', 'loader': '', 'loader_version': ''}
        cfg = Path(os.environ['APPDATA'], 'PrismLauncher/prismlauncher.cfg')
        cfg.write_text(f"[General]\nInstanceDir={Path(t) / 'elsewhere'}\n")  # Prism's settings moved the instances
        assert str(mc['fo']) not in games.minecraft_folders()
    for vid, want in (('fabric-loader-0.15.11-1.20.1', ('1.20.1', 'fabric', '0.15.11')),
                      ('quilt-loader-0.26.4-1.21', ('1.21', 'quilt', '0.26.4')), ('1.20.1-forge-47.2.0', ('1.20.1', 'forge', '47.2.0')),
                      ('neoforge-21.0.167', ('1.21', 'neoforge', '21.0.167')), ('neoforge-21.1.77', ('1.21.1', 'neoforge', '21.1.77')),
                      ('1.21.4', ('', '', ''))):
        assert games.mc_version_id(vid) == want, vid



if __name__ == '__main__':
    for name, test in list(globals().items()):
        if name.startswith('test_'):
            test()
            print('ok', name)
