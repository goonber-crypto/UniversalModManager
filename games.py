"""Games on this PC: where Steam, the Epic Games Launcher and GOG installed them, and how to start them. It only
reads: the registry (through reg(), which the tests fake), Steam's library files and Epic's manifests, and the
Minecraft launchers' instance files."""
import contextlib
import json
import logging
import os
import re
import sqlite3
from pathlib import Path

TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])')  # Valve's text: quoted strings and braces
ESCAPE = re.compile(r'\\(.)')


def reg(root, path):
    """({value name: value}, [subkey names]) of a registry key, or ({}, []) when it is not there. root:
    'HKEY_CURRENT_USER' or 'HKEY_LOCAL_MACHINE'."""
    import winreg
    try:
        with winreg.OpenKey(getattr(winreg, root), path) as k:
            subs, values, _ = winreg.QueryInfoKey(k)
            return dict(winreg.EnumValue(k, i)[:2] for i in range(values)), [winreg.EnumKey(k, i) for i in range(subs)]
    except OSError:
        return {}, []


def reg_set(path, name, value):
    """Set a text value of a key under HKEY_CURRENT_USER (value None: delete it), making the key if needed."""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as k:
        if value is not None:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        else:
            try:
                winreg.DeleteValue(k, name)
            except FileNotFoundError:
                pass


def reg_drop(path):
    """Delete a key under HKEY_CURRENT_USER, with its subkeys, if it is there."""
    import winreg
    for sub in reg('HKEY_CURRENT_USER', path)[1]:
        reg_drop(path + '\\' + sub)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
    except FileNotFoundError:
        pass


def vdf(text):
    """Valve's quoted key-value text (libraryfolders.vdf, appmanifest_*.acf) as nested dicts."""
    stack, cur, key = [], {}, None
    for s, brace in TOKEN.findall(text):
        if brace == '{':
            new = {}
            cur[key] = new
            stack.append(cur)
            cur, key = new, None
        elif brace == '}':
            cur, key = (stack.pop() if stack else cur), None
        elif key is None:
            key = ESCAPE.sub(r'\1', s)
        else:
            cur[key], key = ESCAPE.sub(r'\1', s), None
    return cur


def steam_dir():
    """Steam's own folder, or None."""
    return reg('HKEY_CURRENT_USER', r'Software\Valve\Steam')[0].get('SteamPath')


def steam_games():
    """{app id: install folder} of the Steam games on this PC, from every Steam library."""
    root = steam_dir()
    if not root:
        return {}
    libs = [Path(root)]
    try:
        data = vdf(Path(root, 'steamapps', 'libraryfolders.vdf').read_text('utf-8', 'replace'))
        libs += [Path(v['path']) for v in (data.get('libraryfolders') or {}).values() if isinstance(v, dict) and v.get('path')]
    except OSError:  # one library only
        pass
    out = {}
    for lib in libs:
        for acf in (lib / 'steamapps').glob('appmanifest_*.acf'):
            try:
                st = vdf(acf.read_text('utf-8', 'replace')).get('AppState') or {}
            except OSError:
                continue
            d = lib / 'steamapps' / 'common' / st.get('installdir', '')
            if st.get('appid') and st.get('installdir') and d.is_dir():
                out.setdefault(st['appid'], str(d))
    return out


def epic_games():
    """[(name, app name, folder, exe)] from the Epic Games Launcher's manifests."""
    d = Path(os.environ.get('PROGRAMDATA', r'C:\ProgramData'), 'Epic', 'EpicGamesLauncher', 'Data', 'Manifests')
    out = []
    for f in sorted(d.glob('*.item')):
        try:
            m = json.loads(f.read_text('utf-8'))
            out.append((m.get('DisplayName') or '', m.get('AppName') or '', m.get('InstallLocation') or '',
                        m.get('LaunchExecutable') or ''))
        except (OSError, ValueError, AttributeError):
            pass
    return out


def gog_games():
    """[(name, id, folder)] from GOG's registry keys."""
    base = r'SOFTWARE\WOW6432Node\GOG.com\Games'
    out = []
    for k in reg('HKEY_LOCAL_MACHINE', base)[1]:
        v = reg('HKEY_LOCAL_MACHINE', base + '\\' + k)[0]
        out.append((v.get('gameName') or '', k, v.get('path') or ''))
    return out


def documents():
    """The user's Documents folder, where Windows keeps it (OneDrive may have moved it)."""
    p = reg('HKEY_CURRENT_USER', r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders')[0].get('Personal')
    return os.path.expandvars(p) if p else str(Path.home() / 'Documents')


def expand(path):
    """A rule's path with %VARIABLES%: Windows' own, and %DOCUMENTS%."""
    return os.path.expandvars(path.replace('%DOCUMENTS%', documents()))


def ids(value):
    """A rule's id field: one id, or a list of them."""
    return [str(v) for v in (value if isinstance(value, list) else [value] if value else [])]


def norm(name):
    return re.sub(r'[^a-z0-9]', '', name.lower())


def found_folders(rule, app=''):
    """Folders on this PC that fit a game's rule (game_rules.json), best first: its fixed 'folder', then the Steam,
    Epic and GOG installs, proven by its 'exe' when it names one. app: a Steam Workshop game's app id: its install
    folder, plus the dir of the rule's 'workshop' part, or only that part's fixed 'folder' (items outside the game)."""
    fixed = (rule.get('workshop') or {}).get('folder') if app else None
    if fixed:
        return [str(Path(expand(fixed)))] if os.path.isdir(expand(fixed)) else []
    steam = ids(app) or ids(rule.get('steam'))
    places = [expand(rule['folder'])] if rule.get('folder') else []
    games = steam_games() if steam else {}
    places += [games[i] for i in steam if i in games]
    name, exe = norm(rule.get('name') or ''), rule.get('exe') or ''
    if not app and name:  # names differ a little between stores: the exe proves the folder
        fits = (lambda n: name in norm(n)) if exe else (lambda n: norm(n) == name)
        places += [f for n, a, f, _ in epic_games() if a in ids(rule.get('epic')) or fits(n)]
        places += [f for n, g, f in gog_games() if g in ids(rule.get('gog')) or fits(n)]
    sub = (rule.get('workshop') or {}).get('dir', '') if app else ''
    out = []
    for f in places:
        p = Path(f, *sub.split('/')) if sub else Path(f)
        if f and p.is_dir() and (not exe or Path(f, *exe.split('/')).is_file()) and str(p) not in out:
            out.append(str(p))
    return out


# ---- Minecraft: one folder key per instance of a launcher, and the instance's Minecraft version and mod loader ----

MC_LOADERS = {'net.fabricmc.fabric-loader': 'fabric', 'net.minecraftforge': 'forge', 'net.neoforged': 'neoforge',
              'org.quiltmc.quilt-loader': 'quilt'}  # Prism Launcher's and MultiMC's components
CF_MC_LOADERS = {1: 'forge', 4: 'fabric', 5: 'quilt', 6: 'neoforge'}  # the CurseForge app's ModLoaderType
LAUNCHERS = {'prism': 'Prism Launcher', 'multimc': 'MultiMC', 'curseforge': 'CurseForge', 'modrinth': 'Modrinth App'}


def subdirs(path):
    try:
        return sorted(p for p in Path(path).iterdir() if p.is_dir())
    except OSError:
        return []


def minecraft_folders():
    """Minecraft folders on this PC: .minecraft, and the instances of Prism Launcher, the CurseForge app and the
    Modrinth app (MultiMC keeps its own where it was unzipped: its instance folders are picked by hand)."""
    appdata, out = expand('%APPDATA%'), []
    prism = Path(appdata, 'PrismLauncher')
    where = prism / 'instances'
    try:  # Settings > Launcher > Folders can move the instances
        moved = re.search(r'(?m)^InstanceDir=(.+)$', (prism / 'prismlauncher.cfg').read_text('utf-8', 'replace'))
        where = prism / moved[1].strip() if moved else where  # an absolute path replaces prism
    except OSError:
        pass
    for d in subdirs(where):
        if (d / 'mmc-pack.json').is_file():  # the game's own folder is .minecraft, or minecraft in older instances
            out.append(d / 'minecraft' if (d / 'minecraft').is_dir() and not (d / '.minecraft').is_dir() else d / '.minecraft')
    out += [d for d in subdirs(Path(expand('%USERPROFILE%'), 'curseforge', 'minecraft', 'Instances'))
            if (d / 'minecraftinstance.json').is_file()]
    for app in ('ModrinthApp', 'com.modrinth.theseus'):  # the Modrinth app, and its name before version 0.8
        out += subdirs(Path(appdata, app, 'profiles'))
    plain = Path(appdata, '.minecraft')
    return ([str(plain)] if plain.is_dir() else []) + [str(p) for p in out]


def mc_version_id(vid):
    """(Minecraft version, loader, loader version) of a Minecraft Launcher version id: fabric-loader-0.15.11-1.20.1,
    1.20.1-forge-47.2.0, neoforge-21.1.77 (for 1.21.1). ('', '', '') for others."""
    if m := re.fullmatch(r'(fabric|quilt)-loader-([^-]+)-(\d[\w.-]*)', vid):
        return m[3], m[1], m[2]
    if m := re.match(r'(\d+(?:\.\d+)+)-(neo)?forge-?([\w.]*)', vid):
        return m[1], 'neoforge' if m[2] else 'forge', m[3]
    if m := re.fullmatch(r'neoforge-((\d+)\.(\d+)\.[\w.-]+)', vid):  # NeoForge 21.0 is Minecraft 1.21, 21.1 is 1.21.1
        return f"1.{m[2]}{'' if m[3] == '0' else '.' + m[3]}", 'neoforge', m[1]
    return '', '', ''


def mc_instance(folder):
    """A Minecraft folder's instance: {'key', 'name', 'version', 'loader', 'loader_version'} from its launcher's files. Key:
    minecraft:<launcher>:<instance> (minecraft for .minecraft and folders of no launcher); version and loader '' when
    not known (a Minecraft Launcher folder: its profile used last that has a mod loader)."""
    p = Path(folder)
    kind, inst = ('multimc' if 'multimc' in str(p).lower() else 'prism', p.parent) if (p.parent / 'mmc-pack.json').is_file() \
        else ('curseforge', p) if (p / 'minecraftinstance.json').is_file() \
        else ('modrinth', p) if p.parent.name.lower() == 'profiles' and (
            (p.parent.parent / 'app.db').is_file() or (p / 'profile.json').is_file()) else ('', p)
    slug = re.sub(r'[^\w.-]+', '_', inst.name).strip('_') or 'instance'
    out = {'key': f'minecraft:{kind}:{slug}' if kind else 'minecraft', 'version': '', 'loader': '', 'loader_version': '',
           'name': f'{inst.name} ({LAUNCHERS[kind]})' if kind else
           '.minecraft (Minecraft Launcher)' if (p / 'launcher_profiles.json').is_file() else inst.name}
    try:
        if kind in ('prism', 'multimc'):
            have = {c.get('uid'): str(c.get('version') or '')
                    for c in json.loads((inst / 'mmc-pack.json').read_text('utf-8')).get('components') or []}
            cfg = inst / 'instance.cfg'
            name = re.search(r'(?m)^name=(.+)$', cfg.read_text('utf-8', 'replace')) if cfg.is_file() else None
            uid = next((u for u in MC_LOADERS if u in have), '')
            out.update(version=have.get('net.minecraft', ''), loader=MC_LOADERS.get(uid, ''), loader_version=have.get(uid, ''))
            if name:
                out['name'] = f'{name[1].strip()} ({LAUNCHERS[kind]})'
        elif kind == 'curseforge':
            data = json.loads((p / 'minecraftinstance.json').read_text('utf-8-sig'))
            base = data.get('baseModLoader') or {}
            out.update(version=str(data.get('gameVersion') or base.get('minecraftVersion') or ''),
                       loader=CF_MC_LOADERS.get(base.get('type'), ''),  # name: neoforge-47.1.106, fabric-0.15.11-1.20.1
                       loader_version=str(base.get('forgeVersion') or (str(base.get('name') or '').split('-') + [''])[1]))
            if data.get('name'):
                out['name'] = f"{data['name']} (CurseForge)"
        elif kind == 'modrinth':
            got = modrinth_profile(p)
            out.update(version=str(got.get('version') or ''), loader='' if got.get('loader') == 'vanilla' else str(got.get('loader') or ''),
                       loader_version=str(got.get('loader_version') or ''))
            if got.get('name'):
                out['name'] = f"{got['name']} (Modrinth App)"
        elif (p / 'launcher_profiles.json').is_file():
            profiles = json.loads((p / 'launcher_profiles.json').read_text('utf-8')).get('profiles') or {}
            used = sorted((str(v.get('lastUsed') or ''), mc_version_id(str(v.get('lastVersionId') or '')))
                          for v in profiles.values() if isinstance(v, dict))
            out['version'], out['loader'], out['loader_version'] = next((v for _, v in reversed(used) if v[1]), ('', '', ''))
    except (OSError, ValueError, AttributeError, TypeError, sqlite3.Error) as e:  # a launcher's file the app cannot read
        logging.warning('could not read the Minecraft instance in %s: %s', folder, e)
    return out


def modrinth_profile(p):
    """A Modrinth app profile's {'name', 'version', 'loader'}: from its app.db (version 0.8 and later), or its
    profile.json (before)."""
    if (p / 'profile.json').is_file():
        meta = json.loads((p / 'profile.json').read_text('utf-8')).get('metadata') or {}
        return {'name': meta.get('name'), 'version': meta.get('game_version'), 'loader': meta.get('loader'),
                'loader_version': (meta.get('loader_version') or {}).get('id') if isinstance(meta.get('loader_version'), dict) else None}
    uri = (p.parent.parent / 'app.db').as_uri() + '?mode=ro'  # read only: the app may be running
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        if not {'path', 'name', 'game_version', 'mod_loader', 'mod_loader_version'} <= {
                r[1] for r in db.execute('PRAGMA table_info(profiles)')}:
            return {}  # another layout: version and loader unknown
        row = db.execute('SELECT name, game_version, mod_loader, mod_loader_version FROM profiles WHERE path = ?',
                         (p.name,)).fetchone()
    return dict(zip(('name', 'version', 'loader', 'loader_version'), row)) if row else {}


def launcher(rule):
    """The first of a rule's 'launchers' (Minecraft's) that is on this PC, or None."""
    return next((p for p in map(expand, rule.get('launchers') or []) if os.path.isfile(p)), None)


def play_command(rule, folder, app='', args=()):
    """The command Play runs, or None: the game's exe in its folder (the folder the mods went into), else Steam's
    -applaunch for its app id when Steam has it, else a launcher (Minecraft). args: launch arguments (Steam games)."""
    exe = rule.get('exe') or ''
    if folder and exe and Path(folder, *exe.split('/')).is_file():
        return [str(Path(folder, *exe.split('/'))), *args]
    steam = ids(app) or ids(rule.get('steam'))
    root = steam_dir() if steam else None
    games = steam_games() if root else {}
    for i in steam:
        if i in games:
            return [str(Path(root, 'steam.exe')), '-applaunch', i, *args]
    found = launcher(rule)
    return [found] if found else None
