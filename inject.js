// Injected by mod_manager.py into every page of its window, as the page starts loading.
// On the Steam Workshop it takes over the "Subscribe" buttons, labelled "Download" (the click goes to the app's
// download queue instead of Steam), and marks links to items already downloaded with ✓ (○ when turned off). The other
// mod sites need nothing here: the app catches their download and mod manager buttons itself. The panel shows the
// sites, the API key and folder of the page's site and game, and the install queue, with the running download's
// progress, the questions an install asks (key, folder, clash, installer options) and the steps left to do by hand.
// Keys, the Steam account name and errors go in the panel too: no browser dialog boxes.
// The Library, a layer over the whole window, lists each game's mods: Remove, Turn off and on, Check for updates,
// Update all, Reinstall, the To do list, mod list files and profiles.
(() => {
  if (window.top !== window || window.__workshopGrabber) return;  // frames (ads, embeds) get no panel or hooks
  window.__workshopGrabber = true;
  // The app writes its token here. The Library's calls carry it, so the pages' own scripts cannot make them: it stays
  // in this closure, never on window, in the DOM or in storage.
  const TOKEN = '__WSG_TOKEN__';

  const onSteam = /(^|\.)steamcommunity\.com$/.test(location.hostname);
  const HOME = 'https://universalmodmanager.example/home.html';  // the app's start page, on this PC (HOME in the app)
  const onHome = location.origin + location.pathname === HOME;
  // Steam's buttons: SubscribeItem('id','app'), SubscribeCollection('id','app'), SubscribeCollectionItem('id','app')
  const RX = /(?:SubscribeItem|SubscribeCollectionItem|SubscribeCollection)\(\s*'(\d+)'\s*,\s*'(\d+)'/;
  const LABEL = {
    queued: 'Queued…', resolving: 'Finding required items…', downloading: 'Downloading…',
    done: 'Downloaded ✓', failed: 'Failed (see panel)', login: 'Needs Steam login', missing: 'Not on Steam',
    off: 'Turned off', space: 'Needs disk space', cancelled: 'Cancelled',
  };
  const WEB = {  // a mod-site install
    queued: 'Queued…', resolving: 'Finding the mod and the mods it requires…', installing: 'Installing…',
    done: 'Installed ✓', failed: 'Failed', cancelled: 'Cancelled', key: 'Needs an API key',
    folder: 'Needs the game folder', confirm: 'Needs your OK', choose: 'Pick what to install', space: 'Needs disk space',
  };
  const api = () => (window.pywebview && window.pywebview.api && window.pywebview.api.status ? window.pywebview.api : null);
  const esc = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
  const ICON = {  // 24×24 line icons, drawn in the text's colour
    down: '<path d="M12 4v11M7 10.5l5 5 5-5M5 20h14"/>', back: '<path d="M15 18l-6-6 6-6"/>',
    fwd: '<path d="M9 18l6-6-6-6"/>', reload: '<path d="M20 12a8 8 0 1 1-1.45-4.59"/><path d="M19 3.5V8h-4.5"/>',
    fold: '<path d="M6 9l6 6 6-6"/>', x: '<path d="M6 6l12 12M18 6L6 18"/>',
    key: '<circle cx="8" cy="15" r="4"/><path d="M10.8 12.2L20 3M16 7l3 3"/>',
    folder: '<path d="M3 7.5A1.5 1.5 0 0 1 4.5 6H9l2 2h8.5A1.5 1.5 0 0 1 21 9.5v8a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 ' +
            '1 3 17.5z"/>',
    search: '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.4-4.4"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.5v.01"/>',
    home: '<path d="M4 11l8-7 8 7"/><path d="M6 9.5V20h12V9.5"/>',
    pin: '<path d="M9 4h6M10 4v6l-4 4h12l-4-4V4M12 14v6"/>',
    gear: '<circle cx="12" cy="12" r="3"/><path d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3M5.3 5.3l2.1 2.1M16.6 16.6l2.1 ' +
          '2.1M5.3 18.7l2.1-2.1M16.6 7.4l2.1-2.1"/>',
  };
  const svg = name => `<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">${ICON[name]}</svg>`;
  const buttons = () => onSteam ? [...document.querySelectorAll('[onclick*="Subscribe"]')]
    .map(el => [el, RX.exec(el.getAttribute('onclick') || '')])
    .filter(([, m]) => m) : [];
  const pageApp = () => (location.pathname.match(/\/app\/(\d+)/) || [])[1] ||
    (onSteam && new URLSearchParams(location.search).get('appid')) || ((buttons()[0] || [])[1] || [])[2] || '';
  const gameName = () => onSteam ? ((document.querySelector('.apphub_AppName') || {}).textContent || '').trim() : '';
  const links = () => {  // items' tiles and titles, not the page's own tabs: its Subscribe button shows its state
    const self = new URLSearchParams(location.search).get('id');
    return onSteam ? [...document.querySelectorAll('a[href*="filedetails/?id="]')]
      .map(el => [el, (/[?&]id=(\d+)/.exec(el.href) || [])[1]]).filter(([, id]) => id && id !== self) : [];
  };
  const size = n => n >= 1e9 ? `${(n / 1e9).toFixed(2)} GB` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB`
    : `${Math.max(1, Math.round(n / 1e3))} KB`;
  // Made once: given options, toLocaleDateString and localeCompare make a formatter per call (1000 dates: 150 ms)
  const DAY = new Intl.DateTimeFormat(undefined, {day: 'numeric', month: 'short', year: 'numeric'});
  const day = t => DAY.format(t * 1000);
  const ORDER = new Intl.Collator(undefined, {numeric: true});
  const onSite = (home, host) => {  // host is home's site, or one of its subdomains
    const d = new URL(home).hostname.replace(/^www\./, '');
    return host === d || host.endsWith('.' + d);
  };
  const known = host => (last.sites || []).some(([, home]) => onSite(home, host));
  let last = {}, bridgeUp;
  const bridge = new Promise(r => { bridgeUp = r; });  // resolved by the first status() call that works
  const asks = {};  // job id -> its question, for the buttons that answer it
  const busy = new Set();  // items whose click the app is still taking (its folder picker may be open): labels stay

  function setLabel(el, text) {
    let t = el.querySelector('[data-wsg-orig]') || el.querySelector('#SubscribeItemOptionAdd, .subscribeText');
    if (!t) {  // icon-only buttons (items listed on a collection page) get a small text badge
      t = el.appendChild(document.createElement('span'));
      t.style.cssText = 'margin-left:6px;font-size:12px';
    }
    if (t.dataset.wsgOrig === undefined) t.dataset.wsgOrig = t.innerHTML;  // Steam's markup, restored as is
    if (t.textContent !== text) t.textContent = text;
  }
  const resetLabel = el => {
    const t = el.querySelector('[data-wsg-orig]');
    if (t) t.innerHTML = t.dataset.wsgOrig;
  };

  let form = null;  // the field open in the panel: {kind: 'key', k} or {kind: 'login'}, and done(saved)

  // A site redesign can break the app's hooks without a word: watch.click is a download or mod manager click the
  // hooks should take ({at, hooked: the app's count of taken links then}), and watch.broken says what went wrong on
  // this page: 'steam' (no Subscribe button found) or 'click' (nothing came of the click).
  const watch = {click: null, broken: '', href: location.href};
  const BROKEN = {
    steam: 'The app found no Subscribe button on this page. If Steam shows one, the page changed: paste its link instead.',
    click: 'Nothing came of that click in 30 seconds: this site may have changed. Paste the mod\'s link instead.',
  };
  const HOOKED = /^(?:nxm|curseforge|ror2mm):|\/api\/v1\/mods\/\d+\/files\/\d+\/download|forgecdn\.net\/files\/|thunderstore\.io\/package\/download\/|cdn\.modrinth\.com\/data\/|gamebanana\.com\/(?:dl|mmdl)\//i;
  addEventListener('click', e => {
    const el = !onSteam && last.site && e.target.closest && e.target.closest('a[href], button');
    if (el && (HOOKED.test(el.href || '') || /^\s*slow download\s*$/i.test(el.textContent))) {  // Nexus: a button
      watch.click = {at: Date.now(), hooked: last.hooked || 0};
    }
  }, true);

  function checkHooks(list) {  // after each status: did the hooks do their job on this page?
    if (watch.href !== location.href) Object.assign(watch, {click: null, broken: '', href: location.href});
    if (watch.click && (last.hooked || 0) > watch.click.hooked) watch.click = null;  // the app took it
    else if (watch.click && Date.now() - watch.click.at > 30000) Object.assign(watch, {click: null, broken: 'click'});
    // a Workshop item's page (its breadcrumbs lead to a Workshop), loaded a while ago, with no button the app knows
    if (onSteam && !list.length && !watch.broken && /\/filedetails\//.test(location.pathname) &&
        document.readyState === 'complete' && performance.now() > 5000 &&
        document.querySelector('.breadcrumbs a[href*="/workshop/"]')) watch.broken = 'steam';
  }

  function say(text, kind = 'msg') {  // the app's errors, and what it waits for, in the panel: it opens to show them
    const el = $('.say');
    el.className = `say ${kind}`;
    el.textContent = text;
    if (text) shut(false);
  }

  function openForm(f) {  // a field in the panel; resolves true once its value is saved, false on Cancel
    if (form) form.done(false);  // one field at a time: a new one replaces the open one
    return new Promise(done => {
      form = {...f, done};
      shut(false);
      render(last);
      $('#wsg-field').focus();
    });
  }

  function closeForm(saved) {
    const f = form, focused = ui.activeElement && ui.activeElement.closest('.ask');
    if (!f) return;
    form = null;
    render(last);
    const b = focused && $(f.kind === 'key' ? '.key button' : f.kind === 'paste' ? '.paste button' : '.login button');
    if (b) b.focus();  // keyboard users stay in the panel
    f.done(saved);
  }

  const askKey = k => openForm({kind: 'key', k});  // k: the key's name, site (source), page (url) and use (why)

  async function save(a) {  // the open field's Save (or Enter): the app checks the value, its error shows under the field
    const f = form, input = $('#wsg-field'), value = input.value.trim();
    if (!value) {
      input.focus();
      return;
    }
    const r = f.kind === 'key' ? await a.set_key(value, f.k.source) : f.kind === 'paste' ? await a.paste(value)
      : await a.login(value);
    if (form !== f) return;  // closed meanwhile
    if (!r.ok) {
      $('#wsg-err').textContent = r.error || 'That did not work. Try again.';
      input.focus();
      return;
    }
    if (f.kind === 'key' && f.k.source === 'steam') last.has_key = true;
    if (f.kind === 'key' && last.key && last.key.source === f.k.source) last.key.set = true;  // shown now, not in 1 s
    closeForm(true);
    if (r.note) say(r.note, 'note');  // saved, but the site did not answer the check
    if (f.kind === 'paste') {
      watch.broken = 'pasted';  // the link went in: the notice goes, and does not come back on this page
      const went = [r.steam && plural(r.steam, 'Workshop item'), r.sites && plural(r.sites, 'mod link')].filter(Boolean);
      say([went.length ? `Queued ${went.join(' and ')}: the progress shows below.` : 'Nothing to install in that.',
           r.bad.length ? `Not used: ${names(r.bad)}.` : ''].filter(Boolean).join(' '), r.bad.length ? 'note' : 'ok');
    }
  }

  const field = (label, input, note, buttons) =>  // a labelled field, its note, its error (filled by save) and buttons
    `<div class="ask"><label for="wsg-field">${label}</label>${input}<small id="wsg-note" class="muted">${note}</small>` +
    `<div id="wsg-err" class="msg" role="alert"></div><div class="btns">${buttons}<button data-go="close">Cancel</button>` +
    '</div></div>';

  async function answer(a, b, id, reply) {
    b.disabled = true;  // one answer per question
    const r = await a.answer(+id, reply);
    if (r.error) {
      say(r.error);
      b.disabled = false;
    }
  }

  // Capture phase runs before Steam's inline onclick handlers, so Steam never sees these clicks.
  addEventListener('click', async e => {
    const link = e.target.closest && e.target.closest('a[target="_blank"]');
    if (link && known(link.hostname) && !link.pathname.startsWith('/linkfilter')) {
      link.target = '_self';  // keep the sites' links (e.g. "Required items") inside the app
    }
    const el = onSteam && e.target.closest && e.target.closest('[onclick*="Subscribe"]');
    const m = el && RX.exec(el.getAttribute('onclick') || '');
    if (!m) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    if (!last.key) {  // the app's bridge arrives once the page's HTML is in (its images may still load): wait for it
      setLabel(el, 'Starting…');
      await bridge;
      resetLabel(el);
    }
    const a = api();
    say('');
    if (last.app === m[2] && !last.folder) {  // the app opens Windows' folder picker next: say what it is for
      const game = gameName() || 'this game';
      say(`Pick the mods folder for ${game}… Every ${game} item you download goes there, in a folder named by its ` +
          'Workshop ID, with its required items next to it.', 'note');
    }
    setLabel(el, LABEL.queued);
    busy.add(m[1]);
    // the page's own item: its Required items box (none: it needs nothing) goes with the click, so the app knows them
    // without a key or a second look at the page. The page is in: the bridge answered after it loaded.
    const own = new URLSearchParams(location.search).get('id') === m[1] && document.readyState !== 'loading' &&
      !/SubscribeCollection\(/.test(el.getAttribute('onclick'));
    const box = own && document.getElementById('RequiredItems');
    const r = await a.subscribe(m[1], m[2], own ? [...(box ? box.querySelectorAll('a[href*="filedetails/?id="]') : [])]
      .map(l => (/[?&]id=(\d+)/.exec(l.href) || [])[1]).filter(Boolean) : null);
    busy.delete(m[1]);
    say(r.error || '');
    if (!r.ok) resetLabel(el);
  }, true);

  // Panel and Library in a closed shadow root: the sites' CSS and ours stay apart, and the page cannot reach in.
  const host = document.createElement('div');
  host.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647';
  const ui = host.attachShadow({mode: 'closed'});
  ui.innerHTML = `<style>
      :host{color-scheme:dark;accent-color:#66c0f4;
            --bg:#0e1319;--panel:#11171f;--surface:#161e28;--surface-2:#1e2834;--surface-3:#293544;--hover:#2b3747;
            --field:#0a0e13;--line:#ffffff12;--line-2:#ffffff21;--text:#e1e8f0;--muted:#8e9cad;--accent:#66c0f4;
            --accent-2:#3b8fd8;--focus:#9fd3ff;--ok:#74d495;--warn:#f1c46c;--err:#ff9184;--radius:8px;--gap:8px;
            --font:"Segoe UI Variable Text","Segoe UI",system-ui,sans-serif;--mono:"Cascadia Mono",Consolas,monospace}
      *{box-sizing:border-box}
      svg{width:16px;height:16px;flex:none;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;
          stroke-linejoin:round}
      .sr{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
      button{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:5px 10px;font:inherit;
             font-weight:500;line-height:1.2;white-space:nowrap;color:var(--text);background:var(--surface-2);
             border:1px solid var(--line);border-radius:var(--radius);cursor:pointer;
             transition:background-color .12s,border-color .12s,color .12s}
      button:hover{background:var(--hover);border-color:var(--line-2)}
      button:active{transform:translateY(1px)}
      button:disabled{opacity:.45;cursor:default;pointer-events:none}
      :focus-visible{outline:2px solid var(--focus);outline-offset:1px}
      .pri{color:#04111c;font-weight:600;background:linear-gradient(180deg,#78c8f7,#4a9de0);border-color:#0000}
      .pri:hover{background:linear-gradient(180deg,#8ad1f9,#5aa8e6);border-color:#0000}
      .dan{color:var(--err)}
      .dan:hover{background:color-mix(in srgb,var(--err) 15%,var(--surface-2));
                 border-color:color-mix(in srgb,var(--err) 35%,#0000)}
      .ico{width:28px;height:28px;padding:0;color:var(--muted);background:none;border-color:#0000}
      .ico:hover{color:var(--text);background:var(--surface-2);border-color:#0000}
      .link{padding:0;font-size:12px;color:var(--accent);background:none;border:0}
      .link:hover{background:none;text-decoration:underline}
      .muted{color:var(--muted)}
      .ok{color:var(--ok)}
      .note{color:var(--warn)}
      .msg,.err{color:var(--err)}
      .msg{font-size:12px}
      code{font-family:var(--mono);color:var(--focus);word-break:break-all}
      ul{margin:2px 0;padding-left:18px}
      progress{appearance:none;display:block;width:100%;height:6px;margin:4px 0 2px;border:0;border-radius:999px;
               overflow:hidden;background:var(--surface-3)}
      progress::-webkit-progress-bar{background:var(--surface-3)}
      progress::-webkit-progress-value{background:linear-gradient(90deg,var(--accent-2),var(--accent));border-radius:999px}
      .btns{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}

      .p{width:392px;max-height:70vh;display:flex;flex-direction:column;color:var(--text);font:13px/1.45 var(--font);
         background:var(--panel);border:1px solid var(--line-2);border-radius:14px;overflow:hidden;
         box-shadow:0 20px 50px #000000b3,0 2px 8px #00000066;animation:wsg-in .2s ease-out}
      /* .p is opaque, with no backdrop-filter: a blur under a fixed panel is redrawn on every frame the page scrolls */
      .bar{position:relative;display:flex;gap:4px;align-items:center;padding:8px 8px 8px 10px;
           background:linear-gradient(180deg,#1b2430,#151c25);border-bottom:1px solid var(--line)}
      .bar::after{content:"";position:absolute;left:0;bottom:-1px;height:2px;width:calc(var(--prog,0) * 100%);
                  background:linear-gradient(90deg,var(--accent-2),var(--accent));transition:width .5s}
      .brand{display:flex;align-items:center;gap:9px;flex:1;min-width:0}
      .logo{display:grid;place-items:center;flex:none;width:28px;height:28px;border-radius:8px;color:#04111c;
            background:linear-gradient(140deg,#8fd6ff,#2f80d8);box-shadow:inset 0 1px 0 #ffffff66,0 2px 8px #2f80d84d}
      .logo svg{stroke-width:2.6}
      .bt{min-width:0;line-height:1.25}
      .bt b,.bt small{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
      .bt b{font-weight:600}
      .bt small{font-size:11px;color:var(--muted)}
      .bt small:empty{display:none}
      .bar [aria-pressed=true]{color:var(--accent)}
      .lb{margin-left:2px}
      .n:not(:empty){padding:0 6px;border-radius:999px;font-size:11px;background:#04111c33;font-variant-numeric:tabular-nums}
      .p[hidden],.pill[hidden],.top[hidden]{display:none}
      .pill{gap:8px;padding:5px 12px 5px 5px;font:600 13px/1 var(--font);background:var(--panel);
            border:1px solid var(--line-2);border-radius:999px;box-shadow:0 8px 24px #00000080;animation:wsg-in .2s ease-out}
      .pill:hover{background:var(--surface-2)}
      .pill .logo{width:26px;height:26px;border-radius:50%}
      .pill .n{font-variant-numeric:tabular-nums}
      .top{position:fixed;top:0;left:0;right:0;display:flex;gap:4px;align-items:center;padding:6px 10px;
           color:var(--text);font:13px/1.45 var(--font);background:var(--panel);border-bottom:1px solid var(--line-2);
           box-shadow:0 8px 24px #00000080;animation:wsg-drop .15s ease-out}
      /* over the page, not in its flow: the sites' layouts do not move */
      #wsg-addr{flex:1 1 220px;min-width:120px;padding:5px 10px;font:inherit;color:inherit;background:var(--field);
                border:1px solid var(--line-2);border-radius:999px}
      #wsg-addr:focus{border-color:var(--accent);outline:0}
      .body{display:flex;flex-direction:column;gap:10px;padding:12px;overflow:auto;overscroll-behavior:contain}
      .body>:empty{display:none}
      .body,.lbody{scrollbar-width:thin;scrollbar-color:var(--surface-3) #0000}
      .sites{display:flex;gap:5px;overflow-x:auto;scrollbar-width:none}
      .jobs::before{font-size:11px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);
                    content:"Activity" / ""}
      .sites button{padding:4px 10px;font-size:12px;background:var(--surface);border-radius:999px}
      .sites [aria-current]{color:var(--accent);background:color-mix(in srgb,var(--accent) 13%,var(--surface));
                            border-color:color-mix(in srgb,var(--accent) 45%,#0000)}
      .tool{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted)}
      .dot{flex:none;width:8px;height:8px;border-radius:50%;background:var(--warn)}
      .dot.ok{background:var(--ok);box-shadow:0 0 0 3px color-mix(in srgb,var(--ok) 22%,#0000)}
      .dot.err{background:var(--err)}
      .dot.busy{animation:wsg-pulse 1.2s ease-in-out infinite}
      .say{padding:8px 10px;font-size:12px;border:1px solid;border-radius:var(--radius)}
      .say.msg{background:color-mix(in srgb,var(--err) 10%,#0000);border-color:color-mix(in srgb,var(--err) 30%,#0000)}
      .say.note{background:color-mix(in srgb,var(--warn) 10%,#0000);border-color:color-mix(in srgb,var(--warn) 30%,#0000)}
      .say.ok{background:color-mix(in srgb,var(--ok) 10%,#0000);border-color:color-mix(in srgb,var(--ok) 30%,#0000)}
      .card,.job,.ask,.hint{padding:10px 12px;background:var(--surface);border:1px solid var(--line);border-radius:10px}
      .card{display:flex;gap:10px;align-items:center}
      .card:has(.btns){align-items:flex-start}
      .card>svg{color:var(--accent)}
      .card:has(.btns)>svg{margin-top:2px}
      .card.warn{border-color:color-mix(in srgb,var(--warn) 35%,#0000)}
      .card.warn>svg{color:var(--warn)}
      .grow{flex:1;min-width:0}
      .card b{font-weight:600}
      .card small{display:block;font-size:12px;color:var(--muted)}
      .card small.ok{color:var(--ok)}
      .folder code{display:block;margin-top:2px;font-size:12px;line-height:1.4;color:var(--text);word-break:normal;
                   overflow-wrap:anywhere}
      .folder .muted{color:var(--muted)}
      .line{display:flex;gap:8px;align-items:center;padding:6px 12px;font-size:12px;background:var(--surface);
            border:1px solid var(--line);border-radius:10px}
      .line>svg{color:var(--accent)}
      .line code{color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;word-break:normal}
      .line .link+.link::before{content:"·";margin-right:8px;color:var(--muted)}
      .hint{display:flex;gap:10px;color:var(--muted);background:none;border-style:dashed}
      .hint svg{margin-top:1px}
      .login>button{width:100%}
      .jobs{display:flex;flex-direction:column;gap:8px}
      .job{display:flex;flex-direction:column;gap:4px}
      .jh{display:flex;align-items:flex-start;gap:8px}
      .jh b{flex:1;min-width:0;font-weight:600;overflow-wrap:anywhere}
      .job>small{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
      .job .btns{margin-top:4px}
      .badge{flex:none;padding:1px 8px;border-radius:999px;font-size:11px;font-weight:600;color:var(--tone,var(--muted));
             background:color-mix(in srgb,var(--tone,var(--muted)) 15%,#0000)}
      .st-done{--tone:var(--ok)}
      .st-resolving,.st-downloading,.st-installing{--tone:var(--accent)}
      .st-key,.st-folder,.st-confirm,.st-choose,.st-space{--tone:var(--warn);border-color:color-mix(in srgb,var(--warn) 35%,#0000)}
      .st-failed,.st-login{--tone:var(--err);border-color:color-mix(in srgb,var(--err) 30%,#0000)}
      .item{display:flex;align-items:center;gap:10px;margin-top:4px}
      .item img,.item i{flex:none;width:40px;height:40px;border-radius:6px;background:var(--surface-2);object-fit:cover}
      .it{flex:1;min-width:0}
      .it span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px}
      .it progress{height:4px;margin:4px 0 0}
      .item em{min-width:34px;font-size:12px;font-style:normal;text-align:right;color:var(--muted);
               font-variant-numeric:tabular-nums}
      .steps{margin-top:4px;padding-top:8px;border-top:1px solid var(--line)}
      .steps b{font-size:12px}
      .steps ul{margin:4px 0 0;padding:0;list-style:none}
      .steps li{display:flex;align-items:center;gap:8px;padding:3px 0;font-size:12px}
      .steps li span{flex:1}
      .steps button,.l2 button,.lhead button{padding:4px 9px;font-size:12px}
      .ask{border-color:color-mix(in srgb,var(--accent) 45%,#0000);
           box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 10%,#0000)}
      .ask label{display:block;margin:0 0 6px;font-weight:600;cursor:default}
      .ask input,.ask textarea{display:block;width:100%;margin:0 0 6px;padding:7px 9px;font:inherit;color:inherit;
                 background:var(--field);border:1px solid var(--line-2);border-radius:var(--radius);resize:vertical}
      .ask input:focus,.ask textarea:focus{border-color:var(--accent)}
      .found{display:flex;align-items:center;gap:8px;margin-top:6px}
      .found code{flex:1;min-width:0;margin:0}
      .found span{flex:1;min-width:0}.found span code{display:block;margin-top:2px}
      .paste>button{width:100%}
      .ask small{display:block;font-size:12px}
      #wsg-err{margin-top:4px}
      #wsg-err:empty{display:none}
      .fomod{margin-top:4px}
      fieldset{margin:6px 0 0;padding:2px 6px 6px;border:1px solid var(--line);border-radius:8px}
      legend{padding:0 4px;font-size:12px;font-weight:600}
      fieldset label{display:block;margin:0;padding:5px 6px;border-radius:6px;cursor:pointer}
      fieldset label:hover{background:var(--surface-2)}
      fieldset input{margin:0 6px 0 0;vertical-align:-2px}
      fieldset small{display:block;max-height:5.6em;margin:2px 0 0 22px;overflow:auto;font-size:12px;color:var(--muted)}

      .lib{--pad:max(20px,calc((100% - 1120px) / 2));position:fixed;inset:0;z-index:1;display:flex;
           flex-direction:column;color:var(--text);font:13px/1.45 var(--font);background:var(--bg);
           animation:wsg-fade .15s ease-out}
      .lib[hidden]{display:none}
      .lib header{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center;padding:12px var(--pad);
                  background:linear-gradient(180deg,#19212c,#131a22);border-bottom:1px solid var(--line)}
      .lib .brand{flex:none}
      .lib h2{margin:0;font-size:17px;font-weight:600}
      .lib label{display:inline-flex;align-items:center;gap:6px;margin:0;cursor:pointer}
      .game{font-size:12px;color:var(--muted)}
      .lib select,.lib input:not([type=checkbox]){padding:6px 10px;font:inherit;font-size:13px;color:var(--text);
        background:var(--field);border:1px solid var(--line-2);border-radius:var(--radius)}
      .lib select:hover,.lib input:not([type=checkbox]):hover{border-color:#ffffff38}
      .search{position:relative;display:flex;align-items:center;flex:1;min-width:200px}
      .search svg{position:absolute;left:10px;color:var(--muted);pointer-events:none}
      #wsg-q{flex:1;padding-left:32px}
      input[type=checkbox]{width:16px;height:16px;margin:0;cursor:pointer}
      .row4{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
      .seg{gap:2px;padding:3px;background:var(--field);border:1px solid var(--line);border-radius:10px}
      .seg button{padding:5px 12px;color:var(--muted);background:none;border-color:#0000}
      .seg button:hover{color:var(--text);background:var(--surface-2)}
      .seg [aria-pressed=true]{color:var(--text);background:var(--surface-3)}
      .cnt{padding:0 6px;border-radius:999px;font-size:11px;background:#ffffff14;font-variant-numeric:tabular-nums}
      .lbar{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px 16px;align-items:center;
            padding:12px var(--pad) 0}
      .l2{padding-top:8px}
      .l2 label{font-size:12px;color:var(--muted)}
      .lchips button{padding:4px 12px;font-size:12px;background:var(--surface);border-radius:999px}
      .lchips [aria-pressed=true]{color:var(--accent);background:color-mix(in srgb,var(--accent) 14%,var(--surface));
                                  border-color:color-mix(in srgb,var(--accent) 45%,#0000)}
      .checking{display:inline-flex;align-items:center;gap:8px;font-size:12px;color:var(--muted)}
      .spin{width:12px;height:12px;border:2px solid var(--surface-3);border-top-color:var(--accent);border-radius:50%;
            animation:wsg-spin .8s linear infinite}
      .lprog,.lask{padding:12px var(--pad) 0}
      .lprog{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:8px}
      .lprog:empty,.lask:empty{display:none}
      .lask>.ok,.lask>.err{padding:9px 12px;font-size:12.5px;border:1px solid;border-radius:var(--radius)}
      .lask>.ok{background:color-mix(in srgb,var(--ok) 9%,#0000);border-color:color-mix(in srgb,var(--ok) 28%,#0000)}
      .lask>.err{background:color-mix(in srgb,var(--err) 9%,#0000);border-color:color-mix(in srgb,var(--err) 28%,#0000)}
      .lq{padding:12px 14px;background:var(--surface);border:1px solid var(--line-2);border-left:3px solid var(--accent);
          border-radius:10px}
      .lq.dz{border-left-color:var(--err)}
      .lq p{margin:0 0 8px}
      .lq ul{margin:0 0 8px}
      .lq label{margin-right:8px}
      .lq .err{margin-top:8px}
      .lbody{flex:1;margin-top:4px;padding:var(--gap) var(--pad) 24px;overflow:auto;overscroll-behavior:contain}
      .lbody>p{max-width:480px;margin:48px auto;text-align:center}
      .lbody .lq{margin-bottom:10px}
      .lbody [role=list]{background:var(--surface);border:1px solid var(--line);border-radius:12px}
      .lbody [role=list]>:first-child{border-radius:11px 11px 0 0}
      .lbody [role=list]>:last-child{border-radius:0 0 11px 11px}
      .lrow{display:grid;grid-template-columns:20px calc(44px + var(--depth,0) * 28px) minmax(0,1fr) 136px 40px 30px;
            gap:12px;align-items:center;min-height:64px;padding:8px 14px;border-bottom:1px solid var(--line);
            content-visibility:auto;contain-intrinsic-size:auto 64px}
      .lrow:last-child{border-bottom:0}
      .lrow.kid{background:#00000024}
      .lrow:hover,.lrow.kid:hover{background:#ffffff08}
      .lrow.open{content-visibility:visible}
      .lrow.lhead{grid-template-columns:20px 1fr;min-height:44px;position:sticky;z-index:1;top:calc(-1 * var(--gap));
                  padding:6px 15px;background:var(--bg);border:0;content-visibility:visible}  /* over the list's top padding too */
      .lhead b{margin-right:4px}
      .lrow img,.tile{width:44px;height:44px;justify-self:end;border-radius:8px;background:var(--surface-2);object-fit:cover}
      .tile{display:grid;place-items:center;font-size:16px;font-weight:600;color:var(--muted);
            background:linear-gradient(140deg,#283445,#1b232e)}
      .rs-off .info,.rs-off img,.rs-off .tile{opacity:.55}
      .info{min-width:0}
      .info .t{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
      .info b{font-weight:600}
      .chip{display:inline-block;margin:0 4px;padding:0 7px;font-size:11px;line-height:17px;color:var(--muted);
            background:var(--surface-3);border-radius:999px;vertical-align:1px}
      .notes{margin-top:1px;font-size:12px;color:var(--muted)}
      .rs-ok{--tone:var(--ok)}
      .rs-update{--tone:var(--accent)}
      .rs-missing,.rs-replaced,.rs-step{--tone:var(--warn)}
      .rs-failed{--tone:var(--err)}
      .rs-off,.rs-gone{--tone:var(--muted)}
      .state{justify-self:start;display:inline-flex;align-items:center;gap:6px;padding:3px 10px;font-size:12px;
             font-weight:500;white-space:nowrap;color:var(--tone);background:color-mix(in srgb,var(--tone) 13%,#0000);
             border-radius:999px}
      button.state{border:0}
      button.state:hover{text-decoration:none;background:color-mix(in srgb,var(--tone) 24%,#0000)}
      [role=switch]{position:relative;width:38px;height:22px;padding:0;font-size:0;background:var(--surface-3);
                    border-color:var(--line-2);border-radius:999px}
      [role=switch]::after{content:"";position:absolute;top:3px;left:3px;width:14px;height:14px;border-radius:50%;
                           background:#a3b1c2;transition:transform .15s,background-color .15s}
      [role=switch][aria-checked=true]{background:var(--accent-2);border-color:#0000}
      [role=switch][aria-checked=true]:hover{background:#4d9fe6}
      [role=switch][aria-checked=true]::after{transform:translateX(16px);background:#fff}
      .mw{position:relative}
      .mw .ico{font-size:18px;line-height:1}
      .menu{position:absolute;right:0;top:calc(100% + 6px);z-index:2;display:flex;flex-direction:column;min-width:170px;
            padding:5px;background:var(--surface-2);border:1px solid var(--line-2);border-radius:10px;
            box-shadow:0 14px 36px #000000b3}
      .menu button{justify-content:flex-start;padding:7px 10px;font-weight:400;background:none;border-color:#0000}
      .menu button:hover,.menu button:focus-visible{background:var(--surface-3);outline:0}
      .menu [data-lib=remove1],.menu [data-lib=pdel]{color:var(--err)}
      .lfile .menu{left:0;right:auto}
      .menu .mlabel{display:flex;gap:8px;align-items:center;padding:7px 10px;color:var(--text);white-space:nowrap}
      .menu .mlabel select{margin-left:auto}
      .todo{margin:0;padding:0;list-style:none;background:var(--surface);border:1px solid var(--line);border-radius:12px}
      .todo li{display:flex;align-items:center;gap:10px;padding:12px 14px;border-bottom:1px solid var(--line)}
      .todo li:last-child{border-bottom:0}
      .todo li::before{content:"";flex:none;width:8px;height:8px;border-radius:50%;background:var(--warn)}
      .todo span{flex:1}
      .todo.bk li::before{display:none}
      .todo.bk b{font-weight:600;word-break:break-all}
      .prow{display:grid;grid-template-columns:minmax(0,1fr) 200px 240px;gap:12px;padding:10px 14px;
            border-bottom:1px solid var(--line)}
      .prow:last-child{border-bottom:0}
      .fsite{margin:16px 0 6px;font-size:13px}
      .fnote{margin:0 0 4px}
      .frow{display:flex;gap:12px;align-items:center;padding:10px 14px;border-bottom:1px solid var(--line)}
      .frow:last-child{border-bottom:0}
      .frow>span{flex:1;min-width:0}
      .frow img,.frow i{flex:none;width:40px;height:40px;border-radius:6px;background:var(--surface-2);object-fit:cover}
      @keyframes wsg-in{from{opacity:0;transform:translateY(8px)}}
      @keyframes wsg-fade{from{opacity:0}}
      @keyframes wsg-drop{from{transform:translateY(-100%)}}
      @keyframes wsg-pulse{50%{opacity:.3}}
      @keyframes wsg-spin{to{transform:rotate(360deg)}}
      @media (prefers-reduced-motion:reduce){*,::before,::after{animation:none!important;transition:none!important}}
    </style>
    <button class="pill" data-go="open" title="Open Universal Mod Manager"><span class="logo" aria-hidden="true">${svg('down')}
      </span><span class="sr">Universal Mod Manager: starting</span><span class="dot busy" aria-hidden="true"></span></button>
    <div class="p" role="region" aria-label="Universal Mod Manager" hidden>
      <div class="bar">
        <div class="brand"><span class="logo" aria-hidden="true">${svg('down')}</span>
          <span class="bt"><b>Universal Mod Manager</b><small></small></span></div>
        <button class="pri lb" data-go="lib" aria-haspopup="dialog">Library<span class="n"></span></button>
        <button class="ico" data-go="pin" aria-pressed="false" title="Keep the panel open on every page"
                aria-label="Keep the panel open on every page">${svg('pin')}</button>
        <button class="ico" data-go="min" title="Shrink to a pill" aria-label="Shrink to a pill">${svg('fold')}</button>
      </div>
      <div class="body" aria-live="polite">
        <div class="tool"><span class="dot busy" aria-hidden="true"></span><span>Starting…</span></div>
        <div class="say" role="alert"></div><div class="key"></div>
        <div class="folder"></div><div class="jobs"></div><div class="login"></div><div class="paste"></div>
      </div>
    </div>
    <div class="top" role="navigation" aria-label="Browse" hidden>
      <button class="ico" data-go="back" title="Back (Alt+Left)" aria-label="Back">${svg('back')}</button>
      <button class="ico" data-go="fwd" title="Forward (Alt+Right)" aria-label="Forward">${svg('fwd')}</button>
      <button class="ico" data-go="reload" title="Reload (F5)" aria-label="Reload">${svg('reload')}</button>
      <input id="wsg-addr" placeholder="Address, or words to search for" aria-label="Address, or words to search for"
             autocomplete="off" spellcheck="false">
      <nav class="sites" aria-label="Mod sites"></nav>
      <button class="ico" data-go="home" title="Home" aria-label="Home">${svg('home')}</button>
    </div>
    <div class="lib" role="dialog" aria-modal="true" aria-labelledby="wsg-lt" hidden>
      <header>
        <div class="brand"><span class="logo" aria-hidden="true">${svg('down')}</span><h2 id="wsg-lt">Library</h2></div>
        <label class="game">Game <select id="wsg-game"></select></label>
        <div class="search">${svg('search')}<input id="wsg-q" type="search" placeholder="Search mods"
               aria-label="Search mods" autocomplete="off" spellcheck="false"></div>
        <div class="row4 ltabs seg" role="group" aria-label="Show"></div>
        <button class="ico" data-lib="close" title="Close (Esc)" aria-label="Close">${svg('x')}</button>
      </header>
      <div class="lbar"><div class="row4 lchips" role="group" aria-label="Filter"></div><div class="row4 lact"></div></div>
      <div class="lbar l2"><div class="row4 lfile"></div><div class="row4 lprof"></div></div>
      <div class="lprog"></div><div class="lask"></div>
      <div class="lbody"></div>
    </div>`;
  const $ = s => ui.querySelector(s);
  // The panel is a pill until something runs, asks or is clicked (or it is pinned): shut is undefined until the page's
  // first status, then true for the pill; seen: the jobs that ran while this page was open
  const panel = {shut: undefined, seen: new Set(), broken: ''};
  function shut(on) {
    panel.shut = on;
    $('.p').hidden = on;
    $('.pill').hidden = !on;
  }

  // The top bar: it slides over the page when the mouse reaches the window's top edge, or on Ctrl+L
  const topBar = $('.top'), addr = $('#wsg-addr');
  function showTop(focus) {
    if (lib.open) return;  // the Library has its own header
    if (topBar.hidden) {
      addr.value = location.href;
      topBar.hidden = false;
    }
    if (focus) {
      addr.focus();
      addr.select();
    }
  }
  const hideTop = () => {
    if (!topBar.contains(ui.activeElement) && !topBar.matches(':hover')) topBar.hidden = true;
  };
  addEventListener('mousemove', e => { if (e.clientY < 4 && topBar.hidden) showTop(false); }, {passive: true});
  topBar.addEventListener('mouseleave', hideTop);
  topBar.addEventListener('focusout', () => setTimeout(hideTop));  // once focus has moved: a click in the bar keeps it
  addEventListener('keydown', e => {  // capture: before the page's own shortcuts
    if (e.ctrlKey && !e.altKey && !e.shiftKey && (e.key === 'l' || e.key === 'L')) {
      e.preventDefault();
      e.stopPropagation();
      showTop(true);
    }
  }, true);

  function goTo(text) {  // the top bar's Enter: an address; else words, searched on the Workshop or by Find mods
    text = text.trim();
    const app = onSteam && pageApp();
    if (/^https?:\/\//i.test(text)) location.href = text;
    else if (/^[^\s/]+\.\S+$/.test(text)) location.href = 'https://' + text;  // a dot and no space: an address
    else if (text && app) {
      location.href = `https://steamcommunity.com/workshop/browse/?appid=${app}&searchtext=${encodeURIComponent(text)}`;
    } else if (text) {
      openLib();
      $('#wsg-q').value = lib.q = text;
      loadFind();
    }
  }
  const badges = document.createElement('style');  // links to downloaded items: page CSS, no nodes in Steam's markup
  badges.textContent = 'a[data-wsg-done]:not(:has(img))::after{content:" ✓";color:#74d495}' +  // the panel's --ok
                       'a[data-wsg-done] img{outline:3px solid #74d495;outline-offset:-3px}' +
                       'a[data-wsg-off]:not(:has(img))::after{content:" ○";color:#8e9cad}' +  // --muted
                       'a[data-wsg-off] img{outline:3px dashed #8e9cad;outline-offset:-3px}';
  const mount = () => document.documentElement.append(host, badges);  // a page that starts loading has no <html> yet
  if (document.readyState === 'loading') addEventListener('DOMContentLoaded', mount, {once: true}); else mount();

  ui.addEventListener('click', async e => {
    const b = e.target.closest('button');
    if (!b) return;
    const {go, id, url} = b.dataset;
    const a = api();
    say('');  // a new action: the last error has been seen
    if (go === 'back') history.back();
    else if (go === 'fwd') history.forward();
    else if (go === 'reload') location.reload();
    else if (go === 'home') location.href = HOME;
    else if (go === 'min') {
      shut(true);
      $('.pill').focus();
    } else if (go === 'open') {
      shut(false);
      $('[data-go="lib"]').focus();
    } else if (go === 'pin') {
      const on = b.getAttribute('aria-pressed') !== 'true';
      b.setAttribute('aria-pressed', on);
      const r = await call('lib_option', 'pin', on);
      if (r.error) {
        b.setAttribute('aria-pressed', !on);
        say(r.error);
      }
    }
    else if (go === 'url') { if (/^https?:\/\//i.test(url)) location.href = url; }  // links come from the sites' data
    else if (go === 'close') closeForm(false);
    else if (go === 'lib') openLib();
    else if (!a) return;
    else if (go === 'key') askKey(id ? asks[id] : last.key);
    else if (go === 'save') await save(a);
    else if (go === 'change') await a.change_folder(id ? asks[id].game : last.app);
    else if (go === 'open') a.open_folder(last.app);
    else if (go === 'kept') a.open_kept();
    else if (go === 'use') {
      const r = await a.use_folder(id ? asks[id].game : last.app, b.dataset.path);
      if (r.error) say(r.error);
    } else if (go === 'play') {
      const r = await call('lib_play', last.app);
      if (r.error) say(r.error);
    } else if (go === 'paste') openForm({kind: 'paste'});
    else if (go === 'pastehere') {  // a broken hook: the page's own link, ready to install
      openForm({kind: 'paste'});
      $('#wsg-field').value = location.href;
    }
    else if (go === 'yes' || go === 'anyway' || go === 'cancel') await answer(a, b, id, go);
    else if (go === 'next') {
      const step = asks[id].step;
      const picks = step.groups.map((g, gi) => [...ui.querySelectorAll(`[name="j${id}g${gi}"]`)]
        .filter(i => i.checked).map(i => +i.value));
      await answer(a, b, id, {n: step.n, picks});
    } else if (go === 'login') openForm({kind: 'login'});
  });

  // The page sees key presses in the panel as its own (on our host, not on an input): its shortcuts must not get them.
  for (const type of ['keydown', 'keypress', 'keyup']) ui.addEventListener(type, e => e.stopPropagation());
  ui.addEventListener('keydown', e => {
    if (e.target === addr && (e.key === 'Enter' || e.key === 'Escape')) {
      e.preventDefault();
      if (e.key === 'Enter') goTo(addr.value);
      addr.blur();
      topBar.hidden = true;
      return;
    }
    const enter = e.key === 'Enter' && e.target.id === 'wsg-field' && (e.target.tagName !== 'TEXTAREA' || e.ctrlKey);
    if (!e.target.closest('.ask') || !(e.key === 'Escape' || enter)) return;
    e.preventDefault();  // no keypress: it would click the button that has the focus once the field closes
    if (e.key === 'Escape') closeForm(false);
    else save(api());
  });

  function stepHtml(q, id) {  // a step of a mod's installer: groups of options (its Next button: jobHtml)
    const s = q.step;
    return `<div class="fomod"><b>${esc(q.title)}${s.name ? ': ' + esc(s.name) : ''}</b>` + s.groups.map((g, gi) =>
      `<fieldset><legend>${esc(g.name || 'Options')} <span class="muted">(${esc(g.how)})</span></legend>` +
      g.plugins.map((p, pi) => {
        const fixed = g.type === 'SelectAll' || p.type === 'Required' || p.type === 'NotUsable';
        return `<label><input type="${g.type === 'SelectExactlyOne' ? 'radio' : 'checkbox'}" name="j${id}g${gi}" ` +
          `value="${pi}"${g.on.includes(pi) ? ' checked' : ''}${fixed ? ' disabled' : ''}> ${esc(p.name)}` +
          `${p.type === 'Recommended' ? ' <span class="muted">(recommended)</span>' : ''}` +
          `${p.desc ? `<small>${esc(p.desc)}</small>` : ''}</label>`;
      }).join('') + '</fieldset>').join('') + '</div>';
  }

  function jobHtml(j) {
    const web = !!j.site, q = j.ask, id = j.id;
    const meta = [web && esc(j.site), j.total && `${j.done}/${j.total} ${web ? 'mod' : 'item'}${j.total > 1 ? 's' : ''}`,
      j.size && `${size(j.got)} of ${size(j.size)}`].filter(Boolean).join(' · ');
    let h = `<div class="jh"><b>${esc(j.title)}</b><span class="badge">${esc((web ? WEB : LABEL)[j.state] || j.state)}` +
      `</span></div>${meta ? `<small>${meta}</small>` : ''}`;
    if (j.now) {  // the Steam job downloading now: its bar, the items in progress, and the ones that failed so far
      h += `<progress max="${j.size || j.total}" value="${j.size ? j.got : j.done}"></progress>` + j.now.map(([title, img, got]) =>
        `<div class="item">${/^https:\/\//.test(img) ? `<img src="${esc(img)}" alt="" referrerpolicy="no-referrer">` : '<i></i>'}` +
        `<span class="it"><span>${esc(title)}</span><progress max="1" value="${+got}"></progress></span>` +
        `<em>${Math.round(got * 100)}%</em></div>`).join('');
      if (j.failed.length) h += `<div class="msg">Failed so far:</div><ul class="msg">${j.failed.map(f => `<li>${esc(f)}</li>`).join('')}</ul>`;
    }
    if (j.msg) h += `<div class="msg">${esc(j.msg)}</div>`;
    const b = [];  // the question's answers, before its Cancel
    if (q && q.kind === 'key') b.push(`<button class="pri" data-go="key" data-id="${id}">Set key</button>`,
                                      `<button data-go="url" data-url="${esc(q.url)}">Get a key</button>`);
    if (q && q.kind === 'folder') {
      h += foundHtml(q.found || [], id, q.labels);
      b.push(`<button class="${(q.found || []).length ? '' : 'pri'}" data-go="change" data-id="${id}">` +
             `${(q.found || []).length ? 'Pick another…' : 'Pick folder…'}</button>`);
    }
    if (q && q.kind === 'clash') {
      h += `<ul>${q.lines.map(l => `<li>${esc(l)}</li>`).join('')}</ul>`;
      b.push(`<button class="pri" data-go="yes" data-id="${id}">Install anyway</button>`);
    }
    if (q && q.kind === 'choose') {
      h += stepHtml(q, id);
      b.push(`<button class="pri" data-go="next" data-id="${id}">Next</button>`);
    }
    if (q && q.kind === 'fit') {  // a Minecraft file for another version or mod loader than the instance's
      h += `<ul><li>${esc(q.text)}</li></ul>`;
      b.push(`<button class="pri" data-go="yes" data-id="${id}">Install the version that fits</button>`,
             `<button data-go="anyway" data-id="${id}">Install this file</button>`);
    }
    if (q && q.kind === 'space') {
      h += `<ul><li>It needs about ${size(q.need)}, and drive ${esc(q.drive)} has ${size(q.free)} free.</li></ul>`;
      b.push(`<button class="pri" data-go="yes" data-id="${id}">Download anyway</button>`);
    }
    if (q) h += `<div class="btns">${b.join('')}<button data-go="cancel" data-id="${id}">Cancel</button></div>`;
    if (j.steps && j.steps.length) {
      h += '<div class="steps"><b>To do by hand</b><ul>' + j.steps.map(s => `<li><span>${esc(s.text)}</span>` +
        stepButtons(s) + '</li>').join('') + '</ul></div>';
    }
    return h;
  }

  const foundHtml = (list, id, labels) => list.map((f, i) =>  // folders found on this PC (Minecraft's: named), each with Use this
    `<div class="found">${labels && labels[i] ? `<span><b>${esc(labels[i])}</b>` : ''}` +
    `<code>${esc(f).replace(/[\\/]/g, '$&<wbr>')}</code>${labels && labels[i] ? '</span>' : ''}<button class="pri" data-go="use" ` +
    `data-path="${esc(f)}"${id ? ` data-id="${id}"` : ''}>Use this</button></div>`).join('');

  const stepButtons = s =>  // a step's page, or the folder of the file it is about (modpacks the launcher did not take)
    (/^https?:\/\//i.test(s.url || '') ? `<button data-go="url" data-url="${esc(s.url)}">Open</button>` : '') +
    (s.folder ? '<button data-go="kept">Open folder</button>' : '');

  // A control by its id or data- attributes, to find it again once redrawn.
  const where = el => el.id ? '#' + CSS.escape(el.id) : ['lib', 'go', 'key', 'v', 'id']
    .filter(k => el.dataset[k] !== undefined).map(k => `[data-${k}="${CSS.escape(el.dataset[k])}"]`).join('') || null;

  const put = (sel, html) => {  // only changed parts are redrawn: the rest keeps focus and ticked boxes
    const el = $(sel);
    if (el.wsg === html) return;
    const f = ui.activeElement, at = f && el.contains(f) && where(f);
    el.innerHTML = el.wsg = html;
    const again = at && el.querySelector(at);
    if (again) again.focus();  // the same control, redrawn: keyboard users keep their place
  };

  function render(s) {
    const key = JSON.stringify([s, form && [form.kind, form.k]]);
    if (key === render.key) return;  // unchanged: keep the DOM (and keyboard focus) as is
    render.key = key;
    const here = s.sites.find(([, home]) => onSite(home, location.hostname)), game = s.game_name || gameName();
    put('.bt small', esc([here && here[0], game].filter(Boolean).join(' · ')));
    put('.sites', s.sites.map(([name, home]) => `<button data-go="url" data-url="${esc(home)}"` +
      `${here && here[1] === home ? ' aria-current="page"' : ''}>${esc(name)}</button>`).join(''));
    const tone = /fail/i.test(s.tool) ? 'err' : /ready/i.test(s.tool) ? 'ok' : 'busy';  // SteamCMD's setup
    put('.tool', `<span class="dot ${tone}" aria-hidden="true"></span>` +
      `<span>${esc([s.tool, s.notice].filter(Boolean).join(' · '))}</span>`);
    put('.bar .n', s.count ? `<span class="sr">, </span>${s.count}<span class="sr"> mods</span>` : '');
    put('.pill', `<span class="logo" aria-hidden="true">${svg('down')}</span><span class="sr">Universal Mod Manager</span>` +
      (s.count ? `<span class="n">${s.count}<span class="sr"> mods</span></span>` : '') +
      `<span class="dot ${tone}" title="${esc(s.tool)}" aria-hidden="true"></span><span class="sr">${esc(s.tool)}</span>`);
    $('[data-go="pin"]').setAttribute('aria-pressed', !!s.pin);
    const run = s.jobs.find(j => j.state === 'downloading' || j.state === 'installing');  // the line under the title
    $('.p').style.setProperty('--prog', run ? (run.size ? run.got / run.size : run.done / (run.total || 1)) : 0);
    const k = s.key, f = form || {};
    put('.key', f.kind === 'key' ? field(`Paste your ${esc(f.k.name)}`,
        '<input id="wsg-field" type="password" autocomplete="off" aria-describedby="wsg-note wsg-err">',
        `The app uses it to ${esc(f.k.why)}.${f.k.personal ? ' Use your own key, for your personal use only: the site ' +
          'does not allow sharing one.' : ''} It is saved in settings.json on this PC.`,
        `<button class="pri" data-go="save">Save</button><button data-go="url" data-url="${esc(f.k.url)}">Get a key</button>`)
      : !k ? '' : k.set ? `<div class="line">${svg('key')}<span class="grow">${esc(k.name)} <span class="ok">✓</span>` +
        '<span class="sr"> set</span></span><button class="link" data-go="key">Change</button></div>'
      : `<div class="card${k.optional ? '' : ' warn'}">${svg('key')}<div class="grow"><b>${esc(k.name)}</b>` +
        `<small>${k.optional ? 'Optional: it helps to ' : 'Not set: needed to '}${esc(k.why)}</small>` +
        `<div class="btns"><button class="${k.optional ? '' : 'pri'}" data-go="key">Set key</button>` +
        `<button data-go="url" data-url="${esc(k.url)}">Get a key</button></div></div></div>`);
    const parts = (s.folder || '').split(/[\\/]/).filter(Boolean);  // a set folder: its last two parts, on one line
    put('.folder', s.app && s.folder
      ? `<div class="line" title="${esc(s.folder)}">${svg('folder')}<code class="grow"><span class="sr">` +
        `${onSteam ? 'Mods folder' : 'Folder'}: </span>${esc((parts.length > 2 ? '…\\' : '') + parts.slice(-2).join('\\'))}` +
        '</code><button class="link" data-go="change">Change</button><button class="link" data-go="open">Open</button>' +
        `<button class="link" data-go="play">${/^minecraft(:|$)/.test(s.app) ? 'Open launcher' : 'Play'}</button></div>`
      : s.app
      ? `<div class="card">${svg('folder')}<div class="grow"><small>${onSteam ? 'Mods folder' : 'Folder'} for ` +
        `${game ? esc(game) : 'this game'}</small><code class="muted">` +
        `${s.found.length ? 'Found on this PC:' : 'Not chosen yet: asked on the first install'}</code>` +
        `${foundHtml(s.found)}<div class="btns"><button data-go="change">` +
        `${s.found.length ? 'Pick another…' : 'Pick folder…'}</button></div></div></div>`
      : `<div class="hint">${svg('info')}<span>${onSteam
          ? 'Open a game\'s Workshop and click Download (Steam\'s Subscribe button) on any item.'
          : s.site ? 'Click a mod\'s download or mod manager button: the app installs it, with the mods it requires.'
          : 'Pick a mod site: move the mouse to the top edge of the window, or press Ctrl+L.'}</span></div>`);
    const box = $('.jobs'), old = new Map([...box.children].map(el => [el.dataset.id, el]));
    const els = s.jobs.map(j => {
      asks[j.id] = j.ask;
      const k = JSON.stringify(j);
      let el = old.get(String(j.id));
      if (!el || el.wsg !== k) {
        el = document.createElement('div');
        el.wsg = k;
        el.dataset.id = j.id;
        el.className = `job st-${j.state}`;  // st-: state names (key, folder, login) are also panel parts
        el.innerHTML = jobHtml(j);
      }
      return el;
    });
    if (els.length !== box.children.length || els.some((el, n) => box.children[n] !== el)) box.replaceChildren(...els);
    put('.login', f.kind === 'login' ? field('Steam account name (not your password)',
        `<input id="wsg-field" value="${esc(s.user || '')}" autocomplete="off" spellcheck="false" ` +
        'aria-describedby="wsg-note wsg-err">',
        'A SteamCMD window opens next: type your password and Steam Guard code there. They never go into this app.',
        '<button class="pri" data-go="save">Log in</button>')
      : s.needs_login ? '<button class="pri" data-go="login">Log in to Steam…</button>' : '');
    put('.paste', f.kind === 'paste' ? field('Paste links or Workshop IDs, one per line',
        '<textarea id="wsg-field" rows="5" autocomplete="off" spellcheck="false" aria-describedby="wsg-note wsg-err">' +
        '</textarea>', 'Workshop items and collections, and mod links from Nexus Mods, Thunderstore, Modrinth, ' +
        'CurseForge, mod.io and GameBanana. Ctrl+Enter installs.', '<button class="pri" data-go="save">Install</button>')
      : BROKEN[watch.broken] ? `<div class="say note">${BROKEN[watch.broken]}</div>` +
        '<button class="pri" data-go="pastehere">Paste this page\'s link</button>'
      : s.site || onHome ? '<button data-go="paste">Paste links…</button>' : '');
    const asking = s.jobs.filter(j => j.ask).map(j => j.id).join();
    const active = s.jobs.filter(j => j.ask || !['done', 'failed', 'cancelled'].includes(j.state));
    const fresh = active.some(j => !panel.seen.has(j.id));  // a job that started since: show it
    active.forEach(j => panel.seen.add(j.id));
    if (panel.shut === undefined) shut(!s.pin && !active.length && !form && !BROKEN[watch.broken]);
    else if (fresh || (asking && asking !== render.asking) || (watch.broken && watch.broken !== panel.broken)) shut(false);
    render.asking = asking;  // a new question opens the panel too
    panel.broken = watch.broken;
  }

  // ---- the Library: a layer over the whole window, one row per mod of a game ----

  const STATE = {  // a row's status: its icon and word come first, colour third
    ok: ['✓', 'Installed'], update: ['↑', 'Update'], missing: ['!', 'Missing files'], changed: ['≠', 'Changed'],
    replaced: ['⚡', 'Replaced'],
    step: ['•', 'Needs a step'], failed: ['✕', 'Failed'], off: ['○', 'Turned off'], gone: ['✕', 'Not on Steam'],
  };
  const FILTERS = [['all', 'All'], ['updates', 'Updates'], ['problems', 'Problems'], ['off', 'Turned off']];
  const SORTS = [['name', 'Name'], ['size', 'Size'], ['date', 'Date'], ['status', 'Status']];
  const RANK = ['failed', 'missing', 'changed', 'replaced', 'gone', 'step', 'update', 'ok', 'off'];  // problems first
  const BY = {size: (x, y) => y.size - x.size, date: (x, y) => (y.date || 0) - (x.date || 0),  // biggest, newest first
              status: (x, y) => RANK.indexOf(x.status) - RANK.indexOf(y.status)};  // ties keep the names' order
  const fits = (r, f) => f === 'all' || (f === 'updates' ? r.newer : f === 'off' ? r.status === 'off'
    : ['missing', 'changed', 'replaced', 'step', 'failed', 'gone'].includes(r.status));
  const LISTED = {  // a mod of an imported mod list
    new: 'New', installed: 'Installed', other: 'Another version installed', off: 'Turned off',
    cannot: 'The app cannot install it from the list', disabled: 'Off in the profile: not installed',
  };
  const names = list => list.slice(0, 3).join(', ') + (list.length > 3 ? ` and ${list.length - 3} more` : '');
  const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
  // data: what the app sent; sel: ticked rows; shown: rows whose required mods show; menu: the row whose ⋯ menu is
  // open; ask: the inline question; note: the last result; preview: an imported list; keys: the rows shown;
  // from: where focus goes back to after a question; seen: the app's change counter when last loaded
  const lib = {open: false, game: '', data: null, q: '', filter: 'all', sort: 'name', tab: 'mods', sel: new Set(), shown: new Set(),
               menu: '', ask: null, note: null, preview: null, prof: '', keys: [], from: null, seen: undefined, n: 0,
               stopping: false, backups: null, clash: null, health: null, found: null};  // backups: the Backups tab's
  // rows, once loaded; clash: the files a mod shares with others ({key, title, rows}), shown in place of the list;
  // health: Check this game's problems, once checked; found: Find mods' search ({q, groups, fits}), groups once back

  async function call(name, ...args) {  // a Library call: it carries the token; errors come back as {error}
    const a = api();
    if (!a || !a[name]) return {error: 'The app is still starting: try again in a moment.'};
    try {
      return (await a[name](TOKEN, ...args)) || {};
    } catch (err) {
      return {error: String((err && err.message) || err)};
    }
  }

  async function loadLib(fresh = false) {  // fresh: the Library opened a game, whose files the app checks again
    const n = ++lib.n;
    lib.seen = last.lib;
    const d = await call('lib_library', lib.game, fresh);
    if (n !== lib.n || !lib.open) return;  // another load started meanwhile, or the Library was closed
    if (d.error) return tell(d.error, 'err');
    d.rows.sort((x, y) => ORDER.compare(x.title, y.title));
    const keys = new Set(d.rows.map(r => r.key));
    for (const k of lib.sel) if (!keys.has(k)) lib.sel.delete(k);
    lib.game = d.game;
    lib.data = d;
    const profiles = Object.keys(d.profiles).sort();
    if (!profiles.includes(lib.prof)) lib.prof = d.profile || profiles[0] || '';
    renderLib();
    if (lib.tab === 'backups' && !d.steam && d.there) loadBackups();  // an install may have kept more files
  }

  function tell(text, kind = 'ok') {  // the Library's last result or error, above the list
    lib.note = text ? {text, kind} : null;
    renderLib();
  }

  const show = (r, text) => {  // a call's result: its error, or what it did; then the rows as they are now
    tell(r.error || text || '', r.error ? 'err' : 'ok');
    if (!r.error) loadLib();
  };

  function openLib(game) {  // game: a home page card's; else the page's, or the one shown last
    Object.assign(lib, {open: true, game: game || last.app || lib.game, ask: null, note: null, menu: '', preview: null,
                        backups: null, clash: null, health: null, found: null});
    $('.lib').hidden = false;
    renderLib();
    $('#wsg-q').focus();
    loadLib(true);
  }

  function closeLib() {
    lib.open = false;
    lib.n++;  // a load still running is dropped
    $('.lib').hidden = true;
    $('[data-go="lib"]').focus();
  }

  function ask(q, from) {  // an inline question: q.text, q.lines, q.field (a name), q.yes, and q.run() on yes
    Object.assign(lib, {ask: q, note: null, menu: '', from});
    renderLib();
    ($('#wsg-pname') || $('.lask [data-lib="yes"]')).focus();
  }

  function endAsk() {
    lib.ask = null;
    renderLib();
    ((lib.from && $(lib.from)) || $('[data-lib="all"]') || $('#wsg-q')).focus();
  }

  function tree(rows, by) {  // [row, depth, its required mods] in order: each mod under the first mod that needed it
    const up = new Map();
    for (const r of rows) {
      const p = r.parents.find(k => k !== r.key && by.has(k));
      if (p) up.set(r.key, p);
    }
    for (const r of rows) {  // a loop (A needs B, B needs A): one of its mods goes to the top
      const seen = new Set();
      for (let k = up.get(r.key); k !== undefined && !seen.has(k); k = up.get(k)) {
        if (k === r.key) {
          up.delete(r.key);
          break;
        }
        seen.add(k);
      }
    }
    const kids = new Map(), out = [];
    for (const r of rows) if (up.has(r.key)) kids.set(up.get(r.key), [...(kids.get(up.get(r.key)) || []), r]);
    const walk = (r, depth) => {
      const ks = kids.get(r.key) || [];
      out.push([r, depth, ks]);
      if (lib.shown.has(r.key)) ks.forEach(k => walk(k, depth + 1));
    };
    rows.filter(r => !up.has(r.key)).forEach(r => walk(r, 0));
    return out;
  }

  function menuHtml(r) {  // a row's ⋯ menu
    const k = esc(r.key);
    return `<div class="menu" role="menu" aria-label="${esc(r.title)}">` + [
      /^https?:\/\//.test(r.page) && ['page', 'Open page'], ['show', 'Show files'],
      r.source === 'Steam' && ['rate', 'Rate on Steam'], r.source === 'Nexus Mods' && r.endorse && ['endorse', 'Endorse'],
      r.newer && r.status !== 'off' && ['update1', 'Update'], r.redeploy && ['redeploy', 'Redeploy'],
      ['again', 'Reinstall'], ['remove1', 'Remove…'],
    ].filter(Boolean).map(([go, name]) => `<button role="menuitem" data-lib="${go}" data-key="${k}">${name}</button>`)
      .join('') + '</div>';
  }

  function rowHtml(r, depth, kids, by, flat) {  // every row has its controls in the same places
    const [icon, word] = STATE[r.status] || ['?', r.status];
    const k = esc(r.key), open = lib.menu === r.key, on = r.status !== 'off';
    const needers = r.parents.filter(p => p !== r.key && by.has(p)).map(p => by.get(p).title);
    const nested = !flat && depth > 0, others = nested ? needers.slice(1) : needers;
    const notes = [...r.notes, ...(others.length ? [`${nested ? 'Also needed' : 'Needed'} by ${names(others)}`] : [])];
    const meta = [r.source === 'Steam' ? r.date && 'updated ' + day(r.date) : r.version, r.size && size(r.size)]
      .filter(Boolean).join(' · ');
    const thumb = /^https:\/\//.test(r.thumb)
      ? `<img src="${esc(r.thumb)}" alt="" loading="lazy" referrerpolicy="no-referrer">`
      : `<span class="tile" aria-hidden="true">${esc((r.title.match(/[\p{L}\p{N}]/u) || ['?'])[0].toUpperCase())}</span>`;
    const status = `<span aria-hidden="true">${icon}</span> ${word}`;
    return `<div class="lrow rs-${esc(r.status)}${depth ? ' kid' : ''}${open ? ' open' : ''}" role="listitem" ` +
      `style="--depth:${depth}">` +
      `<input type="checkbox" data-lib="sel" data-key="${k}"${lib.sel.has(r.key) ? ' checked' : ''} ` +
      `aria-label="Select ${esc(r.title)}">${thumb}` +
      `<div class="info"><div class="t"><b>${esc(r.title)}</b> <span class="chip">${esc(r.source)}</span>` +
      (meta ? ` <span class="muted">${esc(meta)}</span>` : '') + '</div>' +
      (notes.length ? `<div class="notes">${notes.map(esc).join(' · ')}</div>` : '') +
      (kids.length ? `<button class="link" data-lib="kids" data-key="${k}" aria-expanded="${lib.shown.has(r.key)}">` +
        `${lib.shown.has(r.key) ? 'Hide' : '+' + kids.length} required</button>` : '') +
      (r.clash ? `<button class="link" data-lib="clash" data-key="${k}">Clashing files…</button>` : '') + '</div>' +
      (r.status === 'step' ? `<button class="link state" data-lib="tab" data-v="todo">${status}</button>`
        : `<span class="state">${status}</span>`) +
      `<button role="switch" aria-checked="${on}" data-lib="turn" data-key="${k}" aria-label="${esc(r.title)}">` +
      `${on ? 'On' : 'Off'}</button><span class="mw"><button class="ico" data-lib="menu" data-key="${k}" aria-haspopup="menu" ` +
      `aria-expanded="${open}" aria-label="More for ${esc(r.title)}">⋯</button>${open ? menuHtml(r) : ''}</span></div>`;
  }

  function othersHtml(d) {  // folders with this game's mods that it does not use now
    if (!d.others || !d.others.length) return '';
    return '<p class="muted">Other folders with mods of this game:</p><ul class="todo bk">' + d.others.map((o, i) =>
      `<li><span><b>${esc(o.folder)}</b> <span class="muted">${plural(o.count, 'mod')}</span></span>` +
      `<button data-lib="oswitch" data-v="${i}">Switch to this folder</button>` +
      `<button data-lib="oforget" data-v="${i}">Forget…</button></li>`).join('') + '</ul>';
  }

  function rowsHtml(d) {
    if (!lib.data) return '<p class="muted">Loading…</p>';
    if (!d.game) return '<p class="muted">No games yet. Download a Workshop item, or install a mod from a mod site, ' +
                        'and its game shows here.</p>';
    if (!d.there) return `<p class="err">This game's folder is not there: <code>${esc(d.folder)}</code>. ` +
                         'Pick it again in the panel (Change…).</p>';
    const q = lib.q.trim().toLowerCase(), flat = !!q || lib.filter !== 'all', by = new Map(d.rows.map(r => [r.key, r]));
    const all = BY[lib.sort] ? [...d.rows].sort(BY[lib.sort]) : d.rows;  // the rows come sorted by name
    const list = flat ? all.filter(r => fits(r, lib.filter) && (r.title.toLowerCase().includes(q) ||
      r.key.toLowerCase().includes(q))).map(r => [r, 0, []]) : tree(all, by);
    const total = list.reduce((n, [r]) => n + (r.size || 0), 0);
    lib.keys = list.map(([r]) => r.key);
    if (!list.length) return `<p class="muted">${d.rows.length ? 'No mod fits.' : 'No mods installed yet.'}</p>`;
    const n = lib.sel.size;  // what to do with the selection shows in place of the count: the rows do not move
    return `<div class="lrow lhead"><input type="checkbox" data-lib="all"${lib.keys.every(k => lib.sel.has(k)) ? ' checked' : ''}` +
      ` aria-label="Select the ${list.length} mods shown">` + (n ? `<span class="row4"><b>${n} selected</b>` +
        '<button data-lib="on">Turn on</button><button data-lib="off">Turn off</button>' +
        '<button class="dan" data-lib="remove">Remove…</button><button data-lib="none">Clear selection</button></span>'
        : `<span class="muted">${plural(list.length, 'mod')} shown${total ? ' · ' + size(total) : ''}</span>`) + '</div>' +
      `<div role="list">${list.map(([r, depth, kids]) => rowHtml(r, depth, kids, by, flat)).join('')}</div>`;
  }

  function clashHtml() {  // the files a mod shares with mods that are on: the game uses one version of each
    const c = lib.clash, by = new Map();
    if (!c.rows) return '<p class="muted">Loading…</p>';
    for (const f of c.rows) by.set(f.other, [...(by.get(f.other) || []), f]);
    const use = (win, lose, title, rel, all) => `<button data-lib="prefer" data-key="${esc(win)}" data-v="${esc(lose)}"` +
      `${rel ? ` data-rel="${esc(rel)}"` : ''}${all ? '' : ' disabled'}>Use ${esc(title)}'s version${rel ? '' : ' of all'}</button>`;
    return `<div class="lq"><p>Files <b>${esc(c.title)}</b> shares with other mods that are on. The game uses one ` +
      'version of each: switching takes no download.</p><button data-lib="noclash">Back to the list</button></div>' +
      (by.size ? '' : '<p class="muted">No file shared with a mod that is on.</p>') +
      [...by].map(([other, fs]) => {
        const name = fs[0].title, mine = fs.filter(f => f.winner === c.key).length;
        return `<div class="lq"><p><b>${esc(c.title)}</b> and <b>${esc(name)}</b>: ${plural(fs.length, 'file')}</p>` +
          use(c.key, other, c.title, '', mine < fs.length) + ' ' + use(other, c.key, name, '', mine > 0) + '</div>' +
          '<ul class="todo">' + fs.map(f => {
            const ours = f.winner === c.key;
            return `<li><span><b>${esc(f.rel)}</b> <span class="muted">${esc(ours ? c.title : name)}'s version is used` +
              `</span></span>${ours ? use(other, c.key, name, f.rel, true) : use(c.key, other, c.title, f.rel, true)}</li>`;
          }).join('') + '</ul>';
      }).join('');
  }

  async function loadClash() {
    const c = lib.clash, r = await call('lib_clashes', lib.game, c.key);
    if (lib.clash !== c || !lib.open) return;
    if (r.error) {
      lib.clash = null;
      return tell(r.error, 'err');
    }
    c.rows = r.files;
    renderLib();
  }

  function todoHtml(d) {
    if (!d.todo.length) return '<p class="muted">Nothing to do by hand for this game.</p>';
    return '<ul class="todo">' + d.todo.map((s, i) => `<li><span>${esc(s.text)}</span>` + stepButtons(s) +
      `<button data-lib="done" data-v="${i}">Done</button></li>`).join('') + '</ul>';
  }

  function backupsHtml() {  // the game files mods replaced, kept by the app
    const b = lib.backups;
    if (!b) return '<p class="muted">Loading…</p>';
    if (!b.rows.length) return '<p class="muted">No game files kept: no mod replaced one.</p>';
    return `<p class="muted">The game's own files that mods replaced, kept in <code>${esc(b.folder)}</code>.</p>` +
      '<ul class="todo bk">' + b.rows.map((r, i) => `<li><span><b>${esc(r.rel)}</b> <span class="muted">` +
        `${esc([size(r.size), day(r.date), r.owner && 'replaced by ' + r.owner].filter(Boolean).join(' · '))}</span></span>` +
        `<button data-lib="brestore" data-v="${i}">Restore</button>` +
        `<button data-lib="brecycle" data-v="${i}">Recycle…</button></li>`).join('') + '</ul>';
  }

  async function loadBackups() {
    const game = lib.game, r = await call('lib_backups', game);
    if (game !== lib.game || !lib.open) return;
    if (r.error) return tell(r.error, 'err');
    lib.backups = r;
    renderLib();
  }

  async function loadHealth() {  // Check this game: every file is checked, so it takes a moment
    const game = lib.game;
    lib.health = null;
    renderLib();
    const r = await call('lib_health', game);
    if (game !== lib.game || !lib.open) return;
    if (r.error) return tell(r.error, 'err');
    lib.health = r;
    renderLib();
  }

  function healthHtml() {
    const h = lib.health;
    if (!h) return '<p class="muted">Checking every mod of this game…</p>';
    const again = '<p><button data-lib="tab" data-v="health">Check again</button></p>';
    if (!h.problems.length) return '<p class="muted">No problems found: the mods these mods need are installed and on, ' +
      'no two mods that do not work together are on, no file changed outside the app, and the game\'s own list has ' +
      'every mod on.</p>' + again;
    return '<ul class="todo">' + h.problems.map((p, i) => `<li><span>${esc(p.text)}</span>` + p.fix.map(([label, act, x], j) =>
      act === 'open' ? stepButtons({url: x}) : `<button data-lib="fix" data-v="${i}.${j}">${esc(label)}</button>`).join('') +
      '</li>').join('') + '</ul>' + again;
  }

  async function fix(v) {  // a Check this game fix; then the game is checked again
    const [i, j] = v.split('.').map(Number), [, act, keys] = lib.health.problems[i].fix[j];
    if (act === 'on' || act === 'off') {
      lib.from = '[data-lib="none"]';
      await turn(keys, act === 'on');
    } else {
      const one = ['redeploy', 'again', 'fit'].includes(act);  // fit: a Minecraft mod's version for the instance
      const r = await call({install: 'lib_install', redeploy: 'lib_redeploy', again: 'lib_reinstall', fit: 'lib_reinstall',
                            activate: 'lib_activate'}[act], lib.game, one ? keys[0] : keys, ...(act === 'fit' ? [true] : []));
      show(r, {install: 'Installing: the progress shows above.', redeploy: 'Put its files back from its staging folder.',
               again: 'Installing it again: the progress shows above.', activate: "Turned on in the game's own list.",
               fit: 'Installing the version that fits: the progress shows above.'}[act]);
      if (r.error) return;
    }
    if (lib.tab === 'health') await loadHealth();
  }

  async function backup(go, v) {  // Restore (asks first when a mod has its own file there) or Recycle (asks first)
    const r0 = lib.backups.rows[+v], restore = go === 'brestore';
    const run = async () => {
      const r = await call('lib_backups', lib.game, restore ? 'restore' : 'recycle', [r0.rel]);
      if (r.error) return tell(r.error, 'err');
      tell(r.failed.length ? `Could not ${restore ? 'put back' : 'recycle'} ${r0.rel}: ${r.failed[0][1]}`
        : restore ? `Put the game's own ${r0.rel} back.` : `${r0.rel} went to the Recycle Bin.`, r.failed.length ? 'err' : 'ok');
      lib.backups = r;
      loadLib();
    };
    if (restore && !r0.owner) return run();
    ask(restore ? {text: `Put the game's own ${r0.rel} back? The file ${r0.owner} put there goes to the Recycle Bin, ` +
                         `and ${r0.owner} may not work without it.`, yes: 'Put back', run}
      : {text: `Send the game's own ${r0.rel} to the Recycle Bin?` + (r0.owner ? ` Removing ${r0.owner} then cannot ` +
               'put it back.' : ''), yes: 'Recycle', danger: true, run}, `[data-lib="${go}"][data-v="${v}"]`);
  }

  function previewHtml() {  // an imported mod list, before anything is installed
    const p = lib.preview, count = s => p.rows.filter(r => r.state === s).length, go = count('new') + count('other');
    const parts = [['new', 'new'], ['installed', 'installed'], ['other', 'with another version installed'],
      ['off', 'turned off'], ['cannot', 'the app cannot install']].filter(([s]) => count(s)).map(([s, w]) => `${count(s)} ${w}`);
    return `<div class="lq"><p>${p.pack ? `<b>${esc(p.pack)}</b>, for ${esc(p.name)}` : `Mod list for <b>${esc(p.name)}</b>`}, ` +
      `${plural(p.rows.length, 'mod')}${parts.length ? ': ' + parts.join(', ') : ''}.</p>` +
      `${p.note ? `<p class="muted">${esc(p.note)}</p>` : ''}<button class="pri" data-lib="go"${go ? '' : ' disabled'}>Install all (${go})` +
      '</button> <button data-lib="nogo">Cancel</button></div><div role="list">' + p.rows.map(r =>
        `<div class="prow" role="listitem"><b>${esc(r.title)}</b><span class="muted">${esc(r.version)}</span>` +
        `<span>${esc(LISTED[r.state] || r.state)}</span></div>`).join('') + '</div>';
  }

  function askHtml() {
    const q = lib.ask, n = lib.note;
    const noteHtml = n ? `<div class="${n.kind}" role="${n.kind === 'err' ? 'alert' : 'status'}">${esc(n.text)}</div>` : '';
    if (!q) return noteHtml;
    return `<div class="lq${q.danger ? ' dz' : ''}" role="group" aria-label="${esc(q.text)}"><p>${esc(q.text)}</p>` +
      ((q.lines || []).length ? `<ul>${q.lines.map(l => `<li>${esc(l)}</li>`).join('')}</ul>` : '') +
      (q.field ? `<label>${esc(q.field)} <input id="wsg-pname" maxlength="40" autocomplete="off" spellcheck="false" ` +
                 `value="${esc(q.value || '')}"></label> ` : '') +
      `<button class="${q.danger ? 'dan' : 'pri'}" data-lib="yes">${esc(q.yes)}</button> <button data-lib="no">Cancel</button>` +
      (n && n.kind === 'err' ? noteHtml : '') + '</div>';
  }

  const NO_DATA = {game: '', rows: [], todo: [], games: [], profiles: {}, there: false, steam: false};

  function renderLib() {
    if (!lib.open) return;
    const d = lib.data || NO_DATA, rows = d.rows;
    put('#wsg-game', d.games.length ? d.games.map(([k, name]) =>
      `<option value="${esc(k)}"${k === d.game ? ' selected' : ''}>${esc(name)}</option>`).join('')
      : '<option value="">No games yet</option>');
    const kept = !d.steam && d.there, tab = lib.tab === 'backups' && !kept ? 'mods' : lib.tab;  // Workshop items replace nothing
    put('.ltabs', `<button data-lib="tab" data-v="mods" aria-pressed="${tab === 'mods'}">Mods ` +
      `<span class="cnt">${rows.length}</span></button><button data-lib="tab" data-v="todo" ` +
      `aria-pressed="${tab === 'todo'}">To do <span class="cnt">${d.todo.length}</span></button>` +
      (kept ? `<button data-lib="tab" data-v="backups" aria-pressed="${tab === 'backups'}">Backups` +
              `${lib.backups ? ` <span class="cnt">${lib.backups.rows.length}</span>` : ''}</button>` : '') +
      (d.there ? `<button data-lib="tab" data-v="health" aria-pressed="${tab === 'health'}">Check this game` +
                 `${lib.health ? ` <span class="cnt">${lib.health.problems.length}</span>` : ''}</button>` : '') +
      (d.game ? `<button data-lib="tab" data-v="find" aria-pressed="${tab === 'find'}">Find mods</button>` : ''));
    put('.lchips', FILTERS.map(([v, name]) => `<button data-lib="filter" data-v="${v}" aria-pressed="${lib.filter === v}">` +
      `${name} <span class="cnt">${rows.filter(r => fits(r, v)).length}</span></button>`).join(''));
    const mc = /^minecraft(:|$)/.test(d.game), ts = /^thunderstore:/.test(d.game), off = d.there ? '' : ' disabled';
    const item = (go, name, more = '') => `<button role="menuitem" data-lib="${go}"${more}>${name}</button>`;
    const menu = (key, label, face, items) => `<span class="mw"><button${face === label ? '' : ` class="ico" title="${label}"`}` +
      ` data-lib="menu" data-key="${key}" aria-haspopup="menu" aria-expanded="${lib.menu === key}" aria-label="${label}">` +
      `${face}${face === label ? '<span aria-hidden="true">▾</span>' : ''}</button>${lib.menu === key ? `<div class="menu" role="menu" aria-label="${label}">${items}</div>` : ''}</span>`;
    const profiles = Object.keys(d.profiles).sort();
    put('.lfile', menu('#share', 'Share', 'Share', item('export', 'Export list…', off) +
        (mc ? item('export', 'Export modpack…', ` data-v="mrpack"${off}`) : '') +
        (ts ? item('export', 'Export profile…', ` data-v="r2z"${off}`) + item('sharecode', 'Share as code', off) : '') +
        item('import', `Import${mc ? ' list or modpack' : ts ? ' list or profile' : ' list'}…`) +
        (ts ? item('importcode', 'Import code…', off) : '') +
        (d.steam ? item('copy', 'Copy Workshop IDs', rows.length ? '' : ' disabled') : '')) +
      menu('#prof', 'Profiles', 'Profiles', (profiles.length ? '<label class="mlabel">Profile <select id="wsg-prof">' +
          profiles.map(p => `<option value="${esc(p)}"${p === lib.prof ? ' selected' : ''}>${esc(p)}` +
            `${p === d.profile ? ' (in use)' : ''}</option>`).join('') + '</select></label>' + item('puse', 'Use') : '') +
        item('psave', d.ts ? 'New profile…' : 'Save as profile…', d.there ? '' : ' disabled') +
        (profiles.length ? item('pdel', 'Delete…') : '')) +
      '<label>Sort <select id="wsg-sort">' + SORTS.map(([v, name]) =>
        `<option value="${v}"${lib.sort === v ? ' selected' : ''}>${name}</option>`).join('') + '</select></label>');
    put('.lprof', menu('#gear', 'Settings', svg('gear'),
      `<label class="mlabel"><input type="checkbox" data-lib="auto"${d.check_on_start ? ' checked' : ''}> ` +
      'Check for updates when the app starts</label>' +
      '<label class="mlabel">Keep downloaded files <select data-lib="keep">' + [0, 2, 5, 10, 20].map(n =>
        `<option value="${n}"${n === (d.keep_gb || 0) ? ' selected' : ''}>${n ? `up to ${n} GB` : 'no'}</option>`).join('') +
      '</select></label>' +
      `<label class="mlabel"><input type="checkbox" data-lib="links"${d.links ? ' checked' : ''}> Open mod manager links ` +
      'from my browser</label>' + item('debug', 'Copy debug info')));
    renderProgress();
    put('.lask', askHtml());
    put('.lbody', lib.preview ? previewHtml() : lib.clash ? clashHtml() : tab === 'todo' ? todoHtml(d)
      : tab === 'backups' ? backupsHtml() : tab === 'health' && d.there ? healthHtml() : tab === 'find' ? findHtml()
      : rowsHtml(d) + othersHtml(d));
  }

  async function loadFind() {  // Find mods: the search box's text goes to the mod sites that have this game
    const game = lib.game, q = lib.q.trim(), f = {q, groups: null, fits: ''};
    Object.assign(lib, {found: f, tab: 'find', preview: null, clash: null});
    renderLib();
    const r = await call('lib_find', game, q);
    if (lib.found !== f || game !== lib.game || !lib.open) return;  // another search, game or close meanwhile
    if (r.error) {
      lib.found = null;
      return tell(r.error, 'err');
    }
    Object.assign(f, {groups: r.groups, fits: r.fits});
    renderLib();
  }

  function findHtml() {  // what each site found
    const f = lib.found;
    if (!f) return '<p class="muted">Type what you look for in Search mods, above, and press Enter: the app asks the mod ' +
      'sites that have this game (Modrinth, Thunderstore, CurseForge, mod.io and GameBanana).</p>';
    if (!f.groups) return `<p class="muted">Searching the mod sites for “${esc(f.q)}”…</p>`;
    if (!f.groups.length) return "<p class=\"muted\">None of the sites the app searches has this game: use its mod site's own " +
      'search.</p>';
    return (f.fits ? `<p class="muted fnote">Mods for ${esc(f.fits)}, as this instance is.</p>` : '') +
      f.groups.map((g, i) => `<h3 class="fsite">${esc(g.name)}</h3>` + (g.error ? `<p class="muted">${esc(g.error)}</p>`
        : !g.results.length ? `<p class="muted">Nothing found for “${esc(f.q)}”.</p>` : '<div role="list">' + g.results.map((r, j) => {
          const icon = /^https:\/\//.test(r.icon) ? `<img src="${esc(r.icon)}" alt="" loading="lazy" referrerpolicy="no-referrer">`
            : '<i></i>', about = [r.author && 'by ' + r.author, r.stat].filter(Boolean).join(' · ');
          return `<div class="frow" role="listitem">${icon}<span><b>${esc(r.title)}</b> <span class="muted">${esc(about)}</span>` +
            (r.summary ? `<br><span class="muted">${esc(r.summary)}</span>` : '') + '</span>' +
            `<button data-lib="fpage" data-v="${i}.${j}">Page</button><button class="pri" data-lib="fget" data-v="${i}.${j}"` +
            (r.installed ? ' disabled>Installed' : '>Install') + '</button></div>';
        }).join('') + '</div>')).join('');
  }

  function renderProgress() {  // the update check's and the downloads' progress: tick() redraws only these, not the rows
    if (!lib.open) return;
    const d = lib.data || NO_DATA, c = last.check, can = d.rows.filter(r => r.newer && r.status !== 'off').length;
    put('.lact', (c && c.game === d.game ? '<span class="checking"><span class="spin" aria-hidden="true"></span>' +
        `Checking ${c.done} of ${c.total || '…'}…</span><button data-lib="stop">Stop</button>`
      : `<button data-lib="check"${c || !d.there ? ' disabled' : ''}>${svg('reload')}Check for updates</button>`) +
      `<button class="pri" data-lib="update"${can ? '' : ' disabled'}>Update all (${can})</button>` +
      `<button data-lib="files"${d.there && d.rows.length ? '' : ' disabled'}>Check files</button>` +
      (d.sort ? '<button data-lib="sort">Sort</button>' : '') + (d.loot ? '<button data-lib="loot">Open LOOT</button>' : '') +
      `<button data-lib="folder"${d.there ? '' : ' disabled'}>${svg('folder')}Open folder</button>` +
      `<button data-lib="play"${d.game ? '' : ' disabled'}>${/^minecraft(:|$)/.test(d.game) ? 'Open launcher' : 'Play'}</button>` +
      (d.ts ? '<button data-lib="vanilla">Play vanilla</button>' : ''));
    const jobs = (last.jobs || []).filter(j => j.game === d.game && !['done', 'failed', 'cancelled'].includes(j.state));
    put('.lprog', jobs.map(j => `<div class="job st-${j.state}">${jobHtml(j)}</div>`).join(''));
  }

  async function turn(keys, on, force = false) {
    const by = new Map(lib.data.rows.map(r => [r.key, r]));
    keys = keys.filter(k => by.has(k) && (by.get(k).status === 'off') === on);  // the others are that way already
    if (!keys.length) return tell(`They are ${on ? 'on' : 'off'} already.`);
    const r = await call('lib_turn', lib.game, keys, on, force);
    if (r.error) return tell(r.error, 'err');
    if (r.asks.length) {
      return ask({text: 'Turning on clashes with mods that are on:', lines: r.asks, yes: 'Turn on anyway',
                  run: () => turn(keys, true, true)}, lib.from);
    }
    const done = keys.length - r.failed.length;
    tell([done && `Turned ${on ? 'on' : 'off'} ${plural(done, 'mod')}.`, r.failed.length &&
      `Could not turn ${on ? 'on' : 'off'}: ${r.failed.map(([t, why]) => `${t} (${why})`).join('; ')}`]
      .filter(Boolean).join(' '), r.failed.length ? 'err' : 'ok');
    loadLib();
  }

  async function update(keys) {
    const r = await call('lib_update', lib.game, keys);
    if (r.error) return tell(r.error, 'err');
    const queued = keys.length - r.skipped - r.steps;
    show(r, [queued && `Updating ${plural(queued, 'mod')}: the progress shows above.`,
      r.steps && `${plural(r.steps, 'mod')} need a click on their page: see To do.`,
      r.skipped && `Skipped ${plural(r.skipped, 'turned-off mod')}: turn them on to update them.`].filter(Boolean).join(' '));
  }

  function askRemove(keys, from) {
    const d = lib.data, by = new Map(d.rows.map(r => [r.key, r])), going = new Set(keys);
    const rows = keys.filter(k => by.has(k)).map(k => by.get(k)), files = rows.reduce((n, r) => n + r.files, 0);
    const needers = [...new Set(rows.flatMap(r => r.parents))].filter(k => !going.has(k) && by.has(k))
      .map(k => by.get(k).title);
    ask({text: `Remove ${rows.length === 1 ? rows[0].title : plural(rows.length, 'mod')}` +
               `${files ? ` (${plural(files, 'file')})` : ''}? ${rows.length === 1 ? 'It goes' : 'They go'} to the ` +
               `Recycle Bin.${d.steam ? '' : ` Game files ${rows.length === 1 ? 'it' : 'they'} replaced are put back.`}`,
         lines: needers.length ? [`Still needed by: ${names(needers)}`] : [],
         yes: needers.length ? 'Remove anyway' : 'Remove', danger: true,
         run: async () => {
           const r = await call('lib_remove', d.game, keys);
           if (r.error) return tell(r.error, 'err');
           keys.forEach(k => lib.sel.delete(k));
           const gone = !r.removed ? !r.failed.length && 'Removed.'  // a mod with no files left
             : d.steam ? `Removed ${plural(r.removed, 'mod')}: ${r.removed === 1 ? 'it is' : 'they are'} in the Recycle Bin.`
             : `Removed: ${plural(r.removed, 'file')} went to the Recycle Bin.`;
           tell([gone, r.restored && `${plural(r.restored, 'game file')} put back.`, r.failed.length &&
             `Could not remove ${r.failed.map(([what, why]) => `${what} (${why})`).join('; ')}`].filter(Boolean).join(' '),
             r.failed.length ? 'err' : 'ok');
           loadLib();
         }}, from);
  }

  function askUse() {
    const d = lib.data, name = lib.prof, want = new Set(d.profiles[name] || []), have = new Set(d.rows.map(r => r.key));
    if (d.ts) return ask({text: `Use the profile "${name}"? The game loads its mods from now on, and the Library shows ` +
                               'them. No files move.', yes: 'Use profile', run: async () => {
                           const r = await call('lib_profile', d.game, 'use', name);
                           show(r, `Using the profile "${name}".`);
                         }}, '[data-lib="menu"][data-key="#prof"]');
    const on = d.rows.filter(r => r.status === 'off' && want.has(r.key)).length;
    const off = d.rows.filter(r => r.status !== 'off' && !want.has(r.key)).length;
    const gone = [...want].filter(k => !have.has(k)).length;
    const what = [[on, 'on'], [off, 'off']].filter(([n]) => n).map(([n, w]) => `${plural(n, 'mod')} turn${n === 1 ? 's' : ''} ${w}`);
    ask({text: `Use the profile "${name}"? ${what.length ? what.join(' and ') + '.' : 'Nothing changes.'}`,
         lines: gone ? [`${plural(gone, 'mod')} of it ${gone === 1 ? 'is' : 'are'} not installed any more.`] : [],
         yes: 'Use profile', run: async () => {
           const r = await call('lib_profile', d.game, 'use', name);
           if (r.error) return tell(r.error, 'err');
           tell(r.failed.length ? `Some mods did not change: ${r.failed.map(([t, why]) => `${t} (${why})`).join('; ')}`
             : `Using the profile "${name}".`, r.failed.length ? 'err' : 'ok');
           loadLib();
         }}, '[data-lib="menu"][data-key="#prof"]');
  }

  function previewOf(r) {  // an imported list, pack or profile: what installing it would do, before it does
    if (r.rows) {
      Object.assign(lib, {preview: r, tab: 'mods', note: null});
      renderLib();
    } else if (!r.cancelled) show(r);
  }

  async function importCode() {
    const r = await call('lib_import_code', lib.game, (lib.ask.value || '').trim());
    if (r.error) {
      tell(r.error, 'err');
      return true;  // the field stays open, with the error under it
    }
    lib.ask = null;
    previewOf(r);
  }

  async function saveProfile() {
    const name = (lib.ask.value || '').trim(), r = await call('lib_profile', lib.game, 'save', name);
    if (r.error) {
      tell(r.error, 'err');
      return true;  // the field stays open, with the error under it
    }
    lib.prof = name;
    show(r, lib.data.ts ? `Made the profile "${name}", and using it: mods you install now go into it.`
      : `Saved the profile "${name}": the mods that are on now.`);
  }

  async function copyText(text, from) {  // true once text is on the clipboard; from: the button, focused again
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (err) {  // the older way, for pages the clipboard API refuses
      const t = document.createElement('textarea');
      t.value = text;
      $('.lib').append(t);
      t.select();
      const ok = document.execCommand('copy');
      t.remove();
      const back = $(from);  // the menu it was in may be closed
      if (back) back.focus();
      return ok;
    }
  }

  async function copyIds(d) {
    const ids = d.rows.filter(r => r.status !== 'off').map(r => r.key);
    const ok = await copyText(ids.join(','), '[data-lib="menu"][data-key="#share"]');
    tell(ok ? `Copied ${plural(ids.length, 'Workshop ID')} (the mods that are on).` : 'Windows did not let the app copy them.',
         ok ? 'ok' : 'err');
  }

  async function copyDebug() {
    const r = await call('lib_debug');
    if (r.error) return tell(r.error, 'err');
    const ok = await copyText(r.text, '[data-lib="menu"][data-key="#gear"]');
    tell(ok ? 'Copied the debug info: paste it where you ask for help. API keys and your Steam account name are hidden.'
      : 'Windows did not let the app copy it.', ok ? 'ok' : 'err');
  }

  ui.addEventListener('click', async e => {
    if (!lib.open) return;
    const item = e.target.closest('[role="menuitem"]');
    if (lib.menu && (item || !e.target.closest('.mw'))) {  // a pick, or a click outside the open menu, closes it
      const was = lib.menu;
      lib.menu = '';
      renderLib();
      if (item) $(`[data-lib="menu"][data-key="${CSS.escape(was)}"]`).focus();  // as Esc does
    }
    const b = e.target.closest('button[data-lib]');
    if (!b || b.disabled) return;
    const {lib: go, key, v} = b.dataset, d = lib.data, row = key && d && d.rows.find(r => r.key === key);
    const at = name => key && `[data-lib="${name}"][data-key="${CSS.escape(key)}"]`;  // where focus goes back to
    if (go === 'close') closeLib();
    else if (go === 'tab' || go === 'filter' || go === 'kids' || go === 'none' || go === 'nogo') {
      if (go === 'tab') Object.assign(lib, {tab: v, preview: null, clash: null});
      if (go === 'tab' && v === 'backups') loadBackups();
      if (go === 'tab' && v === 'health') loadHealth();
      if (go === 'tab' && v === 'find' && !lib.found && lib.q.trim().length > 1) return loadFind();
      if (go === 'filter') lib.filter = v;
      if (go === 'kids' && !lib.shown.delete(key)) lib.shown.add(key);
      if (go === 'none') lib.sel.clear();
      if (go === 'nogo') lib.preview = null;
      renderLib();
    } else if (go === 'menu') {
      lib.menu = lib.menu === key ? '' : key;
      renderLib();
      const first = $('.menu [role="menuitem"]:not(:disabled)');
      if (first) first.focus();
    } else if (go === 'no') endAsk();
    else if (go === 'yes' && lib.ask) {
      const q = lib.ask;
      b.disabled = true;  // one answer per question
      const keep = await q.run();
      if (lib.ask === q && !keep) endAsk();
      else {
        b.disabled = false;
        renderLib();
      }
    } else if (go === 'folder') api().open_folder(lib.game);
    else if (go === 'play' || go === 'vanilla') {
      const r = await call('lib_play', lib.game, go === 'vanilla');
      tell(r.error || `Starting ${d.name}${go === 'vanilla' ? ' without mods' : ''}…`, r.error ? 'err' : 'ok');
    }
    else if (go === 'page') { if (row && /^https?:\/\//.test(row.page)) location.href = row.page; }
    else if (go === 'rate') { if (row && /^https:\/\//.test(row.page)) location.href = row.page + '#wsg-rate'; }
    else if (go === 'endorse') {
      const r = await call('lib_endorse', lib.game, key);
      show(r, `${r.status === 'Endorsed' ? 'Endorsed' : r.status}: ${row.title}, on Nexus Mods. Its author sees it.`);
    }
    else if (go === 'fpage' || go === 'fget') {
      const [i, j] = v.split('.').map(Number), g = lib.found.groups[i], r = g.results[j];
      if (go === 'fpage') { if (/^https:\/\//.test(r.page)) location.href = r.page; }
      else {
        const res = await call('lib_find_get', lib.game, g.site, r.key);
        tell(res.error || `Installing ${r.title}: the progress shows above.`, res.error ? 'err' : 'ok');
      }
    }
    else if (go === 'copy') await copyIds(d);
    else if (go === 'debug') await copyDebug();
    else if (go === 'brestore' || go === 'brecycle') await backup(go, v);
    else if (go === 'fix') await fix(v);
    else if (go === 'oswitch') {
      const o = d.others[+v];
      show(await call('lib_other', lib.game, 'switch', o.folder), `The game's folder is ${o.folder} again.`);
    } else if (go === 'oforget') {
      const o = d.others[+v];
      ask({text: `Forget ${o.folder}? Its ${plural(o.count, 'mod')} stay where they are, but the Library stops ` +
                 'listing them.', yes: 'Forget folder',
           run: async () => show(await call('lib_other', lib.game, 'forget', o.folder), `Forgot ${o.folder}.`)},
          `[data-lib="oforget"][data-v="${v}"]`);
    }
    else if (go === 'check') {
      const r = await call('lib_check', lib.game);
      if (!r.error) last.check = {game: lib.game, done: 0, total: 0};  // a check over before the next poll ends too
      show(r, 'Checking for updates…');
    }
    else if (go === 'stop') {
      lib.stopping = true;
      show(await call('lib_stop'), 'Stopping the update check…');
    }
    else if (go === 'clash') {
      lib.clash = {key, title: row.title, rows: null};
      renderLib();
      await loadClash();
      const back = $('[data-lib="noclash"]');
      if (back) back.focus();
    }
    else if (go === 'noclash') {
      lib.clash = null;
      renderLib();
    }
    else if (go === 'prefer') {
      const title = (d.rows.find(r => r.key === key) || {}).title || key, rel = b.dataset.rel;
      const r = await call('lib_prefer', lib.game, key, v, rel ? [rel] : null);
      show(r, `Using ${title}'s version of ${plural(r.files, 'file')}.`);
      if (!r.error && lib.clash) await loadClash();
    }
    else if (go === 'files') {
      tell('Checking every file of these mods…');
      const r = await call('lib_check_files', lib.game);
      show(r, r.changed ? `${plural(r.changed, 'mod')} ${r.changed === 1 ? 'has' : 'have'} files changed outside the ` +
        `app: ≠ Changed. Redeploy, in ${r.changed === 1 ? 'its' : 'their'} ⋯ menu, puts ${r.changed === 1 ? 'its' : 'their'} own back.`
        : 'No file changed outside the app.');
    }
    else if (go === 'sort') {
      const r = await call('lib_sort', lib.game);
      show(r, r.loop && r.loop.length ? `Not sorted: each of these mods asks to load after the next, and the last after ` +
        `the first: ${r.loop.join(', ')}. Change one of them in RimSort or the game's mod list.`
        : r.moved ? `Sorted: ${plural(r.moved, 'mod')} moved.` : 'The list was in order already.');
    }
    else if (go === 'loot') show(await call('lib_loot', lib.game), 'LOOT is opening.');
    else if (go === 'redeploy') {
      const r = await call('lib_redeploy', lib.game, key);
      show(r, `Put back ${plural(r.files, 'file')} of ${row.title} from its staging folder.`);
    }
    else if (go === 'update') await update(d.rows.filter(r => r.newer).map(r => r.key));
    else if (go === 'update1') await update([key]);
    else if (go === 'again') {
      const r = await call('lib_reinstall', lib.game, key);
      show(r, r.steps ? `${row.title} needs a click on its page: see To do.`
        : `Installing ${row.title} again: the progress shows above.`);
    } else if (go === 'show') show(await call('lib_show', lib.game, key));
    else if (go === 'turn' || go === 'on' || go === 'off') {
      lib.from = go === 'turn' ? at('turn') : '[data-lib="none"]';
      await (go === 'turn' ? turn([key], row.status === 'off') : turn([...lib.sel], go === 'on'));
    } else if (go === 'remove1') askRemove([key], at('menu'));
    else if (go === 'remove') askRemove([...lib.sel], '[data-lib="none"]');
    else if (go === 'done') show(await call('lib_todo_done', lib.game, d.todo[+v].text));
    else if (go === 'export') {
      const r = await call('lib_export', lib.game, v || 'list');
      if (!r.cancelled) show(r, `Saved ${plural(r.count, 'mod')} to ${r.path}.` + (r.missing && r.missing.length
        ? ` Not in it, as their authors do not allow sharing their files (or the app cannot tell): ${r.missing.join(', ')}.` : ''));
    } else if (go === 'import') previewOf(await call('lib_import', lib.game));
    else if (go === 'importcode') ask({text: 'Paste a profile code from r2modman or Gale (their Share profile).', field: 'Code',
                                       yes: 'Show its mods', run: importCode}, '[data-lib="menu"][data-key="#share"]');
    else if (go === 'sharecode') {
      const r = await call('lib_share_code', lib.game);
      if (r.error) return show(r);
      const ok = await copyText(r.code, '[data-lib="menu"][data-key="#share"]');
      tell(`Profile code ${r.code}${ok ? ' (copied)' : ''}: in r2modman or Gale, import it from a code. It holds ` +
           `${plural(r.count, 'mod')} and the BepInEx config files, kept by Thunderstore for a while.`, 'ok');
    } else if (go === 'go') {
      lib.preview = null;
      const r = await call('lib_import_go');
      if (!r.cancelled) show(r, `Installing the list: the progress shows above.${r.steps ? ` ${plural(r.steps, 'mod')} ` +
                                'need a click on their page: see To do.' : ''}`);
    } else if (go === 'psave') ask(d.ts ? {text: 'A new, empty profile, used from now on: the mods you install next go ' +
                                             'into it. The other profiles keep theirs.', field: 'Name', yes: 'Make profile',
                                       run: saveProfile}
      : {text: 'Save which mods are on now, under a name.', field: 'Name', yes: 'Save profile', run: saveProfile},
      '[data-lib="menu"][data-key="#prof"]');
    else if (go === 'puse') askUse();
    else if (go === 'pdel') {
      const name = lib.prof;
      ask({text: d.ts ? `Delete the profile "${name}"? Its mods go to the Recycle Bin.`
                      : `Delete the profile "${name}"? The mods stay as they are.`, yes: 'Delete profile', danger: true,
           run: async () => show(await call('lib_profile', lib.game, 'delete', name), `Deleted the profile "${name}".`)},
          '[data-lib="menu"][data-key="#prof"]');
    }
  });

  ui.addEventListener('change', e => {
    const t = e.target, go = t.dataset.lib;
    if (t.id === 'wsg-game') {
      Object.assign(lib, {game: t.value, data: null, ask: null, note: null, menu: '', preview: null, backups: null,
                          clash: null, health: null, found: null});
      lib.sel.clear();
      lib.shown.clear();
      renderLib();
      loadLib(true);
    } else if (t.id === 'wsg-prof') lib.prof = t.value;
    else if (t.id === 'wsg-sort') {
      lib.sort = t.value;
      renderLib();
    }
    else if (go === 'sel' || go === 'all') {
      for (const k of go === 'sel' ? [t.dataset.key] : lib.keys) {
        if (t.checked) lib.sel.add(k); else lib.sel.delete(k);
      }
      renderLib();
    } else if (go === 'auto') call('lib_option', 'check_on_start', t.checked).then(r => r.error && tell(r.error, 'err'));
    else if (go === 'links') call('lib_option', 'links', t.checked).then(r => r.error ? (t.checked = !t.checked,
      tell(r.error, 'err')) : tell(t.checked ? 'Mod manager links (nxm://, curseforge://, ror2mm://) from your browser ' +
        'open in the app now. The program that had them gets them back when you untick this.'
        : 'Mod manager links from your browser go back to the program that had them.'));
    else if (go === 'keep') call('lib_option', 'keep_gb', +t.value).then(r => r.error ? tell(r.error, 'err')
      : tell(+t.value ? `Downloads are kept, up to ${t.value} GB: Reinstall uses them, the oldest go first.`
                      : 'Downloads are not kept: the kept ones are deleted.'));
  });

  ui.addEventListener('input', e => {
    if (e.target.id === 'wsg-q') {
      lib.q = e.target.value;  // search runs on the rows already here: no call per key press
      renderLib();
    } else if (e.target.id === 'wsg-pname' && lib.ask) lib.ask.value = e.target.value;
  });

  ui.addEventListener('keydown', e => {  // Esc closes the menu, the question, the list preview, then the Library
    if (!lib.open) return;
    const t = e.target;
    if (e.key === 'Escape') {
      e.preventDefault();
      if (lib.menu) {
        const k = lib.menu;
        lib.menu = '';
        renderLib();
        $(`[data-lib="menu"][data-key="${CSS.escape(k)}"]`).focus();
      } else if (lib.ask) endAsk();
      else if (lib.preview || lib.clash) {
        const k = lib.clash && lib.clash.key;
        Object.assign(lib, {preview: null, clash: null});
        renderLib();
        if (k) $(`[data-lib="clash"][data-key="${CSS.escape(k)}"]`).focus();
      } else closeLib();
    } else if (e.key === 'Tab') {  // focus stays in the Library while it is open
      const els = [...$('.lib').querySelectorAll('button:not([disabled]),input:not([disabled]),select:not([disabled])')];
      const i = els.indexOf(ui.activeElement);
      if (e.shiftKey ? i <= 0 : i < 0 || i === els.length - 1) {
        e.preventDefault();
        els[e.shiftKey ? els.length - 1 : 0].focus();
      }
    } else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && t.getAttribute('role') === 'menuitem') {
      e.preventDefault();
      const items = [...t.parentNode.querySelectorAll('[role="menuitem"]:not(:disabled)')], i = items.indexOf(t);
      items[(i + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length].focus();
    } else if (e.key === 'Enter' && t.id === 'wsg-pname') {
      e.preventDefault();
      $('.lask [data-lib="yes"]').click();
    } else if (e.key === 'Enter' && t.id === 'wsg-q' && lib.game) {  // typing filters the mods here; Enter asks the sites
      e.preventDefault();
      if (lib.q.trim().length > 1) loadFind();
      else tell('Type two letters or more, then press Enter to search the mod sites.', 'err');
    }
  });

  // ---- the home page (onHome): the games, the games found on this PC, the mods installed lately ----

  const home = {seen: undefined};  // seen: the app's change counter when last loaded

  async function loadHome() {
    home.seen = last.lib;
    const d = await call('lib_home');
    if (d.error) return say(d.error);
    const fill = (id, list, html) => {
      const box = document.getElementById(id);
      if (!box) return;
      box.hidden = !list.length;
      box.querySelector('.cards,.recent').innerHTML = list.map(html).join('');
    };
    const of = g => `data-game="${esc(g.game)}"`;
    fill('wsg-games', d.games, g => '<div class="card">' + (/^\d+$/.test(g.game)  // a Steam app: its store header
      ? `<img src="https://cdn.cloudflare.steamstatic.com/steam/apps/${g.game}/header.jpg" alt="" loading="lazy" ` +
        'referrerpolicy="no-referrer">' : '') + `<b>${esc(g.name)}</b>` +
      `<small>${g.there ? plural(g.count, 'mod') + (g.problems ? ` · <button class="link" data-home="problems" ${of(g)}>` +
        `${plural(g.problems, 'problem')}</button>` : '') : 'Its folder is not there: pick it again in the panel'}</small>` +
      `<code>${esc(g.folder)}</code><div class="btns"><button class="pri" data-home="lib" ${of(g)}>Library</button>` +
      (g.there ? `<button data-home="play" ${of(g)}>${/^minecraft(:|$)/.test(g.game) ? 'Open launcher' : 'Play'}</button>` +
                 `<button data-home="open" ${of(g)}>Open folder</button>` : '') +
      (g.browse ? `<a href="${esc(g.browse)}">Browse mods</a>` : '') + '</div></div>');
    fill('wsg-found', d.found, f => `<div class="card"><b>${esc(f.name)}</b><code>${esc(f.folder)}</code>` +
      `<div class="btns"><button data-home="use" ${of(f)} data-path="${esc(f.folder)}">Use this folder</button>` +
      '</div></div>');
    fill('wsg-recent', d.recent, r => `<li><b>${esc(r.title)}</b><span>${esc(r.game)}</span>` +
      `<time>${day(r.when)}</time></li>`);
    for (const img of document.querySelectorAll('#wsg-games img')) img.addEventListener('error', () => img.remove());
  }

  if (onHome) addEventListener('click', async e => {  // the home page's own buttons (the panel's are in its shadow)
    const b = e.target.closest && e.target.closest('[data-home]'), a = api();
    if (!b) return;
    const {home: go, game = '', path} = b.dataset;
    let r = {};
    if (go === 'lib' || go === 'problems') {
      if (go === 'problems') lib.filter = 'problems';
      openLib(game);
    } else if (!a) return;
    else if (go === 'play') r = await call('lib_play', game);
    else if (go === 'open') a.open_folder(game);
    else if (go === 'use') r = await a.use_folder(game, path);
    if (r.error) say(r.error);
    else if (go === 'use') loadHome();
  });

  let rate = onSteam && location.hash === '#wsg-rate';  // the item's page, opened by Rate on Steam
  async function tick() {
    try {
      const a = api();
      if (a) {
        const list = buttons(), tiles = links();
        const ids = [...new Set([...list.map(([, m]) => m[1]), ...tiles.map(([, id]) => id)])].slice(0, 2000);
        const was = last.check;
        last = await a.status(ids, pageApp(), location.href, gameName());
        checkHooks(list);
        if (was && !last.check) {  // the "Checking…" note gives way to how the check ended
          if (lib.open && was.game === lib.game) tell(lib.stopping ? 'Update check stopped.' : 'Update check done.');
          lib.stopping = false;
        }
        bridgeUp();
        for (const [el, m] of list) {
          if (last.items[m[1]]) setLabel(el, LABEL[last.items[m[1]]]);
          else if (!busy.has(m[1]) && el.querySelector('#SubscribeItemOptionAdd, .subscribeText')) {
            // the click downloads, it subscribes no Steam account (icon-only buttons keep their icon)
            setLabel(el, /SubscribeCollection\(/.test(el.getAttribute('onclick')) ? 'Download all' : 'Download');
          }
        }
        for (const [el, id] of tiles) {
          el.toggleAttribute('data-wsg-done', last.items[id] === 'done');
          el.toggleAttribute('data-wsg-off', last.items[id] === 'off');
        }
        render(last);
        if (rate) {  // Rate on Steam, from the Library's ⋯ menu: point at Steam's own vote button
          rate = false;
          say('Rate this item with the thumbs-up button on its page. Steam asks you to sign in first.', 'note');
          const up = document.getElementById('VoteUpBtn');
          if (up) up.scrollIntoView({block: 'center'});
        }
        if (onHome && last.lib !== home.seen) loadHome();
        if (lib.open && last.lib !== lib.seen) loadLib();  // the app changed what the Library shows
        else renderProgress();
      }
    } catch (err) {
      console.error('Universal Mod Manager:', err);
    }
    clearTimeout(tick.timer);  // one timer, also when pywebviewready started this tick
    tick.timer = setTimeout(tick, 1000);
  }
  addEventListener('pywebviewready', tick);  // the bridge is in: show the panel's state now, not up to 1 s later
  tick();
})();
