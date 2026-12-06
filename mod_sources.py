"""Mod sites: what a click or a download on a mod site points at, and the files to install for it, required
mods first. Each site is read through its own API: Thunderstore, Modrinth, CurseForge, Nexus Mods, mod.io
and GameBanana. (Steam Workshop goes through SteamCMD, in mod_manager.py.)

A plan, what resolve() returns:
  {'game': folder key ('thunderstore:lethal-company', 'minecraft'...), 'game_name', 'title',
   'rule': install rule (Thunderstore only: from Thunderstore's own schema; else game_rules.json is used),
   'packages': [{'key', 'title', 'version', 'url' or 'path', 'filename', 'kind', 'incompatible', 'icon', 'page',
                 'ref', ...}],
   'steps': [{'text', 'url'?, 'key'?}]}   # what the user has to do by hand: shown in the panel
A package's 'ref' resolves that package again, at the same version; latest() finds the newest version's ref.
"""
import concurrent.futures
import functools
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

@functools.cache
def ssl_context():
    """Made on first use: certifi's certificates take a third of a second to load, too long to hold up the window."""
    try:  # some Windows certificate stores still hold an expired Let's Encrypt cross-certificate, which Python picks
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


APP_VERSION = '3.2'  # the app's version, for the whole app: User-Agent, Nexus Mods' headers, the build's exe
CONTACT = ''  # a GitHub page or an email address: Modrinth asks apps to name one in their User-Agent
USER_AGENT = f'UniversalModManager/{APP_VERSION}' + (f' ({CONTACT})' if CONTACT else '')
STATUS = {'notice': ''}  # shown in the panel


class NeedKey(Exception):
    """The site's API needs the user's own key. args[0]: the site."""


class Misfit(Exception):
    """The file clicked is for another Minecraft version or mod loader than the instance picked. args[0]: the
    panel's question."""


SITES = {  # name, start page, page hosts, hosts its files download from, the API key it needs (if any) and why
    'steam': {'name': 'Steam Workshop', 'home': 'https://steamcommunity.com/workshop/', 'hosts': ['steamcommunity.com'],
              'files': [], 'key': 'https://steamcommunity.com/dev/apikey',
              'why': "look up items and their required items faster (without a key, the app reads each item's page)"},
    'nexus': {'name': 'Nexus Mods', 'home': 'https://www.nexusmods.com/', 'hosts': ['nexusmods.com'],
              'files': ['nexusmods.com', 'nexus-cdn.com'], 'key': 'https://next.nexusmods.com/settings/api-keys',
              'why': 'turn "Mod manager download" clicks into downloads ("Manual download" works without it)'},
    'thunderstore': {'name': 'Thunderstore', 'home': 'https://thunderstore.io/', 'hosts': ['thunderstore.io'],
                     'files': ['thunderstore.io']},
    'modrinth': {'name': 'Modrinth', 'home': 'https://modrinth.com/mods', 'hosts': ['modrinth.com'],
                 'files': ['modrinth.com']},
    'curseforge': {'name': 'CurseForge', 'home': 'https://www.curseforge.com/', 'hosts': ['curseforge.com'],
                   'files': ['curseforge.com', 'forgecdn.net'], 'key': 'https://console.curseforge.com/',
                   'why': 'install required mods, and for the Install button'},
    'modio': {'name': 'mod.io', 'home': 'https://mod.io/', 'hosts': ['mod.io'], 'files': ['mod.io', 'modapi.io', 'modcdn.io'],
              'key': 'https://mod.io/me/access', 'why': 'look up mods and the mods they require'},
    'gamebanana': {'name': 'GameBanana', 'home': 'https://gamebanana.com/', 'hosts': ['gamebanana.com'],
                   'files': ['gamebanana.com']},
}


def on_host(url, hosts):
    host = (urllib.parse.urlparse(url or '').hostname or '').lower()
    return any(host == h or host.endswith('.' + h) for h in hosts)


def site_of(url):
    return next((s for s, info in SITES.items() if on_host(url, info['hosts'])), None)


def http(url, headers=None, data=None, tries=6):
    """Body of url: a GET, or a POST of data. Waits and retries when the site limits requests."""
    host = urllib.parse.urlparse(url).hostname
    sent = {'User-Agent': USER_AGENT, **(headers or {})}
    if on_host(url, ['nexusmods.com']):  # Nexus Mods asks apps to name themselves
        sent.update({'Application-Name': 'Universal Mod Manager', 'Application-Version': APP_VERSION})
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data, sent)
            with urllib.request.urlopen(req, timeout=30, context=ssl_context()) as r:
                body = r.read().decode('utf-8', 'replace')
            if STATUS['notice'].startswith(f'{host} is limiting'):
                STATUS['notice'] = ''
            return body
        except urllib.error.HTTPError as e:
            if attempt == tries - 1 or (e.code != 429 and e.code < 500):
                raise
            retry_after = e.headers.get('Retry-After', '')
            wait = int(retry_after) if retry_after.isdigit() else 5 * 2 ** attempt  # rate limit: back off
            STATUS['notice'] = f'{host} is limiting requests, waiting {wait}s…'
        except OSError:
            if attempt == tries - 1:
                raise
            wait = 2 ** attempt
        time.sleep(wait)


def api(url, headers=None, body=None):
    """JSON from url. A body (sent as JSON) makes it a POST."""
    if body is None:
        return json.loads(http(url, headers=headers))
    return json.loads(http(url, headers={'Content-Type': 'application/json', **(headers or {})},
                           data=json.dumps(body).encode()))


# ---- what a link, a download or a page is ----

LINKS = [  # mod-manager links and download addresses
    ('nexus', r'nxm://(?P<game>[\w-]+)/mods/(?P<mod>\d+)/files/(?P<file>\d+)'),
    ('nexus', r'nxm://(?P<game>[\w-]+)/collections/(?P<collection>\w+)/revisions/(?P<revision>\d+)'),  # Add collection
    ('curseforge', r'curseforge://install\?(?=.*\baddonId=(?P<mod>\d+))(?=.*\bfileId=(?P<file>\d+))'),
    ('curseforge', r'https://www\.curseforge\.com/api/v1/mods/(?P<mod>\d+)/files/(?P<file>\d+)/download'),
    ('curseforge', r'https://(?:edge|mediafilez)\.forgecdn\.net/files/(?P<hi>\d+)/(?P<lo>\d+)/'),
    ('thunderstore', r'ror2mm://v1/install/thunderstore\.io/(?P<ns>\w+)/(?P<name>\w+)/(?P<version>[\d.]+)'),
    ('thunderstore', r'https://thunderstore\.io/package/download/(?P<ns>\w+)/(?P<name>\w+)/(?P<version>[\d.]+)'),
    ('thunderstore', r'https://\w+\.thunderstore\.io/live/repository/packages/(?P<ns>\w+)-(?P<name>\w+)-(?P<version>[\d.]+)\.zip'),
    ('modrinth', r'https://cdn\.modrinth\.com/data/(?P<project>\w+)/versions/(?P<version>\w+)/'),
    ('gamebanana', r'[\w+.-]+:https://gamebanana\.com/mmdl/(?P<file>\d+),Mod,(?P<mod>\d+)'),  # 1-click install
    ('gamebanana', r'https://gamebanana\.com/dl/(?P<file>\d+)'),
]
PAGES = [  # mod pages: a download started there is that mod
    ('nexus', r'https://(?:www\.|next\.)?nexusmods\.com/(?:games/)?(?P<game>[\w-]+)/collections/(?P<collection>\w+)'
              r'(?:/revisions/(?P<revision>\d+))?'),  # a collection, pasted
    ('nexus', r'https://(?:www\.)?nexusmods\.com/(?:games/)?(?P<game>[\w-]+)/mods/(?P<mod>\d+)(?:[^#]*?[?&]file_id=(?P<file>\d+))?'),
    ('curseforge', r'https://www\.curseforge\.com/(?P<game>[\w-]+)/(?P<cls>[\w-]+)/(?P<slug>[\w-]+)(?:/(?:download|files)/(?P<file>\d+))?'),
    ('thunderstore', r'https://thunderstore\.io/c/(?P<community>[\w-]+)/p/(?P<ns>\w+)/(?P<name>\w+)'),
    ('modrinth', r'https://modrinth\.com/(?:mod|plugin|resourcepack|shader|datapack|modpack|project)/(?P<slug>[\w-]+)'),
    ('modio', r'https://mod\.io/g/(?P<game>[\w-]+)/m/(?P<mod>[\w-]+)'),
    ('gamebanana', r'https://gamebanana\.com/mods/(?P<mod>\d+)'),
]


def match(table, url):
    for site, rx in table:
        m = re.match(rx, url or '')
        if m:
            return {'source': site, **{k: v for k, v in m.groupdict().items() if v}}
    return None


def find(url, page='', download=False):
    """What a link (or, with download, a download) started on page installs: {'source': site, ids...}, or None.
    Another download from the site's own servers is the mod of the page it started on."""
    ref, on = match(LINKS, url), match(PAGES, page)
    if ref and on and on['source'] == ref['source']:
        ref = {**on, **ref}  # the page adds what the link lacks: Thunderstore's community, CurseForge's game
    if not ref and download and on and on_host(url, SITES[on['source']]['files']):
        ref = on
    if not ref:
        return None
    if ref['source'] == 'nexus' and url.startswith('nxm:'):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        ref.update(key=query.get('key', [''])[0], expires=query.get('expires', [''])[0])
    if 'hi' in ref:  # forgecdn.net/files/5846/880/ is file 5846880
        ref['file'] = str(int(ref.pop('hi')) * 1000 + int(ref.pop('lo')))
    return ref


def game_key(site, game):
    """Folder key of a game: Minecraft is one game on every site."""
    return 'minecraft' if site == 'modrinth' or game == 'minecraft' else f'{site}:{game}'


def page_game(url):
    """The game a mod site's page is about, as a folder key, or None."""
    site = site_of(url)
    if site == 'modrinth':
        return 'minecraft'
    on = match(PAGES, url)
    if on and on.get('game'):
        return game_key(site, on['game'])
    m = re.match(r'https://thunderstore\.io/c/([\w-]+)', url or '')
    return game_key('thunderstore', m[1]) if m else None


def single(ref, game, kind, steps):
    """A plan for a file the site's own download gave, when its API cannot be used."""
    name = os.path.basename(ref['path'])
    return {'game': game, 'game_name': game.split(':')[-1], 'title': name, 'steps': steps,
            'packages': [{'key': f"{ref['source']}:{name}", 'title': name, 'version': '', 'path': ref['path'],
                          'filename': name, 'kind': kind}]}


# ---- Thunderstore: dependencies are "Namespace-Name-Version", a minimum: the newest version is installed ----

TS = 'https://thunderstore.io'
SCHEMA = {}  # Thunderstore's ecosystem schema: every game's mod loader and install rules. Read once per run.
LOADER_RULES = {  # loaders the schema has no install rules for (r2modman, Thunderstore's mod manager, builds them in)
    'return-of-modding': [{'route': 'ReturnOfModding/plugins', 'isDefaultLocation': True, 'trackingMethod': 'subdir'},
                          {'route': 'ReturnOfModding/plugins_data', 'trackingMethod': 'subdir'},
                          {'route': 'ReturnOfModding/config', 'trackingMethod': 'none'}],
    'gdweave': [{'route': 'GDWeave/mods', 'isDefaultLocation': True, 'trackingMethod': 'subdir'}],
    'lovely': [{'route': 'Mods', 'isDefaultLocation': True, 'trackingMethod': 'subdir'}],
}
TS_SKIP = ['manifest.json', 'icon.png', 'README.md', 'CHANGELOG.md', 'LICENSE', 'LICENCE']  # package files, not mod files


def schema():
    """Thunderstore's ecosystem schema (SCHEMA), read once per run."""
    if not SCHEMA:
        SCHEMA.update(api(TS + '/api/experimental/schema/dev/latest/'))
    return SCHEMA


def ts_rule(community):
    """How a Thunderstore community's game installs packages, from Thunderstore's schema."""
    game = schema()['games'].get(community, {})
    r2 = (game.get('r2modman') or [{}])[0]
    loader = r2.get('packageLoader') or 'none'
    rules = r2.get('installRules') or LOADER_RULES.get(loader)
    if not rules and loader == 'recursive-melonloader':  # MelonLoader's folders, found at any depth
        rules = next((r['installRules'] for g in SCHEMA['games'].values() for r in g.get('r2modman') or []
                      if r.get('packageLoader') == 'melonloader' and r.get('installRules')), None)
    name = (game.get('meta') or {}).get('displayName') or community
    exe = (r2.get('exeNames') or [''])[0]
    steam = [d['identifier'] for d in game.get('distributions') or [] if d.get('platform') == 'steam' and d.get('identifier')]
    return {'type': 'thunderstore', 'name': name, 'loader': loader, 'rules': rules or [], 'exe': exe, 'steam': steam,
            'skip': None, 'exclude': TS_SKIP + (r2.get('relativeFileExclusions') or []),
            'loaders': {p['packageId']: p['rootFolder'] for p in SCHEMA['modloaderPackages'] if p['loader'] == loader},
            'pick': f'the {name} game folder' + (f' (the one with {exe})' if exe else '')}


def thunderstore(ref, keys):
    pkgs, steps, seen, community = [], [], set(), ref.get('community')

    def visit(ns, name, version):
        nonlocal community
        full = f'{ns}-{name}'
        if full.lower() in seen:
            return
        seen.add(full.lower())
        base = f'{TS}/api/experimental/package/{ns}/{name}/'
        try:
            info = api(base)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            steps.append({'text': f'{full} is required but no longer on Thunderstore'})
            return
        community = community or next((c['community'] for c in info.get('community_listings') or []), None)
        v = api(f'{base}{version}/') if version else info['latest']
        for dep in v['dependencies']:
            visit(*dep.split('-')[:2], None)
        pkgs.append({'key': 'thunderstore:' + full, 'name': full, 'title': name.replace('_', ' '),
                     'version': v['version_number'], 'url': v['download_url'],
                     'filename': f"{full}-{v['version_number']}.zip", 'page': info.get('package_url'),
                     'icon': v.get('icon'), 'ref': {'source': 'thunderstore', 'ns': ns, 'name': name,
                                                    'version': v['version_number'], 'community': community}})

    visit(ref['ns'], ref['name'], ref.get('version'))
    if not pkgs or not community:
        raise RuntimeError(f"Thunderstore has no package {ref['ns']}-{ref['name']}")
    rule = ts_rule(community)
    return {'game': game_key('thunderstore', community), 'game_name': rule['name'], 'title': pkgs[-1]['title'],
            'rule': rule, 'packages': pkgs, 'steps': steps}


# ---- Modrinth (Minecraft): required projects get their newest version for the same game versions and loaders ----

MR = 'https://api.modrinth.com/v2'


MC_NAMES = {'fabric': 'Fabric', 'forge': 'Forge', 'neoforge': 'NeoForge', 'quilt': 'Quilt'}  # Minecraft's mod loaders


def mc_label(versions, loaders):
    """What a file is for, or an instance is: '1.21 NeoForge', '1.20–1.20.4 Fabric/Quilt'."""
    v = versions[0] if len(versions) == 1 else f'{versions[0]}–{versions[-1]}' if versions else ''
    return ' '.join(filter(None, [v, '/'.join(MC_NAMES[n] for n in loaders if n in MC_NAMES)]))


def misfit(versions, loaders, want):
    return Misfit(f"This file is for {mc_label(versions, loaders)}, your instance is "
                  f"{mc_label([want['version']], [want['loader']])}. Install the version that fits?")


def modrinth(ref, keys, want=None):
    # a pasted page names no version: its newest one
    root = api(f"{MR}/version/{ref['version']}") if ref.get('version') else \
        next(iter(api(f"{MR}/project/{ref['slug']}/version")), None)
    if not root:
        raise RuntimeError('Modrinth has no version of this mod to install')
    if want and not set(root['loaders']) & set(MC_NAMES):
        want = None  # not a mod (a resource pack, a shader...): as clicked
    if want and not (want['version'] in root['game_versions'] and want['loader'] in root['loaders']):
        if not want.get('refit'):
            raise misfit(root['game_versions'], root['loaders'], want)
        query = {'loaders': json.dumps([want['loader']]), 'game_versions': json.dumps([want['version']])}
        root = next(iter(api(f"{MR}/project/{root['project_id']}/version?" + urllib.parse.urlencode(query))), None)
        if not root:
            raise RuntimeError(f"Modrinth has no version of this mod for {mc_label([want['version']], [want['loader']])}")
    loaders, versions = ([want['loader']], [want['version']]) if want else (root['loaders'], root['game_versions'])
    pkgs, steps, seen = [], [], set()

    def newest(project):
        for fit in ({'loaders': loaders, 'game_versions': versions}, {'game_versions': versions}):
            found = api(f'{MR}/project/{project}/version?' + urllib.parse.urlencode({k: json.dumps(v) for k, v in fit.items()}))
            if found:
                return found[0]
        return None

    def visit(v):
        if v['project_id'] in seen:
            return
        seen.add(v['project_id'])
        p = api(f"{MR}/project/{v['project_id']}")
        bad = []
        for d in v['dependencies']:
            if d['dependency_type'] == 'incompatible' and d.get('project_id'):
                bad.append('modrinth:' + d['project_id'])
            elif d['dependency_type'] == 'required' and d.get('project_id') not in seen:
                dep = api(f"{MR}/version/{d['version_id']}") if d.get('version_id') else \
                    newest(d['project_id']) if d.get('project_id') else None
                if dep:
                    visit(dep)
                else:
                    steps.append({'text': f"{p['title']} requires a project with no version for "
                                          f"{', '.join(versions[-3:])}",
                                  'url': f"https://modrinth.com/project/{d.get('project_id')}"})
        f = next((f for f in v['files'] if f['primary']), v['files'][0])
        pkgs.append({'key': 'modrinth:' + v['project_id'], 'title': p['title'], 'version': v['version_number'],
                     'url': f['url'], 'filename': f['filename'], 'size': f.get('size') or 0,
                     'kind': p['project_type'], 'incompatible': bad,
                     'page': f"https://modrinth.com/{p['project_type']}/{p['slug']}", 'icon': p.get('icon_url'),
                     'ref': {'source': 'modrinth', 'project': v['project_id'], 'version': v.get('id'),
                             'loaders': loaders, 'game_versions': versions,
                             'channel': v.get('version_type') or 'release'}})

    visit(root)
    return {'game': 'minecraft', 'game_name': 'Minecraft', 'title': pkgs[-1]['title'], 'packages': pkgs, 'steps': steps}


# ---- CurseForge: needs the user's API key (the API and, since July 2026, its CDN) ----

CF = 'https://api.curseforge.com/v1'
CF_KINDS = {6: 'mod', 5: 'plugin', 12: 'resourcepack', 17: 'world', 6552: 'shader', 6945: 'datapack', 4471: 'modpack'}
CF_PAGES = {'mc-mods': 'mod', 'bukkit-plugins': 'plugin', 'texture-packs': 'resourcepack', 'worlds': 'world',
            'shaders': 'shader', 'data-packs': 'datapack', 'modpacks': 'modpack'}
CF_LOADERS = {'forge': 1, 'fabric': 4, 'quilt': 5, 'neoforge': 6}  # names in a file's gameVersions: ModLoaderType
CF_NAMES = {n: name for name, n in CF_LOADERS.items()}
REQUIRED, INCOMPATIBLE = 3, 5  # FileRelationType
CF_CHANNELS = {1: 'release', 2: 'beta', 3: 'alpha'}  # a file's releaseType


def cf_package(f, mod, h, versions, loader):
    """A CurseForge file (f) of a mod, as a package to install. h: the request headers, with the user's key."""
    url = f.get('downloadUrl')
    cdn = bool(url) and urllib.parse.urlparse(url).hostname.endswith('forgecdn.net')
    return {'key': f"curseforge:{mod['id']}", 'title': mod['name'], 'version': f['displayName'], 'url': url,
            'headers': h if cdn else {},  # the key goes to CurseForge's CDN only
            'filename': f['fileName'], 'size': f.get('fileLength') or 0,
            'kind': CF_KINDS.get(mod.get('classId'), 'mod'), 'incompatible': [],
            'manual': None if url else f"{mod['links']['websiteUrl']}/download/{f['id']}",
            'page': (mod.get('links') or {}).get('websiteUrl'), 'icon': (mod.get('logo') or {}).get('thumbnailUrl'),
            'ref': {'source': 'curseforge', 'mod': str(mod['id']), 'file': str(f['id']), 'versions': versions,
                    'loader': loader, 'channel': CF_CHANNELS.get(f.get('releaseType'), 'release')}}


def curseforge(ref, keys, want=None):
    key = keys.get('curseforge')
    if not key or not (ref.get('file') or ref.get('mod')):
        if ref.get('path') and ref.get('game'):  # the site's own download: install it, required mods need the API
            return single(ref, game_key('curseforge', ref['game']), CF_PAGES.get(ref.get('cls'), 'mod'),
                          [] if key else [{'text': 'Set a CurseForge API key in the panel to get required mods installed too'}])
        if not key:
            raise NeedKey('curseforge')
        raise RuntimeError("CurseForge did not say which file this is: start the download from the file's page")
    h = {'x-api-key': key}

    def file(i):
        return api(f'{CF}/mods/files', h, {'fileIds': [int(i)]})['data'][0]

    root = file(ref['file'] if ref.get('file') else api(f"{CF}/mods/{ref['mod']}", h)['data']['mainFileId'])
    versions = [v for v in root['gameVersions'] if re.fullmatch(r'\d+(\.\d+)+', v)]
    loader = next((CF_LOADERS[v.lower()] for v in root['gameVersions'] if v.lower() in CF_LOADERS), None)
    named = [v.lower() for v in root['gameVersions'] if v.lower() in CF_LOADERS]  # its mod loaders: a mod
    if want and named and want['loader'] in CF_LOADERS:
        if not (want['version'] in versions and want['loader'] in named):
            if not want.get('refit'):
                raise misfit(versions, named, want)
            mod = api(f"{CF}/mods/{root['modId']}", h)['data']
            fits = [x['fileId'] for x in mod.get('latestFilesIndexes') or [] if x['gameVersion'] == want['version']
                    and x.get('modLoader') in (None, 0, CF_LOADERS[want['loader']])]
            if not fits:
                raise RuntimeError(f"{mod['name']} has no file for {mc_label([want['version']], [want['loader']])} "
                                   'on CurseForge')
            root = file(max(fits))  # the newest that fits
        versions, loader = [want['version']], CF_LOADERS[want['loader']]
    pkgs, steps, seen, game = [], [], set(), []

    def visit(f, mod):
        seen.add(mod['id'])
        game.append(mod['gameId'])
        bad = []
        for d in f.get('dependencies') or []:
            if d['relationType'] == INCOMPATIBLE:
                bad.append(f"curseforge:{d['modId']}")
            elif d['relationType'] == REQUIRED and d['modId'] not in seen:
                dep = api(f"{CF}/mods/{d['modId']}", h)['data']
                fits = [x['fileId'] for x in dep.get('latestFilesIndexes') or []
                        if x['gameVersion'] in versions and (loader is None or x.get('modLoader') in (None, 0, loader))]
                fid = max(fits) if fits else None if versions else dep.get('mainFileId')  # newest file that fits
                if fid:
                    visit(file(fid), dep)
                else:
                    steps.append({'text': f"{mod['name']} requires {dep['name']}, which has no file for this game version",
                                  'url': dep['links']['websiteUrl']})
        pkgs.append({**cf_package(f, mod, h, versions, loader), 'incompatible': bad})

    visit(root, api(f"{CF}/mods/{root['modId']}", h)['data'])
    slug = api(f'{CF}/games/{game[0]}', h)['data']['slug']
    return {'game': game_key('curseforge', slug), 'game_name': slug, 'title': pkgs[-1]['title'],
            'packages': pkgs, 'steps': steps}


# ---- Nexus Mods: mod data comes from the public GraphQL API. Downloads need the user's key: a premium account
# gets them straight from the API, a free one through the site's "Mod manager download" button (nxm:// links). ----

NX = 'https://api.nexusmods.com'
NX_MOD = '''query($m: ID!, $g: ID!) { mod(modId: $m, gameId: $g) { name thumbnailUrl modRequirements {
  nexusRequirements { nodes { modId modName gameId url notes externalRequirement } }
  dlcRequirements { gameExpansion { name } } } } }'''
NX_FILES = 'query($m: ID!, $g: ID!) { modFiles(modId: $m, gameId: $g) { fileId version categoryId date uri sizeInBytes } }'
MAIN = 1  # file category
PREMIUM = {}  # key -> premium account?


def gql(query, **variables):
    r = api(NX + '/v2/graphql', None, {'query': query, 'variables': variables})
    if r.get('errors'):
        raise RuntimeError('Nexus Mods: ' + r['errors'][0].get('message', 'error'))
    return r['data']


def premium(key):
    """Whether a Nexus Mods key is a premium account's: only those get download links straight from the API."""
    if key and key not in PREMIUM:
        PREMIUM[key] = bool(api(NX + '/v1/users/validate.json', {'apikey': key}).get('is_premium'))
    return PREMIUM.get(key, False)


ENDORSE_SAYS = {  # what Nexus Mods answers an endorsement it refuses, in plain words
    'NOT_DOWNLOADED_MOD': 'Nexus Mods takes endorsements only for mods your account downloaded.',
    'TOO_SOON_AFTER_DOWNLOAD': 'Nexus Mods takes an endorsement 15 minutes after the download: try again later.',
    'IS_OWN_MOD': 'Nexus Mods takes no endorsements of your own mods.',
}


def endorse(ref, version, key):
    """Endorse a Nexus Mods mod for the user (their key): its author sees it. Nexus Mods' answer, e.g. 'Endorsed'."""
    url = f"{NX}/v1/games/{ref['game']}/mods/{ref['mod']}/endorse.json"
    try:
        body = http(url, {'apikey': key}, urllib.parse.urlencode({'version': version}).encode(), tries=2)
    except urllib.error.HTTPError as e:
        try:
            said = str(json.loads(e.read().decode('utf-8', 'replace')).get('message', ''))
        except (ValueError, AttributeError, OSError):
            said = ''
        raise RuntimeError(ENDORSE_SAYS.get(said, f"Nexus Mods did not take the endorsement ({said or e.code}).")) from None
    return str(json.loads(body or '{}').get('status') or 'Endorsed')


NX_COLLECTION = '''query($s: String, $d: String, $r: Int) { collectionRevision(slug: $s, domainName: $d, revision: $r,
  viewAdultContent: true) { collection { name game { domainName name } } externalResources { name optional resourceUrl }
  modFiles { optional file { fileId version uri sizeInBytes mod { modId name game { domainName } } } } } }'''


def nexus_collection(ref, keys):
    """A Nexus Mods collection's revision (its latest one when ref names none): its mods that are not optional, at
    the files it lists. A premium account downloads them all; a free one gets a step per mod, to click on its page
    (Nexus Mods allows free accounts no other way). The collection's install choices are not applied."""
    key = keys.get('nexus')
    if not key:
        raise NeedKey('nexus')
    rev = gql(NX_COLLECTION, s=ref['collection'], d=ref['game'],
              r=int(ref['revision']) if ref.get('revision') else None)['collectionRevision']
    if not rev:
        raise RuntimeError(f"Nexus Mods has no collection {ref['collection']}")
    paid, pkgs, steps = premium(key), [], []
    for m in rev['modFiles']:
        f = m.get('file')
        if m['optional'] or not f:  # optional mods: the user picks those on the collection's page
            continue
        mod, domain = f['mod'], f['mod']['game']['domainName']
        page = f"https://www.nexusmods.com/{domain}/mods/{mod['modId']}"
        if not paid:
            steps.append({'text': f"{mod['name']}, from the collection: on its page, click \"Mod manager download\"",
                          'url': f"{page}?tab=files&file_id={f['fileId']}", 'key': f"nexus:{domain}:{mod['modId']}"})
            continue
        links = api(f"{NX}/v1/games/{domain}/mods/{mod['modId']}/files/{f['fileId']}/download_link.json", {'apikey': key})
        pkgs.append({'key': f"nexus:{domain}:{mod['modId']}", 'title': mod['name'], 'version': f['version'] or str(f['fileId']),
                     'url': links[0]['URI'], 'filename': f['uri'], 'size': int(f.get('sizeInBytes') or 0), 'page': page,
                     'ref': {'source': 'nexus', 'game': domain, 'mod': str(mod['modId']), 'file': str(f['fileId'])}})
    steps += [{'text': f"The collection needs {x['name']} (not on Nexus Mods)", 'url': x.get('resourceUrl') or ''}
              for x in rev['externalResources'] if not x['optional']]
    game = rev['collection']['game']
    return {'game': game_key('nexus', game['domainName']), 'game_name': game['name'], 'collection': True,
            'title': f"{rev['collection']['name']} (collection)", 'packages': pkgs, 'steps': steps}


def nexus(ref, keys):
    if ref.get('collection') and not ref.get('mod'):  # a mod clicked on a collection's page is that mod
        return nexus_collection(ref, keys)
    key = keys.get('nexus')
    if not key and not ref.get('path'):
        raise NeedKey('nexus')
    paid = premium(key)
    game = gql('query($d: String) { game(domainName: $d) { id name domainName } }', d=ref['game'])['game']
    if not game:
        raise RuntimeError(f"Nexus Mods has no game {ref['game']}")
    pkgs, steps, seen = [], [], set()

    def visit(gid, domain, mod_id, file_id=None, clicked=None):
        seen.add((str(gid), str(mod_id)))
        info = gql(NX_MOD, m=str(mod_id), g=str(gid))['mod']
        needs = info['modRequirements']
        for r in needs['nexusRequirements']['nodes']:
            if r['externalRequirement']:
                steps.append({'text': f"Requires {r['modName']} (not on Nexus Mods)" + (f": {r['notes']}" if r['notes'] else ''),
                              'url': r['url']})
            elif (str(r['gameId']), str(r['modId'])) not in seen:
                d = domain if str(r['gameId']) == str(gid) else \
                    gql('query($i: ID) { game(id: $i) { domainName } }', i=str(r['gameId']))['game']['domainName']
                if paid:
                    visit(r['gameId'], d, r['modId'])
                else:
                    seen.add((str(r['gameId']), str(r['modId'])))
                    steps.append({'text': f"Requires {r['modName']}: on its page, click \"Mod manager download\"",
                                  'url': f"https://www.nexusmods.com/{d}/mods/{r['modId']}?tab=files",
                                  'key': f"nexus:{d}:{r['modId']}"})
        steps.extend({'text': f"Requires the DLC {x['gameExpansion']['name']}", 'dlc': x['gameExpansion']['name']}
                     for x in needs['dlcRequirements'])
        files = gql(NX_FILES, m=str(mod_id), g=str(gid))['modFiles']
        if not files:
            raise RuntimeError(f"{info['name']} has no files on Nexus Mods")
        f = next((f for f in files if str(f['fileId']) == str(file_id)), None) or \
            max([f for f in files if f['categoryId'] == MAIN] or files, key=lambda f: f['date'])
        clicked, url = clicked or {}, None
        if not clicked.get('path'):  # an nxm:// link's key and expiry let a free account download that one file
            query = '?' + urllib.parse.urlencode({'key': clicked['key'], 'expires': clicked['expires']}) \
                if clicked.get('key') else ''
            links = api(f"{NX}/v1/games/{domain}/mods/{mod_id}/files/{f['fileId']}/download_link.json{query}",
                        {'apikey': key})
            url = links[0]['URI']
        pkgs.append({'key': f'nexus:{domain}:{mod_id}', 'title': info['name'], 'version': f['version'] or str(f['fileId']),
                     'url': url, 'filename': f['uri'], 'size': int(f.get('sizeInBytes') or 0),
                     'page': f'https://www.nexusmods.com/{domain}/mods/{mod_id}',
                     'icon': info.get('thumbnailUrl'),
                     'ref': {'source': 'nexus', 'game': domain, 'mod': str(mod_id), 'file': str(f['fileId'])}})

    visit(game['id'], game['domainName'], ref['mod'], ref.get('file'), ref)
    return {'game': game_key('nexus', game['domainName']), 'game_name': game['name'], 'title': pkgs[-1]['title'],
            'packages': pkgs, 'steps': steps}


# ---- mod.io: needs the user's API key ----

MODIO = 'https://api.mod.io/v1'


def modio(ref, keys):
    key = keys.get('modio')
    if not key:
        if ref.get('path'):
            return single(ref, game_key('modio', ref['game']), 'mod',
                          [{'text': 'Set a mod.io API key in the panel to get required mods installed too'}])
        raise NeedKey('modio')

    def get(path, **params):
        return api(f'{MODIO}{path}?' + urllib.parse.urlencode({'api_key': key, **params}))

    game = next(iter(get('/games', name_id=ref['game'])['data']), None)
    mod = game and next(iter(get(f"/games/{game['id']}/mods", name_id=ref['mod'])['data']), None)
    if not mod:
        raise RuntimeError(f"mod.io has no mod {ref['game']}/{ref['mod']}")
    deps = get(f"/games/{game['id']}/mods/{mod['id']}/dependencies", recursive='true')['data']
    pkgs, steps = [], []
    for m in sorted(deps, key=lambda m: -m.get('dependency_depth', 0)) + [mod]:  # deepest first
        mid = m.get('id') or m.get('mod_id')
        if 'modfile' not in m:
            m = get(f"/games/{game['id']}/mods/{mid}")
        f = m.get('modfile') or {}
        if not f.get('download'):
            steps.append({'text': f"{m['name']} has no file to download", 'url': m.get('profile_url')})
            continue
        pkgs.append({'key': f"modio:{game['id']}:{mid}", 'title': m['name'], 'version': f.get('version') or str(f['id']),
                     'url': f['download']['binary_url'], 'filename': f['filename'], 'size': f.get('filesize') or 0,
                     'page': m.get('profile_url'),
                     'icon': (m.get('logo') or {}).get('thumb_320x180'),
                     'ref': m.get('name_id') and {'source': 'modio', 'game': game['name_id'], 'mod': m['name_id'],
                                                  'gid': str(game['id']), 'mid': str(mid)}})
    if not pkgs or pkgs[-1]['key'] != f"modio:{game['id']}:{mod['id']}":
        raise RuntimeError(f"{mod['name']} has no file to download")
    return {'game': game_key('modio', game['name_id']), 'game_name': game['name'], 'title': mod['name'],
            'packages': pkgs, 'steps': steps}


# ---- GameBanana: requirements are links; links to GameBanana mods are installed too ----

GB = 'https://gamebanana.com/apiv11'


def gb_newest(files):
    return max([f for f in files if not f.get('_bIsArchived')] or files, key=lambda f: f['_tsDateAdded'], default=None)


def gb_icon(p):
    img = next(iter((p.get('_aPreviewMedia') or {}).get('_aImages') or []), None)
    return img and f"{img['_sBaseUrl']}/{img.get('_sFile100') or img['_sFile']}"


def gamebanana(ref, keys):
    pkgs, steps, seen, games = [], [], set(), []

    def visit(mod_id, file_id=None, path=None):
        seen.add(str(mod_id))
        p = api(f'{GB}/Mod/{mod_id}/ProfilePage')
        games.append(p.get('_aGame') or {})
        for need in p.get('_aRequirements') or []:
            name, url = (list(need) + ['', ''])[:2]
            m = re.match(r'https://(?:www\.)?gamebanana\.com/mods/(\d+)', url or '')
            if m and m[1] not in seen:
                visit(m[1])
            elif not m:
                steps.append({'text': f'Requires {name}', 'url': url})
        files = p.get('_aFiles') or []
        f = next((f for f in files if str(f['_idRow']) == str(file_id)), None) or \
            next((f for f in files if path and f['_sFile'].lower() == os.path.basename(path).lower()), None) or \
            gb_newest(files)
        if not f and not path:
            steps.append({'text': f"{p['_sName']} has no file to download", 'url': p.get('_sProfileUrl')})
            return
        pkgs.append({'key': f'gamebanana:{mod_id}', 'title': p['_sName'],
                     'version': p.get('_sVersion') or str(f['_idRow'] if f else ''), 'url': f and f['_sDownloadUrl'],
                     'filename': f['_sFile'] if f else os.path.basename(path), 'size': (f or {}).get('_nFilesize') or 0,
                     'page': p.get('_sProfileUrl'),
                     'icon': gb_icon(p), 'ref': f and {'source': 'gamebanana', 'mod': str(mod_id), 'file': str(f['_idRow'])}})

    visit(ref['mod'], ref.get('file'), ref.get('path'))
    if not pkgs:
        raise RuntimeError('This GameBanana mod has no file to download')
    game = games[0]
    return {'game': game_key('gamebanana', game.get('_idRow')), 'game_name': game.get('_sName') or 'this game',
            'title': pkgs[-1]['title'], 'packages': pkgs, 'steps': steps}


RESOLVERS = {'thunderstore': thunderstore, 'modrinth': modrinth, 'curseforge': curseforge, 'nexus': nexus,
             'modio': modio, 'gamebanana': gamebanana}


def resolve(ref, keys, want=None):
    """The plan for a ref from find(). The clicked mod is the last package; ref['path'] is its file when the
    site's own download already fetched it. Raises NeedKey when the site needs a key the user has not set.
    want: a Minecraft instance's {'version', 'loader'}: Modrinth's and CurseForge's files and required mods are
    picked by them, and Misfit is raised when the file clicked is for another; with 'refit', the newest that fits."""
    how = RESOLVERS[ref['source']]
    plan = how(ref, keys, want) if want and ref['source'] in ('modrinth', 'curseforge') else how(ref, keys)
    if ref.get('path') and not (want or {}).get('refit'):  # refit: another file than the one downloaded
        plan['packages'][-1]['path'] = ref['path']
    return plan


# ---- update checks: the newest version of an installed package ----

CHANNELS = {'release': {'release'}, 'beta': {'release', 'beta'}, 'alpha': {'release', 'beta', 'alpha'}}
NX_GAMES = {}  # Nexus Mods game domain -> id


def latest(ref, keys):
    """The newest version of the package a ref (a package's 'ref') installs, picked the way resolve() picks:
    {'version', 'ref'}, the ref installing that version. Only release versions, unless the installed one was a
    beta or alpha (Modrinth, CurseForge). Raises NeedKey when the site needs a key the user has not set."""
    site, fits = ref['source'], CHANNELS.get(ref.get('channel'), CHANNELS['release'])
    if site == 'thunderstore':
        v = api(f"{TS}/api/experimental/package/{ref['ns']}/{ref['name']}/")['latest']['version_number']
        return {'version': v, 'ref': {**ref, 'version': v}}
    if site == 'modrinth':
        found = api(f"{MR}/project/{ref['project']}/version?" + urllib.parse.urlencode(
            {'loaders': json.dumps(ref['loaders']), 'game_versions': json.dumps(ref['game_versions'])}))
        v = next((v for v in found if v.get('version_type', 'release') in fits), None)  # newest first
        if not v:
            raise RuntimeError('no version for this game version and mod loader')
        return {'version': v['version_number'], 'ref': {**ref, 'version': v['id'], 'channel': v.get('version_type')}}
    if site == 'curseforge':
        if not keys.get('curseforge'):
            raise NeedKey('curseforge')
        h = {'x-api-key': keys['curseforge']}
        mod = api(f"{CF}/mods/{ref['mod']}", h)['data']
        ids = [x['fileId'] for x in mod.get('latestFilesIndexes') or [] if CF_CHANNELS.get(x.get('releaseType')) in fits
               and (not ref['versions'] or x['gameVersion'] in ref['versions'])
               and (ref['loader'] is None or x.get('modLoader') in (None, 0, ref['loader']))]
        if not ids:
            raise RuntimeError('no file for this game version')
        f = api(f'{CF}/mods/files', h, {'fileIds': [max(ids)]})['data'][0]
        return {'version': f['displayName'],
                'ref': {**ref, 'file': str(f['id']), 'channel': CF_CHANNELS.get(f.get('releaseType'), 'release')}}
    if site == 'nexus':  # the public API: no key needed to look
        if ref['game'] not in NX_GAMES:
            NX_GAMES[ref['game']] = gql('query($d: String) { game(domainName: $d) { id } }', d=ref['game'])['game']['id']
        files = gql(NX_FILES, m=ref['mod'], g=str(NX_GAMES[ref['game']]))['modFiles']
        f = max([f for f in files if f['categoryId'] == MAIN] or files, key=lambda f: f['date'])
        return {'version': f['version'] or str(f['fileId']), 'ref': {**ref, 'file': str(f['fileId'])}}
    if site == 'modio':
        if not keys.get('modio'):
            raise NeedKey('modio')
        f = api(f"{MODIO}/games/{ref['gid']}/mods/{ref['mid']}?" + urllib.parse.urlencode(
            {'api_key': keys['modio']})).get('modfile') or {}
        return {'version': f.get('version') or str(f.get('id', '')), 'ref': ref}  # mod.io offers the current file only
    p = api(f"{GB}/Mod/{ref['mod']}/ProfilePage")  # GameBanana
    f = gb_newest(p.get('_aFiles') or [])
    if not f:
        raise RuntimeError('no file to download')
    return {'version': p.get('_sVersion') or str(f['_idRow']), 'ref': {**ref, 'file': str(f['_idRow'])}}


# ---- search: one query on every site that has the game ----

FIND_MAX = 10  # results per site
FIND_IDS = {}  # (site, folder key) -> the site's id of that game, None when it has no such game: found once per run
CF_GAMES = []  # CurseForge's games, read once per run
CF_MINECRAFT = '432'  # CurseForge's id of Minecraft


def quick(url, headers=None):
    return json.loads(http(url, headers, tries=2))  # a search waits for no long retries


def plain(name):
    """A game's name as compared across sites: "Baldur's Gate 3" and "Baldurs Gate 3" are one."""
    return re.sub(r'[^a-z0-9]+', '', str(name or '').lower())


def found(key, title, author, summary, count, icon, page, ref, what='downloads'):
    return {'key': key, 'title': str(title or key)[:200], 'author': str(author or '')[:80], 'summary': str(summary or '')[:300],
            'stat': f'{int(count):,} {what}' if count else '', 'icon': icon or '', 'page': page or '', 'ref': ref}


def modio_get(key, path, **params):
    return quick(f'{MODIO}{path}?' + urllib.parse.urlencode({'api_key': key, **params}))


def site_game(site, game, name, keys):
    """The id of a game (a folder key, named name) on another site than its own, found by its name there (Thunderstore
    also knows Steam games by their app ID); None when the site has no game of that name."""
    if (site, game) not in FIND_IDS:
        want = plain(name)
        if site == 'thunderstore':
            hit = next((c for c, g in schema()['games'].items() if plain((g.get('meta') or {}).get('displayName')) == want
                        or any(d.get('platform') == 'steam' and d.get('identifier') == game
                               for d in g.get('distributions') or [])), None)
        elif site == 'gamebanana':
            hit = next((str(r['_idRow']) for r in quick(f'{GB}/Util/Search/Results?' + urllib.parse.urlencode(
                {'_sModelName': 'Game', '_sOrder': 'best_match', '_sSearchString': name, '_nPage': 1}))['_aRecords']
                        if plain(r.get('_sName')) == want), None)
        elif site == 'curseforge':
            hit = next((str(g['id']) for g in cf_games(keys) if plain(g.get('name')) == want), None)
        else:  # mod.io
            if not keys.get('modio'):
                raise NeedKey('modio')
            hit = next((g['name_id'] for g in modio_get(keys['modio'], '/games', _q=name)['data']
                        if plain(g.get('name')) == want), None)
        FIND_IDS[site, game] = hit
    return FIND_IDS[site, game]


def cf_games(keys):
    if not CF_GAMES:
        if not keys.get('curseforge'):
            raise NeedKey('curseforge')
        games, page = [], None
        while page is None or len(page) == 50 and len(games) < 1000:  # pages of 50 until one is not full
            page = quick(f'{CF}/games?index={len(games)}&pageSize=50', {'x-api-key': keys['curseforge']})['data']
            games += page
        CF_GAMES.extend(games)
    return CF_GAMES


def find_modrinth(query, gid, keys, want):
    facets = [['project_type:mod']] + ([[f"versions:{want['version']}"], [f"categories:{want['loader']}"]] if want else [])
    hits = quick(f'{MR}/search?' + urllib.parse.urlencode({'query': query, 'limit': FIND_MAX, 'facets': json.dumps(facets)}))
    return [found(f"modrinth:{h['project_id']}", h['title'], h.get('author'), h.get('description'), h.get('downloads'),
                  h.get('icon_url'), f"https://modrinth.com/{h['project_type']}/{h['slug']}",
                  {'source': 'modrinth', 'slug': h['project_id']}) for h in hits['hits']]


def find_curseforge(query, gid, keys, want):
    if not keys.get('curseforge'):
        raise NeedKey('curseforge')
    q = {'gameId': gid, 'searchFilter': query, 'sortField': 2, 'sortOrder': 'desc', 'pageSize': FIND_MAX}  # 2: popularity
    if gid == CF_MINECRAFT:
        q['classId'] = 6  # mods, not modpacks or worlds
        if want and want['loader'] in CF_LOADERS:
            q.update(gameVersion=want['version'], modLoaderType=CF_LOADERS[want['loader']])
    mods = quick(f'{CF}/mods/search?' + urllib.parse.urlencode(q), {'x-api-key': keys['curseforge']})['data']
    return [found(f"curseforge:{m['id']}", m['name'], ', '.join(a['name'] for a in m.get('authors') or []), m.get('summary'),
                  m.get('downloadCount'), (m.get('logo') or {}).get('thumbnailUrl'), (m.get('links') or {}).get('websiteUrl'),
                  {'source': 'curseforge', 'mod': str(m['id'])}) for m in mods]


def find_thunderstore(query, gid, keys, want):  # the listing Thunderstore's own pages use
    got = quick(f'{TS}/api/cyberstorm/listing/{urllib.parse.quote(gid)}/?' + urllib.parse.urlencode(
        {'q': query, 'ordering': 'most-downloaded'}))['results']
    return [found(f"thunderstore:{p['namespace']}-{p['name']}", p['name'].replace('_', ' '), p['namespace'],
                  p.get('description'), p.get('download_count'), p.get('icon_url'), f"{TS}/c/{gid}/p/{p['namespace']}/{p['name']}/",
                  {'source': 'thunderstore', 'ns': p['namespace'], 'name': p['name'], 'community': gid})
            for p in got[:FIND_MAX]]


def find_modio(query, gid, keys, want):
    if not keys.get('modio'):
        raise NeedKey('modio')
    game = next(iter(modio_get(keys['modio'], '/games', name_id=gid)['data']), None)
    mods = modio_get(keys['modio'], f"/games/{game['id']}/mods", _q=query, _limit=FIND_MAX)['data'] if game else []
    return [found(f"modio:{game['id']}:{m['id']}", m['name'], (m.get('submitted_by') or {}).get('username'), m.get('summary'),
                  (m.get('stats') or {}).get('downloads_total'), (m.get('logo') or {}).get('thumb_320x180'), m.get('profile_url'),
                  {'source': 'modio', 'game': game['name_id'], 'mod': m['name_id']}) for m in mods]


def find_gamebanana(query, gid, keys, want):
    got = quick(f'{GB}/Util/Search/Results?' + urllib.parse.urlencode(
        {'_sModelName': 'Mod', '_sOrder': 'best_match', '_idGameRow': gid, '_sSearchString': query, '_nPage': 1}))
    return [found(f"gamebanana:{r['_idRow']}", r['_sName'], (r.get('_aSubmitter') or {}).get('_sName'), '',
                  r.get('_nViewCount'), gb_icon(r), r.get('_sProfileUrl'), {'source': 'gamebanana', 'mod': str(r['_idRow'])},
                  'views') for r in got['_aRecords'] if r.get('_bHasFiles', True)][:FIND_MAX]


FINDERS = {'modrinth': find_modrinth, 'curseforge': find_curseforge, 'thunderstore': find_thunderstore,
           'modio': find_modio, 'gamebanana': find_gamebanana}


def search(query, game, name, keys, want=None):
    """Mods matching query on each site that has the game (a folder key, named name), the most used first:
    [{'site', 'results': [{'key', 'title', 'author', 'summary', 'stat', 'icon', 'page', 'ref'}]} or {'site', 'error'}].
    A site that may have the game only by its name is left out when it does not, or cannot tell (no key). want: a
    Minecraft instance's {'version', 'loader'}: mods for it only."""
    own, _, gid = game.partition(':')
    sites = {'modrinth': '', 'curseforge': CF_MINECRAFT} if own == 'minecraft' else \
        {s: gid if s == own else None for s in ('thunderstore', 'curseforge', 'modio', 'gamebanana')}  # None: by name

    def one(site):
        name_of = SITES[site]['name']
        try:
            g = sites[site] if sites[site] is not None else site_game(site, game, name, keys)
        except (NeedKey, OSError, ValueError, KeyError, TypeError):
            return None
        if g is None:
            return None
        try:
            return {'site': site, 'results': FINDERS[site](query, g, keys, want)}
        except NeedKey:
            return {'site': site, 'error': f'Set your {name_of} API key (on a {name_of} page, in the panel) to search it too.'}
        except (OSError, ValueError, KeyError, TypeError) as e:
            return {'site': site, 'error': f'{name_of} did not answer: {e}'}

    with concurrent.futures.ThreadPoolExecutor(len(sites)) as pool:
        return [g for g in pool.map(one, sites) if g]


# ---- mod lists: a list file's mods, installed the way a click on their sites would install them ----

LISTED = {  # a mod's key in a mod list: the ref that installs it, and the field of its ref that pins a version
    'thunderstore': (r'thunderstore:(?P<ns>\w+)-(?P<name>\w+)', 'version', r'\d+(\.\d+)*'),
    'modrinth': (r'modrinth:(?P<project>\w+)', 'version', r'\w+'),
    'curseforge': (r'curseforge:(?P<mod>\d+)', 'file', r'\d+'),
    'nexus': (r'nexus:(?P<game>[\w-]+):(?P<mod>\d+)', 'file', r'\d+'),
    'gamebanana': (r'gamebanana:(?P<mod>\d+)', 'file', r'\d+'),
}


def listed(key, page, ref):
    """The ref that installs a mod of a mod list file (its key, page and ref as the file has them), or None when the
    app cannot install it from those. Anyone can write a list file: only ids these patterns allow get through."""
    site = key.partition(':')[0]
    if site == 'modio':  # mod.io's API finds a mod by the names in its page's address
        on = match(PAGES, page) if isinstance(page, str) else None
        return on if on and on['source'] == 'modio' and re.fullmatch(r'modio:\d+:\d+', key) else None
    if site not in LISTED or not (m := re.fullmatch(LISTED[site][0], key)):
        return None
    out, (_, field, rx) = {'source': site, **m.groupdict()}, LISTED[site]
    pin = ref.get(field) if isinstance(ref, dict) else None
    if isinstance(pin, str) and re.fullmatch(rx, pin):
        out[field] = pin
    return out if site != 'modrinth' or 'version' in out else None  # Modrinth installs a version, not a project


# ---- API keys: checked once when they are saved ----

def key_check(site, key):
    """A cheap call that each site answers with 401 or 403 when the key is wrong: (url, headers)."""
    if site == 'steam':
        return 'https://api.steampowered.com/IPublishedFileService/GetDetails/v1/?' + urllib.parse.urlencode(
            {'key': key, 'publishedfileids[0]': '1'}), {}
    if site == 'nexus':
        return NX + '/v1/users/validate.json', {'apikey': key}  # as premium() asks
    if site == 'curseforge':
        return CF + '/games?pageSize=1', {'x-api-key': key}
    return MODIO + '/games?' + urllib.parse.urlencode({'api_key': key, '_limit': 1}), {}


def check_key(site, key):
    """Try a key once. Raises HTTPError (401 or 403: the key is wrong) or OSError (the site did not answer)."""
    url, headers = key_check(site, key)
    http(url, headers, tries=1)
