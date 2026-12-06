"""Offline self-checks for load_order: each game's own list of active mods. Run: python test_load_order.py"""
import codecs
import os
import struct
import tempfile
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from unittest import mock

import load_order as lo
import mod_installer as mi


def test_plugins_txt_keeps_the_users_lines_and_order():
    text = '# Skyrim keeps this list\r\n*Theirs.esp\r\nOld.esp\r\n*Mine.ESP\r\nUnknown.esm\r\n'
    new = lo.plugins_txt(text, {'mine.esp': False, 'New.esp': True, 'Off.esp': False}, {'Old.esp'})
    # the user's spelling and place stay; turned off: listed without the star; new ones last
    assert new == '# Skyrim keeps this list\r\n*Theirs.esp\r\nMine.ESP\r\nUnknown.esm\r\n*New.esp\r\nOff.esp\r\n'
    # no star (Oblivion, Fallout 3 and New Vegas): only active plugins are listed
    assert lo.plugins_txt('A.esp\nOld.esp\nB.esp\n', {'A.esp': False, 'C.esp': True}, {'Old.esp'}, star=False) == 'B.esp\nC.esp\n'
    assert lo.plugins_txt('', {'A.esp': True}, set()) == '*A.esp\r\n'
    assert lo.plugins_txt('*A.esp\r\n', {'A.esp': True}, set()) == '*A.esp\r\n'  # nothing to change


def test_morrowind_ini_renumbers_its_game_files():
    text = ('[General]\r\nfoo=1\r\n[Game Files]\r\nGameFile0=Morrowind.esm\r\nGameFile1=Old.esp\r\nGameFile2=Mine.esp\r\n\r\n'
            '[Archives]\r\nArchive 0=Tribunal.bsa\r\n')
    assert lo.morrowind_ini(text, {'New.esp': True}, {'Old.esp'}) == (
        '[General]\r\nfoo=1\r\n[Game Files]\r\nGameFile0=Morrowind.esm\r\nGameFile1=Mine.esp\r\nGameFile2=New.esp\r\n\r\n'
        '[Archives]\r\nArchive 0=Tribunal.bsa\r\n')
    assert lo.morrowind_ini('[General]\r\nfoo=1\r\n', {'A.esp': True}, set()) == '[General]\r\nfoo=1\r\n[Game Files]\r\nGameFile0=A.esp\r\n'


MODS_CONFIG = ('<?xml version="1.0" encoding="utf-8"?>\r\n<ModsConfigData>\r\n  <version>1.5.4104 rev435</version>\r\n'
               '  <activeMods>\r\n    <li>brrainz.harmony</li>\r\n    <li>ludeon.rimworld</li>\r\n    <li>old.mod</li>\r\n'
               '    <li>user.mod</li>\r\n  </activeMods>\r\n  <knownExpansions>\r\n    <li>ludeon.rimworld.royalty</li>\r\n'
               '  </knownExpansions>\r\n</ModsConfigData>\r\n')


def test_rimworld_keeps_the_order_and_the_expansions():
    new = lo.rimworld(MODS_CONFIG, {'new.mod': True, 'user.mod': False}, {'old.mod'})
    assert new == MODS_CONFIG.replace('    <li>old.mod</li>\r\n    <li>user.mod</li>\r\n', '    <li>new.mod</li>\r\n')
    empty = MODS_CONFIG.replace(MODS_CONFIG[MODS_CONFIG.index('  <activeMods>'):MODS_CONFIG.index('  <knownExpansions>')],
                                '  <activeMods />\r\n')
    assert '<activeMods>\r\n    <li>a&amp;b</li>\r\n  </activeMods>' in lo.rimworld(empty, {'a&b': True}, set())


LAUNCHER_DATA = '''<?xml version="1.0" encoding="utf-8"?>
<UserData xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <GameType>Singleplayer</GameType>
  <SingleplayerData>
    <ModDatas>
      <UserModData>
        <Id>Native</Id>
        <LastKnownVersion>v1.2.9</LastKnownVersion>
        <IsSelected>true</IsSelected>
      </UserModData>
      <UserModData>
        <Id>Old</Id>
        <IsSelected>true</IsSelected>
      </UserModData>
      <UserModData>
        <Id>Mine</Id>
        <IsSelected>true</IsSelected>
      </UserModData>
    </ModDatas>
  </SingleplayerData>
  <MultiplayerData>
    <ModDatas>
      <UserModData>
        <Id>Old</Id>
        <IsSelected>true</IsSelected>
      </UserModData>
    </ModDatas>
  </MultiplayerData>
</UserData>
'''.replace('\n', '\r\n')


def test_bannerlord_selects_modules_in_single_player_only():
    new = lo.bannerlord(LAUNCHER_DATA, {'Mine': False, 'New': True}, {'Old'})
    single, multi = new.split('<MultiplayerData>')
    assert multi == LAUNCHER_DATA.split('<MultiplayerData>')[1]  # multiplayer is the user's
    assert '<Id>Old</Id>' not in single and '<Id>Native</Id>' in single
    assert '<Id>Mine</Id>\r\n        <IsSelected>false</IsSelected>' in single
    assert single.endswith('      <UserModData>\r\n        <Id>New</Id>\r\n        <IsSelected>true</IsSelected>\r\n'
                           '      </UserModData>\r\n    </ModDatas>\r\n  </SingleplayerData>\r\n  ')
    ET.fromstring(new.encode())  # still XML


GUSTAV = '28ac9ce2-2aba-8cda-b3b5-6e922f71b6b8'
MODSETTINGS = f'''<?xml version="1.0" encoding="UTF-8"?>
<save>
  <version major="4" minor="0" revision="9" build="331"/>
  <region id="ModuleSettings">
    <node id="root">
      <children>
        <node id="ModOrder">
          <children>
            <node id="Module">
              <attribute id="UUID" value="{GUSTAV}" type="FixedString"/>
            </node>
          </children>
        </node>
        <node id="Mods">
          <children>
            <node id="ModuleShortDesc">
              <attribute id="Folder" value="GustavDev" type="LSString"/>
              <attribute id="MD5" value="" type="LSString"/>
              <attribute id="Name" value="GustavDev" type="LSString"/>
              <attribute id="UUID" value="{GUSTAV}" type="FixedString"/>
              <attribute id="Version64" value="36028797018963968" type="int64"/>
            </node>
          </children>
        </node>
      </children>
    </node>
  </region>
</save>
'''
MINE = {'Folder': 'MyMod', 'MD5': '', 'Name': 'My Mod', 'UUID': 'aaaa-1111', 'Version64': '36028797018963968'}


def test_bg3_adds_a_mod_the_way_the_file_writes_them():
    assert lo.bg3(MODSETTINGS, {'aaaa-1111': False}, set(), {}) == MODSETTINGS  # nothing to change: the text as it was
    root = ET.fromstring(lo.bg3(MODSETTINGS, {'aaaa-1111': True}, set(), {'aaaa-1111': MINE}))
    mods = root.findall(".//node[@id='Mods']/children/node")
    assert [m.find("attribute[@id='UUID']").get('value') for m in mods] == [GUSTAV, 'aaaa-1111']
    assert [(a.get('id'), a.get('type'), a.get('value')) for a in mods[1]] == [
        ('Folder', 'LSString', 'MyMod'), ('MD5', 'LSString', ''), ('Name', 'LSString', 'My Mod'),
        ('UUID', 'FixedString', 'aaaa-1111'), ('Version64', 'int64', '36028797018963968')]
    order = root.findall(".//node[@id='ModOrder']/children/node/attribute")
    assert [(a.get('value'), a.get('type')) for a in order] == [(GUSTAV, 'FixedString'), ('aaaa-1111', 'FixedString')]
    back = ET.fromstring(lo.bg3(ET.tostring(root, 'unicode'), {}, {'AAAA-1111'}, {}))  # taken away
    assert len(back.findall(".//node[@id='Mods']/children/node")) == 1
    assert len(back.findall(".//node[@id='ModOrder']/children/node")) == 1


def test_lz4_blocks_unpack():
    assert lo.lz4_block(b'\x35abc\x03\x00\x10X', 13) == b'abcabcabcabcX'  # a match that overlaps itself
    assert lo.lz4_block(bytes([0xF0, 5]) + b'x' * 20, 20) == b'x' * 20  # a length of 15 and more
    for bad in ((b'\x35abc\x09\x00\x10X', 13), (b'\x30abc', 4)):
        try:
            lo.lz4_block(*bad)
            raise AssertionError('a damaged block passed')
        except ValueError:
            pass


def pak(path, files):
    """A Baldur's Gate 3 .pak (LSPK version 18): files {name: (data, how packed: 0 or zlib's 1)}; the file list is
    an LZ4 block of literals only."""
    body, table = b'', b''
    for name, (data, how) in files.items():
        packed = zlib.compress(data) if how == 1 else data
        table += name.encode().ljust(256, b'\0') + struct.pack('<IHBBII', 40 + len(body), 0, 0, how, len(packed), len(data))
        body += packed
    n = len(table) - 15
    block = bytes([0xF0]) + b'\xff' * (n // 255) + bytes([n % 255]) + table
    head = b'LSPK' + struct.pack('<IQIBB16sH', 18, 40 + len(body), 8 + len(block), 0, 0, b'\0' * 16, 1)
    assert len(head) == 40
    path.write_bytes(head + body + struct.pack('<II', len(files), len(block)) + block)
    return path


META = b'''<?xml version="1.0" encoding="UTF-8"?>
<save><version major="4" minor="0" revision="9" build="328"/><region id="Config"><node id="root"><children>
<node id="ModuleInfo"><attribute id="Author" type="LSString" value="Me"/><attribute id="Folder" type="LSString" value="MyMod"/>
<attribute id="MD5" type="LSString" value=""/><attribute id="Name" type="LSString" value="My Mod"/>
<attribute id="UUID" type="FixedString" value="aaaa-1111"/><attribute id="Version" type="int32" value="268435456"/>
</node></children></node></region></save>'''


def test_bg3_module_reads_meta_lsx_inside_a_pak():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        for how in (0, 1):
            p = pak(t / f'mine{how}.pak', {'Public/MyMod/a.txt': (b'x', 0), 'Mods/MyMod/meta.lsx': (META, how)})
            assert lo.bg3_module(p) == MINE  # the 32-bit Version 1.0.0.0 is the Version64 the game writes
        assert lo.bg3_module(pak(t / 'fix.pak', {'Public/a.txt': (b'x', 0)})) is None  # ModFixer: no entry
        (t / 'not.pak').write_bytes(b'PK\3\4' + b'\0' * 60)
        try:
            lo.bg3_module(t / 'not.pak')
            raise AssertionError('a zip passed for a .pak')
        except ValueError:
            pass


def test_write_finds_the_list_keeps_a_backup_and_its_bom():
    with tempfile.TemporaryDirectory() as t, mock.patch.object(mi, 'BACKUPS', Path(t) / 'backups'):
        t = Path(t)
        rule = {'name': 'Skyrim', 'dir': 'Data', 'activate': {'kind': 'plugins_txt', 'star': False, 'loadorder': True,
                                                              'files': [str(t / 'a' / 'plugins.txt'), str(t / 'b' / 'plugins.txt')]}}
        game = t / 'game'
        (game / 'Data').mkdir(parents=True)
        assert lo.write(rule, game, {'A.esp': True}) == 'Skyrim has not made its list of mods yet (start the game once)'
        assert lo.write(rule, game, {}) == ''  # nothing to write
        for d, when in (('a', 1000), ('b', 2000)):
            (t / d).mkdir()
            (t / d / 'plugins.txt').write_bytes(codecs.BOM_UTF8 + 'Th\xe9irs.esp\r\n'.encode('cp1252'))
            os.utime(t / d / 'plugins.txt', (when, when))
        (t / 'b' / 'loadorder.txt').write_bytes(b'Skyrim.esm\r\nTh\xe9irs.esp\r\n')
        assert lo.write(rule, game, {'A.esp': True, 'B.esp': False}) == ''
        assert (t / 'b' / 'plugins.txt').read_bytes() == codecs.BOM_UTF8 + b'Th\xe9irs.esp\r\nA.esp\r\n'  # the newer one
        assert (t / 'a' / 'plugins.txt').read_bytes() == codecs.BOM_UTF8 + b'Th\xe9irs.esp\r\n'
        assert (t / 'b' / 'loadorder.txt').read_bytes() == b'Skyrim.esm\r\nTh\xe9irs.esp\r\nA.esp\r\nB.esp\r\n'
        lo.write(rule, game, {}, {'A.esp'})
        assert (t / 'b' / 'plugins.txt').read_bytes() == codecs.BOM_UTF8 + b'Th\xe9irs.esp\r\n'
        kept = sorted(p.name[9:] for p in (t / 'backups' / 'lists').iterdir())
        assert kept == ['loadorder.txt', 'plugins.txt']  # each list as it was before the first change, once
        assert next((t / 'backups' / 'lists').glob('*-plugins.txt')).read_bytes() == codecs.BOM_UTF8 + b'Th\xe9irs.esp\r\n'


def test_a_game_a_mod_manager_manages_is_left_alone():
    with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {'LOCALAPPDATA': str(Path(t) / 'Local')}):
        t = Path(t)
        rule = {'name': 'Skyrim', 'dir': 'Data', 'activate': {'kind': 'plugins_txt', 'files': [str(t / 'plugins.txt')]}}
        game = t / 'Skyrim Special Edition'
        (game / 'Data').mkdir(parents=True)
        (t / 'plugins.txt').write_text('')
        assert lo.managed_by(rule, game) == ''
        ini = t / 'Local' / 'ModOrganizer' / 'Skyrim Special Edition' / 'ModOrganizer.ini'
        ini.parent.mkdir(parents=True)
        ini.write_text('[General]\ngamePath=@ByteArray(' + str(game).replace('\\', '\\\\') + ')\n')
        assert lo.managed_by(rule, game) == 'Mod Organizer 2'
        assert lo.write(rule, game, {'A.esp': True}) == 'Mod Organizer 2 manages this game, so its list of mods is in Mod Organizer 2'
        assert (t / 'plugins.txt').read_text() == ''
        ini.unlink()
        (game / 'Data' / 'vortex.deployment.json').write_text('{}')
        assert lo.managed_by(rule, game) == 'Vortex'


def test_mod_entries():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        assert lo.plugins_of({'dir': 'Data'}, ['Data/A.esp', 'Data/sub/B.esp', 'Data/C.ESM', 'Data/t.bsa', 'D.esp']) == ['A.esp', 'C.ESM']
        (t / 'About').mkdir()
        (t / 'About' / 'About.xml').write_text('<ModMetaData><packageId> Me.MyMod </packageId></ModMetaData>')
        (t / 'SubModule.xml').write_text('<Module><Id value="MyModule"/></Module>')
        assert lo.package_id(t) == 'me.mymod' and lo.module_id(t) == 'MyModule'
        assert lo.package_id(t / 'nope') is None and lo.module_id(t / 'nope') is None


def test_rimworld_sort_follows_about_xml_and_names_a_loop():
    about = {'b.lib': ({'ludeon.rimworld'}, set()), 'a.big': ({'b.lib', 'not.active'}, set()),
             'c.early': (set(), {'b.lib'}), 'brrainz.harmony': (set(), {'ludeon.rimworld'})}
    ids = ['a.big', 'ludeon.rimworld.biotech', 'user.mod', 'b.lib', 'ludeon.rimworld', 'c.early', 'brrainz.harmony']
    order, loop = lo.rimworld_sort(ids, about)
    assert loop == [] and order == ['brrainz.harmony', 'ludeon.rimworld', 'ludeon.rimworld.biotech', 'user.mod',
                                    'c.early', 'b.lib', 'a.big']
    assert lo.rimworld_sort(order, about) == (order, [])  # sorted already: nothing moves
    about['b.lib'] = ({'ludeon.rimworld', 'a.big'}, set())  # a needs b, b now asks to load after a
    order, loop = lo.rimworld_sort(ids, about)
    assert order == ids and loop in (['a.big', 'b.lib'], ['b.lib', 'a.big'])


def test_rimworld_sort_reads_the_mods_the_game_sees():
    with tempfile.TemporaryDirectory() as t, mock.patch.object(mi, 'BACKUPS', Path(t) / 'backups'),             mock.patch.dict(os.environ, {'LOCALAPPDATA': str(Path(t) / 'Local')}):
        t = Path(t)
        game = t / 'steamapps' / 'common' / 'RimWorld'

        def mod(d, pid, after=(), before=()):
            (d / 'About').mkdir(parents=True)
            (d / 'About' / 'About.xml').write_text(
                f'<ModMetaData><packageId>{pid}</packageId><modDependencies>' +
                ''.join(f'<li><packageId>{a}</packageId></li>' for a in after) + '</modDependencies><loadBeforeByVersion><v1.5>' +
                ''.join(f'<li>{b}</li>' for b in before) + '</v1.5></loadBeforeByVersion></ModMetaData>')

        mod(game / 'Data' / 'Core', 'Ludeon.RimWorld')
        mod(game / 'Mods' / '111', 'Me.Needs', ['me.lib'])
        mod(t / 'steamapps' / 'workshop' / 'content' / '294100' / '222', 'Me.Lib', before=['ludeon.rimworld'])
        assert lo.rimworld_about(game / 'Mods') == {'ludeon.rimworld': (set(), set()), 'me.needs': ({'me.lib'}, set()),
                                                    'me.lib': (set(), {'ludeon.rimworld'})}
        config = t / 'ModsConfig.xml'
        rule = {'name': 'RimWorld', 'activate': {'kind': 'rimworld', 'files': [str(config)]}}
        assert lo.sort_rimworld(rule, game / 'Mods') == (0, [], 'RimWorld has not made its list of mods yet (start the game once)')
        config.write_bytes(b'\xef\xbb\xbf<ModsConfigData>\r\n  <activeMods>\r\n    <li>me.needs</li>\r\n'
                           b'    <li>ludeon.rimworld</li>\r\n    <li>me.lib</li>\r\n  </activeMods>\r\n</ModsConfigData>\r\n')
        assert lo.sort_rimworld(rule, game / 'Mods') == (2, [], '')  # Core stays second
        assert config.read_bytes() == (b'\xef\xbb\xbf<ModsConfigData>\r\n  <activeMods>\r\n    <li>me.lib</li>\r\n'
                                       b'    <li>ludeon.rimworld</li>\r\n    <li>me.needs</li>\r\n  </activeMods>\r\n</ModsConfigData>\r\n')


def test_loot_is_found_where_its_installer_puts_it():
    with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {'LOCALAPPDATA': t, 'ProgramFiles': t}),             mock.patch.object(lo.games, 'reg', return_value=({}, [])):
        assert lo.loot() is None
        (Path(t) / 'LOOT').mkdir()
        (Path(t) / 'LOOT' / 'LOOT.exe').write_text('')
        assert lo.loot() == Path(t) / 'LOOT' / 'LOOT.exe'


if __name__ == '__main__':
    for name, test in list(globals().items()):
        if name.startswith('test_'):
            test()
            print('ok', name)
