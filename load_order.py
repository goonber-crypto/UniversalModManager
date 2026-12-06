"""Turn mods on in a game's own list of active mods: the rule's "activate" in game_rules.json. One writer per kind of
list: plugins_txt (the Bethesda games' plugins.txt, and Skyrim's loadorder.txt), morrowind_ini (Morrowind.ini's
[Game Files]), rimworld (ModsConfig.xml), bannerlord (LauncherData.xml) and bg3 (modsettings.lsx).

Every writer keeps the user's own order and entries, and entries it does not know; adds mods turned on at the end;
removes the entries of mods taken away; and marks turned-off mods inactive (a list with no such mark drops them).
The file is copied into backups\\lists before the app first changes it."""

import codecs
import hashlib
import os
import re
import shutil
import struct
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from xml.sax.saxutils import escape, unescape

import games
import mod_installer

PLUGINS = ('.esp', '.esm', '.esl')
V64_1 = 36028797018963968  # version 1.0.0.0 as Baldur's Gate 3 writes a Version64


# ---- what a mod puts in the list ----

def plugins_of(rule, files):
    """A mod's plugins: its .esp, .esm and .esl files at the top of the game's data folder (the rule's dir)."""
    top = rule.get('dir', 'Data').lower() + '/'
    return [rel[len(top):] for rel in files if rel.lower().startswith(top) and '/' not in rel[len(top):]
            and rel.lower().endswith(PLUGINS)]


def package_id(item):
    """A RimWorld mod's packageId, from About\\About.xml: lowercase, as ModsConfig.xml has it. None without one."""
    try:
        pid = ET.parse(Path(item, 'About', 'About.xml')).getroot().findtext('packageId')
    except (OSError, ET.ParseError):
        return None
    return pid.strip().lower() if pid and pid.strip() else None


def module_id(module):
    """A Bannerlord module's Id, from its SubModule.xml. None without one."""
    try:
        node = ET.parse(Path(module, 'SubModule.xml')).getroot().find('Id')
    except (OSError, ET.ParseError):
        return None
    return node.get('value') if node is not None and node.get('value') else None


def lz4_block(src, size):
    """Unpack an LZ4 block (Larian's .pak files use them), which must give size bytes."""
    out, i = bytearray(), 0

    def length(n):  # a length of 15 goes on in the next bytes, 255 at a time
        nonlocal i
        if n == 15:
            while True:
                b = src[i]
                i += 1
                n += b
                if b != 255:
                    break
        return n

    while i < len(src):
        token = src[i]
        i += 1
        n = length(token >> 4)
        out += src[i:i + n]
        i += n
        if i >= len(src):  # the last sequence has literals only
            break
        back = src[i] | src[i + 1] << 8
        i += 2
        m = length(token & 15) + 4
        if not 0 < back <= len(out):
            raise ValueError('a damaged LZ4 block')
        start = len(out) - back
        out += (out[start:] * (m // back + 1))[:m] if back < m else out[start:start + m]  # an overlap repeats
    if len(out) != size:
        raise ValueError('a damaged LZ4 block')
    return bytes(out)


def v64(a):
    """A meta.lsx version as Version64: its Version64, else its 32-bit Version (major.minor.revision.build)."""
    if (a.get('Version64') or '').isdigit():
        return a['Version64']
    if (a.get('Version') or '').isdigit():
        v = int(a['Version'])
        return str((v >> 28) << 55 | (v >> 24 & 0xF) << 47 | (v >> 16 & 0xFF) << 31 | v & 0xFFFF)
    return str(V64_1)


def bg3_module(pak):
    """A Baldur's Gate 3 mod's entry for modsettings.lsx, from the meta.lsx inside its .pak (Larian's LSPK version 18):
    {'Folder', 'MD5', 'Name', 'UUID', 'Version64'}. None for a .pak without one (ModFixer needs no entry)."""
    with open(pak, 'rb') as f:
        head = f.read(40)
        if len(head) < 40 or head[:4] != b'LSPK' or struct.unpack_from('<I', head, 4)[0] != 18:
            raise ValueError(f"{Path(pak).name} is not a Baldur's Gate 3 .pak the app can read")
        f.seek(struct.unpack_from('<Q', head, 8)[0])
        n, size = struct.unpack('<II', f.read(8))
        table = lz4_block(f.read(size), n * 272)  # 272 bytes a file: its name (256), then where it is and how packed
        for k in range(n):
            name = table[k * 272:k * 272 + 256].split(b'\0')[0].decode('utf-8', 'replace')
            if not re.fullmatch(r'Mods/[^/]+/meta\.lsx', name):
                continue
            low, high, part, flags, disk, real = struct.unpack_from('<IHBBII', table, k * 272 + 256)
            if part:
                raise ValueError(f'{Path(pak).name} keeps its meta.lsx in another part of the .pak')
            f.seek(low | high << 32)
            data, how = f.read(disk), flags & 0x0F
            data = data if how == 0 else zlib.decompress(data) if how == 1 else lz4_block(data, real) if how == 2 else None
            if data is None:
                raise ValueError(f'{Path(pak).name} is packed in a way the app cannot read')
            node = ET.fromstring(data).find(".//node[@id='ModuleInfo']")
            if node is None:
                return None
            a = {x.get('id'): x.get('value') or '' for x in node.findall('attribute')}
            return {'Folder': a.get('Folder', ''), 'MD5': a.get('MD5', ''), 'Name': a.get('Name', ''),
                    'UUID': a.get('UUID', ''), 'Version64': v64(a)}
    return None


# ---- the writers: a list's text in, its new text out ----

def newline(text):
    return '\n' if '\n' in text and '\r\n' not in text else '\r\n'


def plugins_txt(text, want, gone, star=True):
    """plugins.txt, one plugin a line, # for comments. With star, every plugin is listed and '*' marks the active ones
    (Skyrim Special Edition, Fallout 4, Starfield); without, only the active ones are listed (Oblivion, Fallout 3 and
    New Vegas, Skyrim), or every plugin in load order (Skyrim's loadorder.txt)."""
    nl, wants = newline(text), {k.lower(): (k, on) for k, on in want.items()}
    drop, out, seen = {g.lower() for g in gone} - set(wants), [], set()
    for line in text.splitlines():
        name = line.strip().lstrip('*').strip()
        low = name.lower()
        if line.lstrip().startswith('#') or low not in wants and low not in drop:
            out.append(line)
        elif low in wants and low not in seen:  # the user's spelling and place are kept
            seen.add(low)
            on = wants[low][1]
            if on or star:
                out.append(('*' if star and on else '') + name)
    out += [('*' if star and on else '') + k for low, (k, on) in wants.items() if low not in seen and (on or star)]
    return nl.join(out) + nl if out else ''


def morrowind_ini(text, want, gone):
    """Morrowind.ini: its [Game Files] section lists the active plugins in order, GameFile0=Morrowind.esm and on."""
    nl, lines = newline(text), text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().lower() == '[game files]'), None)
    if start is None:
        lines, start = lines + ['[Game Files]'], len(lines)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith('[')), len(lines))
    entry = re.compile(r'\s*GameFile\d+\s*=\s*(.*?)\s*$', re.I)
    have = [m.group(1) for line in lines[start + 1:end] if (m := entry.match(line))]
    files = [f for f in plugins_txt(nl.join(have), want, gone, star=False).splitlines()]
    rest = [line for line in lines[start + 1:end] if not entry.match(line)]  # blank lines, other settings
    return nl.join(lines[:start + 1] + [f'GameFile{n}={f}' for n, f in enumerate(files)] + rest + lines[end:]) + nl


def rimworld(text, want, gone, order=None):
    """ModsConfig.xml: <activeMods> lists the active mods' packageIds, in load order, one <li> each. order: the
    whole list, in a new order (see rimworld_sort)."""
    text = re.sub(r'<activeMods\s*/>', '<activeMods>\n  </activeMods>', text)
    m = re.search(r'<activeMods>(.*?)([ \t]*</activeMods>)', text, re.S)
    if not m:
        raise ValueError('ModsConfig.xml has no list of active mods')
    nl = newline(text)
    indent = (re.search(r'\n([ \t]*)<li>', m.group(1)) or re.search(r'\n([ \t]*)<activeMods>', text) or [0, ''])[1]
    indent = indent if '<li>' in m.group(1) else indent + '  '
    ids = order if order is not None else plugins_txt('\n'.join(rimworld_active(text)), want, gone, star=False).splitlines()
    return text[:m.start(1)] + nl + ''.join(f'{indent}<li>{escape(i)}</li>{nl}' for i in ids) + text[m.start(2):]


def rimworld_active(text):
    """ModsConfig.xml's active mods, in load order."""
    m = re.search(r'<activeMods>(.*?)</activeMods>', text, re.S)
    return [unescape(i) for i in re.findall(r'<li>\s*(.*?)\s*</li>', m.group(1), re.S)] if m else []


# ---- RimWorld's sort ----

FIRST = ('brrainz.harmony', 'ludeon.rimworld', 'ludeon.rimworld.royalty', 'ludeon.rimworld.ideology',
         'ludeon.rimworld.biotech', 'ludeon.rimworld.anomaly', 'ludeon.rimworld.odyssey')  # Harmony, Core, the DLCs
AFTER = ('modDependencies/li/packageId', 'modDependenciesByVersion/*/li/packageId', 'loadAfter/li',
         'loadAfterByVersion/*/li', 'forceLoadAfter/li')
BEFORE = ('loadBefore/li', 'loadBeforeByVersion/*/li', 'forceLoadBefore/li')


def rimworld_about(mods):
    """{packageId: (what it loads after, what it loads before)} of the RimWorld mods the game sees from its Mods folder
    mods: Core and the DLCs (Data), the Mods folder, and Steam's Workshop folder of RimWorld. Every version's
    lists count (shortcut: not only the game's own version's)."""
    mods = Path(mods)
    places = [mods.parent / 'Data', mods] + ([mods.parents[2] / 'workshop' / 'content' / '294100']
                                            if len(mods.parents) > 2 else [])
    out = {}
    for place in places:
        for d in sorted(place.iterdir()) if place.is_dir() else ():
            try:
                root = ET.parse(d / 'About' / 'About.xml').getroot()
            except (OSError, ET.ParseError):
                continue
            pid = (root.findtext('packageId') or '').strip().lower()
            if pid and pid not in out:  # the first one found is the one the game loads
                out[pid] = tuple({(e.text or '').strip().lower() for path in paths for e in root.findall(path)} - {''}
                                 for paths in (AFTER, BEFORE))
    return out


def rimworld_sort(ids, about):
    """ids (the active packageIds, in their order) sorted so each mod loads after those it needs or asks to load after,
    and before those it asks to load before (about: see rimworld_about): Harmony, Core and the DLCs first, the
    others in the order they were where nothing asks otherwise. Returns (the new order, []), or (ids, a loop: mods
    that each must load after the next, the last after the first), which the app reports and does not guess."""
    rank = {p: n for n, p in enumerate(ids)}
    need = {p: set() for p in ids}  # need[p]: the mods p loads after
    for p in ids:
        after, before = about.get(p, ((), ()))
        need[p] |= {q for q in after if q in rank and q != p}
        for q in before:
            if q in rank and q != p:
                need[q].add(p)
    key = lambda p: (FIRST.index(p) if p in FIRST else len(FIRST), rank[p])
    out, left = [], set(ids)
    while left:
        ready = [p for p in left if not need[p] & left]
        if not ready:  # every mod left waits for another: follow what they wait for until one comes back
            p, seen = min(left, key=key), []
            while p not in seen:
                seen.append(p)
                p = min(need[p] & left, key=key)
            return list(ids), seen[seen.index(p):]
        p = min(ready, key=key)
        out.append(p)
        left.discard(p)
    return out, []


def bannerlord(text, want, gone):
    """LauncherData.xml: <SingleplayerData><ModDatas> has a <UserModData> per module, with its <Id> and
    <IsSelected>."""
    text = re.sub(r'(<SingleplayerData>\s*)<ModDatas\s*/>', r'\1<ModDatas>\n    </ModDatas>', text)
    m = re.search(r'<SingleplayerData>\s*<ModDatas>(.*?)([ \t]*</ModDatas>)', text, re.S)
    if not m:
        raise ValueError('LauncherData.xml has no list of single player modules')
    nl, parts = newline(text), re.split(r'(<UserModData>.*?</UserModData>)', m.group(1), flags=re.S)
    gap = parts[0] if len(parts) > 1 else nl + '      '  # what comes before a module: a new line and its indent
    drop, seen, body = set(gone) - set(want), set(), ''
    for space, block in zip(parts[0::2], parts[1::2]):
        mid = unescape(re.search(r'<Id>(.*?)</Id>', block, re.S).group(1).strip()) if '<Id>' in block else None
        if mid in drop:
            continue
        if mid in want:
            seen.add(mid)
            block = re.sub(r'<IsSelected>.*?</IsSelected>', f'<IsSelected>{str(want[mid]).lower()}</IsSelected>', block)
        body += space + block
    pad = gap.rsplit('\n', 1)[-1]
    for mid, on in want.items():
        if mid not in seen:
            body += (f'{gap}<UserModData>{nl}{pad}  <Id>{escape(mid)}</Id>{nl}{pad}  <IsSelected>{str(on).lower()}'
                     f'</IsSelected>{nl}{pad}</UserModData>')
    return text[:m.start(1)] + body + (parts[-1] if len(parts) > 1 else nl) + text[m.start(2):]


def bg3(text, want, gone, info):
    """modsettings.lsx: node Mods lists a ModuleShortDesc (Folder, MD5, Name, UUID, Version64...) per active mod, in
    load order; files from before Patch 7 also have node ModOrder, with a Module (UUID) per mod. info: each new mod's
    entry (see bg3_module)."""
    root = ET.fromstring(text)
    mods, order = root.find(".//node[@id='Mods']/children"), root.find(".//node[@id='ModOrder']/children")
    if mods is None:
        raise ValueError('modsettings.lsx has no list of mods')

    def uuid(node):
        a = node.find("attribute[@id='UUID']")
        return (a.get('value') or '').lower() if a is not None else ''

    drop = {g.lower() for g in gone} - {k.lower() for k in want} | {k.lower() for k, on in want.items() if not on}
    changed = False
    for parent in [p for p in (mods, order) if p is not None]:
        for node in list(parent):
            if uuid(node) in drop:
                parent.remove(node)
                changed = True
    have = {uuid(n) for n in mods}
    sample = mods.find("node[@id='ModuleShortDesc']")  # the attributes, as this version of the game writes them
    shape = [dict(a.attrib) for a in sample.findall('attribute')] if sample is not None else [
        {'id': i, 'type': t, 'value': ''} for i, t in (('Folder', 'LSString'), ('MD5', 'LSString'), ('Name', 'LSString'),
                                                        ('PublishHandle', 'uint64'), ('UUID', 'guid'), ('Version64', 'int64'))]
    for k, on in want.items():
        if on and k.lower() not in have:
            mod, node = info[k], ET.SubElement(mods, 'node', id='ModuleShortDesc')
            for a in shape:
                ET.SubElement(node, 'attribute', {**a, 'value': str(mod.get(a['id'], '0' if a['type'].startswith(
                    ('uint', 'int')) else ''))})
            if order is not None:
                kind = next((a['type'] for a in shape if a['id'] == 'UUID'), 'FixedString')
                ET.SubElement(ET.SubElement(order, 'node', id='Module'), 'attribute', id='UUID', value=mod['UUID'],
                              type=kind)
            changed = True
    if not changed:
        return text
    ET.indent(root, '  ')
    return newline(text).join(['<?xml version="1.0" encoding="UTF-8"?>', *ET.tostring(root, 'unicode').split('\n'), ''])


# ---- the game's list file ----

def list_file(rule, folder):
    """The game's list file: of the rule's activate 'files' (in the game folder when relative), the one changed last.
    None when the game has not made one yet."""
    found = [p for f in rule['activate']['files'] if (p := Path(folder, games.expand(f))).is_file()]
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def managed_by(rule, folder):
    """'Vortex' or 'Mod Organizer 2' when that mod manager manages the game in folder (its files are there), else ''.
    The game's list is theirs then."""
    data = Path(folder, rule.get('dir', ''))
    if (data / '__folder_managed_by_vortex').exists() or any(data.glob('vortex.deployment*.json')):
        return 'Vortex'
    for ini in Path(os.environ.get('LOCALAPPDATA', ''), 'ModOrganizer').glob('*/ModOrganizer.ini'):
        try:
            m = re.search(r'^gamePath\s*=\s*(?:@ByteArray\()?(.*?)\)?\s*$', ini.read_text('utf-8', 'replace'), re.M)
        except OSError:
            continue
        if m and os.path.normcase(os.path.abspath(m.group(1).replace('\\\\', '\\'))) == mod_installer.fkey(folder):
            return 'Mod Organizer 2'
    return ''


def where(rule, folder):
    """(the game's list file, '') when the app may change it, else (None, why not)."""
    who = managed_by(rule, folder)
    if who:
        return None, f'{who} manages this game, so its list of mods is in {who}'
    path = list_file(rule, folder)
    return (path, '') if path else (None, f"{rule['name']} has not made its list of mods yet (start the game once)")


def change(p, edit, enc='utf-8'):
    """Edit the list file p: edit gets its text and gives the new one. Its byte order mark and the bytes the
    encoding cannot read stay; the file is copied into backups\\lists before the app first changes it."""
    raw = p.read_bytes()
    bom = raw.startswith(codecs.BOM_UTF8)
    text = raw[3 if bom else 0:].decode(enc, 'surrogateescape')
    new = edit(text)
    if new == text:
        return
    kept = mod_installer.BACKUPS / 'lists' / f'{hashlib.sha1(os.path.normcase(p).encode()).hexdigest()[:8]}-{p.name}'
    if not kept.exists():  # the list as it was before the app's first change
        kept.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, kept)
    tmp = p.with_name(p.name + '.wsg-new')
    tmp.write_bytes((codecs.BOM_UTF8 if bom else b'') + new.encode(enc, 'surrogateescape'))
    os.replace(tmp, p)


def write(rule, folder, want, gone=(), info=None):
    """Write want ({entry: on}, in install order) and gone (entries of mods taken away) into the game's own list.
    Returns '' once done (or nothing changed), else why it could not."""
    act, gone = rule['activate'], set(gone) - set(want)
    if not want and not gone:
        return ''
    path, why = where(rule, folder)
    if not path:
        return why
    kind = act['kind']
    enc = 'cp1252' if kind in ('plugins_txt', 'morrowind_ini') else 'utf-8'  # the Bethesda games' lists are Windows-1252
    change(path, {'plugins_txt': lambda t: plugins_txt(t, want, gone, act.get('star', True)),
                  'morrowind_ini': lambda t: morrowind_ini(t, want, gone), 'rimworld': lambda t: rimworld(t, want, gone),
                  'bannerlord': lambda t: bannerlord(t, want, gone),
                  'bg3': lambda t: bg3(t, want, gone, info or {})}[kind], enc)
    if act.get('loadorder') and path.with_name('loadorder.txt').is_file():  # every plugin, active or not, in order
        change(path.with_name('loadorder.txt'), lambda t: plugins_txt(t, dict.fromkeys(want, True), gone, False), enc)
    return ''


def sort_rimworld(rule, folder):
    """Sort RimWorld's list of active mods (see rimworld_sort). Returns (how many mods moved, a loop, why not)."""
    path, why = where(rule, folder)
    if not path:
        return 0, [], why
    ids = rimworld_active(path.read_text('utf-8-sig'))
    order, loop = rimworld_sort(ids, rimworld_about(folder))
    if not loop:
        change(path, lambda t: rimworld(t, {}, (), order))
    return sum(a != b for a, b in zip(ids, order)), loop, ''


def states(rule, folder):
    """{plugin, lowercase: active?} by the game's own list: the plugins it lists, and those the game loads by itself
    (the rule's implicit ones, and the Creation Club's in its .ccc file). A plugin it does not list is off. RimWorld:
    {package id, lowercase: True} of its active mods. None when the app cannot read a list: another game, no list
    yet, or a mod manager keeps it."""
    act = rule.get('activate') or {}
    path = where(rule, folder)[0] if act.get('kind') in ('plugins_txt', 'morrowind_ini', 'rimworld') else None
    if not path:
        return None
    if act['kind'] == 'rimworld':
        return {p.lower(): True for p in rimworld_active(path.read_text('utf-8-sig', 'replace'))}
    raw = path.read_bytes()
    text = raw[3 if raw.startswith(codecs.BOM_UTF8) else 0:].decode('cp1252', 'replace')
    if act['kind'] == 'morrowind_ini':
        out = {m.group(1).lower(): True for m in re.finditer(r'(?im)^\s*GameFile\d+\s*=\s*(.*?)\s*$', text)}
    else:
        out = {line.strip().lstrip('*').strip().lower(): line.strip().startswith('*') or not act.get('star', True)
               for line in text.splitlines() if line.strip() and not line.strip().startswith('#')}
    ccc = Path(folder, act['ccc']) if act.get('ccc') else None
    for name in act.get('implicit', []) + (ccc.read_text('cp1252', 'replace').split() if ccc and ccc.is_file() else []):
        out[name.lower()] = True
    return out


def loot():
    """LOOT, the Bethesda games' load order sorter, when it is installed: its exe, else None."""
    places = [games.reg(root, r'Software\LOOT')[0].get('Installed Path') for root in ('HKEY_LOCAL_MACHINE', 'HKEY_CURRENT_USER')]
    places += [os.path.expandvars(p) for p in (r'%LOCALAPPDATA%\Programs\LOOT', r'%ProgramFiles%\LOOT')]
    return next((exe for p in places if p and (exe := Path(p, 'LOOT.exe')).is_file()), None)
