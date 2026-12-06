UNIVERSAL MOD MANAGER
=====================

A mod manager for Windows with the mod sites built in. Browse Steam Workshop,
Nexus Mods, Thunderstore, Modrinth, CurseForge, mod.io or GameBanana in its
window, click the site's own download button, and the mod and every mod it
requires go into the right place for that game. No Steam subscription, no
second app.

Free and open source (MIT). Download:
https://github.com/goonber-crypto/UniversalModManager/releases


TL;DR
-----
1. Download UniversalModManager-<version>.zip from Releases and unzip it
   anywhere you can write to (not Program Files).
2. Run UniversalModManager.exe. If SmartScreen warns: More info > Run anyway.
3. Open a mod site from the home page, click its download button. The first
   time per game, pick the game's folder.
Updates install themselves when you close the app.


WHY IT IS FAST
--------------
- Steam Workshop items download 6 at a time with DepotDownloader (about 2x
  SteamCMD), with SteamCMD as fallback. No Steam client needed.
- Required mods are found and installed for you, first.
- Each mod is stored once and hardlinked into the game: turning mods off and
  on, or switching profiles, moves no files and takes no extra space.
- Ads and trackers on mod sites are blocked, so pages load light.
- Downloads run at low priority; the window stays smooth and uses less memory
  while minimized.


WHAT IT DOES
------------
- Installs by each game's rules: Minecraft (per instance, version and loader
  aware), Skyrim, Fallout, Oblivion, Morrowind, Starfield, Cyberpunk 2077,
  Stardew Valley, Bannerlord, Baldur's Gate 3, The Sims 4, WoW, Thunderstore
  games (BepInEx profiles), and Workshop games like RimWorld, Project Zomboid,
  Paradox games, Cities: Skylines and Arma 3. Add a game in game_rules.json.
- Library: all mods of a game in one list. Turn off/on, remove (to the
  Recycle Bin), update, fix problems, profiles, load order (RimWorld sort,
  game plugin lists), mod lists and modpacks (.mrpack, CurseForge, r2modman).
- Handles FOMOD installers, file clashes and backups of game files.
- Finds your games (Steam, Epic, GOG) and starts them with Play.


PRIVACY
-------
API keys and your Steam account name stay in settings.json on your PC. Your
Steam password goes only into Valve's SteamCMD window; the app never sees it.


LIMITS
------
- No DLC downloads. Xbox / Game Pass games: pick the folder by hand.
- Nexus Mods free accounts click once per required mod (Nexus rule).
- Bethesda load order: use LOOT.


FROM SOURCE
-----------
Python 3.12:
    pip install -r requirements.txt
    python mod_manager.py
Self-checks: python test_<name>.py     Build: python build.py

Release: set APP_VERSION in mod_sources.py, commit, then
    git tag v<version>
    git push origin main v<version>
GitHub Actions tests, builds and publishes it; installed copies update on
their next start.

License: MIT (LICENSE.txt). Third-party software: THIRD-PARTY.txt.
