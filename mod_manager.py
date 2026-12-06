"""Universal Mod Manager: browse the Steam Workshop in a window. Its Subscribe buttons download the item
plus everything it requires (recursively) into a per-game mods folder, one folder per Workshop ID, side by
side: DepotDownloader downloads several items at once, and SteamCMD the items that need a Steam account.
Required items come from Steam's Web API (with the user's own API key, if set) or from the items' pages.

Other mod sites open in the same window (Nexus Mods, Thunderstore, Modrinth, CurseForge, mod.io, GameBanana):
their download and mod-manager buttons install the mod and the mods it requires into the game's folder,
by the game's install rules (mod_sources.py finds the files, mod_installer.py puts them in place).

The Library, over any page, lists each game's mods: Remove, Turn off and on, update checks and updates, the
steps left to do by hand, mod lists and profiles.

Run: python mod_manager.py   (needs: pip install pywebview)
"""
import concurrent.futures
import contextlib
import ctypes
import fnmatch
import functools
import hashlib
import hmac
import io
import itertools
import json
import logging
import logging.handlers
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from queue import Queue

import webview

import games
import load_order
import mod_installer
import mod_sources
import packs
import updater
from mod_installer import read_json, write_json
from mod_sources import http

APP_DIR, DATA_DIR = mod_installer.APP_DIR, mod_installer.DATA_DIR  # see mod_installer
STEAMCMD = DATA_DIR / 'steamcmd' / 'steamcmd.exe'
STEAMCMD_ZIP = 'https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip'  # Valve's official download
WORKSHOP = STEAMCMD.parent / 'steamapps' / 'workshop'  # SteamCMD's download cache and its list of items
DEPOTDOWNLOADER = DATA_DIR / 'depotdownloader' / 'DepotDownloader.exe'
DEPOTDOWNLOADER_ZIP = ('https://github.com/SteamRE/DepotDownloader/releases/download/DepotDownloader_3.4.0/'
                       'DepotDownloader-windows-x64.zip')  # SteamRE's release (GPL-2.0), .NET runtime included
DEPOTDOWNLOADER_SHA256 = '41c9e9f0df54b3ad02e67a11726756e5c73283bd7c2e1b04acfa5ae4c2ed3767'  # of that zip
DD_DOWNLOADS = DEPOTDOWNLOADER.parent / 'downloads'  # one folder per item while DepotDownloader downloads it
# DepotDownloader runs at once. Each run spends about 4 s logging in and looking the item up: on 30 RimWorld
# items, 6 at once were 1.9 times as fast as SteamCMD, 3 at once only 1.2 times.
PARALLEL = 6
# Each DepotDownloader run takes 50-110 MB while it downloads (measured): fewer at once on a PC with little free
# memory, so Windows does not start paging. RAM_KEEP_MB stays free for Windows and the window.
RAM_KEEP_MB, RAM_PER_COPY_MB = 1024, 150
SETTINGS_FILE = DATA_DIR / 'settings.json'
LIBRARY_FILE = DATA_DIR / 'library.json'
TODO_FILE = DATA_DIR / 'todo.json'
PROFILES = DATA_DIR / 'profiles'  # Thunderstore games' profiles: see ts_profile
STEAMCMD_LOG = DATA_DIR / 'steamcmd.log'
LOG_FILE = DATA_DIR / 'mod_manager.log'
LOG_SIZE = 2 << 20  # each log is cut to about this size
HOME_HOST = 'universalmodmanager.example'  # WebView2 serves APP_DIR/home at this address (.example: never a real site)
HOME = f'https://{HOME_HOST}/home.html'  # the start page: on this PC, so it opens offline too
RECENT = 10  # mods the home page lists as installed lately
PROBLEMS = ('missing', 'changed', 'replaced', 'step', 'failed', 'gone')  # row states the Library's Problems filter shows
TITLE = 'Universal Mod Manager'
DETAILS_API = 'https://api.steampowered.com/IPublishedFileService/GetDetails/v1/'
KEYLESS_API = 'https://api.steampowered.com/ISteamRemoteStorage/'
ITEM_PAGE = 'https://steamcommunity.com/sharedfiles/filedetails/?id='
REQUIRED_RX = re.compile(r'id="RequiredItems">(.*?)</div>\s*</div>', re.S)  # an item page's Required items box
ID_IN_LINK = re.compile(r'filedetails/\?id=(\d+)')
WORKSHOP_LINK = re.compile(r'https?://steamcommunity\.com/(?:sharedfiles|workshop)/filedetails/\?(?:[^#]*&)?id=(\d+)')
# Helper programs (SteamCMD, DepotDownloader) run without a console, below normal priority: the window gets the
# CPU first, so it does not lag while they unpack and write (2-core laptops).
NO_WINDOW = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
ID = re.compile(r'\d{1,20}')
GAME = re.compile(r'\d{1,20}|[a-z0-9]+(?::[\w.-]+){0,2}')  # a folder key: Steam app id, minecraft, site:game,
# minecraft:<launcher>:<instance>
ACCOUNT = re.compile(r'[A-Za-z0-9_]{2,64}')
API_KEY = re.compile(r'[0-9A-Fa-f]{32}')
SITE_KEY = re.compile(r'[\x21-\x7e]{16,1000}')  # other sites' API keys: printable, no spaces
# Ad hosts that still load with Strict tracking prevention (each site's requests logged in WebView2, Dec 2026):
# CurseForge's ad network (NitroPay: 3 renderers to 1), Modrinth's (Aditude) and GameBanana's ad-recovery loader
# (Admiral). The window refuses their requests. Never list a host that serves mod files or a sign-in.
AD_HOSTS = ('nitropay.com', 'aditude.io', 'aditude.cloud', 'bservr.com', 'robotrefinery.com', 'bookbless.com')
CHUNK = 10  # items per SteamCMD session: it only prints results when it exits, so chunks show progress
STALL = 600  # seconds: a SteamCMD that reads and writes under 1 MB in this time is stuck, and is stopped

OK_RX = re.compile(r'Success\. Downloaded item (\d+) to "([^"]+)"')
ERR_RX = re.compile(r'ERROR! Download item (\d+) failed \(([^)]*)\)')
TIMEOUT_RX = re.compile(r'ERROR! Timeout downloading item (\d+)')
DD_PROGRESS_RX = re.compile(r'\s*(\d+\.\d+)% ')  # DepotDownloader, once per finished file: " 71.46% <file>"
RESULT_RX = re.compile(r'Download item (\d+) result : (\w+)')  # SteamCMD's workshop log, as each item ends
THUMB = 'imw=96&imh=96&ima=fit&impolicy=Letterbox&imcolor=%23000000&letterbox=true'  # Steam's images, scaled down
NO_RESULT = 'SteamCMD gave no result (details in steamcmd.log)'
RETRY = ('Timeout', NO_RESULT)  # worth another SteamCMD session: it resumes timed-out downloads
RIMWORLD = '294100'
PROFILE = re.compile(r'[\w .()-]{1,40}')
TOKEN = secrets.token_hex(16)  # the Library's calls carry it: only inject.js has it, in its closure

# folders: folder key -> folder; names: folder key -> game name; profiles: folder key -> {name: [keys of mods on]}
SETTINGS = {'folders': {}, 'user': '', 'api_key': '', 'keys': {}, 'names': {}, 'profiles': {}, **read_json(SETTINGS_FILE)}
KEEP_GB = (0, 2, 5, 10, 20)  # Keep downloaded files: the sizes offered (0: off)
STATUS = mod_sources.STATUS  # its 'notice' is shared with the site lookups
STATUS['tool'] = 'Setting up SteamCMD…'
STATUS['lib'] = 0  # goes up when what the Library shows changes: an open Library then loads it again
STATUS['hooked'] = 0  # goes up when the app takes a mod site's link or download: the panel sees its hooks work
LIB = read_json(LIBRARY_FILE)  # workshop id -> {'title', 'preview', 'time_updated', 'size', 'app', 'required', 'gone'}
TODO = read_json(TODO_FILE)  # folder key -> [{'text', 'url', 'key', 'for', 'added'}]: steps left to do by hand
CHECK = {'game': '', 'done': 0, 'total': 0}  # the update check running, for the Library's header
MANY_FILES = 200  # a mod with more files is checked for files changed outside the app only on Check files
CHECKED = {}  # folder key -> {mod key: (its mark when checked, [its files changed outside the app])}: see check_files
CHECKING = set()  # folder keys whose files are being checked (check_soon)
CHECK_STOP = threading.Event()
IMPORT = {}  # the mod list the Library shows before installing it: {'game', 'workshop', 'mods'}
FINDS = {}  # the Library's last search of the mod sites (lib_find): (site, key) -> the ref that installs that mod
LOCK = threading.Lock()
JOBS = []   # one per Subscribe click or mod-site install, newest last
JOB_IDS = itertools.count(1)
ITEMS = {}  # workshop id -> {'state', 'title', 'app', 'msg', 'preview', 'size', 'got' (0 to 1 while downloading)}
QUEUE = Queue()
WEB_QUEUE = Queue()  # mod-site installs: they do not wait for SteamCMD
WINDOW = None
CORE = None  # the window's CoreWebView2, once it is ready (memory_use)
ANON_OK = set()  # games whose items SteamCMD downloaded anonymously in this run
FOUND = {}  # folder key -> its folders found on this PC (found()), looked up once per run
STEAMCMD_LOCK = threading.RLock()  # one SteamCMD at a time, they share a folder (a login runs two in a row)
LOGIN_IDLE = threading.Event()  # cleared while a Steam login waits or runs: downloads let it go first
LOGIN_IDLE.set()
PROC = None  # the SteamCMD running in the background, stopped when the window closes
DD_PROCS = set()  # the DepotDownloaders running, stopped when the window closes
DD_REFUSED = set()  # games DepotDownloader may not download anonymously: SteamCMD, with its login, does their items
LOGIN_IDS = itertools.count(1)  # DepotDownloader's -loginid: Steam wants a different one per concurrent run
CLOSING = threading.Event()  # the window is closed: downloads still queued do not start
MIGRATED = threading.Event()  # every mod is in staging (see migrate): downloads and the Library's changes wait
LAYOUT = 2  # settings.json's 'layout' once every mod has moved into staging


def save_settings():
    SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=2), 'utf-8')


def update(record, **changes):
    with LOCK:
        record.update(changes)


def set_item(i, **changes):
    with LOCK:
        ITEMS.setdefault(i, {'state': 'queued', 'title': f'Item {i}', 'app': '', 'msg': '', 'preview': '', 'size': 0,
                             'got': 0}).update(changes)


def changed():
    """What the Library shows has changed: an open Library loads it again."""
    STATUS['lib'] += 1


def thumb(url):
    """A 2 KB thumbnail of a Steam preview image, for the panel and the Library, not the 100 KB image."""
    return url + ('&' if '?' in url else '?') + THUMB if url.startswith('https://') else ''


# ---- Steam lookups ----

def get_details(ids, lookup=None, known=None):
    """id -> IPublishedFileService/GetDetails record: 'children' holds an item's required items, or a collection's
    items. With the user's Steam Web API key, one call per 100 ids. Without one, see keyless_details: lookup (None:
    all) are the items whose required items are looked up on their pages, known ({id: [required ids]}) those already
    known."""
    if not SETTINGS['api_key']:
        out = keyless_details(ids, lookup, known or {})
        remember(out)
        return out
    out = {}
    for n in range(0, len(ids), 100):
        part = ids[n:n + 100]
        query = {'key': SETTINGS['api_key'], 'includechildren': 'true',
                 **{f'publishedfileids[{k}]': i for k, i in enumerate(part)}}
        try:
            body = http(DETAILS_API + '?' + urllib.parse.urlencode(query))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError('Steam rejected the Web API key. Use "Change key" in the panel.') from None
            raise
        for d in json.loads(body)['response'].get('publishedfiledetails', []):
            out[str(d['publishedfileid'])] = {'children': [], **d} if d.get('result') == 1 else d  # none listed: none
    remember(out)
    return out


def steam_post(url, count, ids):
    """One of Steam's old ISteamRemoteStorage calls, which need no key: a POST of a count and the ids."""
    data = {count: len(ids), **{f'publishedfileids[{k}]': i for k, i in enumerate(ids)}}
    return json.loads(http(url, data=urllib.parse.urlencode(data).encode()))['response']


def keyless_details(ids, lookup, known):
    """get_details without a key: GetPublishedFileDetails for the items (its own field names, mapped here to
    GetDetails' names), GetCollectionDetails for the collections' items, and the Required items box of the item's
    page for an item's requirements: Steam's API gives those only with a key. Items not in lookup or known get no
    'children' (not looked up)."""
    out = {}
    for n in range(0, len(ids), 100):
        part = ids[n:n + 100]
        for d in steam_post(KEYLESS_API + 'GetPublishedFileDetails/v1/', 'itemcount', part).get('publishedfiledetails', []):
            out[str(d['publishedfileid'])] = {**d, 'consumer_appid': d.get('consumer_app_id'),
                                              'file_type': 2 if d.get('creator_app_id') == 766 else 0}  # 766: collections
        cols = [i for i in part if out.get(i, {}).get('file_type') == 2 and out[i].get('result') == 1]
        if cols:
            for c in steam_post(KEYLESS_API + 'GetCollectionDetails/v1/', 'collectioncount', cols).get('collectiondetails', []):
                out[str(c['publishedfileid'])]['children'] = [
                    {'publishedfileid': str(k['publishedfileid']), 'file_type': k.get('filetype', 0)} for k in c.get('children') or []]
    for i, d in out.items():
        if d.get('result') == 1 and d['file_type'] != 2:
            req = known[i] if i in known else required_on_page(i) if lookup is None or i in lookup else None
            if req is not None:
                d['children'] = [{'publishedfileid': r} for r in req]
    return out


def required_on_page(i):
    """The ids in the Required items box of a Workshop item's page."""
    m = REQUIRED_RX.search(http(ITEM_PAGE + i, headers={'Accept': 'text/html'}))
    return list(dict.fromkeys(ID_IN_LINK.findall(m.group(1)))) if m else []


def remember(found):
    """Keep what the Library shows of Workshop items in library.json: ITEMS is empty after a restart."""
    with LOCK:
        for i, d in found.items():
            if d.get('result') != 1:  # removed from the Workshop, or private: Steam sends nothing else
                LIB[i] = {**LIB.get(i, {}), 'gone': True}
                continue
            required = LIB.get(i, {}).get('required', [])  # kept when not looked up (keyless update checks)
            LIB[i] = {'title': d.get('title') or f'Item {i}', 'preview': thumb(d.get('preview_url') or ''),
                      'time_updated': d.get('time_updated', 0), 'size': int(d.get('file_size') or 0),
                      'app': str(d.get('consumer_appid') or ''),  # a collection's children are its items, not requirements
                      'required': [] if d.get('file_type') == 2 else
                      [str(c['publishedfileid']) for c in d['children']] if 'children' in d else required}
        write_json(LIBRARY_FILE, LIB)


def resolve(roots, required=None):
    """What one Subscribe click (or an update of several items) downloads: the items, or a collection's items
    (nested collections too), plus every required item, recursively. Returns (ids to download, details by id).
    required: {id: [ids]}, the clicked item's required items as its page lists them."""
    info, level, listed = {}, list(roots), set()
    while level:  # one API call per level; skipping known ids makes cycles harmless
        # shortcut: without a key, a collection's items are taken as it lists them (no page per item: 400 pages for a
        # big collection); look their pages up too if collections that miss requirements turn out common
        found = get_details(level, lookup=[i for i in level if i not in listed], known=required)
        info.update(found)
        children = [str(c['publishedfileid']) for d in found.values() for c in d.get('children') or []]
        listed.update(str(c['publishedfileid']) for d in found.values() if d.get('file_type') == 2
                      for c in d.get('children') or [])
        level = [i for i in dict.fromkeys(children) if i not in info]
    return [i for i, d in info.items() if d.get('file_type') != 2], info  # file_type 2 = collection


# ---- SteamCMD ----

class LoginNeeded(Exception):
    pass


def ensure_steamcmd():
    with STEAMCMD_LOCK:  # one download of it, also when a job needs it while setup_steamcmd runs
        if not STEAMCMD.exists():
            STEAMCMD.parent.mkdir(exist_ok=True)
            with urllib.request.urlopen(STEAMCMD_ZIP, timeout=120) as r:
                zipfile.ZipFile(io.BytesIO(r.read())).extract('steamcmd.exe', STEAMCMD.parent)


def reset_workshop():
    """Empty SteamCMD's workshop folder before each batch. SteamCMD keeps a list of the items it downloaded
    there (appworkshop_<app>.acf), but this app moves them out: with that list stale, SteamCMD downloads
    the moved items again at every login and fails updates with "Missing game files"."""
    shutil.rmtree(WORKSHOP, ignore_errors=True)


class IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ('reads', 'writes', 'others', 'read', 'written', 'other')]


def io_bytes(proc):
    """Bytes a running process has read and written so far: how the watchdog sees SteamCMD working."""
    c = IoCounters()
    ctypes.windll.kernel32.GetProcessIoCounters(ctypes.c_void_p(int(proc._handle)), ctypes.byref(c))
    return c.read + c.written + c.other


class MemoryStatus(ctypes.Structure):  # MEMORYSTATUSEX
    _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32)] + [
        (name, ctypes.c_uint64) for name in ('total', 'avail', 'page_total', 'page_avail', 'virtual_total',
                                             'virtual_avail', 'extended_avail')]


def free_ram_mb():
    """Physical memory available now, in MB."""
    m = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.avail >> 20


def dd_copies():
    """How many DepotDownloaders run at once: up to PARALLEL, as many as the free memory holds."""
    # shortcut: free RAM is read once per job; read it per batch if long jobs starve the PC
    return max(1, min(PARALLEL, (free_ram_mb() - RAM_KEEP_MB) // RAM_PER_COPY_MB))


def run_steamcmd(*args, stall=STALL):
    """Run SteamCMD to the end. Its output is buffered until exit when piped, so read it all at once.
    It never prompts (unseen, a prompt would wait forever), and it is stopped when it does almost no I/O
    for stall seconds: then the exit code is None."""
    global PROC
    with STEAMCMD_LOCK:
        PROC = p = subprocess.Popen([str(STEAMCMD), '+@NoPromptForPassword', '1', *args, '+quit'],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        if CLOSING.is_set():  # started as the window closed: main() may have looked for it already
            p.kill()
        base, since, stopped = io_bytes(p), time.monotonic(), False
        while True:
            try:
                out = p.communicate(timeout=stall / 20)[0]
                break
            except subprocess.TimeoutExpired:
                if stopped:  # SteamCMD is gone, but something it started still holds its output open
                    out = b''
                    break
                now = io_bytes(p)
                if now - base > 1 << 20:
                    base, since = now, time.monotonic()
                elif time.monotonic() - since > stall:
                    p.kill()
                    stopped = True
    code = None if stopped else p.returncode
    out = out.decode('utf-8', 'replace') + (f'\n(stopped: no activity for {stall} seconds)' if stopped else '')
    with LOCK, STEAMCMD_LOG.open('a', encoding='utf-8') as f:  # DepotDownloaders log there too, meanwhile
        f.write(f'\n==== {time.ctime()} steamcmd {" ".join(args)} (exit {code})\n{out}')
    return code, out


def parse_downloads(out, ids):
    """id -> downloaded folder (Path) or error text. Scans the whole text: SteamCMD omits newlines after errors."""
    res = {i: NO_RESULT for i in ids}
    res.update((i, Path(p)) for i, p in OK_RX.findall(out))
    res.update(ERR_RX.findall(out))
    res.update((i, 'Timeout') for i in TIMEOUT_RX.findall(out))
    return {i: res[i] for i in ids}


def watch_steamcmd(app, ids, stop):
    """Runs while SteamCMD downloads ids (one after the other), until stop is set. SteamCMD prints its results only
    when it exits, but its workshop log names each item as it ends, and its downloads folder shows how far the
    current item is."""
    log, left = STEAMCMD.parent / 'logs' / 'workshop_log.txt', list(ids)
    pos = log.stat().st_size if log.exists() else 0
    while left and not stop.wait(1):
        try:
            if log.stat().st_size < pos:  # a new log
                pos = 0
            with log.open('rb') as f:
                f.seek(pos)
                new = f.read()
            new = new[:new.rfind(b'\n') + 1]  # whole lines: the rest is read next time
            pos += len(new)
            for i, result in RESULT_RX.findall(new.decode('utf-8', 'replace')):
                if i in left:
                    del left[:left.index(i) + 1]  # it goes in order: the items before i are over too, logged or not
                    if result == 'OK':
                        set_item(i, got=1)
            if left:
                part = WORKSHOP / 'downloads' / app / left[0]
                have = sum(f.stat().st_size for f in part.rglob('*') if f.is_file())
                got = min(have / max(ITEMS[left[0]]['size'], 1), 0.99)
                set_item(left[0], got=max(got, ITEMS[left[0]]['got']))  # the folder empties as SteamCMD finishes
        except OSError:  # SteamCMD moved or locked a file meanwhile: look again in a second
            pass


def download(app, ids, login):
    """One SteamCMD session for ids; raises LoginNeeded when the account has no saved login."""
    LOGIN_IDLE.wait()  # a Steam login the user started goes first
    args = ['+login', login]
    for i in ids:
        args += ['+workshop_download_item', app, i]
    stop = threading.Event()
    threading.Thread(target=watch_steamcmd, args=(app, ids, stop), daemon=True).start()
    try:
        code, out = run_steamcmd(*args)
    finally:
        stop.set()
    if code is None:  # stopped by the watchdog: try again like a timeout
        return {i: 'Timeout' for i in ids}
    if login != 'anonymous' and (code == 5 or 'Cached credentials not found' in out):
        raise LoginNeeded()
    return parse_downloads(out, ids)


def fetch(app, ids):
    """Anonymous first, then the saved Steam account. Timed-out items are retried (SteamCMD resumes them).
    Returns ({id: Path | error}, needs_login)."""
    res, needs_login = {}, False
    for login in ('anonymous', SETTINGS['user']):
        todo = [i for i in ids if not isinstance(res.get(i), Path)]
        if not todo or not login:
            break
        try:
            for _ in range(3):
                res.update(download(app, todo, login))
                todo = [i for i in todo if res[i] in RETRY]
                if not todo:
                    break
        except LoginNeeded:
            needs_login = True
        if login == 'anonymous' and any(isinstance(r, Path) for r in res.values()):
            ANON_OK.add(app)
    # Steam refusing every anonymous download of a game means it wants an account that owns the game
    # (Arma 3, DayZ...). Where anonymous downloads work, a refused item is a plain failure, not a login matter.
    refused = any(not isinstance(r, Path) and r not in RETRY for r in res.values())
    return res, needs_login or (refused and not SETTINGS['user'] and app not in ANON_OK)


def install(src, dest):
    """Move a finished download to dest. An older copy is removed only once the new one is in place."""
    old = dest.with_name(dest.name + '.old')
    shutil.rmtree(old, ignore_errors=True)
    if dest.exists():
        dest.rename(old)  # fails cleanly, nothing lost, if the game has files open
    try:
        shutil.move(str(src), str(dest))
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        if old.exists():
            old.rename(dest)
        raise
    os.utime(dest)  # the folder's time is the download time: run_job compares it with the item's last update
    shutil.rmtree(old, ignore_errors=True)


def move_in(i, src, dest):
    """Move item i's finished download into the staging folder of the mods folder dest, link its files into the
    game's sight (put_in: dest\\<id> for most games), and mark it done (or failed)."""
    try:
        home = mod_installer.staging_dir(dest) / i
        before = [t for _, t in placed(dest, i, home)] if home.is_dir() else []  # the old version's places
        install(src, home)
        now = [t for _, t in put_in(dest, i, home)]
        set_item(i, state='done')
    except OSError as e:
        set_item(i, state='failed', msg=f'could not move into {dest} (is the game running?): {e}')
        return
    old = [d / i for d in mod_installer.off_dirs(dest) if (d / i).is_dir()]  # a turned-off copy is out of date now
    old += [t for t in before if t not in now and os.path.lexists(t)]  # the new version is laid out otherwise
    if old:
        mod_installer.recycle(old)


# ---- DepotDownloader: anonymous downloads, several at once ----

def depotdownloader():
    """True once DepotDownloader is in place: it is downloaded on first use. False if that fails, and SteamCMD
    downloads every item instead."""
    try:
        if not DEPOTDOWNLOADER.exists():
            with urllib.request.urlopen(DEPOTDOWNLOADER_ZIP, timeout=300) as r:
                data = r.read()
            if hashlib.sha256(data).hexdigest() != DEPOTDOWNLOADER_SHA256:
                raise RuntimeError('the download is not the expected DepotDownloader release')
            z = zipfile.ZipFile(io.BytesIO(data))
            z.extract('LICENSE', DEPOTDOWNLOADER.parent)  # GPL-2.0
            part = DEPOTDOWNLOADER.with_suffix('.part')
            part.write_bytes(z.read('DepotDownloader.exe'))
            part.replace(DEPOTDOWNLOADER)  # whole or absent: a half-written exe would fail every download
        return True
    except Exception:
        logging.exception('DepotDownloader setup failed')
        return False


def stop_when_stuck(p, stall=STALL):
    """Stop p when it reads and writes under 1 MB in stall seconds, as run_steamcmd does. Runs in its own thread:
    DepotDownloader prints a line per finished file, so a big file can be silent for long while it works."""
    base, since = io_bytes(p), time.monotonic()
    while True:
        try:
            p.wait(stall / 20)
            return
        except subprocess.TimeoutExpired:
            now = io_bytes(p)
            if now - base > 1 << 20:
                base, since = now, time.monotonic()
            elif time.monotonic() - since > stall:
                p.kill()
                return


def dd_result(code, lines, out):
    """The folder a DepotDownloader run filled, or why it failed: its last message. The exit code alone says little:
    a run that finds no files (an unknown item, or a game it may not download anonymously) can end with 0 too."""
    shutil.rmtree(out / '.DepotDownloader', ignore_errors=True)  # its own bookkeeping, not part of the mod
    if code == 0 and out.is_dir() and any(out.iterdir()):
        return out
    noise = ('', 'Disconnected from Steam')
    return next((l for l in reversed(lines) if l not in noise and not l.startswith('Total downloaded')
                 and not DD_PROGRESS_RX.match(l)), f'DepotDownloader stopped (exit {code})')


def dd_download(app, i):
    """Download item i anonymously with DepotDownloader into its own staging folder. Returns the folder, or why it
    failed."""
    out = DD_DOWNLOADS / i
    shutil.rmtree(out, ignore_errors=True)
    # .NET sizes its first heap from the CPU's cache: big-cache CPUs gave each copy 100+ MB. With this, 61 MB
    # (measured), with no clear change in speed.
    p = subprocess.Popen([str(DEPOTDOWNLOADER), '-app', app, '-pubfile', i, '-dir', str(out),
                          '-loginid', str(next(LOGIN_IDS))], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                         env={**os.environ, 'DOTNET_GCgen0size': '0x1000000'})
    DD_PROCS.add(p)
    if CLOSING.is_set():  # started as the window closed: main() may have looked for it already
        p.kill()
    threading.Thread(target=stop_when_stuck, args=(p,), daemon=True).start()
    lines = []
    for raw in p.stdout:  # it prints line by line as it works
        lines.append(raw.decode('utf-8', 'replace').strip())
        m = DD_PROGRESS_RX.match(lines[-1])
        if m:
            set_item(i, got=float(m[1]) / 100)
    code = p.wait()
    DD_PROCS.discard(p)
    r = dd_result(code, lines, out)
    if not isinstance(r, Path):
        shutil.rmtree(out, ignore_errors=True)  # a part-done download can be big
    log = '' if isinstance(r, Path) else '\n'.join(lines) + '\n'  # a success prints a line per file: not kept
    with LOCK, STEAMCMD_LOG.open('a', encoding='utf-8') as f:
        f.write(f'\n==== {time.ctime()} depotdownloader -app {app} -pubfile {i} (exit {code})\n{log}')
    return r


def dd_item(app, i, dest):
    """Item i through DepotDownloader, into the mods folder dest. Items it cannot download stay queued for SteamCMD."""
    if CLOSING.is_set() or app in DD_REFUSED:
        return
    set_item(i, state='downloading', msg='', got=0)
    try:
        r = dd_download(app, i)
    except Exception as e:  # DepotDownloader missing or broken: SteamCMD can still download the item
        logging.exception('DepotDownloader failed')
        r = str(e)
    if isinstance(r, Path):
        ANON_OK.add(app)  # anonymous downloads work for this game: a refused item is no login matter (fetch)
        move_in(i, r, dest)
        return
    if 'is not available from this account' in r:
        DD_REFUSED.add(app)  # the game wants an account that owns it (Arma 3, DayZ...)
    set_item(i, state='queued')


# ---- background worker: one job at a time (SteamCMD runs one session at a time) ----

def short_of_room(job, need, folder):
    """True when the drive of folder has less free space than the need bytes a job downloads: the job then waits
    for Download anyway or Cancel. Sizes the sites do not give are left out of need."""
    free = mod_installer.free_space(folder)
    if job.get('room_ok') or need <= free:
        return False
    update(job, state='space', msg='', ask={'kind': 'space', 'need': need, 'free': free,
                                            'drive': Path(folder).absolute().anchor or str(folder)})
    return True


def run_job(job):
    if job['state'] != 'queued':  # cancelled while it waited in the queue
        return
    if not SETTINGS['folders'].get(job['app']):  # a pasted item of a game with no folder yet: the panel asks
        update(job, state='folder', msg=f"Pick the mods folder for {game_name(job['app'])}.",
               ask={'kind': 'folder', 'game': job['app'], 'found': found(job['app'])})
        return
    roots, dest = job['roots'], Path(SETTINGS['folders'][job['app']])
    if not job['items']:  # first run: find the item (or collection) and everything it requires
        update(job, state='resolving')
        ids, info = resolve(roots, job.get('required'))
        kept = workshop(dest)  # where each item is kept: that folder's time is its download's (install() sets it)
        for i in ids:
            d, (have, off) = info[i], kept.get(i, (dest / i, True))
            gone = d.get('result') != 1  # removed from the Workshop, or private
            if not off and i not in job.get('again', ()) and (gone or have.stat().st_mtime >= d.get('time_updated', 0)):
                # shortcut: a folder changed by hand after its download also counts as up to date
                state, msg = 'done', ''
            elif gone:
                state, msg = 'missing', 'Steam no longer offers it (removed or private)'
            else:
                state, msg = 'queued', ''
            set_item(i, state=state, msg=msg, title=d.get('title') or f'Item {i}',
                     app=str(d.get('consumer_appid') or job['app']), size=int(d.get('file_size') or 0),
                     preview=thumb(d.get('preview_url') or ''))
        if len(roots) == 1:
            update(job, title=info.get(roots[0], {}).get('title') or f'Item {roots[0]}')
        update(job, items=ids, fresh=[i for i in ids if i not in kept])  # fresh: not in the folder before
    todo = [i for i in job['items'] if ITEMS[i]['state'] not in ('done', 'missing')]
    if short_of_room(job, sum(ITEMS[i].get('size') or 0 for i in todo), dest):
        return
    dest.mkdir(parents=True, exist_ok=True)
    update(job, state='downloading')
    if todo and depotdownloader():  # several at once, anonymously; SteamCMD below does what it could not
        with concurrent.futures.ThreadPoolExecutor(dd_copies()) as pool:
            list(pool.map(lambda i: dd_item(ITEMS[i]['app'], i, dest), todo))
        todo = [i for i in todo if ITEMS[i]['state'] != 'done']
    if todo:  # only now: DepotDownloader does not wait for SteamCMD's setup
        ensure_steamcmd()
    for _ in range(2):  # the second pass gives failed items one more go, in new SteamCMD sessions
        for app in dict.fromkeys(ITEMS[i]['app'] for i in todo):
            app_todo = [i for i in todo if ITEMS[i]['app'] == app]
            for n in range(0, len(app_todo), CHUNK):
                part = app_todo[n:n + CHUNK]
                for i in part:
                    set_item(i, state='downloading', msg='', got=0)
                reset_workshop()
                res, needs_login = fetch(app, part)
                for i in part:
                    r = res.get(i, 'not attempted')
                    if isinstance(r, Path):
                        move_in(i, r, dest)
                    else:
                        set_item(i, state='login' if needs_login else 'failed', msg=r)
        todo = [i for i in todo if ITEMS[i]['state'] == 'failed']
    fresh = [i for i in job.get('fresh', ()) if ITEMS[i]['state'] == 'done']
    if fresh:  # new items go on in the game's own list too; an update leaves the user's choice there alone
        listed, info = entries(job['app'], dest, fresh)
        activate(job['app'], dest, {e: True for i in fresh for e in listed.get(i, [])}, info=info)
        update(job, fresh=[i for i in job['fresh'] if i not in fresh])
        if 'workshop' not in rule_of(job['app']):
            add_todo(job['app'], [{'text': f"The app has no install rule for {game_name(job['app'])}, so each Workshop "
                                           "item went into its own folder (named by its ID) in the mods folder. If the "
                                           "game does not load one, follow the install steps on the item's page."}])
    bad = [i for i in job['items'] if ITEMS[i]['state'] != 'done']
    state = 'done' if not bad else 'login' if any(ITEMS[i]['state'] == 'login' for i in bad) else 'failed'
    msg = '; '.join(f"{ITEMS[i]['title']}: {ITEMS[i]['msg']}" for i in bad[:3]) + (f' (+{len(bad) - 3} more)' if len(bad) > 3 else '')
    if state == 'login':
        msg += '. Steam refused the anonymous download: log in to use your account.'
    update(job, state=state, msg=msg)


def run_login(account):
    """Runs in its own thread: it waits only for the SteamCMD session that is running, not for the queue.
    The user types password and Steam Guard code into SteamCMD's own window: this app never sees them.
    SteamCMD saves the login, and the jobs that needed it are retried."""
    try:
        STATUS['notice'] = 'Steam login: a SteamCMD window opens when the current download batch ends…'
        with STEAMCMD_LOCK:
            STATUS['notice'] = 'Type your password and Steam Guard code in the SteamCMD window.'
            # account is validated (letters, digits, _). 'pause' keeps the window open after a failed login.
            subprocess.run(['cmd', '/c', str(STEAMCMD), '+login', account, '+quit', '||', 'pause'],
                           creationflags=subprocess.CREATE_NEW_CONSOLE)
            code, out = run_steamcmd('+login', account, stall=120)  # works without a prompt only if saved
        if code != 0 or 'Cached credentials not found' in out:
            STATUS['notice'] = 'Steam login was not saved. Click "Log in to Steam…" to try again.'
            return
        SETTINGS['user'] = account
        save_settings()
        STATUS['notice'] = f'Logged in as {account}. Retrying.'
        with LOCK:
            waiting = [j for j in JOBS if j['state'] == 'login']
        for job in waiting:
            update(job, state='queued')
            QUEUE.put(job)
    except Exception as e:
        logging.exception('Steam login failed')
        STATUS['notice'] = f'Steam login failed: {e}'
    finally:
        LOGIN_IDLE.set()


def migrate():
    """Runs in its own thread when the app starts. Mods laid out as before staging (installed in the game folder, or
    turned off in an off folder) move into their game's staging folder and are linked back in (see
    mod_installer.stage and stage_item). A move a crash cut short is finished first. A mod that cannot move (a file
    in use) keeps the old layout and is named in the panel; the next start tries again."""
    try:
        mod_installer.replay()
        if SETTINGS.get('layout') == LAYOUT:
            return
        named = {mod_installer.fkey(f): f for f in SETTINGS['folders'].values()}  # as the user picked them
        sites = [named.get(k, k) for k in mod_installer.read_json(mod_installer.INSTALLED_FILE)]
        steam = [f for g, f in SETTINGS['folders'].items() if ID.fullmatch(g)]
        failed = []
        for n, folder in enumerate(sites + steam):
            STATUS['notice'] = f'Moving mods into their staging folders: folder {n + 1} of {len(sites + steam)}…'
            folder = Path(folder)
            if not folder.is_dir():  # a game folder that is gone: its mods move when one of them is next changed
                continue
            if n < len(sites):
                failed += mod_installer.stage_all(folder)
                continue
            for i, (path, off) in workshop(folder).items():
                if not staged(folder, path):
                    try:
                        mod_installer.stage_item(folder, i, path, off)
                    except OSError as e:
                        failed.append((LIB.get(i, {}).get('title') or f'Item {i}', str(e)))
        if failed:
            logging.warning('kept the old layout: %s', failed)
            STATUS['notice'] = (f"{len(failed)} mod{'s' if len(failed) > 1 else ''} kept the old layout, as a file was "
                                f"in use ({', '.join(t for t, _ in failed[:3])}): close the game, then start the app again.")
        else:
            SETTINGS['layout'] = LAYOUT
            save_settings()
            STATUS['notice'] = ''
    except Exception:
        logging.exception('moving mods into staging failed')
        STATUS['notice'] = 'Moving mods into staging failed (details in mod_manager.log): the next start tries again.'
    finally:
        MIGRATED.set()
        changed()


def setup_steamcmd():
    """Runs in its own thread at start, apart from worker(): a download waits for it only to use SteamCMD."""
    try:
        ensure_steamcmd()
        run_steamcmd()  # first run updates SteamCMD itself
        STATUS['tool'] = 'SteamCMD ready'
    except Exception as e:
        logging.exception('SteamCMD setup failed')
        STATUS['tool'] = f'SteamCMD setup failed: {e}'


def worker():
    MIGRATED.wait()
    while True:
        job = QUEUE.get()
        try:
            run_job(job)
        except Exception as e:
            logging.exception('job failed')
            for i in job['items']:  # else they would show "Downloading…" forever
                if ITEMS[i]['state'] in ('queued', 'downloading'):
                    set_item(i, state='failed', msg=str(e))
            update(job, state='failed', msg=str(e))
        changed()


def queue_items(app, ids, title='', again=(), required=None):
    """Queue the download of Workshop items, and of the items they require, into app's mods folder, unless the same
    items are queued or downloading already. again: items to download even if up to date (Reinstall). required:
    {id: [ids]} required items already known (see resolve)."""
    with LOCK:
        if any(j.get('roots') == list(ids) and j['state'] not in ('done', 'failed', 'login', 'cancelled') for j in JOBS):
            return
        job = {'id': next(JOB_IDS), 'source': 'steam', 'roots': list(ids), 'app': app, 'title': title or f'Item {ids[0]}',
               'items': [], 'state': 'queued', 'msg': '', 'again': list(again), 'required': required or {}}
        JOBS.append(job)
    QUEUE.put(job)


# ---- mod sites: installs from the other sites, one at a time in their own worker ----

WAITING = ('key', 'folder', 'confirm', 'choose')  # states of a job that waits for the user


def key_info(site):
    """The API key a site's installs need, for the panel, or None."""
    s = mod_sources.SITES.get(site, {})
    if 'key' not in s:
        return None
    has = SETTINGS['api_key'] if site == 'steam' else SETTINGS['keys'].get(site)
    return {'source': site, 'name': ('Steam Web' if site == 'steam' else s['name']) + ' API key', 'set': bool(has),
            'url': s['key'], 'why': s['why'], 'optional': site == 'steam',  # Steam: lookups work without one (keyless_details)
            'personal': site in ('curseforge', 'nexus')}  # their terms: a personal key, in an app not registered with them


def web_job(ref, reinstall=None, **known):
    """Queue the install of what a click or a download on a mod site points at (a ref from mod_sources.find, or a
    package's own ref). reinstall: a package to install again even if it is there. known: what the job need not
    ask: mc, the Minecraft instance; want, its version and loader (see run_web_job)."""
    job = {'id': next(JOB_IDS), 'source': ref['source'], 'ref': ref, 'title': mod_sources.SITES[ref['source']]['name'],
           'state': 'queued', 'msg': '', 'items': [], 'done_keys': [], 'new': 0, 'steps': [], 'ask': None,
           'plan': None, 'game': '', 'force': None, 'fomod': {}, 'reinstall': reinstall, **known}
    with LOCK:
        JOBS.append(job)
    WEB_QUEUE.put(job)


def retry(pick):
    """Queue again the waiting jobs pick() selects: a key, a folder or an answer came in."""
    with LOCK:
        jobs = [j for j in JOBS if j['state'] in WAITING and pick(j)]
        for j in jobs:
            j.update(state='queued', ask=None, msg='')
    for j in jobs:
        (QUEUE if j['source'] == 'steam' else WEB_QUEUE).put(j)


def run_web_job(job):
    """Find the files (once), then install the packages that are not done. A question for the user (key,
    folder, clash, installer options) ends the run: the answer queues the job again."""
    if job['state'] != 'queued':  # cancelled while it waited in the queue
        return
    if not job['plan']:
        update(job, state='resolving')
        try:
            plan = mod_sources.resolve(job['ref'], SETTINGS['keys'], job.get('want'))  # want: a Minecraft instance's
        except mod_sources.NeedKey as e:
            info = key_info(e.args[0])
            update(job, state='key', msg=f"Set your {info['name']} first: the app needs it to {info['why']}.",
                   ask={'kind': 'key', **info})
            return
        except mod_sources.Misfit as e:  # the file clicked does not fit the Minecraft instance
            update(job, state='confirm', msg='', ask={'kind': 'fit', 'text': e.args[0]})
            return
        for p in [] if plan.get('collection') else plan['packages'][:-1]:  # a collection's mods need not each other
            # shortcut: requirements of requirements are filed under the clicked mod, because plans are flat; store
            # the real edges if a resolver ever returns them.
            p['required_by'] = plan['packages'][-1]['key']
        update(job, plan=plan, title=plan['title'], game=plan['game'], items=[p['key'] for p in plan['packages']],
               steps=list(plan['steps']))
    plan = job['plan']
    if plan['game'] == 'minecraft' and plan['packages'][-1].get('kind') != 'modpack':  # modpacks go to a launcher
        game = mc_pick(job)
        if not game:
            return
        if 'want' not in job:  # the instance's Minecraft version and mod loader pick the files: plan again with them
            inst = games.mc_instance(SETTINGS['folders'][game])
            named = any(job['ref'].get(k) for k in ('version', 'file', 'path'))  # else a page or a search result:
            job['want'] = {'version': inst['version'], 'loader': inst['loader'], **({} if named else {'refit': True})} \
                if inst['version'] and inst['loader'] else None  # the version that fits, without a question
            if job['want']:
                update(job, plan=None, state='queued')
                return run_web_job(job)
        plan['game'] = game
        update(job, game=game)
    if (plan.get('rule') or {}).get('type') == 'thunderstore':
        remember_ts(plan)
    folder = SETTINGS['folders'].get(plan['game'])
    if not folder or not os.path.isdir(folder):
        rule = plan.get('rule') or mod_installer.rule_for(plan['game'])
        update(job, state='folder', msg=f"Pick {rule['pick']}.",
               ask={'kind': 'folder', 'game': plan['game'], 'found': found(plan['game'])})
        return
    folder = mods_folder(plan['game'])
    need = sum(p.get('size') or 0 for p in plan['packages'] if p['key'] not in job['done_keys'] and not p.get('path'))
    if short_of_room(job, need, folder):
        return
    update(job, state='installing')
    for pkg in plan['packages']:
        if pkg['key'] in job['done_keys']:
            continue
        before = entries(plan['game'], folder, [pkg['key']])[0].get(pkg['key'], [])
        r = mod_installer.install_package(folder, plan, pkg, job, lambda m: update(job, msg=m))
        if isinstance(r, dict):
            update(job, state='confirm' if r['kind'] == 'clash' else 'choose', ask=r, msg='')
            return
        with LOCK:
            job['done_keys'].append(pkg['key'])
            job['new'] += r
        if r:  # what the install added goes into the game's own list; what an update left out, out of it
            after, info = entries(plan['game'], folder, [pkg['key']])
            after = after.get(pkg['key'], [])
            activate(plan['game'], folder, {e: True for e in after if e not in before},
                     unlisted(plan['game'], folder, set(before) - set(after)), info)
    have, rule = mod_installer.installed(folder), rule_of(plan['game'])
    with LOCK:  # requirements installed since, and DLC the game has
        job['steps'] = [s for s in job['steps'] if s.get('key') not in have and not dlc_there(rule, folder, s.get('dlc'))]
    update(job, state='done', msg=f'Installed in {folder}' if job['new'] else 'Nothing installed: see the steps below'
           if job['steps'] else 'Already installed: nothing to do')


def mc_pick(job):
    """The Minecraft instance (folder key) a job installs in, or None once the job asks which: it asks unless one
    Minecraft folder is known and it is in use. The answer (set_folder) sets job['mc']."""
    if job.get('mc') and os.path.isdir(SETTINGS['folders'].get(job['mc']) or ''):
        return job['mc']
    there = found('minecraft')
    if len(there) == 1 and SETTINGS['folders'].get(games.mc_instance(there[0])['key']) == there[0]:
        job['mc'] = games.mc_instance(there[0])['key']
        return job['mc']
    labels = []
    for f in there:
        inst = games.mc_instance(f)
        what = mod_sources.mc_label([inst['version']] if inst['version'] else [], [inst['loader']])
        labels.append(f"{inst['name']}: {what}" if what else inst['name'])
    update(job, state='folder', msg='Pick the Minecraft instance to install in.',
           ask={'kind': 'folder', 'game': 'minecraft', 'found': there, 'labels': labels})
    return None


def web_worker():
    MIGRATED.wait()
    while True:
        job = WEB_QUEUE.get()
        try:
            run_web_job(job)
        except urllib.error.HTTPError as e:
            logging.exception('install failed')
            hint = ' Check the API key in the panel.' if e.code in (401, 403) else ''
            update(job, state='failed', ask=None, msg=f"{mod_sources.SITES[job['source']]['name']} said: {e.code} {e.reason}.{hint}")
        except Exception as e:
            logging.exception('install failed')
            update(job, state='failed', ask=None, msg=str(e))
        finally:
            keep(job)


def keep(job):
    """After a mod-site job's run: its steps join the game's To do list (jobs are gone after a restart), and the
    game's name is remembered for the Library."""
    plan = job['plan']
    if plan:
        if job['steps']:
            add_todo(plan['game'], [{**s, 'for': plan['packages'][-1]['key'] if plan['packages'] else ''}
                                    for s in job['steps']])  # no package: a free account's collection, all steps
        name = plan.get('game_name')
        if name and name != 'this game' and SETTINGS['names'].get(plan['game']) != name and \
                not plan['game'].startswith('minecraft:'):  # an instance keeps its launcher's name (set_folder)
            SETTINGS['names'][plan['game']] = name
            save_settings()
    changed()


def found(game):
    """Folders on this PC for a folder key (games.found_folders), looked up once per run. A Steam game's: only
    when game_rules.json has a Workshop rule for it, which says where its items go."""
    if game.split(':')[0] == 'minecraft':  # instances come and go: looked up each time (a few folders)
        # the folders picked before too: a MultiMC instance, a server's folder
        picked =[f for k, f in SETTINGS['folders'].items() if k.split(':')[0] == 'minecraft' and f and os.path.isdir(f)]
        return list(dict.fromkeys(games.minecraft_folders() + picked))
    if game not in FOUND:
        try:
            rule = rule_of(game)
            steam = ID.fullmatch(game) and 'workshop' in rule
            FOUND[game] = [] if ID.fullmatch(game) and not steam else games.found_folders(rule, game if steam else '')
        except Exception:  # a broken Steam library file: the user picks the folder
            logging.exception('looking for the game failed')
            FOUND[game] = []
    return FOUND[game]


def set_folder(app, path):
    """Keep a game's folder; the one it replaces is remembered for the Library's Other folders (other_folders). Jobs
    waiting for it go on."""
    if app.split(':')[0] == 'minecraft':  # one folder key per Minecraft instance, by the folder picked
        inst = games.mc_instance(path)
        app = SETTINGS['mc'] = inst['key']  # the instance the panel shows on Minecraft pages from now on
        if app != 'minecraft':
            SETTINGS['names'][app] = inst['name']
        with LOCK:  # the installs that asked which instance: this one
            for j in JOBS:
                if j['state'] == 'folder' and str(j.get('game') or '').split(':')[0] == 'minecraft':
                    j['mc'] = app
    old, key = SETTINGS['folders'].get(app), mod_installer.fkey
    if old and key(old) != key(path):
        was = SETTINGS.setdefault('was', {}).get(app, [])
        SETTINGS['was'][app] = [old, *[f for f in was if key(f) not in (key(old), key(path))]][:10]
    SETTINGS['folders'][app] = path
    save_settings()
    retry(lambda j: j['state'] == 'folder' and app in (j.get('app') or j.get('game'), j.get('mc')))


def other_folders(game):
    """Folders with a game's mods that it does not use now: those it used before (see set_folder), and those with
    Nexus Mods records of the game (named nexus:<game>:<id>) that no game uses. [{'folder', 'count'}]."""
    key, steam = mod_installer.fkey, bool(ID.fullmatch(game))
    seen = {key(f) for f in SETTINGS['folders'].values() if f} | ({key(mods_folder(game))} if mods_folder(game) else set())
    db = mod_installer.read_json(mod_installer.INSTALLED_FILE)
    places = list(SETTINGS.get('was', {}).get(game, []))
    places += [] if steam else [f for f, mods in db.items() if any(k.startswith(game + ':') for k in mods)]
    out = []
    for f in places:
        if key(f) in seen:
            continue
        seen.add(key(f))
        n = len(workshop(f)) if steam else len(db.get(key(f), {}))
        if n:
            out.append({'folder': os.path.realpath(f), 'count': n})  # realpath: its own case, not installed.json's
    return out


def launch_args(game, vanilla=False):
    """Arguments Play adds for a game. A Steam game whose Workshop rule has play: those, {mods} being where its items
    that are on are (Arma 3's -mod=). A Thunderstore game with profiles: Doorstop's, which load BepInEx from the
    profile in use (its loader goes into the game folder first: see doorstop_files), or turn it off (vanilla)."""
    profile, folder = ts_profile(game), SETTINGS['folders'].get(game)
    rule = item_rule(folder) if ID.fullmatch(game) and folder else {}
    if rule.get('play'):
        on = sorted(str(t) for i, (home, off) in workshop(folder).items() if not off
                    for _, t in placed(folder, i, home, rule) if t.is_dir())
        return [a.format(mods=';'.join(on)) for a in rule['play']] if on and not vanilla else []
    if not profile or not folder:
        return []
    if (profile / 'doorstop_config.ini').is_file():
        v4 = doorstop_files(profile, folder)
    elif Path(folder, 'doorstop_config.ini').is_file():  # a profile without BepInEx: only off makes sense
        v4, vanilla = 'target_assembly' in Path(folder, 'doorstop_config.ini').read_text('utf-8', 'replace'), True
    else:
        return []
    target = str(profile / 'BepInEx' / 'core' / 'BepInEx.Preloader.dll')
    if v4:
        return ['--doorstop-enabled', 'false'] if vanilla else ['--doorstop-enabled', 'true', '--doorstop-target-assembly', target]
    return ['--doorstop-enable', 'false'] if vanilla else ['--doorstop-enable', 'true', '--doorstop-target', target]


def page_script():
    """inject.js, with the token the Library's calls carry (see guarded)."""
    return (APP_DIR / 'inject.js').read_text('utf-8').replace('__WSG_TOKEN__', TOKEN)


def hook_browser():
    """Mod sites' mod-manager buttons (nxm://, curseforge://, ror2mm://...) and their downloads go to the
    install queue, instead of to another app or the Downloads folder. Patches pywebview's WebView2 handlers.
    Also adds inject.js to every page as it starts loading, and makes the window a normal, dark browser."""
    from webview.platforms import edgechromium as ec
    from Microsoft.Web.WebView2.Core import (  # loadable only after the ec import
        CoreWebView2HostResourceAccessKind, CoreWebView2PreferredColorScheme, CoreWebView2TrackingPreventionLevel)
    nav, new_window, ready, download, completed = (
        ec.EdgeChrome.on_navigation_start, ec.EdgeChrome.on_new_window_request, ec.EdgeChrome.on_webview_ready,
        ec.EdgeChrome.on_download_starting, ec.EdgeChrome.on_navigation_completed)

    def take(url, page):
        """A mod-manager link followed on a mod site's page: queued (True), or not one."""
        if url.startswith(('http:', 'https:', 'about:', 'data:', 'blob:', 'file:')) or not mod_sources.site_of(page):
            return False
        ref = mod_sources.find(url, page)
        if ref:
            STATUS['hooked'] += 1
            web_job(ref)
        return bool(ref)

    def on_navigation_start(self, sender, args):
        if take(str(args.Uri), str(sender.Source)):
            args.Cancel = True
        else:
            nav(self, sender, args)

    def on_new_window_request(self, sender, args):
        if take(str(args.Uri), str(sender.Source)):
            args.Handled = True
        else:
            new_window(self, sender, args)

    # mod-manager links opened in a hidden frame, and schemes another app registered (Vortex's nxm://...), if not
    # caught above
    def on_frame_or_external(sender, args):
        if take(str(args.Uri), str(sender.Source)):
            args.Cancel = True

    def on_webview_ready(self, sender, args):
        global CORE
        if args.IsSuccess:  # before ready(): it starts the first navigation. Not awaited: that would deadlock
            # inject.js then runs as each page starts loading, before the page's own scripts, not once it has loaded
            sender.CoreWebView2.AddScriptToExecuteOnDocumentCreatedAsync(page_script())
            # the home page, from the app's own folder: no server, no network. Deny: other sites cannot load its files
            sender.CoreWebView2.SetVirtualHostNameToFolderMapping(HOME_HOST, str(APP_DIR / 'home'),
                                                                  CoreWebView2HostResourceAccessKind.Deny)
        ready(self, sender, args)
        if args.IsSuccess:
            # pywebview routes every request through Python for its request_sent event, which this app never uses
            sender.CoreWebView2.RemoveWebResourceRequestedFilter('*', ec.CoreWebView2WebResourceContext.All)
            for host in AD_HOSTS:  # only these requests reach Python (on_web_resource_request): pages stay fast
                for pattern in (f'*://{host}/*', f'*://*.{host}/*'):
                    sender.CoreWebView2.AddWebResourceRequestedFilter(pattern, ec.CoreWebView2WebResourceContext.All)
            sender.CoreWebView2.FrameNavigationStarting += on_frame_or_external
            sender.CoreWebView2.LaunchingExternalUriScheme += on_frame_or_external
            s = sender.CoreWebView2.Settings  # pywebview turns these off outside debug mode; this window is a browser
            s.AreBrowserAcceleratorKeysEnabled = True
            s.AreDefaultContextMenusEnabled = True
            s.IsStatusBarEnabled = True
            # dark dialogs and menus, and prefers-color-scheme: dark for the sites
            sender.CoreWebView2.Profile.PreferredColorScheme = CoreWebView2PreferredColorScheme.Dark
            # Edge's Strict tracking prevention: most ad and tracker frames never load, and each would be a process of
            # its own (GameBanana's mod list: 2 renderers instead of 20 or more, half the memory). WebView2 keeps the
            # level in webdata\: to go back, set Balanced here (deleting this line does not reset it).
            sender.CoreWebView2.Profile.PreferredTrackingPreventionLevel = CoreWebView2TrackingPreventionLevel.Strict
            CORE = sender.CoreWebView2  # for memory_use()
            sender.CoreWebView2.DOMContentLoaded += lambda core, a: on_dom_content_loaded(self, core, a)
            try:  # pywebview also calls into Python for every response (response_received): one call per image
                sender.CoreWebView2.WebResourceResponseReceived -= self.on_web_resource_response
            except ValueError:  # a pywebview that no longer subscribes it
                pass

    # pywebview adds its bridge (window.pywebview, which inject.js calls) once a page has fully loaded, its last image
    # and ad too: the panel and the Download buttons waited seconds for it. It goes in once the page's HTML is in.
    def on_dom_content_loaded(self, sender, args):
        self.wsg_bridged = args.NavigationId
        completed(self, sender, args)

    def on_navigation_completed(self, sender, args):
        if getattr(self, 'wsg_bridged', None) != args.NavigationId:  # no DOMContentLoaded: an error page
            completed(self, sender, args)

    def on_download_starting(self, sender, args):
        page, url = str(sender.Source), str(args.DownloadOperation.Uri)
        ref = mod_sources.find(url, page, download=True) if mod_sources.site_of(page) else None
        if not ref:  # not a mod's download: pywebview's own handling (downloads are off)
            download(self, sender, args)
            return
        name = mod_installer.safe(os.path.basename(str(args.ResultFilePath)))
        path = mod_installer.DOWNLOADS / 'browser' / str(next(JOB_IDS)) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        args.ResultFilePath = str(path)
        args.Handled = True  # no download bar: the panel shows the install
        STATUS['hooked'] += 1  # the job comes once the download is in: the panel knows now

        def changed(op, _):
            if str(op.State) == 'Completed':
                web_job({**ref, 'path': str(path)})
            elif str(op.State) == 'Interrupted':
                STATUS['notice'] = f'The download of {name} stopped ({op.InterruptReason}).'

        args.DownloadOperation.StateChanged += changed

    def on_web_resource_request(self, sender, args):  # an AD_HOSTS request: the only ones with a filter
        args.Response = sender.Environment.CreateWebResourceResponse(None, 403, 'Blocked', '')

    ec.EdgeChrome.on_navigation_start = on_navigation_start
    ec.EdgeChrome.on_new_window_request = on_new_window_request
    ec.EdgeChrome.on_webview_ready = on_webview_ready
    ec.EdgeChrome.on_download_starting = on_download_starting
    ec.EdgeChrome.on_navigation_completed = on_navigation_completed
    ec.EdgeChrome.on_web_resource_request = on_web_resource_request  # not pywebview's request_sent: unused here
    ec.EdgeChrome.on_web_resource_response = lambda self, sender, args: None  # nor its response_received


def job_view(j):
    view = {'id': j['id'], 'title': j['title'], 'state': j['state'], 'msg': j['msg'], 'total': len(j['items']),
            'game': j.get('app') or j.get('game'), 'ask': j.get('ask')}
    if j['source'] == 'steam':
        items = [ITEMS[i] for i in j['items']]
        view['done'] = sum(d['state'] == 'done' for d in items)
        if j['state'] == 'downloading':  # one job at a time: details for that one only keep status() small
            got = sum(d['size'] for d in items if d['state'] == 'done')
            got += sum(d['size'] * d['got'] for d in items if d['state'] == 'downloading')
            view.update(size=sum(d['size'] for d in items), got=int(got),
                        now=[[d['title'], d['preview'], round(d['got'], 2)] for d in items
                             if d['state'] == 'downloading'][:10],
                        failed=[f"{d['title']}: {d['msg']}" for d in items if d['state'] in ('failed', 'login')][:10])
        return view
    return {**view, 'done': len(j['done_keys']), 'site': mod_sources.SITES[j['source']]['name'],
            'steps': list(j['steps']), 'ask': j['ask']}


# ---- the Library: each game's mods, over any page ----

WAIT = 'Wait for the running install of this game to finish.'
LIB_LOCK = threading.Lock()  # one Library call at a time: two could move the same mod's files


class Refused(Exception):
    """A Library call that cannot go on: its message shows in the Library."""


def guarded(f, lock=LIB_LOCK):
    """A Library call. The Library runs over any page and changes files, so its calls must carry the token that only
    inject.js has (in its closure, never on the page): the pages' own scripts cannot make them. lock: a call that
    changes no file (a search) passes contextlib.nullcontext(), and the others need not wait for it."""
    def call(self, token='', *args):
        if not hmac.compare_digest(str(token).encode(), TOKEN.encode()):
            return {'error': 'The Library cannot do that from this page: reload it.'}
        try:
            with lock:
                return f(self, *args)
        except Refused as e:
            return {'error': str(e)}
        except OSError as e:
            logging.exception('library call failed')
            return {'error': f'Windows refused: {e}'}
        except Exception as e:
            logging.exception('library call failed')
            return {'error': f'That did not work: {e}'}
    return call


def game_name(game):
    """A folder key's game, by name: from game_rules.json, or as the sites or Steam's pages named it."""
    if game.startswith('minecraft:'):  # an instance: its name in its launcher
        return 'Minecraft: ' + (SETTINGS['names'].get(game) or game.split(':', 2)[2])
    rule = game if ID.fullmatch(game) else mod_installer.rule_for(game)['name']
    return rule if rule != game else SETTINGS['names'].get(game) or (f'Steam app {game}' if ID.fullmatch(game) else game)


def ts_profile(game):
    """A Thunderstore game's profile in use, for a game whose mod loader is BepInEx: a folder of its own in profiles\\,
    with its mods, where BepInEx loads them from when the game starts (see doorstop_files). None for other games."""
    ts = SETTINGS.get('ts', {}).get(game)
    if not ts or ts.get('loader') != 'bepinex':
        return None
    return PROFILES / mod_installer.safe(game.split(':', 1)[-1]) / mod_installer.safe(ts.get('profile') or 'Default')


def mods_folder(game):
    """Where a game's mods go: the folder picked for it, or a Thunderstore game's profile (ts_profile), made once the
    game's folder is picked."""
    folder, profile = SETTINGS['folders'].get(game), ts_profile(game)
    if folder and profile and os.path.isdir(folder):
        profile.mkdir(parents=True, exist_ok=True)
        return str(profile)
    return folder


def remember_ts(plan):
    """What Thunderstore says of a game (its mod loader, exe and Steam app ids), for its profiles and Play. The first
    time a BepInEx game is seen, its Thunderstore mods installed in its folder before profiles move into the profile
    Default, with the settings files BepInEx keeps (BepInEx\\config)."""
    rule, game = plan['rule'], plan['game']
    old = SETTINGS.setdefault('ts', {}).get(game)
    new = {'loader': rule.get('loader'), 'exe': rule.get('exe', ''), 'steam': rule.get('steam', [])}
    if old and all(old.get(k) == v for k, v in new.items()):
        return
    SETTINGS['ts'][game] = {'profile': 'Default', **(old or {}), **new}
    save_settings()
    folder = SETTINGS['folders'].get(game)
    if old or not folder or not os.path.isdir(folder) or not ts_profile(game):
        return
    profile = Path(mods_folder(game))
    mod_installer.move_mods(folder, profile, [k for k in mod_installer.installed(folder) if k.startswith('thunderstore:')])
    config = Path(folder, 'BepInEx', 'config')
    for rel in mod_installer.walk(config) if config.is_dir() else ():
        if not (to := profile.joinpath('BepInEx', 'config', *rel.split('/'))).exists():
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(config.joinpath(*rel.split('/')), to)


def doorstop_files(profile, folder):
    """Put a profile's Doorstop (the loader of BepInEx: winhttp.dll and doorstop_config.ini) into the game folder,
    its config pointing at the profile's BepInEx, so that the game loads that profile's mods however it starts. A
    different file of the same name is kept in backups first. Returns True for Doorstop 4, False for 3."""
    ini = (profile / 'doorstop_config.ini').read_text('utf-8', 'replace')
    target = str(profile / 'BepInEx' / 'core' / 'BepInEx.Preloader.dll')
    files = {'doorstop_config.ini': re.sub(r'(?mi)^(\s*target_?assembly\s*=[ \t]*).*$', lambda m: m.group(1) + target,
                                           ini).encode('utf-8')}
    files.update({n: (profile / n).read_bytes() for n in ('winhttp.dll', '.doorstop_version') if (profile / n).is_file()})
    for name, data in files.items():
        p = Path(folder, name)
        if p.is_file() and p.read_bytes() == data:
            continue
        kept = mod_installer.backup_dir(folder) / name
        if p.is_file() and not kept.exists():
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, kept)
        p.write_bytes(data)
    return bool(re.search(r'(?mi)^\s*target_assembly\s*=', ini))


def folder_of(game):
    """A folder key from the page, and its saved folder: where its mods are (see mods_folder)."""
    game = str(game)
    folder = mods_folder(game) if GAME.fullmatch(game) else None
    if not folder or not os.path.isdir(folder):
        raise Refused("That game's folder is not there: pick it again in the panel.")
    return game, Path(folder)


def workshop(folder):
    """{id: (where it is kept, turned off?)} of the Workshop items of a Steam game's mods folder. A staged item is kept
    in the staging folder, and is on while its files are linked into the game's sight (see placed and move_in). An
    item from before staging is in the mods folder (on), or in an off folder (off). Only folders named by a Workshop
    ID count: the app never touches anything else there."""
    folder, out, rule = Path(folder), {}, item_rule(folder)
    places = [(d, None) for d in mod_installer.staging_dirs(folder)] + [(folder, False)] + \
             [(d, True) for d in mod_installer.off_dirs(folder)]
    for d, off in places:
        try:
            out.update({e.name: (Path(e.path), not any(t.is_dir() for _, t in placed(folder, e.name, e.path, rule))
                                 if off is None else off)
                        for e in os.scandir(d) if e.is_dir() and ID.fullmatch(e.name) and e.name not in out})
        except OSError:  # no such folder
            pass
    return out


def staged(folder, path):
    """True if a Workshop item kept at path (see workshop) is in folder's staging folder."""
    return path.parent in mod_installer.staging_dirs(folder)


def item_rule(folder):
    """The Workshop rule (game_rules.json) of the Steam game whose mods folder this is: where its items go (placed)."""
    want = os.path.normcase(os.path.abspath(folder))
    game = next((g for g, f in SETTINGS['folders'].items()
                 if ID.fullmatch(g) and f and os.path.normcase(os.path.abspath(f)) == want), None)
    return (rule_of(game).get('workshop') or {}) if game else {}


def meta_name(home):
    """The name in an Arma 3 item's meta.cpp (name = "...";), or None."""
    try:
        m = re.search(r'(?mi)^\s*name\s*=\s*"([^"]*)"', (Path(home) / 'meta.cpp').read_text('utf-8', 'replace'))
    except OSError:
        return None
    return m.group(1).strip() or None if m else None


def placed(folder, i, home, rule=None):
    """Where Workshop item i, kept at home, is linked into the game's sight, by its game's Workshop rule (item_rule):
    [(a folder of its files, where it goes)]. By default the whole item goes into folder\\<id>. each: its subfolders
    that fit go in one by one, under their own names (Project Zomboid's mods\\<name>). into: an item with a top file
    that fits a pattern goes into that folder instead (Cities: Skylines's assets). name: the folder's name, {title}
    being the name in the item's meta.cpp (Arma 3's @<title>)."""
    rule = item_rule(folder) if rule is None else rule
    home, folder = Path(home), Path(folder)
    if rule.get('each'):
        parts = sorted(p for p in home.glob(rule['each']) if p.is_dir() and '.wsg-' not in p.name)  # not a deploy's
        if parts:
            return [(p, folder / p.name) for p in parts]
    try:
        tops = [e.name.lower() for e in os.scandir(home) if e.is_file()]
    except OSError:
        tops = []
    where = next((Path(os.path.normpath(folder / to)) for pattern, to in rule.get('into') or ()
                  if any(fnmatch.fnmatch(n, pattern) for n in tops)), folder)
    name = rule['name'].format(title=meta_name(home) or i) if rule.get('name') else i
    return [(home, where / mod_installer.safe(name).replace(';', '_'))]  # a ; would split Arma 3's -mod= list


def put_in(folder, i, home):
    """Link Workshop item i, kept at home, into the game's sight (see placed and mod_installer.deploy_tree), with its
    .mod file for a Paradox game's launcher (mod_file). Returns placed's list."""
    rule = item_rule(folder)
    parts = placed(folder, i, home, rule)
    for src, target in parts:
        mod_installer.deploy_tree(src, target)
    if rule.get('mod_file'):
        mod_file(rule, i, home, parts[0][1], True)
    return parts


def take_out(folder, i, home):
    """Take Workshop item i's links out of the game's sight (see placed and mod_installer.take_out_tree)."""
    rule = item_rule(folder)
    parts = placed(folder, i, home, rule)
    if rule.get('mod_file'):
        mod_file(rule, i, home, parts[0][1], False)
    for src, target in parts:
        if os.path.lexists(target):
            mod_installer.take_out_tree(src, target)


def mod_file(rule, i, home, target, on):
    """A Paradox game's launcher lists mods by their .mod files: ugc_<id>.mod in the rule's mod_file folder, made from
    the item's descriptor.mod, with path= pointing at where the item is linked in. Off takes it away again: only the
    app's own (with that path), as Steam's launcher writes one of that name for an item someone subscribed to."""
    p = Path(games.expand(rule['mod_file'])) / f'ugc_{i}.mod'
    line = f'path="{Path(target).as_posix()}"'
    try:
        ours = line in p.read_text('utf-8', 'replace')
    except OSError:
        ours = False
    if not on:
        if ours:
            p.unlink()
        return
    try:
        text = (Path(home) / 'descriptor.mod').read_text('utf-8-sig', 'replace')
    except OSError:  # no descriptor: not a mod the launcher can list
        return
    text = re.sub(r'(?m)^[ \t]*(path|archive)[ \t]*=.*\n?', '', text.replace('\r\n', '\n')).rstrip('\n')
    if p.exists() and not ours and mod_installer.recycle([p]):
        return  # someone else's, which could not go to the Recycle Bin: it stays
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f'{text}\n{line}\n', 'utf-8')


def offs(game, folder):
    """{key: turned off?} of a game's mods."""
    if ID.fullmatch(game):
        return {i: off for i, (_, off) in workshop(folder).items()}
    return {k: bool(m.get('off')) for k, m in mod_installer.installed(folder).items()}


def chosen(game, folder, keys):
    """The page's mod keys, checked against what is installed: Workshop IDs in the folder (or turned off), or
    packages the app installed there. Python looks up the paths: none comes from the page."""
    keys = [str(k) for k in keys][:5000] if isinstance(keys, list) else []
    have = offs(game, folder)
    if not keys or any(k not in have for k in keys):
        raise Refused('Some of those mods are not installed there any more. The Library shows them again now.')
    return list(dict.fromkeys(keys))


def busy(game):
    """A download or install into game's folder is under way: the Library does not change its files meanwhile. Nor
    while the mods move into staging when the app starts (migrate)."""
    if not MIGRATED.is_set():
        raise Refused('The app is moving your mods into their staging folders: try again in a moment.')
    with LOCK:
        return any((j.get('app') or j.get('game')) == game and j['state'] in ('queued', 'resolving', 'downloading', 'installing')
                   for j in JOBS)


def dlc_there(rule, folder, name):
    """True if the game has the DLC called name: the rule names its file (dlc), and that file is in the game folder.
    Names are compared loosely (Hearthfire, HearthFires)."""
    flat = lambda t: re.sub(r'[^a-z0-9]', '', str(t).lower())
    want = flat(name or '')
    return bool(want) and any(flat(d) and (flat(d) in want or want in flat(d)) and Path(folder, *rel.split('\\')).is_file()
                              for d, rel in (rule.get('dlc') or {}).items())


def add_todo(game, steps):
    """Keep steps to do by hand in todo.json, under their game, once each: jobs are gone after a restart."""
    with LOCK:
        have = TODO.setdefault(game, [])
        for s in steps:
            if not any(t['text'] == s['text'] for t in have):
                have.append({**s, 'added': int(time.time())})
        write_json(TODO_FILE, TODO)
    changed()


def todo(game, folder=None):
    """A game's steps to do by hand, without those whose required mod, or DLC (dlc_there), is there now."""
    have, rule = (mod_installer.installed(folder), rule_of(game)) if folder else ({}, {})
    with LOCK:
        steps = TODO.get(game, [])
        keep = [s for s in steps if s.get('key') not in have and not dlc_there(rule, folder, s.get('dlc'))]
        if len(keep) != len(steps):
            TODO[game] = keep
            write_json(TODO_FILE, TODO)
        return list(keep)


# ---- the game's own list of active mods (game_rules.json's activate: see load_order) ----

LIST_LOCK = threading.Lock()  # one write of a game's list at a time


def rule_of(game):
    """game_rules.json's rule for a folder key: a Steam game's is its steam:<app id> rule."""
    return mod_installer.rule_for(f'steam:{game}' if ID.fullmatch(game) else game)


def entries(game, folder, keys=None):
    """What a game's mods (keys: these only) put in the game's own list of active mods: ({key: [entries]}, info),
    info: {entry: what a bg3 list needs to add it}. Nothing for a game without an activate rule."""
    rule, folder, out, info = rule_of(game), Path(folder), {}, {}
    kind = rule.get('activate', {}).get('kind')
    if ID.fullmatch(game) and kind:  # RimWorld: an item's packageId, wherever it is kept
        for i, (path, _) in workshop(folder).items():
            if keys is None or i in keys:
                out[i] = [p] if (p := load_order.package_id(path)) else []
        return out, info
    top = rule.get('dir', '').lower() + '/'
    for k, m in mod_installer.installed(folder).items() if kind else ():
        if keys is not None and k not in keys:
            continue
        home = Path(m['staged']) if m.get('staged') else folder  # a staged mod's own copies are there, on or off
        mine = [f for f in m.get('files', []) if f.lower().startswith(top) and f.count('/') >= 1]
        if kind == 'bannerlord':  # one module per folder in Modules
            out[k] = [x for d in dict.fromkeys('/'.join(f.split('/')[:2]) for f in mine if f.count('/') > 1)
                      if (x := load_order.module_id(home.joinpath(*d.split('/'))))]
        elif kind == 'bg3':  # each .pak's meta.lsx
            out[k] = []
            for f in (f for f in mine if f.count('/') == 1 and f.lower().endswith('.pak')):
                try:
                    mod = load_order.bg3_module(home.joinpath(*f.split('/')))
                except Exception as e:  # a damaged or unknown .pak: the user turns it on by hand
                    logging.warning('cannot read %s: %s', f, e)
                    continue
                if mod:
                    out[k].append(mod['UUID'])
                    info[mod['UUID']] = mod
        else:
            out[k] = load_order.plugins_of(rule, mine)
    return out, info


def unlisted(game, folder, gone):
    """Of the entries of mods taken away, those no other mod of the game has (two mods can have one plugin)."""
    left = {e for es in entries(game, folder)[0].values() for e in es} if gone else set()
    return set(gone) - left


def activate(game, folder, want, gone=(), info=None):
    """Write mods turned on or off (want: {entry: on}) and the entries of mods taken away (gone) into the game's own
    list of active mods, with what an earlier call could not write. When the app cannot, the rule's by_hand step
    waits in the To do list with why, and the next call tries again (the Library makes one when it opens)."""
    rule = rule_of(game)
    act = rule.get('activate')
    if not act:
        return
    with LIST_LOCK:
        with LOCK:
            old = next((dict(s) for s in TODO.get(game, []) if 'pending' in s), None)
        if old:  # this call's wishes come last, and win
            want = {**{e: on for e, on in old['pending'].items() if e not in gone}, **want}
            gone = set(old['gone']) - set(want) | set(gone)
            info = {**old['info'], **(info or {})}
        gone = set(gone) - set(want)
        if not want and not gone and not old:
            return
        try:
            why = load_order.write(rule, folder, want, gone, info)
        except Exception as e:  # a damaged list, a file in use: the step to do it by hand says why
            logging.exception('could not write the list of active mods')
            why = str(e)
        with LOCK:
            steps = [s for s in TODO.get(game, []) if 'pending' not in s]
            if why:
                steps.append({'text': f"{act['by_hand']} The app could not do it: {why}.",
                              **({'url': act['url']} if act.get('url') else {}), 'pending': want, 'gone': sorted(gone),
                              'info': {e: d for e, d in (info or {}).items() if e in want},
                              'added': old['added'] if old else int(time.time())})
            if steps == TODO.get(game, []):
                return
            TODO[game] = steps
            write_json(TODO_FILE, TODO)
    changed()


def workshop_rows(folder):
    """The Library's rows for a Steam game: one per Workshop item in its mods folder (or turned off)."""
    with LOCK:
        info, items = dict(LIB), {i: dict(d) for i, d in ITEMS.items()}
        checked = dict(CHECKED.get(mod_installer.fkey(folder), {}))
    parents = {}
    for i, d in info.items():
        for c in d.get('required', []):
            parents.setdefault(c, []).append(i)
    rows = []
    for i, (path, off) in workshop(folder).items():
        d, item = info.get(i, {}), items.get(i, {})
        got, notes = path.stat().st_mtime, []  # the folder's time is the download's (install() sets it)
        newer = d.get('time_updated', 0) > got and not d.get('gone')
        was, changes = checked.get(i, (None, []))
        changes = changes if not off and was == mark(path) else []  # stale once downloaded or turned on again
        status = 'off' if off else 'failed' if item.get('state') == 'failed' else 'changed' if changes else \
            'gone' if d.get('gone') else 'update' if newer else 'ok'
        if status == 'failed':
            notes.append(item['msg'])
        elif status == 'changed':
            notes.append(f"{len(changes)} file{'s' if len(changes) > 1 else ''} changed outside the app, or gone: "
                         "Redeploy puts the item's own back")
        elif newer:
            notes.append('Steam has a newer version, from ' + time.strftime('%d %b %Y', time.localtime(d['time_updated'])))
        rows.append({'key': i, 'title': d.get('title') or item.get('title') or f'Item {i}', 'source': 'Steam',
                     'version': '', 'date': int(min(d.get('time_updated') or got, got)),
                     'size': d.get('size') or item.get('size') or 0, 'thumb': d.get('preview') or item.get('preview') or '',
                     'status': status, 'newer': newer, 'notes': notes, 'parents': parents.get(i, []), 'files': 0,
                     'redeploy': status == 'changed', 'page': f'https://steamcommunity.com/sharedfiles/filedetails/?id={i}'})
    return rows


def site_rows(game, folder):
    """The Library's rows for a mod-site game: one per package the app installed in its folder."""
    mods, steps = mod_installer.installed(folder), todo(game, folder)
    with LOCK:
        failed = {k: j['msg'] for j in JOBS if j.get('game') == game and j['state'] == 'failed'
                  for k in j['items'] if k not in j['done_keys']}
        checked = dict(CHECKED.get(mod_installer.fkey(folder), {}))
    clash = {k for pair in mod_installer.shared(mods) for k in pair[:2]}  # mods that share files with one that is on
    taken = {}  # key -> titles of the mods that took some of its files
    for m in mods.values():
        for owner in set(m.get('took', {}).values()):
            if owner in mods and not m.get('off'):
                taken.setdefault(owner, []).append(m['title'])
    names = {}  # folder (as in the records) -> {name: size} in it: one listing per folder, not one look per file

    def there(rel):
        d, _, name = rel.rpartition('/')
        if d not in names:
            try:
                with os.scandir(folder.joinpath(*d.split('/'))) as listing:  # on Windows it carries the sizes: no stat
                    names[d] = {e.name: e.stat().st_size if e.is_file() else 0 for e in listing}
            except OSError:  # no such folder
                names[d] = {}
        return name in names[d] or folder.joinpath(*rel.split('/')).exists()  # exists(): Windows ignores case

    rows = []
    for k, m in mods.items():
        latest, notes = m.get('latest') or {}, []
        newer = latest.get('version') and latest['version'] != m['version']
        if newer:
            notes.append(f"{m['version'] or '?'} → {latest['version']}")
        replaces = sorted({mods[o]['title'] for o in m.get('took', {}).values() if o in mods})
        if replaces:
            notes.append('Replaces files of ' + ', '.join(replaces))
        if taken.get(k):
            notes.append('Some files replaced by ' + ', '.join(sorted(taken[k])))
        bad = sorted(mods[o]['title'] for o in m.get('incompatible', []) if o in mods and not mods[o].get('off'))
        if bad and not m.get('off'):
            notes.append(f"Does not work with {', '.join(bad)}, says its author")
        if k in failed:
            notes.append(failed[k])
        if latest.get('error'):
            notes.append(latest['error'])
        elif not m.get('ref'):
            notes.append("Can't check for updates: installed before the app kept where it came from, or from a download")
        gone = [f for f in m['files'] if not there(f)]
        # shortcut: a turned-off mod's files are not in the folder, so it counts 0 bytes; sum its staging folder if asked
        got = sum(names[f.rpartition('/')[0]].get(f.rpartition('/')[2], 0) for f in m['files'])
        was, changes = checked.get(k, (None, []))
        changes = changes if was == mark(m) else []  # stale once installed again, or turned off or on
        status = 'off' if m.get('off') else 'missing' if gone else 'changed' if changes else \
            'replaced' if taken.get(k) else 'failed' if k in failed else \
            'step' if any(s.get('for') == k for s in steps) else 'update' if newer else 'ok'
        fix = status == 'changed' or status == 'missing' and bool(m.get('staged')) and \
            any(Path(m['staged'], *f.split('/')).is_file() for f in gone)  # Redeploy: from staging, no download
        if status == 'missing':
            notes.append(f"Some of its files are gone: {'Redeploy' if fix else 'Reinstall'} puts them back")
        elif status == 'changed':
            notes.append(f"{len(changes)} file{'s' if len(changes) > 1 else ''} changed outside the app (a game update, "
                         "or Steam's Verify integrity of game files): Redeploy puts the mod's own back")
        rows.append({'key': k, 'title': m['title'], 'version': m['version'], 'size': got, 'thumb': m.get('icon') or '',
                     'source': mod_sources.SITES.get(k.partition(':')[0], {}).get('name', 'Other'), 'status': status,
                     'newer': bool(newer), 'notes': notes, 'page': m.get('page') or '', 'redeploy': fix, 'clash': k in clash,
                     'parents': m.get('required_by', []), 'files': len(m['files']),
                     'endorse': (m.get('ref') or {}).get('source') == 'nexus',  # the ⋯ menu's Endorse
                     'date': m.get('when', 0)})
    return rows


def mark(mod):
    """What a mod's files were checked as (see check_files): the check is stale once this changes. mod: a mod-site
    mod's record, or a Workshop item's staging folder (its time is its download's)."""
    if isinstance(mod, Path):
        return str(mod), mod.stat().st_mtime_ns
    return mod.get('staged'), mod.get('off'), tuple(mod['files']), mod.get('when')


def check_files(game, folder, every=False):
    """Look for the files of a game's mods that changed outside the app (mod_installer.changed_files and
    changed_tree), for the Library's ≠ Changed. Each file costs a look on the drive: unless every (Check files), only
    mod-site mods with at most MANY_FILES files, and no Workshop items. Returns how many mods have changed files."""
    folder, out = Path(folder), {}
    if ID.fullmatch(game):
        rule = item_rule(folder)
        for i, (path, off) in (workshop(folder).items() if every else ()):
            if not off and staged(folder, path):
                out[i] = (mark(path), [c for src, target in placed(folder, i, path, rule)
                                       for c in mod_installer.changed_tree(src, target)])
    else:
        for k, m in mod_installer.installed(folder).items():
            if every or len(m['files']) <= MANY_FILES:
                out[k] = (mark(m), mod_installer.changed_files(folder, m))
    with LOCK:
        CHECKED.setdefault(mod_installer.fkey(folder), {}).update(out)
    return sum(1 for _, changes in out.values() if changes)


def health(game, folder):
    """Check this game: its mods' problems, each with the fixes the Library offers: [{'text', 'fix': [[label, act,
    keys or a page]]}], act: install (Workshop items), on, off, redeploy, again (Reinstall), activate (Turn on in
    game) or open. Every file is checked first, as Check files does."""
    folder, out, steam = Path(folder), [], bool(ID.fullmatch(game))
    check_files(game, folder, every=True)
    rows = workshop_rows(folder) if steam else site_rows(game, folder)
    title, off = {r['key']: r['title'] for r in rows}, {r['key']: r['status'] == 'off' for r in rows}
    if steam:
        with LOCK:
            info = {i: (d.get('title'), d.get('required', [])) for i, d in LIB.items()}
        for i in title:
            for c in info.get(i, (0, []))[1] if not off[i] else ():
                if c not in title:
                    out.append({'text': f"{title[i]} needs {info.get(c, ('',))[0] or f'Item {c}'}, which is not installed.",
                                'fix': [['Install', 'install', [c]]]})
                elif off[c]:
                    out.append({'text': f"{title[i]} needs {title[c]}, which is off.", 'fix': [['Turn on', 'on', [c]]]})
    else:
        mods, source = mod_installer.installed(folder), {r['key']: r['source'] for r in rows}
        for k, m in mods.items():
            needs = [title[p] for p in m.get('required_by', []) if p in mods and not off[p]]
            if off[k] and needs:
                out.append({'text': f"{', '.join(needs)} need{'s' * (len(needs) == 1)} {m['title']}, which is off.",
                            'fix': [['Turn on', 'on', [k]]]})
        pairs = {tuple(sorted((k, o))) for k, m in mods.items() if not off[k]
                 for o in m.get('incompatible', []) if o in mods and not off[o]}
        for a, b in sorted(pairs):
            out.append({'text': f"{title[a]} and {title[b]} do not work together, says one of their authors.",
                        'fix': [[f'Turn off {title[a]}', 'off', [a]], [f'Turn off {title[b]}', 'off', [b]]]})
        for a, b in sorted(twins(mods, folder)):
            out.append({'text': f"{title[a]} ({source[a]}) and {title[b]} ({source[b]}) look like one mod, installed twice.",
                        'fix': [[f'Turn off the one from {source[a]}', 'off', [a]], [f'Turn off the one from {source[b]}', 'off', [b]]]})
        out += [{'text': s['text'], 'fix': [['Open', 'open', s['url']]]} for s in todo(game, folder) if s.get('key') and s.get('url')]
        inst = games.mc_instance(folder) if game.split(':')[0] == 'minecraft' else {}
        for k, m in mods.items() if inst.get('version') and inst.get('loader') else ():  # mods for another Minecraft
            ref = m.get('ref') or {}
            versions = ref.get('game_versions') or ref.get('versions') or []
            loaders = [n for n in ref.get('loaders') or [mod_sources.CF_NAMES.get(ref.get('loader'))] if n in mod_sources.MC_NAMES]
            if not off[k] and versions and loaders and (inst['version'] not in versions or inst['loader'] not in loaders):
                out.append({'text': f"{m['title']} is for {mod_sources.mc_label(versions, loaders)}, this instance is "
                                    f"{mod_sources.mc_label([inst['version']], [inst['loader']])}.",
                            'fix': [['Install the version that fits', 'fit', [k]], ['Turn off', 'off', [k]]]})
    for r in rows:
        if r['status'] in ('changed', 'missing'):
            out.append({'text': f"{r['title']}: {r['notes'][-1]}.",
                        'fix': [['Redeploy', 'redeploy', [r['key']]] if r['redeploy'] else ['Reinstall', 'again', [r['key']]]]})
    states = load_order.states(rule_of(game), folder)
    for k, names in (entries(game, folder)[0].items() if states is not None else ()):
        gone = [n for n in names if not states.get(n.lower())]
        if gone and not off.get(k, True):
            out.append({'text': f"{title[k]}: {', '.join(gone)} {'is' if len(gone) == 1 else 'are'} not on in the game's own "
                                "list of mods.", 'fix': [['Turn on in game', 'activate', [k]]]})
    return out


def twins(mods, folder):
    """Pairs of mods that are on, from two sites, that look like one mod installed twice: the same title, or every
    file of one the same as a file of the other (same size, then same SHA-1)."""
    on = {k: m for k, m in mods.items() if not m.get('off')}
    site = lambda k: k.partition(':')[0]
    by_title, by_size, same = {}, {}, {}
    for k, m in on.items():
        by_title.setdefault(re.sub(r'[^a-z0-9]', '', m['title'].lower()), []).append(k)
        for rel in m['files']:
            try:
                by_size.setdefault(folder.joinpath(*rel.split('/')).stat().st_size, []).append((k, rel))
            except OSError:  # gone: the Library shows it as Missing files
                pass
    pairs = {tuple(sorted((a, b))) for ks in by_title.values() for a in ks for b in ks if site(a) != site(b)}
    for size, group in by_size.items():
        if not size or len({site(k) for k, _ in group}) < 2:
            continue
        sums = {}
        for k, rel in group:
            try:
                with open(folder.joinpath(*rel.split('/')), 'rb') as f:
                    sums.setdefault(hashlib.file_digest(f, 'sha1').digest(), []).append(k)
            except OSError:
                pass
        for ks in sums.values():
            for a in set(ks):
                for b in {b for b in ks if site(b) != site(a)}:
                    same[a, b] = same.get((a, b), 0) + ks.count(a)
    pairs |= {tuple(sorted(ab)) for ab, n in same.items() if n >= len(on[ab[0]]['files'])}
    return pairs


def check_soon(game, folder):
    """check_files in its own thread, so the Library opens meanwhile; then the Library loads again."""
    key = mod_installer.fkey(folder)
    with LOCK:
        if key in CHECKING:
            return
        CHECKING.add(key)

    def run():
        try:
            check_files(game, folder)
        except Exception:
            logging.exception('checking files failed')
        finally:
            with LOCK:
                CHECKING.discard(key)
            changed()
    threading.Thread(target=run, daemon=True).start()


def library(game, fresh=False):
    """What the Library shows for a game (the first one when game is not known): its mods and To do steps. fresh: the
    Library opened the game, so its mods' files are checked again (see check_files)."""
    games = list(SETTINGS['folders'])
    game = game if game in games else games[0] if games else ''
    folder = mods_folder(game) if game else None
    there = bool(folder) and os.path.isdir(folder)
    if there and not ID.fullmatch(game) and (fresh or mod_installer.fkey(folder) not in CHECKED):
        check_soon(game, folder)
    if there and any('pending' in s for s in TODO.get(game, [])):  # the game may have made its list of mods since
        activate(game, folder, {})
    rows = (workshop_rows(folder) if ID.fullmatch(game) else site_rows(game, Path(folder))) if there else []
    kind = rule_of(game).get('activate', {}).get('kind') if game else None
    ts = ts_profile(game) if game else None
    return {'game': game, 'name': game_name(game) if game else '', 'folder': folder or '', 'there': there,
            'rows': rows, 'todo': todo(game, folder if there else None), 'steam': bool(ID.fullmatch(game)),
            'games': [[g, game_name(g)] for g in games], 'profiles': ts_list(game) if ts else SETTINGS['profiles'].get(game, {}),
            'ts': bool(ts), 'profile': ts.name if ts else '',
            'check_on_start': bool(SETTINGS.get('check_on_start')), 'sort': there and kind == 'rimworld',
            'loot': there and kind in ('plugins_txt', 'morrowind_ini') and bool(load_order.loot()),
            'others': other_folders(game) if game else [], 'keep_gb': SETTINGS.get('keep_gb', 0),
            'links': bool(SETTINGS.get('links'))}


def browse_url(game):
    """Where the home page's Browse mods goes for a game (a folder key): its Workshop, or its site."""
    if ID.fullmatch(game):
        return f'https://steamcommunity.com/app/{game}/workshop/'
    site = mod_sources.SITES.get('modrinth' if game.split(':')[0] == 'minecraft' else game.split(':')[0])
    return site['home'] if site else ''


def home():
    """What the home page lists: the games with a mods folder; the games found on this PC that have none yet; and the
    mods installed last (Workshop items by their folder's time, which is the download's; other mods by their record's
    'when')."""
    games, recent, shown = [], [], set()
    for game, folder in list(SETTINGS['folders'].items()):
        there = os.path.isdir(folder)
        if ID.fullmatch(game):
            items = workshop(folder) if there else {}
            with LOCK:
                titles = {i: LIB.get(i, {}).get('title') or f'Item {i}' for i in items}
            for i, (path, _) in items.items():
                try:
                    recent.append((path.stat().st_mtime, titles[i], game))
                except OSError:  # gone since the listing
                    pass
        else:
            items = mod_installer.installed(folder) if there else {}
            recent += [(m['when'], m['title'], game) for m in items.values() if m.get('when')]
        rows = (workshop_rows(folder) if ID.fullmatch(game) else site_rows(game, Path(folder))) if there else []
        games.append({'game': game, 'name': game_name(game), 'folder': folder, 'there': there, 'count': len(items),
                      'browse': browse_url(game), 'problems': sum(r['status'] in PROBLEMS for r in rows)})
        shown.add(os.path.normcase(folder))
    others = []
    for key, rule in json.loads(mod_installer.RULES_FILE.read_text('utf-8')).items():
        game = key.removeprefix('steam:')
        if key in ('_help', 'default') or game in SETTINGS['folders']:
            continue
        for path in found(game):
            if os.path.normcase(path) not in shown:  # Stardew Valley's Nexus and CurseForge rules: one folder
                shown.add(os.path.normcase(path))
                others.append({'game': game, 'name': rule.get('name') or game, 'folder': path})
    names = {g['game']: g['name'] for g in games}
    recent = sorted(recent, reverse=True)[:RECENT]
    return {'games': sorted(games, key=lambda g: g['name'].lower()), 'found': others,
            'recent': [{'title': title, 'game': names[game], 'when': int(when)} for when, title, game in recent]}


def begin_check(game):
    """Mark an update check of game as running, unless one is."""
    with LOCK:
        if CHECK['game']:
            return False
        CHECK.update(game=game, done=0, total=0)
    CHECK_STOP.clear()
    return True


def check_updates(game):
    """Runs in its own thread, after begin_check: the newest version of each of a game's mods, kept for the Library
    (Workshop items in library.json, packages on their record)."""
    folder = Path(mods_folder(game))
    try:
        if ID.fullmatch(game):
            ids = sorted(workshop(folder))
            CHECK['total'] = len(ids)
            for n in range(0, len(ids), 100):  # Steam answers for 100 items per call
                if CHECK_STOP.is_set():
                    break
                get_details(ids[n:n + 100], lookup=())  # it keeps the results in library.json; no pages needed
                CHECK['done'] = min(n + 100, len(ids))
        else:
            mods = {k: m for k, m in mod_installer.installed(folder).items() if m.get('ref')}
            CHECK['total'] = len(mods)
            for k, m in mods.items():
                if CHECK_STOP.is_set():
                    break
                mod_installer.mark(folder, k, latest=look(m['ref']), checked=int(time.time()))
                CHECK['done'] += 1
    except Exception as e:
        logging.exception('update check failed')
        STATUS['notice'] = f'Update check failed: {e}'
    finally:
        CHECK['game'] = ''
        changed()


def look(ref):
    """One mod-site package's update check, as kept on its record: a missing key marks the mod, not the check."""
    try:
        return mod_sources.latest(ref, SETTINGS['keys'])
    except mod_sources.NeedKey as e:
        return {'error': f"Set your {mod_sources.SITES[e.args[0]]['name']} API key to check for updates"}
    except Exception as e:
        logging.exception('update check failed')
        return {'error': f'Update check failed: {e}'}


def check_all():
    """The "check for updates when the app starts" option: every game, one after the other."""
    for game, folder in list(SETTINGS['folders'].items()):
        if os.path.isdir(folder) and begin_check(game):
            check_updates(game)


def again(game, key, rec, ref, reinstall=False, fit=False):
    """Install a mod-site mod again, or its newer version, as a click on its site would. Nexus Mods gives free
    accounts no download links: they get a step to click "Mod manager download" on the mod's page instead.
    A Minecraft instance's mod goes back into that instance; fit: its version for the instance's Minecraft version
    and mod loader. Returns True when the install is queued, False when it became a step."""
    if ref['source'] == 'nexus' and not mod_sources.premium(SETTINGS['keys'].get('nexus')):
        page = rec.get('page') or f"https://www.nexusmods.com/{ref['game']}/mods/{ref['mod']}"
        add_todo(game, [{'text': f"{rec['title']}: click \"Mod manager download\" on its page to "
                                 f"{'install it again' if reinstall else 'update it'}", 'url': page + '?tab=files', 'for': key}])
        return False
    known = {'mc': game} if game.split(':')[0] == 'minecraft' else {}
    inst = games.mc_instance(mods_folder(game)) if fit and known else {}
    if inst.get('version') and inst.get('loader'):
        known['want'] = {'version': inst['version'], 'loader': inst['loader'], 'refit': True}
    web_job(ref, reinstall=key if reinstall else None, **known)
    return True


def turn_items(folder, ids, on):
    """Turn Workshop items off (their links leave the mods folder: see mod_installer.take_out_tree) or back on (linked
    in again: see put_in). An item from before staging moves into staging first."""
    have, failed = workshop(folder), []
    for i in ids:
        path, off = have[i]
        try:
            if on and off:
                home = path if staged(folder, path) else mod_installer.stage_item(folder, i, path, True)
                put_in(folder, i, home)
            elif not on and not off:
                if staged(folder, path):
                    take_out(folder, i, path)
                else:  # not staged yet: into staging it goes, turned off
                    mod_installer.move_to(path, mod_installer.staging_dir(folder) / i)
        except OSError as e:
            failed.append((LIB.get(i, {}).get('title') or f'Item {i}', f'{e} (is the game running?)'))
    return {'asks': [], 'failed': failed}


def turn(game, folder, keys, on, force=False):
    """Turn a game's mods on or off."""
    with LOCK:  # their files are laid out anew: what check_files found is stale
        for k in keys:
            CHECKED.get(mod_installer.fkey(folder), {}).pop(k, None)
    if ID.fullmatch(game):
        r = turn_items(folder, keys, on)
    elif on:
        r = mod_installer.turn_on(folder, keys, force)
    else:
        r = {'asks': [], 'failed': mod_installer.turn_off(folder, keys, game)}
    if rule_of(game).get('activate'):  # the mods that did turn on or off, in the game's own list too
        now, (listed, info) = offs(game, folder), entries(game, folder, keys)
        activate(game, folder, {e: on for k in keys if now.get(k) != on for e in listed.get(k, [])}, info=info)
    changed()
    return r


def read_list(path):
    """A mod list file, checked: anyone could have written it, so every ID, key and page must be one the app knows.
    Returns {'game', 'workshop': [ids], 'mods': [{'key', 'title', 'version', 'ref'}]}; ref None: cannot install."""
    if path.stat().st_size > 1 << 20:
        raise ValueError('it is over 1 MB')
    data = json.loads(path.read_text('utf-8'))
    # 'Workshop Grabber': the app's name before 3.2, in mod lists saved then
    if not isinstance(data, dict) or data.get('app') not in (TITLE, 'Workshop Grabber') or data.get('version') != 1:
        raise ValueError(f'{TITLE} did not save it')
    game, ids, mods = data.get('game'), data.get('workshop') or [], data.get('mods') or []
    if not isinstance(game, str) or not GAME.fullmatch(game):
        raise ValueError('it names no game')
    if not isinstance(ids, list) or not isinstance(mods, list) or len(ids) + len(mods) > 5000:
        raise ValueError('its lists of mods are not lists, or too long')
    if not all(isinstance(i, str) and ID.fullmatch(i) for i in ids) or (ids and not ID.fullmatch(game)):
        raise ValueError('a Workshop ID in it is not a number, or its game is not a Steam game')
    out = []
    for m in mods:
        key = m.get('key') if isinstance(m, dict) else None
        if not isinstance(key, str) or not 0 < len(key) <= 200:
            raise ValueError('a mod in it has no key')
        title, version = m.get('title'), m.get('version')
        out.append({'key': key, 'title': title[:200] if isinstance(title, str) and title else key,
                    'version': version[:100] if isinstance(version, str) else '',
                    'ref': mod_sources.listed(key, m.get('page'), m.get('ref'))})
    return {'game': game, 'workshop': list(dict.fromkeys(ids)), 'mods': out}


def preview(plan):
    """What installing a mod list would do, mod by mod: new, installed, another version installed, turned off,
    or cannot install."""
    game = plan['game']
    folder = mods_folder(game)
    there = bool(folder) and os.path.isdir(folder)
    items = workshop(folder) if there and ID.fullmatch(game) else {}
    have = mod_installer.installed(folder) if there and not ID.fullmatch(game) else {}
    rows = [{'key': i, 'title': LIB.get(i, {}).get('title') or f'Item {i}', 'version': '',
             'state': 'off' if items.get(i, ('', False))[1] else 'installed' if i in items else 'new'} for i in plan['workshop']]
    pack = plan.get('pack')
    if pack and pack['kind'] == 'r2z' and ts_profile(game):  # a profile file goes into a new profile
        have = {}
    rows += [{'key': m['key'], 'title': m['title'], 'version': m['version'],
              'state': 'disabled' if m.get('enabled') is False else 'cannot' if not m['ref']
              else 'off' if have.get(m['key'], {}).get('off')
              else 'installed' if have.get(m['key'], {}).get('version') == m['version']
              else 'other' if m['key'] in have else 'new'} for m in plan['mods']]
    out = {'game': game, 'name': game_name(game), 'rows': rows}
    return {**out, 'pack': pack['name'], 'note': pack_note(game, pack)} if pack else out


def import_file(path, game):
    """A mod list, modpack or profile file, read and shown (preview); IMPORT keeps it for Install all. game: the
    Library's open game, where a pack or profile goes."""
    try:
        if zipfile.is_zipfile(path):
            pack = packs.read(path, SETTINGS['keys'])
            if not pack:
                raise ValueError('it is no modpack or profile file the app knows')
            plan = pack_plan(game, pack, path)
        else:
            plan = read_list(path)
    except mod_sources.NeedKey:
        raise Refused('A CurseForge modpack needs your CurseForge API key: set it in the panel, on a CurseForge page.')
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as e:  # JSON errors are ValueErrors
        raise Refused(f'That file is not a mod list the app can use: {e}.')
    IMPORT.clear()
    IMPORT.update(plan)
    return preview(plan)


def pack_plan(game, pack, path):
    """A modpack or profile file (packs.read) as a mod list plan for game, the Library's open game. Its own files
    (configs) install from a copy of it in downloads\\."""
    if pack['kind'] == 'r2z' and not game.startswith('thunderstore:'):
        raise Refused('That is a profile file: open its Thunderstore game in the Library, and import it there.')
    if pack['kind'] != 'r2z' and game.split(':')[0] != 'minecraft':
        raise Refused('That is a Minecraft modpack: open the instance to put it in, in the Library, and import it there.')
    if not os.path.isdir(mods_folder(game) or ''):
        raise Refused("That game's folder is not there: pick it again in the panel.")
    copy = mod_installer.DOWNLOADS / 'packs' / f'{uuid.uuid4().hex}{path.suffix}'
    copy.parent.mkdir(parents=True, exist_ok=True)
    if copy != path:
        shutil.copy2(path, copy)
    mods = [{'key': m['key'], 'title': m['title'], 'version': m['version'], 'enabled': m['enabled'], 'pkg': m['pkg'],
             'ref': m.get('ref') or (m['pkg'] or {}).get('ref') or {'source': 'pack'}} for m in pack['mods']]
    mods += [{'key': 'missing:' + f, 'title': f, 'version': '', 'enabled': True, 'pkg': None, 'ref': None}
             for f in pack['missing']]  # no download the app may use
    return {'game': game, 'workshop': [], 'mods': mods,
            'pack': {**{k: pack[k] for k in ('kind', 'name', 'mc', 'loader', 'unzip', 'files')}, 'file': str(copy)}}


def pack_note(game, pack):
    """What the Library says above a pack's or profile's mods before they install."""
    if pack['kind'] == 'r2z':
        return f'It goes into a new profile, {free_profile(game, pack["name"])}, used from now on.' if ts_profile(game) else ''
    inst = games.mc_instance(mods_folder(game))
    if pack['mc'] and inst['version'] and (pack['mc'], pack['loader']) != (inst['version'], inst['loader']):
        return (f"This pack is for {mod_sources.mc_label([pack['mc']], [pack['loader']])}, the instance is "
                f"{mod_sources.mc_label([inst['version']], [inst['loader']])}: its mods may not load. Your launcher's own "
                'import makes an instance that fits.')
    return ''


def free_profile(game, name):
    """A Thunderstore profile name like name that the game has no profile of yet."""
    base = re.sub(r'[^\w .()-]+', '', name).strip()[:30] or 'Imported'
    have = {p.lower() for p in ts_list(game)}
    return next(n for n in [base] + [f'{base} ({i})' for i in range(2, 1000)] if n.lower() not in have)


def import_pack(plan):
    """Install a pack or profile (lib_import_go). A modpack: one job with the mods that are new or another version
    (Modrinth's and CurseForge's checked against the pack's hashes) and its own files. A profile file: a new
    profile, one install per mod that is on in it (Thunderstore adds what each requires), and its config files."""
    game, pack = plan['game'], plan['pack']
    states = {r['key']: r['state'] for r in preview(plan)['rows']}
    mods = [m for m in plan['mods'] if states.get(m['key']) in ('new', 'other')]
    own = [{'key': 'pack:' + mod_installer.safe(pack['name']), 'title': f"{pack['name']}: its own files", 'version': '',
            'path': pack['file'], 'filename': Path(pack['file']).name, 'unzip': pack['unzip']}] if pack['files'] else []
    if pack['kind'] == 'r2z':
        if ts_profile(game):
            ts_switch(game, 'save', free_profile(game, pack['name']))
        for m in mods:
            web_job({**m['ref'], 'community': game.partition(':')[2]})
        pkgs, site = own, 'thunderstore'
    else:
        pkgs, site = [m['pkg'] for m in mods] + own, 'modrinth' if pack['kind'] == 'mrpack' else 'curseforge'
    if pkgs:
        ready = {'game': game, 'game_name': game_name(game), 'title': pack['name'], 'packages': pkgs, 'steps': []}
        web_job({'source': site}, plan=ready, title=pack['name'], game=game, items=[p['key'] for p in pkgs])
    changed()
    return {'ok': True, 'steps': 0}


def export_mrpack(game, folder, path):
    """A Minecraft instance's mods that are on, as a .mrpack: Modrinth's by their version (Modrinth gives the hashes);
    CurseForge's files in overrides\\ when their author allows it (CurseForge says, with the user's key), and an
    imported pack's own files; the rest are listed as missing."""
    inst = games.mc_instance(folder)
    if not inst['version'] or inst['loader'] and not inst['loader_version']:
        raise Refused("The app cannot tell this instance's Minecraft version and mod loader: export a mod list instead.")
    mods = {k: m for k, m in mod_installer.installed(folder).items() if not m.get('off')}
    mr = {k: m for k, m in mods.items() if (m.get('ref') or {}).get('source') == 'modrinth' and m['ref'].get('version')}
    cf = {k: m for k, m in mods.items() if k not in mr and (m.get('ref') or {}).get('source') == 'curseforge'}
    files, extra, missing, key = [], [], [], SETTINGS['keys'].get('curseforge')
    try:
        ids = urllib.parse.quote(json.dumps(sorted({m['ref']['version'] for m in mr.values()})))
        got = {v['id']: v for v in mod_sources.api(f'{mod_sources.MR}/versions?ids={ids}')} if mr else {}
        allowed = {str(d['id']) for d in mod_sources.api(f'{mod_sources.CF}/mods', {'x-api-key': key}, {
            'modIds': [int(m['ref']['mod']) for m in cf.values()]})['data'] if d.get('allowModDistribution')} if cf and key else set()
    except OSError as e:
        raise Refused(f'Modrinth or CurseForge did not answer: {e}. Try again.')
    for k, m in sorted(mods.items(), key=lambda km: km[1]['title'].lower()):
        v = got.get((m.get('ref') or {}).get('version')) if k in mr else None
        f = next((f for f in v['files'] if f.get('primary')), v['files'][0]) if v and v.get('files') else None
        if f:
            files.append({'path': m['files'][0] if len(m['files']) == 1 else f"mods/{f['filename']}",
                          'hashes': {a: f['hashes'][a] for a in ('sha1', 'sha512')}, 'downloads': [f['url']],
                          'fileSize': f.get('size') or 0})
        elif k.startswith('pack:') or k in cf and m['ref'].get('mod') in allowed:
            extra += [(folder.joinpath(*r.split('/')), r) for r in m['files'] if folder.joinpath(*r.split('/')).is_file()]
        else:
            missing.append(m['title'])
    packs.mrpack(path, game_name(game).removeprefix('Minecraft: '), inst['version'], inst['loader'], inst['loader_version'],
                 files, extra)
    return {'ok': True, 'count': len(mods) - len(missing), 'missing': missing}


def r2z_bytes(game, folder):
    """A Thunderstore game's mods (on and off) and its BepInEx config files, as an .r2z file's bytes, and how many mods."""
    mods = [(k.partition(':')[2], m['version'], not m.get('off'))
            for k, m in sorted(mod_installer.installed(folder).items()) if k.startswith('thunderstore:')]
    name = (SETTINGS.get('ts', {}).get(game) or {}).get('profile') or 'Default'
    return packs.r2z(name, mods, Path(folder) / 'BepInEx' / 'config'), len(mods)


# ---- API for the page script (window.pywebview.api.*) ----

def on_steam():
    return on_site() == 'steam'


def on_site():
    """The window shows one of the mod sites (Steam too) or the home page: only their pages' calls change settings or
    jobs."""
    url = WINDOW.get_current_url() or ''
    return 'home' if url.startswith(f'https://{HOME_HOST}/') else mod_sources.site_of(url)


class Api:
    def subscribe(self, item, app, required=None):
        """A Download click. required: the ids in the item page's Required items box (the page's own item only), so
        a download without a key needs no second look at the page."""
        item, app = str(item), str(app)
        if not (on_steam() and ID.fullmatch(item) and ID.fullmatch(app)):
            return {'error': 'Downloads can only start from a Steam Workshop page.'}
        if app not in SETTINGS['folders'] and not found(app) and not self.change_folder(app):
            return {'cancelled': True}  # found folders: the job asks in the panel, with Use this
        req = [str(i) for i in required][:200] if isinstance(required, list) else None
        queue_items(app, [item], required={item: req} if req is not None and all(ID.fullmatch(i) for i in req) else None)
        return {'ok': True}

    def change_folder(self, app):
        """Pick the folder of a game (app: its folder key). Mod-site installs waiting for it go on."""
        app = str(app)
        if not GAME.fullmatch(app):
            return None
        picked = WINDOW.create_file_dialog(webview.FileDialog.FOLDER, directory=SETTINGS['folders'].get(app, ''))
        path = picked if isinstance(picked, str) else picked[0] if picked else None
        if path and (any(Path(path).resolve().is_relative_to(d) for d in (
                STEAMCMD.parent, DEPOTDOWNLOADER.parent, mod_installer.DOWNLOADS, mod_installer.BACKUPS, mod_installer.OFF,
                mod_installer.STAGING, mod_installer.MODPACKS, mod_installer.KEPT, PROFILES))
                or any(part.lower().endswith(('.wsg-off', '.wsg-staging')) for part in Path(path).parts)):
            STATUS['notice'] = ("Pick a folder outside the app's steamcmd, depotdownloader, downloads, backups, off, staging, "
                                'modpacks, kept and profiles folders, and outside the folders it keeps mods in (.wsg-staging, '
                                '.wsg-off): the app changes those.')
            return None
        if path:
            set_folder(app, path)
        return path

    def open_folder(self, app):
        path = SETTINGS['folders'].get(str(app))
        if path and os.path.isdir(path):
            os.startfile(path)

    def use_folder(self, app, path):
        """Use a folder the app found on this PC (the panel's Use this)."""
        app, path = str(app), str(path)
        if not on_site() or not GAME.fullmatch(app) or path not in found(app):
            return {'error': 'That folder is not there any more: pick it with Pick folder….'}
        set_folder(app, path)
        return {'ok': True}

    def paste(self, text):
        """Install from pasted lines: Workshop IDs and links queue Steam downloads (one job per game), other mod
        sites' links install as a click on the site does. Returns what went in, and the lines the app cannot use."""
        if not on_site():
            return {'error': 'Paste links on a mod site page.'}
        ids, refs, bad = [], [], []
        for line in [s.strip() for s in str(text).splitlines() if s.strip()][:500]:
            m = WORKSHOP_LINK.match(line)
            ref = None if m or ID.fullmatch(line) else mod_sources.find(line) or mod_sources.match(mod_sources.PAGES, line)
            if m or ID.fullmatch(line):
                ids.append(m[1] if m else line)
            elif ref:
                refs.append(ref)
            else:
                bad.append(line[:200])
        by_game = {}
        if ids:
            info = get_details(list(dict.fromkeys(ids)), lookup=())  # which game each item is for
            for i in dict.fromkeys(ids):
                app = str(info.get(i, {}).get('consumer_appid') or '')
                if info.get(i, {}).get('result') == 1 and ID.fullmatch(app):
                    by_game.setdefault(app, []).append(i)
                else:
                    bad.append(i)
        for app, group in by_game.items():
            queue_items(app, group, title=f'Pasted: {len(group)} items' if len(group) > 1 else '')
        for ref in refs:
            web_job(ref)
        return {'ok': True, 'steam': sum(map(len, by_game.values())), 'sites': len(refs), 'bad': bad}

    def open_kept(self):
        """Show the modpacks folder: the files a launcher did not take (a step's Open folder button)."""
        if on_site() and mod_installer.MODPACKS.is_dir():
            os.startfile(mod_installer.MODPACKS)

    def set_key(self, key, source='steam'):
        """Save an API key, once its site has taken it: a mistyped key fails here, not in the middle of an install.
        A site that does not answer: the key is saved, unchecked."""
        key, source = str(key).strip(), str(source)
        if not on_site():
            return {'error': 'Set keys from a mod site page.'}
        if source == 'steam':
            if not API_KEY.fullmatch(key):
                return {'error': 'A Steam Web API key is 32 letters and digits (0-9, A-F).'}
        elif 'key' in mod_sources.SITES.get(source, {}):
            if not SITE_KEY.fullmatch(key):
                return {'error': 'That is not an API key: copy the whole key, without spaces.'}
        else:
            return {'error': 'That site needs no key.'}
        name, note = 'Steam' if source == 'steam' else mod_sources.SITES[source]['name'], ''
        try:
            mod_sources.check_key(source, key)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return {'error': f'{name} says this key is wrong. Copy the whole key again.'}
            note = f'Saved, but not checked: {name} answered with an error ({e.code}).'
        except OSError:
            note = f'Saved, but not checked: {name} did not answer.'
        if source == 'steam':
            SETTINGS['api_key'] = key  # stays on this PC; status() only reports whether one is set
        else:
            SETTINGS['keys'][source] = key  # same: never sent back to the page
        save_settings()
        retry(lambda j: j['state'] == 'key' and j['source'] == source)
        return {'ok': True, 'note': note}

    def answer(self, job_id, reply):
        """The user's answer to a job's question: 'cancel', 'yes' (download despite too little free space, install
        despite a clash), or {'n': step number, 'picks': [[plugin numbers] per group]} for a step of a mod's
        installer."""
        if not on_site():
            return {'error': 'Answer from a mod site page.'}
        with LOCK:
            job = next((j for j in JOBS if j['id'] == job_id), None)
        ask = job and job.get('ask')
        if not ask:
            return {'error': 'That install is not waiting for an answer.'}
        if reply == 'cancel':
            update(job, state='cancelled', ask=None, msg='Cancelled')
            mod_installer.forget(job)
            for i in job['items'] if job['source'] == 'steam' else ():
                if ITEMS[i]['state'] == 'queued':
                    set_item(i, state='cancelled')
            return {'ok': True}
        if ask['kind'] == 'space' and reply == 'yes':
            update(job, room_ok=True, state='queued', ask=None)
            (QUEUE if job['source'] == 'steam' else WEB_QUEUE).put(job)
            return {'ok': True}
        if ask['kind'] == 'clash' and reply == 'yes':
            update(job, force=ask['pkg'])
        elif ask['kind'] == 'fit' and reply in ('yes', 'anyway'):  # the file that fits the instance, or the one clicked
            update(job, want={**job['want'], 'refit': True} if reply == 'yes' else None)
        elif ask['kind'] == 'choose' and isinstance(reply, dict) and reply.get('n') == ask['step']['n']:
            try:
                step = mod_installer.fomod_answer(job['fomod'][ask['pkg']], reply.get('picks'))
            except ValueError as e:
                return {'error': str(e)}
            if step:
                update(job, ask={**ask, 'step': step})
                return {'ok': True}
        else:
            return {'error': 'That answer does not fit the question.'}
        retry(lambda j: j is job)
        return {'ok': True}

    def login(self, account):
        if not on_steam() or not ACCOUNT.fullmatch(str(account)):
            return {'error': 'Enter your Steam account name: letters, numbers and _ only.'}
        if not LOGIN_IDLE.is_set():
            return {'error': 'A Steam login is already open: finish it in the SteamCMD window.'}
        LOGIN_IDLE.clear()  # downloads wait until the login is done
        threading.Thread(target=run_login, args=(str(account),), daemon=True).start()
        return {'ok': True}

    def status(self, ids, app, url='', name=''):
        """What the panel shows. app: the Steam app of the page, if any; url: the page, for the other sites; name: the
        game's name on a Steam page, for the Library."""
        take_incoming()  # links from the browser: the panel shows their jobs at once
        ids = [str(i) for i in ids if ID.fullmatch(str(i))][:2000]
        steam_app = str(app) if ID.fullmatch(str(app or '')) else ''
        app, game_name = steam_app or mod_sources.page_game(str(url)) or '', ''
        if app == 'minecraft' and SETTINGS.get('mc') in SETTINGS['folders']:  # the Minecraft instance picked last
            app = SETTINGS['mc']
        site = mod_sources.site_of(str(url))
        with LOCK:
            items = {i: ITEMS[i]['state'] for i in ids if i in ITEMS}
            items.update({j['roots'][0]: j['state'] for j in JOBS  # a clicked button shows its job
                          if len(j.get('roots', ())) == 1 and j['roots'][0] in ids})
            jobs = [job_view(j) for j in JOBS[-12:]][::-1]
            if not app and site:  # a page that does not name its game (GameBanana): the game last installed from there
                app, game_name = next(((j['game'], j['plan']['game_name']) for j in reversed(JOBS)
                                       if j['source'] == site and j.get('plan')), ('', ''))
        folder, count = mods_folder(app), 0
        if folder and os.path.isdir(folder):
            if steam_app:
                have = workshop(folder)  # one look at the folder, not one per id: a page can send 2000
                for i in ids:
                    if items.get(i, 'done') == 'done':  # the folder says if it is there still, or turned off
                        if i in have:
                            items[i] = 'off' if have[i][1] else 'done'
                        else:
                            items.pop(i, None)
                count = len(have)
            else:
                count = len(mod_installer.installed(folder))
        name = str(name or '').strip()[:100]
        if steam_app and name and SETTINGS['names'].get(steam_app) != name and on_steam():
            SETTINGS['names'][steam_app] = name
            save_settings()
        return {'app': app, 'game_name': game_name, 'folder': folder, 'items': items, 'jobs': jobs, 'user': SETTINGS['user'],
                'has_key': bool(SETTINGS['api_key']), 'site': site, 'key': key_info(site),
                'sites': [[s['name'], s['home']] for s in mod_sources.SITES.values()],
                'tool': STATUS['tool'], 'notice': STATUS['notice'], 'hooked': STATUS['hooked'], 'needs_login': any(j['state'] == 'login' for j in jobs),
                'lib': STATUS['lib'], 'check': dict(CHECK) if CHECK['game'] else None, 'count': count,
                'pin': bool(SETTINGS.get('pin')),
                'found': found(app) if app and not folder and GAME.fullmatch(app) else []}

    # ---- the Library: its calls carry the token (see guarded); game is a folder key, keys are mods' keys ----

    @guarded
    def lib_library(self, game='', fresh=False):
        return library(str(game), bool(fresh))

    @guarded
    def lib_home(self):
        return home()

    @guarded
    def lib_check(self, game):
        game, _ = folder_of(game)
        if not begin_check(game):
            raise Refused('An update check is running already.')
        threading.Thread(target=check_updates, args=(game,), daemon=True).start()
        changed()
        return {'ok': True}

    @guarded
    def lib_stop(self):
        CHECK_STOP.set()
        return {'ok': True}

    @guarded
    def lib_update(self, game, keys):
        """Install the newer versions the update check found. Turned-off mods are skipped: an update would turn
        them on."""
        game, folder = folder_of(game)
        keys, off = chosen(game, folder, keys), offs(game, folder)
        skipped, keys, steps = sum(off[k] for k in keys), [k for k in keys if not off[k]], 0
        if not keys:
            pass
        elif ID.fullmatch(game):
            queue_items(game, keys, title=f'Update {len(keys)} items' if len(keys) > 1 else '')
        else:
            mods = mod_installer.installed(folder)
            for k in keys:
                ref = (mods[k].get('latest') or {}).get('ref')
                if ref:
                    steps += not again(game, k, mods[k], ref)
        changed()
        return {'steps': steps, 'skipped': skipped}

    @guarded
    def lib_endorse(self, game, key):
        """Endorse a Nexus Mods mod with the user's Nexus Mods key: credit for its author (the ⋯ menu)."""
        game, folder = folder_of(game)
        key = chosen(game, folder, [key])[0]
        rec = {} if ID.fullmatch(game) else mod_installer.installed(folder).get(key, {})
        ref = rec.get('ref') or {}
        if ref.get('source') != 'nexus':
            raise Refused('Only Nexus Mods mods can be endorsed from here.')
        if not SETTINGS['keys'].get('nexus'):
            raise Refused('Endorsing needs your Nexus Mods API key: set it in the panel on a Nexus Mods page.')
        try:
            return {'status': mod_sources.endorse(ref, rec.get('version') or '', SETTINGS['keys']['nexus'])}
        except RuntimeError as e:
            raise Refused(str(e)) from None
        except OSError:
            raise Refused('Nexus Mods did not answer. Check the connection and try again.') from None

    @guarded
    def lib_reinstall(self, game, key, fit=False):
        """Download a mod again and put it in place: for files that went missing or were changed. fit: a Minecraft
        mod's version for its instance (Check this game)."""
        game, folder = folder_of(game)
        key = chosen(game, folder, [key])[0]
        if ID.fullmatch(game):
            queue_items(game, [key], again=[key])
            changed()
            return {'steps': 0}
        rec = mod_installer.installed(folder)[key]
        if not rec.get('ref'):  # installed before the app kept where mods came from, or from a download
            if not rec.get('page'):
                raise Refused('The app does not know where this mod came from: download it again from its site.')
            add_todo(game, [{'text': f"{rec['title']}: click its download button on its page to install it again",
                             'url': rec['page'], 'for': key}])
            return {'steps': 1}
        steps = not again(game, key, rec, rec['ref'], reinstall=True, fit=bool(fit))
        changed()
        return {'steps': int(steps)}

    @guarded
    def lib_remove(self, game, keys):
        """Remove mods: they go to the Recycle Bin, and the game files a mod-site mod replaced come back."""
        game, folder = folder_of(game)
        keys = chosen(game, folder, keys)
        if busy(game):
            raise Refused(WAIT)
        listed = entries(game, folder, keys)[0]  # what they put in the game's own list, read before they go
        if ID.fullmatch(game):
            have, failed = workshop(folder), {}
            for i in keys:  # a staged item's links leave the mods folder first; then its files go to the Recycle Bin
                path, off = have[i]
                if staged(folder, path) and not off:
                    try:
                        take_out(folder, i, path)
                    except OSError as e:
                        failed[path] = f'{e} (is the game running?)'
            failed.update(mod_installer.recycle([have[i][0] for i in keys if have[i][0] not in failed]))
            gone = [i for i in keys if have[i][0] not in failed]
            out = {'removed': len(gone), 'restored': 0,
                   'failed': [[LIB.get(i, {}).get('title') or f'Item {i}', failed[have[i][0]]]
                              for i in keys if have[i][0] in failed]}
            with LOCK:
                for i in gone:
                    LIB.pop(i, None)
                write_json(LIBRARY_FILE, LIB)
        else:
            out = mod_installer.remove(folder, keys)
            left = mod_installer.installed(folder)
            gone = [k for k in keys if k not in left]
            out['failed'] = [list(f) for f in out['failed']]
        with LOCK:  # steps for mods that are gone
            if any(s.get('for') in gone for s in TODO.get(game, [])):
                TODO[game] = [s for s in TODO[game] if s.get('for') not in gone]
                write_json(TODO_FILE, TODO)
        activate(game, folder, {}, unlisted(game, folder, {e for k in gone for e in listed.get(k, [])}))
        changed()
        return out

    @guarded
    def lib_turn(self, game, keys, on, force=False):
        """Turn mods on or off. Turning on asks first when a mod clashes with one that is on, unless force."""
        game, folder = folder_of(game)
        keys = chosen(game, folder, keys)
        if busy(game):
            raise Refused(WAIT)
        r = turn(game, folder, keys, bool(on), bool(force))
        return {'asks': r['asks'], 'failed': [list(f) for f in r['failed']]}

    @guarded
    def lib_show(self, game, key):
        """Show a mod's files in File Explorer."""
        game, folder = folder_of(game)
        key = chosen(game, folder, [key])[0]
        if ID.fullmatch(game):
            path, off = workshop(folder)[key]
            os.startfile(path if off else next((t for _, t in placed(folder, key, path) if t.is_dir()), path))
            return {'ok': True}
        rec = mod_installer.installed(folder)[key]
        where = [mod_installer.parked(folder, key, rec, f) if rec.get('off') else folder.joinpath(*f.split('/'))
                 for f in rec['files']]
        path = next((p for p in where if p.exists()), None)
        if not path:
            raise Refused('Its files are not there any more: Reinstall puts them back.')
        subprocess.Popen(f'explorer /select,"{path}"')  # a path from installed.json: Windows names have no "
        return {'ok': True}

    @guarded
    def lib_clashes(self, game, key):
        """The files a mod shares with other mods that are on, and whose version the game uses."""
        game, folder = folder_of(game)
        key = chosen(game, folder, [key])[0]
        mods = mod_installer.installed(folder)
        return {'files': [{'other': o, 'title': mods[o]['title'], 'rel': rel, 'winner': w}
                          for w, l, rel in mod_installer.shared(mods) if key in (w, l) for o in [l if w == key else w]]}

    @guarded
    def lib_prefer(self, game, key, other, rels=None):
        """Use one mod's version of the files it shares with another (rels: only those) in place of the other's."""
        game, folder = folder_of(game)
        pair = chosen(game, folder, [key, other])
        mods = mod_installer.installed(folder)
        if ID.fullmatch(game) or len(pair) != 2 or any(mods[k].get('off') or not mods[k].get('staged') for k in pair):
            raise Refused('Both mods must be on, and kept in their staging folders: turn them on first.')
        if busy(game):
            raise Refused(WAIT)
        n = mod_installer.prefer(folder, *pair, [str(r) for r in rels][:5000] if isinstance(rels, list) else None)
        changed()
        return {'files': n}

    @guarded
    def lib_sort(self, game):
        """Sort: RimWorld's list of active mods, by what each mod's About.xml asks (see load_order.rimworld_sort)."""
        game, folder = folder_of(game)
        rule = rule_of(game)
        if rule.get('activate', {}).get('kind') != 'rimworld':
            raise Refused("The app sorts RimWorld's list of mods only: for the other games, use LOOT or the game's own.")
        with LIST_LOCK:
            moved, loop, why = load_order.sort_rimworld(rule, folder)
        if why:
            raise Refused(f'Could not sort: {why}.')
        return {'moved': moved, 'loop': loop}

    @guarded
    def lib_loot(self, game):
        """Open LOOT, which sorts the Bethesda games' plugins."""
        exe = load_order.loot()
        if not exe:
            raise Refused('LOOT is not installed: it is at loot.github.io.')
        subprocess.Popen([str(exe)], cwd=exe.parent)
        return {'ok': True}

    @guarded
    def lib_check_files(self, game):
        """Check files: every file of a game's mods against its staging folder, Workshop items too."""
        game, folder = folder_of(game)
        n = check_files(game, folder, every=True)
        changed()
        return {'changed': n}

    @guarded
    def lib_health(self, game):
        """Check this game: its mods' problems and their fixes (see health)."""
        game, folder = folder_of(game)
        if busy(game):
            raise Refused(WAIT)
        problems = health(game, folder)
        changed()
        return {'problems': problems}

    @guarded
    def lib_activate(self, game, keys):
        """Turn on in game: the mods' entries go on in the game's own list of active mods (see activate)."""
        game, folder = folder_of(game)
        keys = chosen(game, folder, keys)
        listed, info = entries(game, folder, keys)
        activate(game, folder, {e: True for k in keys for e in listed.get(k, [])}, info=info)
        changed()
        return {'ok': True}

    @guarded
    def lib_install(self, game, ids):
        """Install Workshop items a game's mods need (Check this game's Install)."""
        game, _ = folder_of(game)
        ids = [str(i) for i in ids][:200] if isinstance(ids, list) else []
        if not ID.fullmatch(game) or not ids or not all(ID.fullmatch(i) for i in ids):
            raise Refused('Only Workshop items install from here.')
        queue_items(game, ids, title=f'Needed: {len(ids)} items' if len(ids) > 1 else '')
        changed()
        return {'ok': True}

    @guarded
    def lib_redeploy(self, game, key):
        """Redeploy: put a mod's own files back from its staging folder. Those that changed outside the app go to the
        Recycle Bin first."""
        game, folder = folder_of(game)
        key = chosen(game, folder, [key])[0]
        if busy(game):
            raise Refused(WAIT)
        if ID.fullmatch(game):
            path, off = workshop(folder)[key]
            if off or not staged(folder, path):
                raise Refused('Only a mod that is on, and kept in its staging folder, can be redeployed: Reinstall puts '
                              'its files back.')
            parts = placed(folder, key, path)
            n = sum(len(mod_installer.changed_tree(src, target)) for src, target in parts)
            for src, target in parts:
                if os.path.lexists(target):
                    mod_installer.take_out_tree(src, target)  # changed files to the Recycle Bin, added ones kept
            put_in(folder, key, path)
        else:
            rec = mod_installer.installed(folder)[key]
            if rec.get('off') or not rec.get('staged'):
                raise Refused('Only a mod that is on, and kept in its staging folder, can be redeployed: Reinstall puts '
                              'its files back.')
            n = mod_installer.redeploy(folder, key)
        with LOCK:
            CHECKED.get(mod_installer.fkey(folder), {}).pop(key, None)
        changed()
        return {'files': n}

    @guarded
    def lib_todo_done(self, game, text):
        game, text = str(game), str(text)
        with LOCK:
            if any(s['text'] == text for s in TODO.get(game, [])):
                TODO[game] = [s for s in TODO[game] if s['text'] != text]
                write_json(TODO_FILE, TODO)
        changed()
        return {'ok': True}

    @guarded
    def lib_option(self, name, value):
        """The Library's settings: check_on_start (check for updates when the app starts), keep_gb (Keep downloaded
        files: how many GB of them, 0 for none), links (Open mod manager links from my browser: register_links), pin
        (the panel opens full on every page, not as a pill)."""
        if name in ('check_on_start', 'pin'):
            SETTINGS[name] = bool(value)
        elif name == 'links':
            try:
                register_links(bool(value))
            except OSError as e:
                raise Refused(f'Windows did not let the app change which program opens these links: {e}')
        elif name == 'keep_gb' and value in KEEP_GB:
            SETTINGS['keep_gb'] = value
            mod_installer.KEEP_BYTES = value * 10 ** 9
            mod_installer.trim_kept(mod_installer.KEEP_BYTES)  # lowered, or off: the oldest go now
        else:
            raise Refused('There is no such option.')
        save_settings()
        return {'ok': True}

    @guarded
    def lib_play(self, game, vanilla=False):
        """Start a game (Play), or Minecraft's launcher: see games.play_command. vanilla: a Thunderstore game without
        its mods (Play vanilla)."""
        game = str(game)
        if not GAME.fullmatch(game):
            raise Refused('Pick a game first.')
        ts = SETTINGS.get('ts', {}).get(game)
        rule = rule_of(game) if not ts else {'steam': ts['steam']} if ts.get('steam') else {'exe': ts.get('exe', '')}
        cmd = games.play_command(rule, SETTINGS['folders'].get(game), game if ID.fullmatch(game) else '',
                                 launch_args(game, bool(vanilla)))
        if not cmd:
            raise Refused(f'The app did not find how to start {game_name(game)} on this PC: start it the usual way.')
        subprocess.Popen(cmd, cwd=str(Path(cmd[0]).parent), creationflags=subprocess.DETACHED_PROCESS)
        return {'ok': True}

    @guarded
    def lib_debug(self):
        """Facts for someone helping with a problem, for the clipboard: see debug_info."""
        return {'text': debug_info()}

    @guarded
    def lib_backups(self, game, action='', rels=()):
        """The game files mods overwrote, kept in backups: listed, put back ('restore': the file a mod put there goes
        to the Recycle Bin) or sent to the Recycle Bin ('recycle'). rels come from the page: only listed ones count."""
        game, folder = folder_of(game)
        if ID.fullmatch(game):  # Workshop items go in folders of their own: they overwrite no game files
            return {'rows': [], 'folder': '', 'failed': []}
        failed = []
        if action:
            have = {b['rel'] for b in mod_installer.backups(folder)}
            rels = list(dict.fromkeys(str(r) for r in rels))[:5000] if isinstance(rels, list) else []
            if not rels or any(r not in have for r in rels):
                raise Refused('Some of those files are not in the backups any more. The list shows them again now.')
            if busy(game):
                raise Refused(WAIT)
            if action == 'restore':
                failed = mod_installer.restore_backups(folder, rels)
            elif action == 'recycle':
                failed = mod_installer.recycle_backups(folder, rels)
            else:
                raise Refused('There is no such action.')
            changed()
        mods = mod_installer.installed(folder)
        rows = [{**b, 'owner': mods[b['owner']]['title'] if b['owner'] in mods else ''}
                for b in mod_installer.backups(folder)]
        return {'rows': rows, 'folder': str(mod_installer.backup_dir(folder)), 'failed': [list(f) for f in failed]}

    @guarded
    def lib_export(self, game, kind='list'):
        """Save a game's mods that are on as a mod list file: Import list installs the same mods on another PC. kind
        'mrpack': a Minecraft instance's as a Modrinth modpack; 'r2z': a Thunderstore game's as an r2modman profile."""
        game, folder = folder_of(game)
        name = re.sub(r'[^\w .()-]+', '', game_name(game).removeprefix('Minecraft: ')).strip() or 'Mods'
        how = {'list': (f'{name} mod list.json', 'Mod list (*.json)', True),
               'mrpack': (f'{name}.mrpack', 'Modrinth modpack (*.mrpack)', game.split(':')[0] == 'minecraft'),
               'r2z': (f'{name}.r2z', 'r2modman profile (*.r2z)', game.startswith('thunderstore:'))}.get(str(kind))
        if not how or not how[2]:
            raise Refused('That kind of file is not for this game.')
        picked = WINDOW.create_file_dialog(webview.FileDialog.SAVE, save_filename=how[0], file_types=(how[1],))
        path = picked if isinstance(picked, str) else picked[0] if picked else None
        if not path:
            return {'cancelled': True}
        if kind == 'mrpack':
            return {**export_mrpack(game, folder, Path(path)), 'path': str(path)}
        if kind == 'r2z':
            data, count = r2z_bytes(game, folder)
            Path(path).write_bytes(data)
            return {'ok': True, 'count': count, 'path': str(path)}
        on = sorted(k for k, off in offs(game, folder).items() if not off)
        mods = {} if ID.fullmatch(game) else mod_installer.installed(folder)
        data = {'app': TITLE, 'version': 1, 'game': game, 'name': game_name(game),
                'workshop': on if ID.fullmatch(game) else [],
                'mods': [{'key': k, 'title': mods[k]['title'], 'version': mods[k]['version'],
                          'source': mod_sources.SITES.get(k.partition(':')[0], {}).get('name', 'Other'),
                          'page': mods[k].get('page') or '', 'ref': mods[k].get('ref')} for k in on if k in mods]}
        Path(path).write_text(json.dumps(data, indent=1), 'utf-8')
        return {'ok': True, 'count': len(on), 'path': str(path)}

    @guarded
    def lib_import(self, game=''):
        """Pick a mod list file, a modpack (.mrpack, CurseForge's zip) or a profile file (.r2z, from r2modman or
        Gale), and show what installing it would do. A pack or profile goes into game, the Library's open game."""
        picked = WINDOW.create_file_dialog(webview.FileDialog.OPEN, file_types=(
            'Mod lists, modpacks and profiles (*.json;*.mrpack;*.zip;*.r2z)', 'All files (*.*)'))
        path = picked if isinstance(picked, str) else picked[0] if picked else None
        if not path:
            return {'cancelled': True}
        return import_file(Path(path), str(game))

    @guarded
    def lib_import_code(self, game, code):
        """A Thunderstore profile code (r2modman's and Gale's Share): its profile, shown as a file's (lib_import)."""
        code = str(code).strip()
        if not packs.CODE.fullmatch(code):
            raise Refused('A profile code is letters, digits and dashes, as r2modman and Gale show it.')
        try:
            data = packs.fetch_code(code)
        except urllib.error.HTTPError as e:
            raise Refused('Thunderstore has no profile with that code: it may have expired, or have a typo.'
                          if e.code == 404 else f'Thunderstore said: {e.code} {e.reason}.')
        except (OSError, ValueError) as e:
            raise Refused(f'Could not get that profile from Thunderstore: {e}.')
        path = mod_installer.DOWNLOADS / 'packs' / f'{uuid.uuid4().hex}.r2z'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return import_file(path, str(game))

    @guarded
    def lib_share_code(self, game):
        """Share a Thunderstore game's mods (and BepInEx's config files) as a profile code, which r2modman and Gale
        import. The profile goes to Thunderstore's servers."""
        game, folder = folder_of(game)
        if not game.startswith('thunderstore:'):
            raise Refused('Profile codes are for Thunderstore games.')
        data, count = r2z_bytes(game, folder)
        if not count:
            raise Refused('This game has no Thunderstore mods to share.')
        try:
            return {'code': packs.share(data), 'count': count}
        except (OSError, ValueError) as e:
            raise Refused(f'Thunderstore did not make a code: {e}.')

    @guarded
    def lib_import_go(self):
        """Install the mod list shown: its mods that are not installed, or are another version."""
        plan = dict(IMPORT)
        IMPORT.clear()
        if not plan:
            raise Refused('Pick the mod list again.')
        if plan.get('pack'):
            return import_pack(plan)
        game, rows, steps = plan['game'], preview(plan)['rows'], 0
        ids = [r['key'] for r in rows[:len(plan['workshop'])] if r['state'] == 'new']
        if ids:
            if game not in SETTINGS['folders'] and not self.change_folder(game):
                return {'cancelled': True}
            queue_items(game, ids, title=f"Mod list: {len(ids)} item{'s' if len(ids) > 1 else ''}")
        mods = {m['key']: m for m in plan['mods']}
        for r in rows[len(plan['workshop']):]:
            if r['state'] in ('new', 'other'):
                steps += not again(game, r['key'], mods[r['key']], mods[r['key']]['ref'])
        changed()
        return {'ok': True, 'steps': steps}

    @functools.partial(guarded, lock=contextlib.nullcontext())
    def lib_find(self, game, query):
        """Find mods: query on the mod sites that have this game (mod_sources.search), with the mods installed
        already marked. A Minecraft instance gets the mods for its version and loader only."""
        game, query = str(game), ' '.join(str(query).split())[:100]
        if not GAME.fullmatch(game):
            raise Refused('Pick a game first.')
        if len(query) < 2:
            raise Refused('Type two letters or more to search.')
        folder = mods_folder(game)
        there = bool(folder) and os.path.isdir(folder)
        inst = games.mc_instance(folder) if there and game.split(':')[0] == 'minecraft' else {}
        want = {'version': inst['version'], 'loader': inst['loader']} if inst.get('version') and inst.get('loader') else None
        groups = mod_sources.search(query, game, game_name(game), SETTINGS['keys'], want)
        have = mod_installer.installed(folder) if there and not ID.fullmatch(game) else {}
        FINDS.clear()
        for g in groups:
            g['name'] = mod_sources.SITES[g['site']]['name']
            for r in g.get('results', []):
                FINDS[g['site'], r['key']] = r.pop('ref')
                r['installed'] = r['key'] in have
        return {'groups': groups, 'fits': mod_sources.mc_label([want['version']], [want['loader']]) if want else ''}

    @guarded
    def lib_find_get(self, game, site, key):
        """Install a mod Find mods found, as a click on its page would: the newest version (in a Minecraft instance,
        the newest for it), with the mods it requires."""
        ref = FINDS.get((str(site), str(key)))
        if not ref:
            raise Refused('Search again: the app no longer has those results.')
        game = str(game)
        mc = site in ('modrinth', 'curseforge') and game.split(':')[0] == 'minecraft' and game in SETTINGS['folders']
        web_job(dict(ref), **({'mc': game} if mc else {}))
        return {'ok': True}

    @guarded
    def lib_other(self, game, action, folder):
        """Other folders (see other_folders): 'switch' makes one the game's folder again; 'forget' drops its records
        from installed.json and the list. The files stay where they are."""
        game = str(game)
        there = next((o['folder'] for o in (other_folders(game) if GAME.fullmatch(game) else [])
                      if mod_installer.fkey(o['folder']) == mod_installer.fkey(str(folder))), None)
        if not there:
            raise Refused('That folder is not listed any more.')
        if busy(game):
            raise Refused(WAIT)
        if action == 'switch':
            if not os.path.isdir(there):
                raise Refused('That folder is not there any more: forget it, or pick a folder in the panel.')
            set_folder(game, there)
        elif action == 'forget':
            mod_installer.forget_folder(there)
            was = SETTINGS.setdefault('was', {}).get(game, [])
            SETTINGS['was'][game] = [f for f in was if mod_installer.fkey(f) != mod_installer.fkey(there)]
            save_settings()
        else:
            raise Refused('That is not something the app does with a folder.')
        changed()
        return {'ok': True}

    @guarded
    def lib_profile(self, game, action, name):
        """Profiles: which of a game's mods are on, saved under a name. Use turns its mods on and the others off."""
        game, folder = folder_of(game)
        name = str(name).strip()
        if not PROFILE.fullmatch(name):
            raise Refused('A profile name is 1 to 40 letters, digits, spaces, dots, dashes and brackets.')
        if ts_profile(game):  # a Thunderstore game's profiles are folders of their own
            return ts_switch(game, action, name)
        profiles, have = SETTINGS['profiles'].setdefault(game, {}), offs(game, folder)
        if action == 'save':
            profiles[name] = sorted(k for k, off in have.items() if not off)
        elif action == 'delete':
            profiles.pop(name, None)
        elif action == 'use' and name in profiles:
            if busy(game):
                raise Refused(WAIT)
            want = set(profiles[name])
            # off first: a mod turned on then finds the files of the mods that make way gone
            r = turn(game, folder, [k for k, off in have.items() if not off and k not in want], False)
            r2 = turn(game, folder, [k for k, off in have.items() if off and k in want], True, force=True)
            return {'failed': [list(f) for f in r['failed'] + r2['failed']], 'missing': len(want - set(have))}
        else:
            raise Refused('That profile is not there any more.')
        save_settings()
        changed()
        return {'ok': True}


def ts_list(game):
    """A Thunderstore game's profiles, as the Library lists profiles: {name: []} (no list of mods: each has its own)."""
    root = ts_profile(game).parent
    return {p.name: [] for p in sorted(root.iterdir()) if p.is_dir() and not p.name.endswith('.wsg-staging')} \
        if root.is_dir() else {}


def ts_switch(game, action, name):
    """A Thunderstore game's profiles (see ts_profile): 'save' makes a new, empty one and uses it; 'use' switches to one
    (no file moves: the game loads its mods from there); 'delete' sends one that is not in use to the Recycle Bin,
    with its staging folder."""
    path = ts_profile(game).parent / mod_installer.safe(name)
    if action == 'delete':
        if path == ts_profile(game):
            raise Refused('That profile is in use: use another one first.')
        failed = mod_installer.recycle([p for p in [path, *mod_installer.staging_dirs(path)] if p.exists()])
        if failed:
            raise Refused(f'Some of its files are in use (is the game running?): {next(iter(failed.values()))}')
        mod_installer.forget_folder(path)
    elif action in ('save', 'use'):
        if action == 'use' and not path.is_dir():
            raise Refused('That profile is not there any more.')
        path.mkdir(parents=True, exist_ok=True)
        SETTINGS['ts'][game]['profile'] = path.name
        save_settings()
        if (path / 'doorstop_config.ini').is_file():  # starting the game from Steam loads this profile now too
            doorstop_files(path, SETTINGS['folders'][game])
    else:
        raise Refused('That profile is not there any more.')
    changed()
    return {'ok': True, 'failed': [], 'missing': 0}


def trim_log(path, keep=LOG_SIZE):
    """Cut a log the app appends to (steamcmd.log) to its last keep bytes, from a line's start."""
    try:
        if path.stat().st_size <= keep:
            return
        with open(path, 'rb') as f:
            f.seek(-keep, os.SEEK_END)
            rest = f.read()
        path.write_bytes(rest[rest.find(b'\n') + 1:])
    except OSError:  # no log yet
        pass


def tail(path, lines=100):
    """The last lines of a text file, or '' when there is none."""
    try:
        with open(path, 'rb') as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 256 * 1024))
            return b'\n'.join(f.read().splitlines()[-lines:]).decode('utf-8', 'replace')
    except OSError:
        return ''


def debug_info():
    """What someone helping with a problem needs, in one paste: versions, each game with its folder and mod count,
    the logs' last lines. API keys, the Steam account name and the Windows user's folder are masked."""
    try:
        from importlib.metadata import version
        pywebview = version('pywebview')
    except Exception:  # not installed as a package
        pywebview = '?'
    out = [f'{TITLE} {mod_sources.APP_VERSION}', f'Windows {platform.version()}', f'Python {platform.python_version()}',
           f'pywebview {pywebview}', '', 'Games:']
    for game, folder in list(SETTINGS['folders'].items()):
        if os.path.isdir(folder):
            count = len(workshop(folder)) if ID.fullmatch(game) else len(mod_installer.installed(mods_folder(game)))
            out.append(f'  {game_name(game)} ({game}): {folder}, {count} mods')
        else:
            out.append(f'  {game_name(game)} ({game}): {folder} (not there)')
    for path in (LOG_FILE, STEAMCMD_LOG):
        out += ['', f'--- last 100 lines of {path.name} ---', tail(path)]
    text = '\n'.join(out)
    hidden = [SETTINGS['api_key'], *SETTINGS['keys'].values(), SETTINGS['user']]
    for s in sorted({str(s) for s in hidden if s}, key=len, reverse=True):  # longest first: a key may hold a name
        text = re.sub(re.escape(s), '[hidden]', text, flags=re.I)
    return re.sub(re.escape(str(Path.home())), '%USERPROFILE%', text, flags=re.I)


def already_running():
    """True if the app is open already (two copies would run SteamCMD on one folder): then show that one."""
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateMutexW(None, False, 'UniversalModManager')  # held until this process exits
    if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
        return False
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, TITLE)
    if hwnd:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
    return True


SCHEMES = ('nxm', 'curseforge', 'ror2mm')  # mod-manager links the app can take from the normal browser
INCOMING = DATA_DIR / 'incoming'  # such links, one file each, handed over by a start of the app (see hand_over)
INCOMING_LOCK = threading.Lock()


def link_command():
    """What Windows runs for a mod-manager link (register_links): the app, with the link."""
    if getattr(sys, 'frozen', False):
        return f'"{sys.executable}" "%1"'
    pythonw = Path(sys.executable).with_name('pythonw.exe')  # no console window
    return f'"{pythonw if pythonw.is_file() else sys.executable}" "{Path(__file__).resolve()}" "%1"'


def register_links(on):
    """Open mod manager links from my browser: Windows sends nxm://, curseforge:// and ror2mm:// links to the app
    (HKEY_CURRENT_USER\\Software\\Classes\\<scheme>). What was there before (Vortex's handler, say) is kept in the
    settings the first time, and put back when this is turned off. OSError: Windows refused."""
    before = SETTINGS.setdefault('links_before', {})
    for scheme in SCHEMES:
        key, command = rf'Software\Classes\{scheme}', rf'Software\Classes\{scheme}\shell\open\command'
        if on:
            if scheme not in before:
                values, had = games.reg('HKEY_CURRENT_USER', key)[0], games.reg('HKEY_CURRENT_USER', command)[0].get('')
                before[scheme] = {'name': values.get(''), 'protocol': 'URL Protocol' in values,
                                  'command': had} if values or had else None
                save_settings()  # kept before anything changes
            games.reg_set(key, '', f'URL:{scheme} (Universal Mod Manager)')
            games.reg_set(key, 'URL Protocol', '')
            games.reg_set(command, '', link_command())
        elif scheme in before:
            was = before[scheme]
            if was is None:  # nothing was there: the app's keys go
                games.reg_drop(key)
            else:
                games.reg_set(key, '', was['name'])
                games.reg_set(key, 'URL Protocol', '' if was['protocol'] else None)
                games.reg_set(command, '', was['command'])
            del before[scheme]
    SETTINGS['links'] = bool(on)
    save_settings()


def hand_over(args):
    """A start of the app with mod-manager links (from the browser: see register_links) leaves them in incoming\\,
    one file each, for the app that is open, or for this one once it runs (take_incoming)."""
    for url in args:
        if str(url).split(':', 1)[0].lower() in SCHEMES:
            INCOMING.mkdir(parents=True, exist_ok=True)
            write_json(INCOMING / f'{time.time_ns()}-{uuid.uuid4().hex[:8]}.json', {'url': str(url)[:4000]})


def take_incoming():
    """Install the links hand_over left, as a click on the site's page would."""
    if not INCOMING.is_dir():
        return
    with INCOMING_LOCK:
        for p in sorted(INCOMING.glob('*.json')):
            url = str(read_json(p).get('url', ''))
            p.unlink(missing_ok=True)
            ref = mod_sources.find(url) if url.split(':', 1)[0].lower() in SCHEMES else None
            if ref:
                web_job(ref)
            else:
                STATUS['notice'] = f'The app cannot install that link: {url[:100]}'


def dark_title_bar(window):
    """Windows 11: dark title bar in Steam's color. Older Windows ignore it. Runs on the window's thread before
    the window first shows, so the bar never paints light."""
    hwnd = ctypes.c_void_p(window.native.Handle.ToInt64())
    for attr, value in ((20, 1), (35, 0x00211A17)):  # DWMWA_USE_IMMERSIVE_DARK_MODE on; DWMWA_CAPTION_COLOR #171a21
        v = ctypes.c_int(value)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v))


def memory_use(level):
    """WebView2's memory target: 'Low' while the window is minimized, so it drops caches and lets Windows page its
    memory out, while scripts, downloads and installs go on (Microsoft calls it best effort); 'Normal' once the window
    is back. Never TrySuspendAsync as well: Microsoft says to use one of the two."""
    core = CORE
    if core is None:  # the WebView is not ready yet
        return
    from System import Action
    from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel
    target = getattr(CoreWebView2MemoryUsageTargetLevel, level)
    WINDOW.native.Invoke(Action(lambda: setattr(core, 'MemoryUsageTargetLevel', target)))  # the window's thread owns it


def taskbar(hwnd):
    """Runs in its own thread, which owns the COM object: the Steam download's progress on the window's taskbar
    button (ITaskbarList3). No flash of the button when it ends: on Windows 11, FlashWindowEx showed nothing once
    this object existed in the process."""
    ole32 = ctypes.windll.ole32
    ole32.CoInitialize(None)
    clsid, iid = ((ctypes.c_char * 16).from_buffer_copy(uuid.UUID(g).bytes_le)  # TaskbarList, ITaskbarList3
                  for g in ('56FDF344-FD6D-11d0-958A-006097C9A090', 'EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF'))
    tb = ctypes.c_void_p()
    if ole32.CoCreateInstance(clsid, None, 1, iid, ctypes.byref(tb)):  # 1: CLSCTX_INPROC_SERVER
        return  # no taskbar (Windows without Explorer)
    slots = ctypes.cast(tb, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents  # its methods' addresses

    def method(slot, *args):
        return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *args)(slots[slot])

    method(3)(tb)  # HrInit
    set_value = method(9, ctypes.c_void_p, ctypes.c_ulonglong, ctypes.c_ulonglong)
    set_state = method(10, ctypes.c_void_p, ctypes.c_int)
    running = False
    while not CLOSING.wait(1):
        with LOCK:
            job = next((job_view(j) for j in JOBS if j['source'] == 'steam' and j['state'] == 'downloading'), None)
        if job:
            done, total = (job['got'], job['size']) if job['size'] else (job['done'], job['total'])
            set_value(tb, hwnd, done, max(total, 1))  # also turns the bar on
        elif running:
            set_state(tb, hwnd, 0)  # TBPF_NOPROGRESS
        running = bool(job)


def main():
    global WINDOW
    if len(sys.argv) == 3 and sys.argv[1] == '--finish-update' and sys.argv[2].isdigit():
        return updater.finish(int(sys.argv[2]))  # the new version, started by the old one as it closed
    hand_over(sys.argv[1:])  # a mod-manager link from the browser: for the open app, or for this one
    if already_running():
        return
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('UniversalModManager')  # own taskbar button, not Python's
    for cache in (mod_installer.DOWNLOADS, DD_DOWNLOADS):  # a past run's downloads are not needed
        shutil.rmtree(cache, ignore_errors=True)
    trim_log(STEAMCMD_LOG)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s', handlers=[
        logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=LOG_SIZE, backupCount=2, encoding='utf-8')])
    threading.Thread(target=updater.check, daemon=True).start()  # the app's own update, from its GitHub releases
    script = page_script()
    # background_color: no white flash between pages. text_select and zoomable: pywebview's defaults block text
    # selection and add a blocking wheel listener to every page, which makes busy pages scroll with lag.
    WINDOW = webview.create_window(TITLE, HOME, js_api=Api(), width=1400, height=900,
                                   background_color='#1b2838', text_select=True, zoomable=True)
    WINDOW.events.before_show += dark_title_bar
    WINDOW.events.before_show += lambda window: threading.Thread(  # the handle is read on the window's own thread
        target=taskbar, args=(window.native.Handle.ToInt64(),), daemon=True).start()
    WINDOW.events.loaded += lambda window: window.run_js(script)
    WINDOW.events.minimized += lambda: memory_use('Low')
    WINDOW.events.restored += lambda: memory_use('Normal')
    WINDOW.events.maximized += lambda: memory_use('Normal')  # a minimized window can come back maximized
    threading.Thread(target=migrate, daemon=True).start()
    threading.Thread(target=setup_steamcmd, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=web_worker, daemon=True).start()
    mod_installer.KEEP_BYTES = SETTINGS.get('keep_gb', 0) * 10 ** 9
    if SETTINGS.get('links'):  # the app may have moved since: Windows starts it where it is now
        try:
            register_links(True)
        except OSError:
            logging.exception('could not register the mod-manager links')
    if SETTINGS.get('check_on_start'):
        threading.Thread(target=check_all, daemon=True).start()
    hook_browser()
    icon = APP_DIR / 'icon.ico'
    webview.start(private_mode=False, storage_path=str(DATA_DIR / 'webdata'),  # keeps the sites' sign-ins
                  icon=str(icon) if icon.exists() else None)
    CLOSING.set()  # the threads running downloads may outlive the window: they start no more
    for p in [PROC, *DD_PROCS]:
        if p and p.poll() is None:
            p.kill()  # the window is closed: do not leave SteamCMD or DepotDownloader running on their own
    updater.apply()  # a new version downloaded at start goes in now


if __name__ == '__main__':
    main()
