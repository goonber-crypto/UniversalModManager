"""Puts a downloaded mod into a game's folder by the game's rules: Thunderstore's own rules for its games,
game_rules.json for the rest. A mod with a FOMOD installer, or a download that holds several versions of a
mod, first asks which parts to install. Every install is recorded in installed.json: that is how clashes with
installed mods are found, how an update removes the files of the version it replaces, and how Remove and
Turn off find a mod's files (and the game files it replaced, kept in backups)."""
import ctypes
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from mod_sources import USER_AGENT, ssl_context

# APP_DIR: the files that ship with the app, only read (the build's _internal folder). DATA_DIR: the user's data, next
# to the exe of the build (a portable folder), or next to the scripts.
APP_DIR = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
DATA_DIR = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
RULES_FILE = APP_DIR / 'game_rules.json'
INSTALLED_FILE = DATA_DIR / 'installed.json'
DOWNLOADS = DATA_DIR / 'downloads'  # a cache: emptied when the app starts
BACKUPS = DATA_DIR / 'backups'
OFF = DATA_DIR / 'off'  # turned-off mods from before staging, of folders that had no room beside them
STAGING = DATA_DIR / 'staging'  # staged mods of folders that have no room beside them (see staging_dir)
JOURNAL = DATA_DIR / 'staging.json'  # a move into staging under way (see journaled): finished by replay
MODPACKS = DATA_DIR / 'modpacks'  # modpack files handed to a launcher (to_launcher): kept, the launcher may want them again
KEPT = DATA_DIR / 'kept'  # downloads kept for reinstalls (Keep downloaded files): see keep
KEEP_BYTES = 0  # how much kept\ may hold, the oldest going first; 0: nothing is kept. workshop_grabber sets it
DB_LOCK = threading.RLock()  # installed.json: installs, the Library's changes and update checks run in different threads
TAR = Path(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'tar.exe')  # Windows' own bsdtar: zip, 7z, rar
ARCHIVES = ('.zip', '.7z', '.rar')


def safe(name):
    """A file or folder name Windows accepts."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(name)).strip(' .') or '_'


def join(*parts):
    return '/'.join(p.strip('/') for p in parts if p and p.strip('/'))


def inside(rel):
    """rel, checked to stay inside the folder it is relative to (a mod's paths come from its archive)."""
    parts = [p for p in str(rel).replace('\\', '/').split('/') if p not in ('', '.')]
    if not parts or '..' in parts or any(':' in p for p in parts):
        raise ValueError(f'unsafe path in the mod: {rel}')
    return '/'.join(parts)


def walk(root):
    """Paths ('a/b.txt') of the regular files under root."""
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not os.path.islink(os.path.join(d, x))]
        out += [Path(d, f).relative_to(root).as_posix() for f in files if not os.path.islink(os.path.join(d, f))]
    return sorted(out)


def note(job, text, url=None):
    """A step for the user, shown under the job (once)."""
    if not any(s['text'] == text for s in job['steps']):
        job['steps'].append({'text': text, **({'url': url} if url else {})})


def read_json(path):
    try:
        return json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=1), 'utf-8')
    os.replace(tmp, path)


# ---- rules ----

def rule_for(game, kind=None):
    """game_rules.json's rule for a game (a folder key), for one kind of mod (Minecraft has several)."""
    rules = json.loads(RULES_FILE.read_text('utf-8'))
    game = 'minecraft' if game.startswith('minecraft:') else game  # an instance (minecraft:<launcher>:<name>)
    rule = dict(rules.get(game) or rules['default'])
    for _ in range(5):  # "like": start from another game's rule
        if 'like' not in rule:
            break
        base = rules[rule.pop('like')]
        if 'activate' in base and 'activate' in rule:  # a like rule's activate changes only the fields it lists
            rule['activate'] = {**base['activate'], **rule['activate']}
        rule = {**base, **rule}
    rule = {**rule, **(rule.get('types') or {}).get(kind or 'mod', {})}
    rule.setdefault('name', game)
    return rule


def layout(root, rule, title):
    """(files, options, found) for an unpacked mod, by a game_rules.json rule. files: [(source, path in the
    picked folder, tracked)]. options: the top folders to choose from when the download holds several versions
    of the mod. found: False when the rule's markers matched nothing, so the files went in as they are."""
    files = walk(root)
    dest, markers = rule.get('dir', ''), [m.lower() for m in rule.get('markers') or []]
    entries = set(files) | {f.rsplit('/', n)[0] for f in files for n in range(1, f.count('/') + 1)}
    holders = {e.rpartition('/')[0] for e in entries if any(fnmatch.fnmatch(e.rpartition('/')[2].lower(), m) for m in markers)}
    tops = sorted(h for h in holders if not any(o != h and (o == '' or h.startswith(o + '/')) for o in holders))

    def under(f, top):
        return not top or f.startswith(top + '/')

    if markers and not tops:  # no marker: loose files of known types go to their folder, the rest as they are
        loose = {k.lower(): v for k, v in (rule.get('loose') or {}).items()}
        place = {f: loose.get(os.path.splitext(f)[1].lower()) for f in files}
        return ([(root / f, join(dest, place[f], f.rpartition('/')[2]) if place[f] else join(dest, f), True) for f in files],
                [], any(place.values()))
    if rule.get('keep_folder'):  # one folder per mod, named as in the download (or after the mod)
        return [(root / f, join(dest, t.rpartition('/')[2] if t else safe(title), f[len(t) + 1:] if t else f), True)
                for t in tops or [''] for f in files if under(f, t)], [], True
    if len(tops) > 1:
        return [], tops, True
    top = tops[0] if tops else ''
    return [(root / f, join(dest, f[len(top) + 1:] if top else f), True) for f in files if under(f, top)], [], True


def flatten(rules, prefix=''):
    """Thunderstore install rules, sub-routes included, with their full routes."""
    out = []
    for r in rules or []:
        route = join(prefix, r['route'])
        out.append({'route': route, 'key': route.lower().split('/'), 'default': bool(r.get('isDefaultLocation')),
                    'exts': [e.lower() for e in r.get('defaultFileExtensions') or []],
                    'tracking': r.get('trackingMethod') or 'subdir'})
        out += flatten(r.get('subRoutes'), route)
    return out


def layout_thunderstore(root, rule, pkg, archive):
    """Files of a Thunderstore package by its game's rules, as r2modman (Thunderstore's mod manager) places them:
    a folder named like a route ("plugins", "BepInEx/config"...) goes to that route; other files go by their
    extension, or to the default route. Routes tracked by "subdir" get a Namespace-Name folder per package."""
    name = pkg['name']
    skip = {s.lower() for s in rule['exclude']}
    files = [f for f in walk(root) if f.lower() not in skip]  # package files at the top: manifest.json, icon...
    if name in rule['loaders']:  # the mod loader itself (BepInExPack...): its folder goes into the game folder
        base = rule['loaders'][name].strip('/').lower()
        return [(root / f, f[len(base) + 1:] if base else f, True) for f in files if not base or f.lower().startswith(base + '/')]
    routes = flatten(rule['rules'])
    if not routes:  # no rules known for this game's mod loader: a folder per package
        return [(root / f, join(name, f), True) for f in files]
    default = next((r for r in routes if r['default']), routes[0])
    if default['tracking'] == 'package-zip':  # the loader reads the package zip itself
        return [(archive, join(default['route'], name + '.zip'), True)]
    by_ext = sorted(((e, r) for r in routes for e in r['exts']), key=lambda x: -len(x[0]))  # ".mm.dll" before ".dll"
    longest = sorted(routes, key=lambda r: -len(r['key']))
    out = []
    for f in files:
        parts = f.split('/')
        low = [p.lower() for p in parts]
        hit = None
        for i in range(len(parts) - 1):  # the first folder that is a route
            r = next((r for r in longest if low[max(0, i + 1 - len(r['key'])):i + 1] == r['key']), None) or \
                next((r for r in routes if low[i] == r['key'][-1]), None)
            if r:
                hit = (r, parts[i + 1:])
                break
        r, rest = hit or (next((r for e, r in by_ext if low[-1].endswith(e)), default), parts)
        sub = [name] if r['tracking'] in ('subdir', 'subdir-no-flatten') else []
        out.append((root / f, join(r['route'], *sub, *rest), r['tracking'] != 'none'))
    return out


# ---- FOMOD: the installer format with options and steps that many Nexus Mods mods use ----

HOW = {'SelectExactlyOne': 'pick one', 'SelectAtMostOne': 'pick one or none', 'SelectAtLeastOne': 'pick one or more',
       'SelectAll': 'all of them', 'SelectAny': 'pick any'}


def _num(text):
    try:
        return int(text or 0)
    except ValueError:
        return 0


def _kids(el, tag):
    return [c for c in el if c.tag == tag] if el is not None else []


def _cond(el):
    """A FOMOD condition (<dependencies>, <visible>) as (operator, items). None: always met."""
    if el is None:
        return None
    items = []
    for c in el:
        if c.tag == 'flagDependency':
            items.append(('flag', c.get('flag', ''), c.get('value', '')))
        elif c.tag == 'fileDependency':
            items.append(('file', c.get('file', ''), c.get('state', 'Active')))
        elif c.tag == 'gameDependency':
            items.append(('game', c.get('version', ''), ''))
        elif c.tag.endswith('seDependency'):  # foseDependency: the script extender (SKSE, F4SE, NVSE, OBSE...)
            items.append(('se', c.get('version', ''), ''))
        elif c.tag == 'dependencies':
            items.append(_cond(c))
        # fommDependency (a version of the old Fallout Mod Manager): met
    return el.get('operator', 'And'), items


def met(cond, flags, exists):
    """Is a FOMOD condition met? exists: what it sees of the game (Seen), or a function that says whether a file is
    there (then plugins count as active, and versions as new enough)."""
    if not cond or not cond[1]:
        return True
    results = []
    for it in cond[1]:
        if it[0] == 'flag':
            results.append(flags.get(it[1], '') == it[2])
        elif it[0] == 'file':
            results.append(exists.file(it[1], it[2]) if isinstance(exists, Seen) else exists(it[1]) != (it[2] == 'Missing'))
        elif it[0] in ('game', 'se'):
            results.append(exists.version(it[0], it[1]) if isinstance(exists, Seen) else True)
        else:
            results.append(met(it, flags, exists))
    return any(results) if cond[0] == 'Or' else all(results)


def file_version(path):
    """A Windows program's file version, (major, minor, build, revision), or None without one."""
    ver = ctypes.windll.version
    ver.GetFileVersionInfoSizeW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
    ver.GetFileVersionInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    ver.VerQueryValueW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p),
                                   ctypes.POINTER(ctypes.c_uint32)]
    size = ver.GetFileVersionInfoSizeW(str(path), None)
    buf = ctypes.create_string_buffer(size) if size else None
    p, n = ctypes.c_void_p(), ctypes.c_uint32()
    if not buf or not ver.GetFileVersionInfoW(str(path), 0, size, buf) or \
            not ver.VerQueryValueW(buf, '\\', ctypes.byref(p), ctypes.byref(n)) or n.value < 52:
        return None
    info = (ctypes.c_uint32 * 4).from_address(p.value)  # VS_FIXEDFILEINFO: signature, its version, then the file's
    return info[2] >> 16, info[2] & 0xFFFF, info[3] >> 16, info[3] & 0xFFFF


def version_of(text):
    """'1.5.97' as (1, 5, 97, 0), to compare with file_version."""
    parts = [int(x) if x.isdigit() else 0 for x in re.split(r'[.,\s]+', text.strip()) if x][:4]
    return tuple(parts + [0] * (4 - len(parts)))


class Seen:
    """What a FOMOD installer's conditions see of the game (fomod: the install's state, see arrange): the files in
    the game's mod folder (call it with a path), plugins on or off in the game's own list (load_order.states), the
    versions of the game's exe and of its script extender's loader. A condition the app cannot check is taken as
    met, and named in fomod['unknown'], for a note."""

    def __init__(self, fomod):
        self.fomod, self.states = fomod, None

    def __call__(self, rel):
        try:
            return Path(self.fomod['base'], *inside(rel).split('/')).exists()
        except ValueError:
            return False

    def unknown(self, what):
        if what not in self.fomod.setdefault('unknown', []):
            self.fomod['unknown'].append(what)
        return True

    def file(self, rel, state):
        """fileDependency: is the file there (Missing), and is a plugin on (Active) or off (Inactive) in the list?"""
        name, there = rel.replace('\\', '/').rsplit('/', 1)[-1], self(rel)
        if not there or state == 'Missing':
            return not there and state == 'Missing'
        if not name.lower().endswith(('.esp', '.esm', '.esl')):  # other files are active when they are there
            return state == 'Active'
        if self.states is None:
            import load_order  # here, not at the top: load_order imports this module
            self.states = load_order.states(self.fomod.get('rule') or {}, self.fomod.get('folder', '')) or {}
        if not self.states:
            return self.unknown(f'whether {name} is {state.lower()}')
        return self.states.get(name.lower(), False) == (state == 'Active')

    def version(self, what, want):
        """gameDependency, foseDependency: is the game's exe, or the script extender's loader, that version or newer?"""
        folder, exe = Path(self.fomod.get('folder') or '.'), (self.fomod.get('rule') or {}).get('exe')
        path = (folder / exe if exe else None) if what == 'game' else next(folder.glob('*_loader.exe'), None)
        have = file_version(path) if path and path.is_file() else None
        if not have:
            return self.unknown("the game's version" if what == 'game' else "the script extender's version")
        return have >= version_of(want)


def _files(el):
    out = []
    for f in [c for c in el if c.tag in ('file', 'folder')] if el is not None else []:
        src = f.get('source', '').replace('\\', '/').strip('/')
        dst = f.get('destination')
        if dst is None:
            dst = src
        elif f.tag == 'file' and (dst == '' or dst.endswith(('/', '\\'))):  # a folder: the file keeps its name
            dst = join(dst.replace('\\', '/'), src.rpartition('/')[2])
        out.append({'src': src, 'dst': dst.replace('\\', '/').strip('/'), 'folder': f.tag == 'folder',
                    'priority': _num(f.get('priority'))})
    return out


def _sorted(el, items):
    """FOMOD's order attribute: Explicit keeps the file's order, Ascending (the default) and Descending sort by name."""
    order = el.get('order', 'Ascending') if el is not None else 'Explicit'
    return items if order == 'Explicit' else sorted(items, key=lambda x: x['name'].lower(), reverse=order == 'Descending')


def fomod_load(path):
    """A FOMOD ModuleConfig.xml as {'name', 'required', 'steps', 'conditional'}."""
    data = path.read_bytes()
    try:
        root = ET.fromstring(data)
    except ET.ParseError:  # often saved in another encoding than the one it declares
        text = data.decode('utf-16' if data[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig', 'replace')
        root = ET.fromstring(re.sub(r'^\s*<\?xml[^>]*\?>', '', text))
    for el in root.iter():
        el.tag = el.tag.rpartition('}')[2]  # namespaces are not used
    steps = []
    for s in _kids(root.find('installSteps'), 'installStep'):
        groups_el = s.find('optionalFileGroups')
        groups = []
        for g in _kids(groups_el, 'group'):
            plugins_el = g.find('plugins')
            plugins = []
            for p in _kids(plugins_el, 'plugin'):
                kind = {'default': 'Optional', 'patterns': []}
                td = p.find('typeDescriptor')
                t, dt = (td.find('type'), td.find('dependencyType')) if td is not None else (None, None)
                if t is not None:
                    kind['default'] = t.get('name', 'Optional')
                elif dt is not None:
                    d = dt.find('defaultType')
                    kind['default'] = d.get('name', 'Optional') if d is not None else 'Optional'
                    for pat in _kids(dt.find('patterns'), 'pattern'):
                        pt = pat.find('type')
                        kind['patterns'].append((_cond(pat.find('dependencies')), pt.get('name', 'Optional') if pt is not None else 'Optional'))
                plugins.append({'name': p.get('name', ''), 'desc': (p.findtext('description') or '').strip(),
                                'files': _files(p.find('files')), 'type': kind,
                                'flags': [(f.get('name', ''), (f.text or '').strip()) for f in _kids(p.find('conditionFlags'), 'flag')]})
            groups.append({'name': g.get('name', ''), 'type': g.get('type', 'SelectAny'), 'plugins': _sorted(plugins_el, plugins)})
        steps.append({'name': s.get('name', ''), 'visible': _cond(s.find('visible')), 'groups': _sorted(groups_el, groups)})
    cfi = root.find('conditionalFileInstalls')
    conditional = [(_cond(p.find('dependencies')), _files(p.find('files')))
                   for p in _kids(cfi.find('patterns') if cfi is not None else None, 'pattern')]
    return {'name': root.findtext('moduleName') or '', 'required': _files(root.find('requiredInstallFiles')),
            'steps': _sorted(root.find('installSteps'), steps), 'conditional': conditional}


def choice(options, title):
    """A one-step installer that asks which of several folders (versions of a mod) to install."""
    plugins = [{'name': o, 'desc': '', 'type': {'default': 'Optional', 'patterns': []}, 'flags': [],
                'files': [{'src': o, 'dst': '', 'folder': True, 'priority': 0}]} for o in options]
    return {'name': title, 'required': [], 'conditional': [],
            'steps': [{'name': 'The download holds several versions: pick one', 'visible': None,
                       'groups': [{'name': 'Version', 'type': 'SelectExactlyOne', 'plugins': plugins}]}]}


def kind_of(plugin, flags, exists):
    t = plugin['type']
    return next((k for c, k in t['patterns'] if met(c, flags, exists)), t['default'])


def fomod_next(cfg, state, exists):
    """The next step to show, as the panel draws it, or None when every visible step is answered."""
    while state['step'] < len(cfg['steps']) and not met(cfg['steps'][state['step']]['visible'], state['flags'], exists):
        state['step'] += 1
    if state['step'] == len(cfg['steps']):
        return None
    view = {'name': cfg['steps'][state['step']]['name'], 'n': state['step'], 'groups': []}
    for g in cfg['steps'][state['step']]['groups']:
        types = [kind_of(p, state['flags'], exists) for p in g['plugins']]
        on = [k for k, t in enumerate(types) if t in ('Required', 'Recommended')]
        if g['type'] == 'SelectAll':
            on = list(range(len(types)))
        elif g['type'] in ('SelectExactlyOne', 'SelectAtMostOne'):
            on = on[:1]
        if not on and g['type'] in ('SelectExactlyOne', 'SelectAtLeastOne'):
            on = [next((k for k, t in enumerate(types) if t != 'NotUsable'), 0)]
        view['groups'].append({'name': g['name'], 'type': g['type'], 'how': HOW.get(g['type'], ''), 'on': on,
                               'plugins': [{'name': p['name'], 'desc': p['desc'][:600], 'type': t}
                                           for p, t in zip(g['plugins'], types)]})
    return view


def fomod_pick(cfg, state, picks, exists):
    """Take the user's picks (per group of the step shown: the chosen plugin numbers), checked against the
    group's rule. Sets the chosen plugins' flags and moves to the next step."""
    groups = cfg['steps'][state['step']]['groups']
    try:
        picks = [{int(k) for k in p} for p in picks]
    except (TypeError, ValueError):
        raise ValueError('Bad answer') from None
    if len(picks) != len(groups):
        raise ValueError('Bad answer')
    chosen = []
    for g, p in zip(groups, picks):
        types = [kind_of(x, state['flags'], exists) for x in g['plugins']]
        p = {k for k in p if 0 <= k < len(types) and types[k] != 'NotUsable'} | {k for k, t in enumerate(types) if t == 'Required'}
        if g['type'] == 'SelectAll':
            p = set(range(len(types)))
        n = len(p)
        if (g['type'] == 'SelectExactlyOne' and n != 1) or (g['type'] == 'SelectAtMostOne' and n > 1) or \
                (g['type'] == 'SelectAtLeastOne' and n < 1):
            raise ValueError(f'{g["name"] or "Options"}: {HOW[g["type"]]}')
        chosen.append(sorted(p))
    for g, p in zip(groups, chosen):
        for k in p:
            state['flags'].update(g['plugins'][k]['flags'])
    state['chosen'][state['step']] = chosen
    state['step'] += 1


def fomod_files(cfg, state, home, exists):
    """[(source file, path under the game's mod folder)] for the choices made, in priority order."""
    entries = list(cfg['required'])
    for n, chosen in sorted(state['chosen'].items()):
        for g, p in zip(cfg['steps'][n]['groups'], chosen):
            for k in p:
                entries += g['plugins'][k]['files']
    entries += [f for cond, files in cfg['conditional'] if met(cond, state['flags'], exists) for f in files]
    out = {}
    for e in sorted(entries, key=lambda e: e['priority']):  # a higher priority comes later and wins
        src = home / e['src']
        if e['folder']:
            for f in walk(src) if src.is_dir() else []:
                out[join(e['dst'], f).lower()] = (src / f, join(e['dst'], f))
        elif src.is_file():
            out[e['dst'].lower()] = (src, e['dst'])
    return list(out.values())


def fomod_answer(fomod, picks):
    """The user's picks for the step shown. Returns the next step to show, or None when all are answered."""
    exists = Seen(fomod)
    fomod_pick(fomod['cfg'], fomod['state'], picks, exists)
    return fomod_next(fomod['cfg'], fomod['state'], exists)


# ---- installed.json: package key -> files, per game folder ----

def fkey(folder):
    return os.path.normcase(os.path.abspath(folder))


_db = (None, {})  # installed.json as installed() last read it: (its path and stat, its data)


def installed(folder):
    """{package key: record} of the mods this app installed in folder. A record: 'title', 'version', 'files',
    'incompatible'; and when known 'icon', 'page', 'ref' (how mod_sources finds it again), 'required_by' (the
    mods that needed it), 'took' ({path: key of the mod that had the file before}), 'over' (mods it was installed
    over, despite a clash), 'latest' and 'checked' (the last update check), 'off' (turned off: 'staged', or
    '.disabled' for Minecraft's renamed jars), 'when' (when it was last installed), 'staged' (its staging folder:
    every file of it, as laid out in folder), 'deploy' ('link': its files in folder are hardlinks; 'copy') and
    'keep' ({path: key of a mod whose version of the file the user turned down for this one's: see prefer}).
    The file is read again only once it changed (the panel asks every second): the records are shared, read only.
    Changes go through read_json, as in put()."""
    global _db
    try:
        s = INSTALLED_FILE.stat()
    except OSError:  # nothing installed yet
        return {}
    at, db = (INSTALLED_FILE, s.st_ino, s.st_mtime_ns, s.st_size), _db  # write_json makes a new file: a new st_ino
    if db[0] != at:
        db = _db = (at, read_json(INSTALLED_FILE))
    return db[1].get(fkey(folder), {})


def clashes(folder, pkg, files):
    """Why installing pkg's files into folder needs the user's OK, as [(the other mod's key, why)]: it overwrites
    files of an installed mod, or an author says the two mods do not work together. Turned-off mods do not count."""
    mine, mods = {rel.lower() for _, rel, tracked in files if tracked}, installed(folder)
    picked = {f.lower(): k for f, k in mods.get(pkg['key'], {}).get('keep', {}).items()}  # the user gave pkg these
    out = []
    for key, m in mods.items():
        if key == pkg['key'] or m.get('off'):
            continue
        kept = {f.lower() for f, k in m.get('keep', {}).items() if k == pkg['key']}  # the user gave m these over pkg
        same = sorted(f for f in m['files'] if f.lower() in mine and f.lower() not in kept and picked.get(f.lower()) != key)
        if same:
            out.append((key, f"{pkg['title']} overwrites {len(same)} file{'s' if len(same) > 1 else ''} of {m['title']}, like {same[0]}"))
        if key in (pkg.get('incompatible') or []) or pkg['key'] in (m.get('incompatible') or []):
            out.append((key, f"{pkg['title']} and {m['title']} do not work together, says their author"))
    return out


def backup_dir(folder):
    return BACKUPS / f'{safe(Path(folder).name)}-{hashlib.sha1(fkey(folder).encode()).hexdigest()[:8]}'


KEEP = ('icon', 'page', 'ref', 'latest', 'checked', 'when')  # kept from the record when a package is installed again


def put(folder, pkg, files, over=(), move=False):
    """Install pkg's files into folder and record them as pkg's. Each file is kept once in pkg's staging folder and
    hardlinked into folder (copied where a link cannot go: see link); a source that is the staged file already (Turn
    on) is only linked. move: the sources may be moved into staging. Files of the version this one replaces that it
    does not have are taken out. A file no mod installed (the game's own, or put there by hand) is backed up before
    a mod's file takes its place: returns how many were. A file of another mod becomes pkg's, and the record keeps
    whose it was ('took'): taking pkg out links that mod's own copy back. over: the mods pkg was installed over."""
    folder = Path(folder)
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        mods = db.setdefault(fkey(folder), {})
        if pkg['key'] in mods and not mods[pkg['key']].get('staged'):  # recorded before staging: it moves in first
            stage(folder, db, pkg['key'])
        rec = mods.get(pkg['key'], {})
        home = Path(rec['staged']) if rec.get('staged') else staging_dir(folder) / safe(pkg['key'])
        old, before = rec.get('files', []), staged_files(home)
        owner = {f.lower(): k for k, m in mods.items() if k != pkg['key'] and not m.get('off') for f in m['files']}
        mine = set() if rec.get('off') else {f.lower() for f in old}  # a turned-off mod's files are not in folder
        yields = {f.lower() for k, m in mods.items() if k != pkg['key'] and not m.get('off')  # see prefer
                  for f, loser in m.get('keep', {}).items() if loser == pkg['key'] and f in m['files']}
        new, took, backed, done, how, fresh, kept = {}, {}, 0, False, set(), False, set()
        try:
            for src, rel, tracked in files:
                rel = inside(rel)
                dest = folder.joinpath(*rel.split('/'))
                if not tracked:  # a shared file (Thunderstore's configs): the user's copy stays, and is not staged
                    if not dest.is_file():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dest)
                    continue
                staged = home.joinpath(*rel.split('/'))
                if Path(src) != staged:
                    stage_file(src, staged, move)
                    fresh = True
                kept.add(rel.lower())
                if rel.lower() in yields:  # the user picked another mod's version: this one waits in staging
                    continue
                if dest.is_file() and rel.lower() not in owner and rel.lower() not in mine:
                    copy = backup_dir(folder).joinpath(*rel.split('/'))
                    if not copy.exists():
                        copy.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(dest, copy)
                        backed += 1
                how.add(link(staged, dest))
                new[rel.lower()] = rel
                if rel.lower() in owner:
                    took[rel] = owner[rel.lower()]
            done = True
        finally:  # recorded even when a copy failed, so the files that did go in are known
            if done:
                for rel in old:  # left from the version this one replaces
                    if rel.lower() not in new and not rec.get('off') and rel.lower() not in owner:
                        folder.joinpath(*rel.split('/')).unlink(missing_ok=True)
                for rel in before if fresh else ():  # staged files of that version (a file another mod took too)
                    if rel.lower() not in kept:
                        home.joinpath(*rel.split('/')).unlink(missing_ok=True)
                if rec.get('off') == '.disabled':  # turned off by name (Minecraft): those renamed links go
                    for rel in old:
                        parked(folder, pkg['key'], rec, rel).unlink(missing_ok=True)
            for k, m in mods.items():  # files this package overwrote are its own now
                if k != pkg['key'] and not m.get('off'):
                    m['files'] = [f for f in m['files'] if f.lower() not in new]
            record = {k: rec[k] for k in KEEP if k in rec and (k not in ('latest', 'checked') or
                                                                rec.get('version') == pkg['version'])}
            record.update({k: pkg[k] for k in ('icon', 'page', 'ref') if pkg.get(k)})
            if done and fresh:  # installed, not only turned on again
                record['when'] = int(time.time())
            for name, value in (('took', {**{p: k for p, k in rec.get('took', {}).items() if p.lower() in new}, **took}),
                                ('keep', {p: k for p, k in rec.get('keep', {}).items() if p.lower() in new}),
                                ('required_by', sorted({*rec.get('required_by', []), *filter(None, [pkg.get('required_by')])})),
                                ('over', sorted({*rec.get('over', []), *over}))):
                if value:
                    record[name] = value
            mods[pkg['key']] = {'title': pkg['title'], 'version': pkg['version'] if done else '',
                                'files': sorted(new.values()) if done else sorted({*old, *new.values()}),
                                'incompatible': pkg.get('incompatible') or [], **record,
                                'staged': str(home), 'deploy': 'copy' if 'copy' in how else 'link'}
            write_json(INSTALLED_FILE, db)
    return backed


def move_to(src, dst):
    """Move a file or folder, replacing a file at dst: a rename on the same drive, so a file in use fails it and
    nothing moves. Across drives, a copy and a delete."""
    try:
        os.replace(src, dst)
    except OSError as e:
        if getattr(e, 'winerror', None) != 17:  # ERROR_NOT_SAME_DEVICE
            raise
        shutil.move(src, dst)


def mark(folder, key, **fields):
    """Store fields on key's record in folder: an update check's result, the mods that need it."""
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        rec = db.get(fkey(folder), {}).get(key)
        if rec is not None:
            rec.update(fields)
            write_json(INSTALLED_FILE, db)


# ---- the Recycle Bin, and the files that come back when a mod leaves ----

class SHFILEOPSTRUCTW(ctypes.Structure):
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        _pack_ = 1  # shellapi.h packs it on 32-bit Windows
    _fields_ = [('hwnd', ctypes.c_void_p), ('wFunc', ctypes.c_uint), ('pFrom', ctypes.c_void_p),
                ('pTo', ctypes.c_void_p), ('fFlags', ctypes.c_ushort), ('fAnyOperationsAborted', ctypes.c_int),
                ('hNameMappings', ctypes.c_void_p), ('lpszProgressTitle', ctypes.c_void_p)]


def recycle(paths):
    """Send files and folders to the Recycle Bin, never deleting anything for good. Returns {path: why} for the
    paths still there."""
    failed, ok = {}, []
    for p in paths:
        if ctypes.windll.kernel32.GetDriveTypeW(Path(p).absolute().anchor) == 3:  # DRIVE_FIXED: it has a Recycle Bin
            ok.append(p)
        else:  # network and removable drives have none: Windows would delete for good
            failed[p] = 'its drive has no Recycle Bin, so it was not deleted'
    for n in range(0, len(ok), 500):
        part = ok[n:n + 500]
        text = '\0'.join(str(Path(p).absolute()) for p in part) + '\0\0'  # a list of paths, ended by an empty one
        buf = (ctypes.c_wchar * len(text))(*text)
        # FO_DELETE (3); FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT: Recycle Bin, no dialogs
        op = SHFILEOPSTRUCTW(wFunc=3, pFrom=ctypes.addressof(buf), fFlags=0x40 | 0x10 | 0x400 | 0x4)
        code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        failed.update((p, f'it is in use (is the game running?), or its path is too long (error {code})')
                      for p in part if os.path.lexists(p))
    return failed


def off_dirs(folder):
    """Where folder's turned-off mods were before staging: beside it, or in the app's off folder."""
    folder = Path(folder)
    return [folder.with_name(folder.name + '.wsg-off')] * bool(folder.name) + [OFF / backup_dir(folder).name]


def parked(folder, key, rec, rel):
    """Where file rel of a turned-off mod is: renamed .disabled in folder (Minecraft's jars, as the Modrinth App and
    Prism Launcher show them), in its staging folder, or in an off folder (from before staging)."""
    if rec['off'] == '.disabled':
        p = folder.joinpath(*rel.split('/'))
        return p.with_name(p.name + '.disabled')
    if rec['off'] == 'staged':
        return Path(rec['staged'], *rel.split('/'))
    return Path(rec['off'], safe(key), *rel.split('/'))


def prune(path, top):
    """Remove the folders path's removal left empty, up to top (not included)."""
    d = path.parent
    while d != top and d.is_relative_to(top):
        try:
            d.rmdir()  # only an empty folder goes
        except OSError:
            return
        d = d.parent


def top_of(folder, rel):
    """The folder a mod's file is in at the top of the game folder (Data, Mods...): left in place when emptied."""
    return folder / rel.split('/')[0]


def restore(folder, rels, mods):
    """Put the game's own copies of rels back from the backups, where no mod that is on records the path now.
    Returns how many came back."""
    others = {f.lower() for m in mods.values() if not m.get('off') for f in m['files']}
    n = 0
    for rel in rels:
        copy = backup_dir(folder).joinpath(*rel.split('/'))
        if rel.lower() not in others and copy.is_file():
            try:
                move_to(copy, folder.joinpath(*rel.split('/')))
                n += 1
            except OSError:  # the copy stays in backups
                pass
    return n


def give_back(mods, keys):
    """The files keys took from mods that are on go back on those mods' records."""
    for k in keys:
        for rel, owner in mods[k].get('took', {}).items():
            if owner in mods and owner not in keys and not mods[owner].get('off'):
                mods[owner]['files'] = sorted({*mods[owner]['files'], rel})


# ---- staging: each mod is kept once, beside its game folder, and hardlinked into it ----

def staging_dirs(folder):
    """Where folder's staged mods can be: beside it, or in the app's staging folder."""
    folder = Path(folder)
    return [folder.with_name(folder.name + '.wsg-staging')] * bool(folder.name) + [STAGING / backup_dir(folder).name]


def staging_dir(folder):
    """Where folder's mods are kept: beside it, out of the game's sight and on its drive, so that their files can be
    hardlinked into it. The app's staging folder when there is no room beside it (permissions): then they are
    copied."""
    for d in staging_dirs(folder):
        try:
            d.mkdir(parents=True, exist_ok=True)
            return d
        except OSError:
            pass
    raise OSError(f'no staging folder could be made next to {folder} or in {STAGING}')


def staged_files(home):
    """Paths ('a/b.txt') of a mod's staged files: none when it has no staging folder yet."""
    return [rel for rel in walk(home) if not rel.endswith('.wsg-new')] if home.is_dir() else []


def stage_file(src, staged, move=False):
    """Copy (or move) src to staged, replacing it in one step: a link to the old file elsewhere keeps the old one."""
    staged.parent.mkdir(parents=True, exist_ok=True)
    tmp = staged.with_name(staged.name + '.wsg-new')
    (move_to if move else shutil.copy2)(src, tmp)
    os.replace(tmp, staged)


def same(staged, target):
    """True if target is still staged's file: its hardlink, or a copy of it (the same size and time)."""
    try:
        if os.path.samefile(staged, target):
            return True
        a, b = os.stat(staged), os.stat(target)
        return a.st_size == b.st_size and int(a.st_mtime) == int(b.st_mtime)
    except OSError:
        return False


def link(staged, target):
    """Put staged's file at target, replacing a file there in one step: a hardlink (no second copy on the drive), or a
    copy where a link cannot go (another drive, FAT32 or exFAT, a network share). Returns 'link' or 'copy'."""
    try:
        if os.path.samefile(staged, target):
            return 'link'
    except OSError:  # nothing at target yet
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + '.wsg-new')
    tmp.unlink(missing_ok=True)
    try:
        os.link(staged, tmp)
        how = 'link'
    except OSError:
        shutil.copy2(staged, tmp)
        how = 'copy'
    try:
        os.replace(tmp, target)  # fails, changing nothing, while the game has the old file open
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return how


def take_out(folder, home, rels):
    """Take files rels of the mod staged in home out of folder. A file that is still the mod's goes (its staged copy
    stays); one that changed since (the game or the user replaced it) goes to the Recycle Bin. All or nothing: when
    one cannot go (in use while the game runs), those taken out come back from staging, and OSError says why.
    Returns the rels that were in folder."""
    there = [(p, rel) for rel in rels if os.path.lexists(p := folder.joinpath(*rel.split('/')))]
    changed = [p for p, rel in there if not same(home.joinpath(*rel.split('/')), p)]
    try:
        for p, rel in there:
            if p not in changed:
                try:
                    p.unlink()
                except OSError:
                    raise OSError(f'{rel} is in use (is the game running?)') from None
        failed = recycle(changed)
        if failed:
            p, why = next(iter(failed.items()))
            raise OSError(f'{Path(p).relative_to(folder).as_posix()}: {why}')
    except OSError:
        for p, rel in there:  # those that went come back: the mod stays as it was
            staged = home.joinpath(*rel.split('/'))
            if not os.path.lexists(p) and staged.is_file():
                link(staged, p)
        raise
    for p, rel in there:
        prune(p, top_of(folder, rel))
    return [rel for _, rel in there]


def back(folder, mods, keys, rels):
    """After keys' files rels left folder: mods that are on and had files taken by keys link their own staged copies
    back, and the game's own files come back from the backups where no mod that is on has the path. Returns how many
    game files came back."""
    give_back(mods, keys)
    owners = {f.lower(): k for k, m in mods.items() if k not in keys and not m.get('off') for f in m['files']}
    for rel in rels:
        k = owners.get(rel.lower())
        if not k or not mods[k].get('staged'):  # none, or recorded before staging: it shows as missing
            continue
        staged = Path(mods[k]['staged'], *rel.split('/'))
        if not staged.is_file():  # its version has no such file (an update since): the path is not its
            mods[k]['files'] = [f for f in mods[k]['files'] if f.lower() != rel.lower()]
            continue
        try:
            link(staged, folder.joinpath(*rel.split('/')))
        except OSError:  # it shows as missing in the Library: Reinstall puts it back
            pass
    return restore(folder, rels, {k: m for k, m in mods.items() if k not in keys})


def deploy_tree(home, target):
    """Link every file of a staged folder (a Workshop item) into target, which it replaces whole. It is built in the
    staging folder, out of the game's sight, then moved in: a failure leaves the old one. Returns 'link' or 'copy'."""
    new, old = home.with_name(home.name + '.wsg-new'), home.with_name(home.name + '.wsg-old')
    for d in (new, old):
        shutil.rmtree(d, ignore_errors=True)  # left by a crash: links only, or a version being replaced
    new.mkdir(parents=True)
    how = {link(home.joinpath(*rel.split('/')), new.joinpath(*rel.split('/'))) for rel in walk(home)}
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(target):
        move_to(target, old)  # fails, changing nothing, while the game has its files open
    try:
        move_to(new, target)
    except OSError:
        if os.path.lexists(old):
            move_to(old, target)
        shutil.rmtree(new, ignore_errors=True)
        raise
    shutil.rmtree(old, ignore_errors=True)  # the replaced version: links, or its files from before staging
    return 'copy' if 'copy' in how else 'link'


def take_out_tree(home, target):
    """Take a deployed Workshop item out of the mods folder. Its files that changed since (the game or the user
    replaced them) go to the Recycle Bin first, and files added since move into its staging folder (they come back
    with it). Then the folder leaves the game's sight in one move: that fails, and the item stays on, while the game
    has its files open."""
    changed, added = [], []
    for rel in walk(target):
        p, staged = target.joinpath(*rel.split('/')), home.joinpath(*rel.split('/'))
        if not os.path.lexists(staged):
            added.append((p, staged))
        elif not same(staged, p):
            changed.append(p)
    failed = recycle(changed)
    if failed:
        raise OSError(next(iter(failed.values())))
    when = home.stat()
    for p, staged in added:
        staged.parent.mkdir(parents=True, exist_ok=True)
        move_to(p, staged)
    os.utime(home, ns=(when.st_atime_ns, when.st_mtime_ns))  # its time stays the download's: see workshop_rows
    out = home.with_name(home.name + '.wsg-old')
    shutil.rmtree(out, ignore_errors=True)
    move_to(target, out)
    shutil.rmtree(out, ignore_errors=True)  # links to the staged files only


def changed_files(folder, rec):
    """Paths of a mod's files in folder that changed outside the app since it put them there (a game update, Steam's
    Verify integrity of game files, or an edit replaced them): there, but no longer its staged file (see same). None
    for a mod that is off, or recorded before staging: nothing of it is deployed to compare."""
    if rec.get('off') or not rec.get('staged'):
        return []
    home = Path(rec['staged'])
    return [rel for rel in rec['files'] if os.path.lexists(p := folder.joinpath(*rel.split('/')))
            and (staged := home.joinpath(*rel.split('/'))).is_file() and not same(staged, p)]


def changed_tree(home, target):
    """Paths of a deployed Workshop item's files that changed outside the app, or are missing from target."""
    return [rel for rel in walk(home) if not same(home.joinpath(*rel.split('/')), target.joinpath(*rel.split('/')))]


def redeploy(folder, key):
    """Put the files of a mod that is on, kept in staging, back into folder from its staging folder: those that
    changed outside the app go to the Recycle Bin first, and missing ones are linked again. Returns how many came
    back. OSError says why one could not."""
    folder = Path(folder)
    with DB_LOCK:
        rec = installed(folder)[key]
        home = Path(rec['staged'])
        rels = [rel for rel in rec['files'] if (staged := home.joinpath(*rel.split('/'))).is_file()
                and not same(staged, folder.joinpath(*rel.split('/')))]
        failed = recycle([p for rel in rels if os.path.lexists(p := folder.joinpath(*rel.split('/')))])
        if failed:
            p, why = next(iter(failed.items()))
            raise OSError(f'{Path(p).relative_to(folder).as_posix()}: {why}')
        for rel in rels:
            link(home.joinpath(*rel.split('/')), folder.joinpath(*rel.split('/')))
    return len(rels)


def shared(mods):
    """The files that mods that are on share, as [(winner key, loser key, path)]: the winner took the file from the
    loser (see put and prefer), and the game uses the winner's version. mods: installed(folder)."""
    return sorted((k, o, rel) for k, m in mods.items() if not m.get('off') for rel, o in m.get('took', {}).items()
                  if rel in m['files'] and o in mods and not mods[o].get('off'))


def prefer(folder, key, other, rels=None):
    """Use key's version of the files it shares with other (rels: only those) in place of other's: key's staged copies
    are linked in, with no download. Both mods must be on and staged. The choice is kept on key's record ('keep'), so
    an update of other does not take the files back, until the user picks other's version again. Returns how many
    files changed hands; OSError says why one could not."""
    folder = Path(folder)
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        mods = db.get(fkey(folder), {})
        win, lose, n = mods[key], mods[other], 0
        want = None if rels is None else {r.lower() for r in rels}
        try:
            for w, l, rel in shared(mods):
                if (w, l) != (other, key) or want is not None and rel.lower() not in want:
                    continue
                staged, target = Path(win['staged'], *rel.split('/')), folder.joinpath(*rel.split('/'))
                if not staged.is_file():  # key's version has no such file any more
                    continue
                if os.path.lexists(target) and not same(Path(lose['staged'], *rel.split('/')), target):
                    failed = recycle([target])  # changed outside the app: it goes to the Recycle Bin, not lost
                    if failed:
                        raise OSError(f'{rel}: {failed[target]}')
                link(staged, target)
                del lose['took'][rel]
                lose['files'] = [f for f in lose['files'] if f != rel]
                lose.get('keep', {}).pop(rel, None)
                win['files'] = sorted({*win['files'], rel})
                win.setdefault('took', {})[rel] = other
                win.setdefault('keep', {})[rel] = other
                n += 1
        finally:  # the files that changed hands are recorded, even when one failed
            for m in (win, lose):
                for name in ('took', 'keep'):
                    if name in m and not m[name]:
                        del m[name]
            write_json(INSTALLED_FILE, db)
    return n


# ---- moving mods from before staging into it, crash-safe ----

def run_moves(moves, tree=False):
    """moves: [(from, to, link back to or None)]. Moves each file (or folder: tree) not moved yet, then links back
    those that have no link yet (see link and deploy_tree): run again after a crash, it finishes the job. On OSError
    every move is undone, and it is raised. Returns 'link' or 'copy'."""
    made, how = [], set()
    try:
        for src, dst, _ in moves:
            if os.path.lexists(src) and not os.path.lexists(dst):
                dst.parent.mkdir(parents=True, exist_ok=True)
                move_to(src, dst)  # a rename on the same drive: instant
        for _, dst, back_to in moves:
            if back_to and not os.path.lexists(back_to) and os.path.lexists(dst):
                how.add(deploy_tree(dst, back_to) if tree else link(dst, back_to))
                made.append(back_to)
    except OSError:
        for p in made:  # links only: the files are in staging
            shutil.rmtree(p) if tree else p.unlink()
        for src, dst, _ in reversed(moves):
            if os.path.lexists(dst) and not os.path.lexists(src):
                move_to(dst, src)
        raise
    return 'copy' if 'copy' in how else 'link'


def journaled(entry, moves, tree=False):
    """run_moves, with entry written to the journal first: a crash in the middle is finished by replay."""
    write_json(JOURNAL, {**entry, 'tree': tree, 'moves': [[str(a), str(b), b2 and str(b2)] for a, b, b2 in moves]})
    try:
        return run_moves(moves, tree)
    finally:  # done, or undone
        JOURNAL.unlink(missing_ok=True)


def replay():
    """Finish a move into staging that was cut short (the app closed or crashed in the middle): its moves and links
    are done, and its record changed, as stage or stage_item would have. Nothing to do when the journal is empty."""
    j = read_json(JOURNAL)
    if not j:
        return
    try:
        how = run_moves([(Path(a), Path(b), b2 and Path(b2)) for a, b, b2 in j['moves']], j.get('tree', False))
        if j.get('key'):
            with DB_LOCK:
                db = read_json(INSTALLED_FILE)
                rec = db.get(fkey(j['folder']), {}).get(j['key'])
                if rec is not None:
                    rec.update(j['record'], deploy=how)
                    write_json(INSTALLED_FILE, db)
    finally:  # finished, or undone: either way the old or the new layout is whole
        JOURNAL.unlink(missing_ok=True)


def stage(folder, db, key):
    """Move a mod recorded before staging into its staging folder: an installed mod's files from folder (linked back
    in), a turned-off one's from its off folder (it stays off), or Minecraft's .disabled jars (linked back under that
    name). Its record in db changes, and installed.json is written. A file that cannot move (in use) stops it: the
    moves are undone, and OSError says why."""
    folder, rec = Path(folder), db[fkey(folder)][key]
    home, off = staging_dir(folder) / safe(key), rec.get('off')
    moves = []
    for rel in rec['files']:
        p = parked(folder, key, rec, rel) if off else folder.joinpath(*rel.split('/'))
        moves.append((p, home.joinpath(*rel.split('/')), None if off and off != '.disabled' else p))
    change = {'staged': str(home), **({'off': 'staged'} if off and off != '.disabled' else {})}
    how = journaled({'folder': str(folder), 'key': key, 'record': change}, moves)
    rec.update(change, deploy=how)
    write_json(INSTALLED_FILE, db)
    if off and off != '.disabled':
        for p, _, _ in moves:
            prune(p, Path(off))


def stage_all(folder):
    """Move every mod of folder recorded before staging into staging (see stage). Returns [(title, why)] for those
    that could not move: they keep the old layout, and the next start tries again."""
    failed = []
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        for key, rec in list(db.get(fkey(folder), {}).items()):
            if not rec.get('staged'):
                try:
                    stage(folder, db, key)
                except OSError as e:
                    failed.append((rec['title'], str(e)))
    return failed


def stage_item(folder, i, path, off):
    """Move Workshop item i from before staging (path: in folder, or turned off in an off folder) into folder's staging
    folder. One that was on is linked back into folder. Journaled, like stage."""
    folder = Path(folder)
    home = staging_dir(folder) / i
    journaled({'folder': str(folder), 'item': i}, [(Path(path), home, None if off else folder / i)], tree=True)
    return home


# ---- Remove, Turn off, Turn on ----

def remove(folder, keys):
    """Remove installed mods from folder: their files leave it (see take_out), their staging folders go to the Recycle
    Bin, and the files they had taken come back: other mods' from staging, the game's from the backups. Returns
    {'removed': files, 'restored', 'failed': [(title, why)]}. A mod that cannot go (a file in use while the game
    runs) stays as it was, so a later Remove can finish."""
    folder = Path(folder)
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        mods = db.get(fkey(folder), {})
        keys = [k for k in dict.fromkeys(keys) if k in mods]
        gone, rels, failed = [], [], []
        for k in keys:
            rec = mods[k]
            try:
                if not rec.get('staged'):
                    stage(folder, db, k)
                if not rec.get('off'):
                    rels += take_out(folder, Path(rec['staged']), rec['files'])
                elif rec['off'] == '.disabled':  # the renamed links: staging has the files
                    for rel in rec['files']:
                        parked(folder, k, rec, rel).unlink(missing_ok=True)
            except OSError as e:
                failed.append((rec['title'], str(e)))
                continue
            gone.append(k)
        restored = back(folder, mods, gone, rels)
        homes = {k: Path(mods[k]['staged']) for k in gone}
        binned = recycle([p for p in homes.values() if os.path.lexists(p)])
        removed = 0
        for k in gone:
            if homes[k] in binned:  # its files are out of the game folder: it stays, turned off
                mods[k]['off'] = 'staged'
                failed.append((mods[k]['title'], binned[homes[k]]))
            else:
                removed += len(mods[k]['files'])
                del mods[k]
        write_json(INSTALLED_FILE, db)
    return {'removed': removed, 'restored': restored, 'failed': failed}


def disable(folder, key, rec):
    """Turn a Minecraft mod off by name: its jars are renamed .disabled, as the Modrinth App and Prism Launcher do. All
    or nothing. Returns the rels renamed."""
    rec['off'] = '.disabled'
    moved = []
    try:
        for rel in rec['files']:
            src, dst = folder.joinpath(*rel.split('/')), parked(folder, key, rec, rel)
            if os.path.lexists(src):  # a file missing already stays missing
                os.replace(src, dst)
                moved.append((src, dst, rel))
    except OSError:
        for src, dst, _ in reversed(moved):
            os.replace(dst, src)
        del rec['off']
        raise
    return [rel for _, _, rel in moved]


def turn_off(folder, keys, game=''):
    """Turn installed mods off: their files leave folder (see take_out; Minecraft's jars are renamed .disabled
    instead), and the files they had taken come back: other mods' from staging, the game's from the backups. A mod
    that cannot go off (a file in use while the game runs) stays on. Returns [(title, why)] for those."""
    folder, failed = Path(folder), []
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        mods = db.get(fkey(folder), {})
        for key in dict.fromkeys(keys):
            rec = mods.get(key)
            if not rec or rec.get('off'):
                continue
            try:
                if not rec.get('staged'):
                    stage(folder, db, key)
                if game.split(':')[0] == 'minecraft' and all(f.lower().endswith('.jar') for f in rec['files']):
                    rels = disable(folder, key, rec)
                else:
                    rels = take_out(folder, Path(rec['staged']), rec['files'])
                    rec['off'] = 'staged'
            except OSError as e:
                failed.append((rec['title'], str(e)))
                continue
            back(folder, mods, [key], rels)
        write_json(INSTALLED_FILE, db)
    return failed


def turn_on(folder, keys, force=False):
    """Turn mods back on, as an install would (see put): their staged files are linked in again, and game files they
    take the place of are backed up again. A mod that would take files of a mod that is on, or that an author says
    does not work with one, stays off unless force. Returns {'asks': [why], 'failed': [(title, why)]}."""
    folder, asks, failed = Path(folder), [], []
    with DB_LOCK:
        for key in dict.fromkeys(keys):
            rec = installed(folder).get(key)
            if not rec or not rec.get('off'):
                continue
            try:
                if not rec.get('staged'):  # turned off before staging: it moves in first
                    stage(folder, read_json(INSTALLED_FILE), key)
                    rec = installed(folder)[key]
            except OSError as e:
                failed.append((rec['title'], str(e)))
                continue
            home = Path(rec['staged'])
            files = [(p, rel, True) for rel in rec['files'] if (p := home.joinpath(*rel.split('/'))).is_file()]
            pkg = {'key': key, 'title': rec['title'], 'version': rec['version'], 'incompatible': rec.get('incompatible')}
            found = clashes(folder, pkg, files)
            if found and not force:
                asks += [why for _, why in found]
                continue
            busy = [rel for _, rel, _ in files if not writable(folder.joinpath(*rel.split('/')))]
            if busy:  # a half-done turn on would leave the mod split in two
                failed.append((rec['title'], f'{busy[0]} is in use: close the game first'))
                continue
            put(folder, pkg, files, over=[k for k, _ in found])
    return {'asks': asks, 'failed': failed}


def move_mods(src, dst, keys):
    """Move mods from folder src into folder dst (a Thunderstore game's, into its profile): their files leave src
    (turn_off: the files they had taken come back), their staging folders and records follow, and those that were on
    are linked into dst. A mod that cannot leave src (a file in use) stays there. Returns how many moved."""
    src, dst = Path(src), Path(dst)
    on = [k for k, m in installed(src).items() if k in keys and not m.get('off')]
    turn_off(src, on)
    moved = []
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        mods, to = db.get(fkey(src), {}), db.setdefault(fkey(dst), {})
        for key in keys:
            rec = mods.get(key)
            if not rec or rec.get('off') != 'staged':  # still on (in use), or never staged
                continue
            home = staging_dir(dst) / safe(key)
            try:
                move_to(rec['staged'], home)
            except OSError:
                continue
            to[key] = {**mods.pop(key), 'staged': str(home)}
            moved.append(key)
        write_json(INSTALLED_FILE, db)
    turn_on(dst, [k for k in moved if k in on], force=True)
    return len(moved)


def forget_folder(folder):
    """Drop folder's records from installed.json: the files stay where they are."""
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        if db.pop(fkey(folder), None) is not None:
            write_json(INSTALLED_FILE, db)


def backups(folder):
    """The game files mods overwrote, kept in backups: [{'rel', 'size', 'date', 'owner'}]. owner: the key of the mod
    that is on and has its own file at that path now, or ''."""
    root = backup_dir(folder)
    owners = {f.lower(): k for k, m in installed(folder).items() if not m.get('off') for f in m['files']}
    out = []
    for rel in walk(root) if root.is_dir() else []:
        st = root.joinpath(*rel.split('/')).stat()
        out.append({'rel': rel, 'size': st.st_size, 'date': int(st.st_mtime), 'owner': owners.get(rel.lower(), '')})
    return out


def restore_backups(folder, rels):
    """Put backed-up game files back in folder. A mod's file at that path goes to the Recycle Bin, and the mod gives
    the path up: removing it later must not take the game's file. Returns [(rel, why)] for files that stayed."""
    folder, failed = Path(folder), []
    with DB_LOCK:
        db = read_json(INSTALLED_FILE)
        mods = db.get(fkey(folder), {})
        for rel in rels:
            copy, dest = backup_dir(folder).joinpath(*rel.split('/')), folder.joinpath(*rel.split('/'))
            why = recycle([dest]).get(dest) if os.path.lexists(dest) else None
            if why:
                failed.append((rel, why))
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                move_to(copy, dest)
            except OSError as e:
                failed.append((rel, str(e)))
                continue
            prune(copy, backup_dir(folder))
            for m in mods.values():
                if not m.get('off'):
                    m['files'] = [f for f in m['files'] if f.lower() != rel.lower()]
        write_json(INSTALLED_FILE, db)
    return failed


def recycle_backups(folder, rels):
    """Send backed-up game files to the Recycle Bin. Returns [(rel, why)] for those that stayed."""
    root = backup_dir(folder)
    paths = {root.joinpath(*rel.split('/')): rel for rel in rels}
    failed = recycle(list(paths))
    for p in paths:
        if p not in failed:
            prune(p, root)
    return [(paths[p], why) for p, why in failed.items()]


def free_space(path):
    """Free bytes on the drive of path, which may not exist yet."""
    p = Path(path).absolute()
    while not p.exists() and p.parent != p:
        p = p.parent
    return shutil.disk_usage(p).free


def writable(path):
    """False when path is a file another program holds open."""
    try:
        if path.exists():
            open(path, 'r+b').close()
        return True
    except OSError:
        return False


# ---- download, unpack, install ----

def fetch(url, dest, headers, progress):
    """Download url to dest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + '.part')
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=60, context=ssl_context()) as r, open(part, 'wb') as f:
        total, done = int(r.headers.get('Content-Length') or 0), 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            progress(done, total)
    os.replace(part, dest)


def unpack(archive, dest):
    tmp = dest.with_name(dest.name + '.tmp')
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    # bsdtar refuses absolute paths and ".." in archives
    # below normal priority: the window gets the CPU first while big archives unpack
    r = subprocess.run([str(TAR), '-xf', str(archive), '-C', str(tmp)], capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
    if r.returncode:
        raise RuntimeError(f'could not unpack {archive.name}: ' + r.stderr.decode('utf-8', 'replace').strip()[-300:])
    tmp.rename(dest)


SKIPPED = ('.dll', '.exe', '.bat', '.cmd', '.ps1', '.vbs', '.com', '.scr', '.msi', '.lnk')  # programs: a shared file runs none
PACK_FILES = {'modrinth.index.json', 'manifest.json', 'modlist.html', 'export.r2x', 'mods.yml'}  # the packs' own lists


def unzipped(file, work, routes):
    """A pack's or profile's own files (file: the pack): [(source, path in the folder, tracked)] of those under each
    route's prefix, [prefix in the pack, where it goes], the first that fits. Programs stay out, as r2modman leaves
    them out of a profile file."""
    root = work / 'files'
    if not root.exists():
        unpack(file, root)
    out = []
    for rel in walk(root):
        low = rel.lower()
        to = next(((t, len(p)) for p, t in routes if low.startswith(p.lower())), None)
        if to and not low.endswith(SKIPPED) and low not in PACK_FILES and rel[to[1]:]:
            out.append((root.joinpath(*rel.split('/')), inside(join(to[0], rel[to[1]:])), True))
    return out


def arrange(folder, rule, pkg, file, work, job):
    """(files, question): [(source, path in folder, tracked)] to copy, or the question to ask first."""
    if not rule.get('unpack', True):
        return [(file, join(rule.get('dir', ''), safe(file.name)), True)], None
    root = work / 'files'
    if not root.exists():
        if file.suffix.lower() in ARCHIVES:
            unpack(file, root)
        else:
            root.mkdir(parents=True)
            shutil.copy2(file, root / file.name)
    if rule.get('type') == 'thunderstore':
        return layout_thunderstore(root, rule, pkg, file), None
    fomod = job['fomod'].get(pkg['key'])
    if not fomod:
        home = next((d for d in [root, *sorted(x for x in root.iterdir() if x.is_dir())]
                     if (d / 'fomod' / 'ModuleConfig.xml').is_file()), None)
        if home:
            cfg = fomod_load(home / 'fomod' / 'ModuleConfig.xml')
        else:
            files, options, found = layout(root, rule, pkg['title'])
            if not found:
                note(job, f"{pkg['title']}: its files are not laid out the usual way for {rule['name']}, so they went "
                          "in as the download has them. Check the mod's page for where they belong.", pkg.get('page'))
            if not options:
                return files, None
            cfg, home = choice(options, pkg['title']), root
        base = folder.joinpath(*[p for p in rule.get('dir', '').split('/') if p])
        fomod = job['fomod'][pkg['key']] = {'cfg': cfg, 'home': home, 'base': base, 'folder': folder, 'rule': rule,
                                            'state': {'step': 0, 'flags': {}, 'chosen': {}}}
    exists = Seen(fomod)
    step = fomod_next(fomod['cfg'], fomod['state'], exists)
    if step:
        return [], {'kind': 'choose', 'pkg': pkg['key'], 'title': pkg['title'], 'step': step}
    files = [(src, join(rule.get('dir', ''), dst), True)
             for src, dst in fomod_files(fomod['cfg'], fomod['state'], fomod['home'], exists)]
    if fomod.get('unknown'):
        note(job, f"{pkg['title']}: its installer checks {'; '.join(fomod['unknown'])}. The app could not tell, so it "
                  "took the answer as yes: check the mod's page if something is missing.")
    return files, None


def install_package(folder, plan, pkg, job, say):
    """Install one package of a plan into folder, the game folder the user picked. Returns True when it
    installed it, False when there was nothing to do, or a question ({'kind': 'choose' | 'clash', ...}):
    then the job waits for the answer, and runs again."""
    folder = Path(folder)
    rule = plan.get('rule') or rule_for(plan['game'], pkg.get('kind'))
    title = pkg['title']
    if rule.get('skip'):
        note(job, f"{title}: {rule['skip']}")
        return False
    if not pkg.get('path') and not pkg.get('url'):
        note(job, f'Download {title} from its page: its author allows downloads there only', pkg.get('manual') or pkg.get('page'))
        return False
    if rule.get('launcher'):  # a modpack: a launcher sets it up, with its own instance
        return to_launcher(pkg, job, say, rule['launcher'])
    have = installed(folder).get(pkg['key'])
    if have and have['version'] == pkg['version'] and not pkg.get('path') and job.get('reinstall') != pkg['key'] \
            and all(folder.joinpath(*f.split('/')).exists() for f in have['files']):
        if pkg.get('required_by') and pkg['required_by'] not in have.get('required_by', []):  # one more mod needs it
            mark(folder, pkg['key'], required_by=sorted({*have.get('required_by', []), pkg['required_by']}))
        return False  # this version is there already
    work = DOWNLOADS / f"{job['id']}-{safe(pkg['key'])}"
    file = Path(pkg['path']) if pkg.get('path') else work / safe(pkg['filename'])
    if not file.exists():
        if not pkg.get('url'):
            raise RuntimeError(f'{title}: the downloaded file is gone. Download it again.')
        if not unkeep(pkg, file):
            say(f'Downloading {title}…')
            fetch(pkg['url'], file, pkg.get('headers'), lambda done, total: say(
                f'Downloading {title}… {done / 1e6:.1f}' + (f' of {total / 1e6:.1f}' if total else '') + ' MB'))
    for algo in ('sha512', 'sha1'):  # a modpack's file: the one the pack lists, or none
        if pkg.get(algo):
            with open(file, 'rb') as f:
                same = hashlib.file_digest(f, algo).hexdigest() == pkg[algo]
            if not same:
                file.unlink(missing_ok=True)
                raise RuntimeError(f'{title}: the download is not the file the pack lists (its {algo} differs). '
                                   'Install the pack again.')
            break
    keep(pkg, file)
    if pkg.get('place'):  # a modpack's file: where the pack puts it
        files, ask = [(file, inside(pkg['place']), True)], None
    elif pkg.get('unzip'):  # a modpack's or profile's own files: configs, options
        files, ask = unzipped(file, work, pkg['unzip']), None
    else:
        files, ask = arrange(folder, rule, pkg, file, work, job)
    if ask:
        return ask
    found = clashes(folder, pkg, files)
    if found and job.get('force') != pkg['key']:  # force: the package the user said to install despite its clash
        return {'kind': 'clash', 'pkg': pkg['key'], 'title': title, 'lines': [why for _, why in found]}
    say(f'Installing {title}…')
    backed = put(folder, pkg, files, over=[k for k, _ in found])
    if backed:
        note(job, f'{title} replaced {backed} file(s) no mod had put there. The old copies are in {backup_dir(folder)}')
    if rule.get('note') and not pkg.get('place') and not pkg.get('unzip'):  # a pack's files went where it says
        note(job, rule['note'])
    shutil.rmtree(work, ignore_errors=True)
    if pkg.get('path'):
        Path(pkg['path']).unlink(missing_ok=True)
    job['fomod'].pop(pkg['key'], None)
    return True


def kept(pkg, file):
    """Where a mod's download is kept for reinstalls: by mod, version and file name."""
    return KEPT / safe(f"{pkg['key']} {pkg['version']}") / file.name


def unkeep(pkg, file):
    """Put the kept download of this version of the mod at file, when there is one: True if it did."""
    k = kept(pkg, file)
    if not KEEP_BYTES or not pkg.get('version') or not k.is_file():
        return False
    file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(k, file)
    os.utime(k)  # used now: it goes after the others
    return True


def keep(pkg, file):
    """Keep a copy of a download (Keep downloaded files), not a link: installing may move the file itself. Then the
    kept files over KEEP_BYTES go, the oldest first."""
    k = kept(pkg, file)
    if not KEEP_BYTES or not pkg.get('version') or k.exists():
        return
    k.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(file, k)
    os.utime(k)
    trim_kept(KEEP_BYTES)


def trim_kept(limit):
    """Delete kept downloads, the oldest first, until they take at most limit bytes (0: all of them). A cache: they
    are not the user's files."""
    files = sorted((p for p in KEPT.rglob('*') if p.is_file()), key=lambda p: p.stat().st_mtime) if KEPT.is_dir() else []
    total = sum(p.stat().st_size for p in files)
    for p in files:
        if total <= limit:
            break
        total -= p.stat().st_size
        p.unlink(missing_ok=True)
        if not any(p.parent.iterdir()):
            p.parent.rmdir()


def to_launcher(pkg, job, say, how):
    """Hand a modpack file to the launcher Windows opens it with: the Modrinth app and Prism Launcher take .mrpack
    files. A CurseForge pack (a zip) is imported in the launcher by hand. The file is kept in modpacks\\. Returns
    False: nothing went into the game folder."""
    file = MODPACKS / safe(pkg.get('filename') or Path(pkg['path']).name)
    if not file.exists():
        if pkg.get('path'):
            file.parent.mkdir(parents=True, exist_ok=True)
            move_to(pkg['path'], file)
        else:
            say(f"Downloading {pkg['title']}…")
            fetch(pkg['url'], file, pkg.get('headers'), lambda done, total: None)
    if file.suffix.lower() == '.mrpack':
        try:
            os.startfile(file)
            note(job, f"{pkg['title']}: opened in your Minecraft launcher. Finish the install there.")
            return False
        except OSError:  # no app takes .mrpack files
            pass
    job['steps'].append({'text': f"{pkg['title']}: {how}", 'folder': str(file.parent)})
    return False


def forget(job):
    """Drop what a cancelled job downloaded."""
    for pkg in (job.get('plan') or {}).get('packages', []):
        if pkg['key'] not in job['done_keys']:
            shutil.rmtree(DOWNLOADS / f"{job['id']}-{safe(pkg['key'])}", ignore_errors=True)
            if pkg.get('path'):
                Path(pkg['path']).unlink(missing_ok=True)
