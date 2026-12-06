WORKSHOP GRABBER
================

Browse the Steam Workshop and six mod sites in one window, and install mods
with one click, together with the mods they require.

Free and open source, MIT License (see LICENSE.txt).
Source and downloads: https://github.com/goonber-crypto/WorkshopGrabber

Needs Windows 10 or 11 with the Edge WebView2 Runtime (built into Windows 11).


WHAT IT DOES
------------
- Steam Workshop: Download (Steam's Subscribe button, relabelled), or
  Download all on a collection, gets the item and every item it requires
  into the game's mods folder. It never subscribes your Steam account.
- Nexus Mods, Thunderstore, Modrinth, CurseForge, mod.io, GameBanana: the
  site's own download or mod manager button installs the mod and its
  required mods where the game expects them.
- Library: every mod of a game in one list. Remove, turn off and on, check
  for updates, fix problems, profiles, mod lists and modpacks.
- Home page: your games with Play, games found on this PC, recent installs.


INSTALL
-------
1. Download WorkshopGrabber-<version>.zip from the Releases page.
2. Unzip it to a folder you can write to (Desktop, Documents, a games drive).
   Not Program Files.
3. Start WorkshopGrabber\WorkshopGrabber.exe.

The exe is not code-signed, so Windows SmartScreen may warn on first start:
click "More info", then "Run anyway".

The app keeps all its data in its own folder. To move it, move the folder.

To check a download, run this in PowerShell and compare with the release's
SHA256SUMS.txt:
    Get-FileHash WorkshopGrabber-<version>.zip


UPDATES
-------
The app updates itself. At start it checks the Releases page, downloads a
newer version in the background and verifies its SHA-256. The update goes in
when you close the app. Your data files are never touched. A failed update
puts the old version back; workshop_grabber.log says why.


FIRST USE
---------
- The first install for a game asks for its folder. Games found on this PC
  (Steam, Epic, GOG) are offered with "Use this".
- Steam Web API key: optional, makes lookups faster. Get one at
  https://steamcommunity.com/dev/apikey and paste it into the panel.
- Nexus Mods, CurseForge and mod.io need your own API key for some installs.
  The panel asks when needed.
- Some Steam games (Arma 3, DayZ) need an account that owns them. The panel
  then shows "Log in to Steam...", and you type your password into SteamCMD.
  The app never sees it.

Keys and your Steam account name are saved in settings.json on this PC only.


SHORTCUTS
---------
Ctrl+L        address bar and site buttons
Ctrl+F        find on page
F5            reload
Alt+Left      back
Alt+Right     forward
Ctrl+wheel    zoom
Esc           close the open menu, then the Library


HOW MODS ARE STORED
-------------------
- Each mod is kept once in "<game folder>.wsg-staging" and hardlinked into
  the game folder. Turning a mod off or on moves no files.
- Game files a mod overwrites are copied to backups\ first.
- Removed files go to the Recycle Bin.
- New mods are turned on in the game's own mod list (Bethesda plugins,
  RimWorld, Bannerlord, Baldur's Gate 3).
- Where each game's mods go is in game_rules.json. Edit it to add a game.


FILES THE APP MAKES
-------------------
settings.json       game folders, API keys, Steam account name
installed.json      every file each mod installed
library.json        Steam items' titles, pictures, required items
todo.json           steps left to do by hand
backups\            game files that mods replaced
profiles\           Thunderstore profiles
steamcmd\           Valve's SteamCMD, with your saved Steam login
depotdownloader\    SteamRE's DepotDownloader
webdata\            site sign-ins (delete it to sign out)
update\             a downloaded update, waiting for the app to close
*.log               logs for troubleshooting

"Copy debug info" (Library settings) copies the logs with keys and names
hidden, for someone helping you.


KNOWN LIMITS
------------
- DLC is not downloaded. The panel says what to get.
- Xbox app and Game Pass games are not found: pick their folder by hand.
- Nexus Mods free accounts get a manual step per required mod.
- New mods go at the end of the load order. RimWorld has Sort; for Bethesda
  games use LOOT.


RUN FROM SOURCE
---------------
Needs Python 3.12.
    pip install -r requirements.txt
    python workshop_grabber.py

Run from source, the app never updates itself.

Self-checks:    python test_<name>.py
Build the zip:  python build.py   (makes dist\WorkshopGrabber-<version>.zip)


MAKE A RELEASE
--------------
1. Set APP_VERSION in mod_sources.py and commit.
2. Tag and push:
       git tag v<version>
       git push origin main v<version>

GitHub Actions runs the self-checks, builds the zip and publishes the
release. Every installed copy picks it up on its next start.


LICENSE
-------
MIT License, see LICENSE.txt. Third-party software: see THIRD-PARTY.txt.
