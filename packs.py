"""Modpack and profile files: Modrinth's .mrpack, CurseForge's modpack zip, and r2modman's .r2z (Gale's too), with
Thunderstore's profile codes. read() turns a file into the mods and files to install; mrpack() and r2z() write one.
Anyone can write these files: their paths, hosts and hashes are checked before anything is used."""
import base64
import io
import json
import re
import urllib.parse
import zipfile
from pathlib import Path, PurePosixPath

import mod_sources
from mod_installer import PACK_FILES, SKIPPED, inside

MRPACK_HOSTS = ['cdn.modrinth.com', 'github.com', 'raw.githubusercontent.com', 'gitlab.com']  # the format allows these
MRPACK_LOADERS = {'fabric-loader': 'fabric', 'quilt-loader': 'quilt', 'forge': 'forge', 'neoforge': 'neoforge'}
LIMIT = 5000  # files a pack may list
CODE = re.compile(r'[\w-]{4,64}')  # a Thunderstore profile code (r2modman shows a UUID)
PROFILE_API = 'https://thunderstore.io/api/experimental/legacyprofile'  # r2modman's and Gale's profile codes
CODE_HEAD = b'#r2modman\n'  # what a profile code's text starts with, before the .r2z file in base64


def read(path, keys):
    """A pack or profile file: {'kind': 'mrpack' | 'curseforge' | 'r2z', 'name', 'mc', 'loader', 'mods': [{'key', 'title',
    'version', 'pkg' (what to install), 'enabled'}], 'missing': [files it cannot install], 'unzip': [[prefix in the file,
    where it goes]], 'files': how many of its own files (configs) go in}; None when it is none of these. keys: the
    user's API keys (a CurseForge pack needs one)."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if 'modrinth.index.json' in names:
            pack = mrpack_read(json.loads(z.read('modrinth.index.json')))
        elif 'export.r2x' in names:
            pack = r2z_read(z.read('export.r2x').decode('utf-8-sig'))
        elif 'manifest.json' in names:
            pack = curseforge_read(json.loads(z.read('manifest.json').decode('utf-8-sig')), keys)
        else:
            return None
    low = [n.lower() for n in names if not n.endswith('/')]  # as mod_installer.unzipped picks them
    pack['files'] = sum(1 for n in low if not n.endswith(SKIPPED) and n not in PACK_FILES
                        and any(n.startswith(p.lower()) for p, _ in pack['unzip']))
    return pack


def mrpack_read(index):
    if not isinstance(index, dict) or index.get('game') != 'minecraft' or not isinstance(index.get('files'), list):
        raise ValueError('it is not a Minecraft pack')
    deps = index.get('dependencies') or {}
    pack = {'kind': 'mrpack', 'name': str(index.get('name') or 'Modpack')[:100], 'mc': str(deps.get('minecraft') or ''),
            'loader': next((n for k, n in MRPACK_LOADERS.items() if k in deps), ''), 'mods': [], 'missing': [],
            'unzip': [['overrides/', ''], ['client-overrides/', '']]}
    for f in index['files'][:LIMIT]:
        if not isinstance(f, dict) or (f.get('env') or {}).get('client') == 'unsupported':  # a server's file
            continue
        place, hashes = inside(f.get('path') or ''), f.get('hashes') or {}  # inside: ValueError for ../ and C:
        url = next((u for u in f.get('downloads') or [] if isinstance(u, str) and u.startswith('https://')
                    and mod_sources.on_host(u, MRPACK_HOSTS)), None)
        sha = {a: str(hashes.get(a, '')).lower() for a, n in (('sha512', 128), ('sha1', 40))
               if re.fullmatch(f'[0-9a-f]{{{n}}}', str(hashes.get(a, '')).lower())}
        if not url or not sha:
            pack['missing'].append(place)
            continue
        ref = mod_sources.match(mod_sources.LINKS, url)  # Modrinth's own files name their project and version
        mr = ref if ref and ref['source'] == 'modrinth' else None
        pkg = {'key': f"modrinth:{mr['project']}" if mr else f'mrpack:{place}', 'title': PurePosixPath(place).stem,
               'version': mr['version'] if mr else next(iter(sha.values()))[:8], 'url': url,
               'filename': PurePosixPath(place).name, 'size': int(f.get('fileSize') or 0), 'place': place, **sha,
               'page': f"https://modrinth.com/project/{mr['project']}" if mr else '',
               'ref': {'source': 'modrinth', 'project': mr['project'], 'version': mr['version'], 'channel': 'release',
                       'loaders': [pack['loader']], 'game_versions': [pack['mc']]} if mr else None}
        pack['mods'].append({'key': pkg['key'], 'title': pkg['title'], 'version': pkg['version'], 'pkg': pkg, 'enabled': True})
    name_modrinth(pack['mods'])
    return pack


def name_modrinth(mods):
    """Modrinth's names and version numbers for a pack's mods (two requests): the Library shows them, and a mod
    installed from Modrinth before counts as the same version. Without an answer, the file names stay."""
    mine = {m['pkg']['ref']['project']: m for m in mods if m['pkg'].get('ref')}
    if not mine:
        return
    try:
        q = lambda ids: urllib.parse.quote(json.dumps(sorted(ids)))
        projects = mod_sources.api(f'{mod_sources.MR}/projects?ids={q(mine)}')
        versions = mod_sources.api(f"{mod_sources.MR}/versions?ids={q(m['pkg']['ref']['version'] for m in mine.values())}")
    except (OSError, ValueError):
        return
    for p in projects:
        m = mine.get(p.get('id'))
        if m:
            m['title'] = m['pkg']['title'] = str(p.get('title') or m['title'])
            m['pkg'].update(kind=p.get('project_type') or 'mod', icon=p.get('icon_url'),
                            page=f"https://modrinth.com/{p.get('project_type') or 'project'}/{p.get('slug') or p['id']}")
    for v in versions:
        m = mine.get(v.get('project_id'))
        if m and v.get('id') == m['pkg']['ref']['version']:
            m['version'] = m['pkg']['version'] = str(v.get('version_number') or m['version'])


def curseforge_read(manifest, keys):
    if not isinstance(manifest, dict) or manifest.get('manifestType') != 'minecraftModpack':
        raise ValueError('it is not a CurseForge Minecraft pack')
    mc = manifest.get('minecraft') or {}
    loaders = [str(x.get('id') or '') for x in mc.get('modLoaders') or [] if isinstance(x, dict)]
    loader = next((n for n in mod_sources.CF_LOADERS if any(i.startswith(n + '-') for i in loaders)), '')
    files = [(int(f['projectID']), int(f['fileID'])) for f in (manifest.get('files') or [])[:LIMIT]
             if isinstance(f, dict) and f.get('required', True)]
    pack = {'kind': 'curseforge', 'name': str(manifest.get('name') or 'Modpack')[:100], 'mc': str(mc.get('version') or ''),
            'loader': loader, 'mods': [], 'missing': [],
            'unzip': [[inside(manifest.get('overrides') or 'overrides') + '/', '']]}
    if not files:
        return pack
    key = keys.get('curseforge')
    if not key:
        raise mod_sources.NeedKey('curseforge')
    h, cf = {'x-api-key': key}, mod_sources.CF
    got = mod_sources.api(f'{cf}/mods/files', h, {'fileIds': [fid for _, fid in files]})['data']
    mods = {m['id']: m for m in mod_sources.api(f'{cf}/mods', h, {'modIds': sorted({pid for pid, _ in files})})['data']}
    for f in got:
        mod = mods.get(f['modId'])
        if not mod:
            continue
        pkg = mod_sources.cf_package(f, mod, h, [pack['mc']], mod_sources.CF_LOADERS.get(loader))
        sha1 = next((x['value'].lower() for x in f.get('hashes') or [] if x.get('algo') == 1), '')  # 1: sha1, 2: md5
        if re.fullmatch('[0-9a-f]{40}', sha1):
            pkg['sha1'] = sha1
        pack['mods'].append({'key': pkg['key'], 'title': pkg['title'], 'version': pkg['version'], 'pkg': pkg, 'enabled': True})
    return pack


def r2x_read(text):
    """export.r2x, the YAML r2modman and Gale write: (profile name, [{'name', 'version', 'enabled'}]). Only this
    one shape: a list of mods, each with name, version (major, minor, patch) and enabled."""
    name, mods = '', []
    for line in text.splitlines():
        m = re.match(r'\s*(-\s+)?(\w+):\s*(.*?)\s*$', line)
        if not m:
            continue
        dash, k, v = m.groups()
        v = v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in '\'"' else v
        if dash:  # a new mod
            mods.append({'version': {}, 'enabled': True})
        if k == 'profileName' and not mods:
            name = v
        elif mods and k == 'name':
            mods[-1]['name'] = v
        elif mods and k in ('major', 'minor', 'patch') and v.isdigit():
            mods[-1]['version'][k] = v
        elif mods and k == 'enabled':
            mods[-1]['enabled'] = v.lower() != 'false'
    return name, [{'name': m['name'], 'enabled': m['enabled'],
                   'version': '.'.join(m['version'].get(p, '0') for p in ('major', 'minor', 'patch'))}
                  for m in mods if re.fullmatch(r'\w+-\w+', m.get('name', ''))]


def r2z_read(text):
    name, mods = r2x_read(text)
    pack = {'kind': 'r2z', 'name': name[:100] or 'Imported', 'mc': '', 'loader': '', 'mods': [], 'missing': [],
            'unzip': [['config/', 'BepInEx/config/'], ['', '']]}  # as r2modman puts a profile file's files back
    for m in mods[:LIMIT]:
        ns, _, pkg_name = m['name'].partition('-')
        ref = {'source': 'thunderstore', 'ns': ns, 'name': pkg_name, 'version': m['version']}
        pack['mods'].append({'key': f"thunderstore:{m['name']}", 'title': pkg_name.replace('_', ' '), 'version': m['version'],
                             'pkg': None, 'ref': ref, 'enabled': m['enabled']})
    return pack


# ---- writing ----

def mrpack(path, name, mc, loader, loader_version, files, extra):
    """Write a .mrpack: files, [{'path', 'hashes', 'downloads', 'fileSize'}] (Modrinth's), and extra, [(file on this
    PC, path in the pack)] that go in overrides\\."""
    deps = {'minecraft': mc, {v: k for k, v in MRPACK_LOADERS.items()}[loader]: loader_version} if loader else {'minecraft': mc}
    index = {'formatVersion': 1, 'game': 'minecraft', 'versionId': '1.0.0', 'name': name, 'files': [
        {**f, 'env': {'client': 'required', 'server': 'required'}} for f in files], 'dependencies': deps}
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('modrinth.index.json', json.dumps(index, indent=1))
        for src, rel in extra:
            z.write(src, 'overrides/' + rel)


def r2z(name, mods, config):
    """An .r2z file's bytes: export.r2x (name; mods, [(Namespace-Name, version, enabled)]) and the profile's
    BepInEx\\config files (config, a folder or None), under config/ as r2modman writes them."""
    lines = [f'profileName: {json.dumps(name)}', 'mods:']  # a JSON string is a YAML string
    for full, version, on in mods:
        major, minor, patch = (version.split('.') + ['0', '0'])[:3]
        lines += [f'  - name: {full}', '    version:', f'      major: {major}', f'      minor: {minor}',
                  f'      patch: {patch}', f"    enabled: {'true' if on else 'false'}"]
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('export.r2x', '\n'.join(lines) + '\n')
        for f in sorted(Path(config).rglob('*')) if config and Path(config).is_dir() else ():
            if f.is_file():
                z.write(f, 'config/' + f.relative_to(config).as_posix())
    return out.getvalue()


def share(data):
    """Upload an .r2z file's bytes as a Thunderstore profile code (r2modman and Gale import it). Returns the code."""
    body = mod_sources.http(f'{PROFILE_API}/create/', {'Content-Type': 'application/octet-stream'},
                            CODE_HEAD + base64.b64encode(data), tries=2)
    code = str(json.loads(body).get('key') or '')
    if not CODE.fullmatch(code):
        raise ValueError('Thunderstore gave no code')
    return code


def fetch_code(code):
    """The .r2z file's bytes of a Thunderstore profile code."""
    text = mod_sources.http(f'{PROFILE_API}/get/{code}/', tries=2).encode('utf-8', 'replace').strip()
    if not text.startswith(CODE_HEAD.strip()):
        raise ValueError('that code holds no r2modman profile')
    return base64.b64decode(text[len(CODE_HEAD.strip()):].strip(), validate=False)
