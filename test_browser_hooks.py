"""Offline checks of the window's hooks: a mod-manager link or a download on a mod site becomes an install, anything
else goes on as before. WebView2's objects are faked. Run: python test_browser_hooks.py"""
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import mod_installer as mi
import workshop_grabber as wg
from webview.platforms import edgechromium as ec

TS_PAGE = 'https://thunderstore.io/c/lethal-company/p/notnotnotswipez/MoreCompany/'
TS_LINK = 'ror2mm://v1/install/thunderstore.io/notnotnotswipez/MoreCompany/1.9.1/'


class Event:
    """A .NET event: handlers are added with +=."""
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)  # ValueError when it is not there, as pythonnet's
        return self


def nav(uri, page):
    return NS(Source=page), NS(Uri=uri, Cancel=False, Handled=False)


def test_hooks_take_mod_links_and_downloads():
    originals = {name: mock.Mock() for name in ('on_navigation_start', 'on_new_window_request', 'on_webview_ready',
                                                'on_download_starting', 'on_web_resource_request',
                                                'on_web_resource_response', 'on_navigation_completed')}
    with tempfile.TemporaryDirectory() as t, mock.patch.multiple(ec.EdgeChrome, **originals), \
            mock.patch.object(wg, 'web_job') as job, mock.patch.object(mi, 'DOWNLOADS', Path(t)):
        wg.hook_browser()
        hooks = ec.EdgeChrome
        hooked = lambda: wg.STATUS['hooked'] - start  # links and downloads the app took: the panel's "site changed"
        start = wg.STATUS['hooked']

        sender, args = nav(TS_LINK, TS_PAGE)  # the "Install with Mod Manager" button
        hooks.on_navigation_start(None, sender, args)
        assert args.Cancel and job.call_args[0][0]['community'] == 'lethal-company'
        assert not originals['on_navigation_start'].called and hooked() == 1

        for uri, page in (('https://thunderstore.io/c/lethal-company/', TS_PAGE), (TS_LINK, 'https://evil.example/')):
            sender, args = nav(uri, page)  # a web page, or a mod link on a page that is not a mod site's
            hooks.on_new_window_request(None, sender, args)
            assert not args.Handled
        assert originals['on_new_window_request'].call_count == 2 and job.call_count == 1 and hooked() == 1

        core = NS(FrameNavigationStarting=Event(), LaunchingExternalUriScheme=Event(), Source=TS_PAGE,
                  Settings=NS(), Profile=NS(), AddScriptToExecuteOnDocumentCreatedAsync=mock.Mock(),
                  RemoveWebResourceRequestedFilter=mock.Mock(), AddWebResourceRequestedFilter=mock.Mock(),
                  SetVirtualHostNameToFolderMapping=mock.Mock(),
                  DOMContentLoaded=Event(), WebResourceResponseReceived=Event())
        view = NS(on_web_resource_response=lambda sender, args: None)  # pywebview's EdgeChrome

        def ready(self, sender, args):  # pywebview's: it starts the first page, so the page script must be in by then
            script = core.AddScriptToExecuteOnDocumentCreatedAsync.call_args[0][0]
            assert '__workshopGrabber' in script and wg.TOKEN in script and '__WSG_TOKEN__' not in script
            host, folder, access = core.SetVirtualHostNameToFolderMapping.call_args[0]  # the home page, offline too
            assert (host, folder, str(access)) == (wg.HOME_HOST, str(wg.APP_DIR / 'home'), 'Deny')
            core.WebResourceResponseReceived += self.on_web_resource_response
        originals['on_webview_ready'].side_effect = ready
        hooks.on_webview_ready(view, NS(CoreWebView2=core), NS(IsSuccess=True))
        assert originals['on_webview_ready'].called
        core.RemoveWebResourceRequestedFilter.assert_called_once_with('*', ec.CoreWebView2WebResourceContext.All)
        assert hooks.on_web_resource_response(None, None, None) is None  # no longer pywebview's header copying
        assert not core.WebResourceResponseReceived.handlers  # no call into Python per response either
        core.DOMContentLoaded.handlers[0](core, NS(NavigationId=7))  # pywebview's bridge goes in with the HTML
        hooks.on_navigation_completed(view, core, NS(NavigationId=7))  # not again once the images have loaded
        hooks.on_navigation_completed(view, core, NS(NavigationId=8))  # a page that had no DOMContentLoaded
        assert [c.args[2].NavigationId for c in originals['on_navigation_completed'].call_args_list] == [7, 8]
        assert core.Settings.AreBrowserAcceleratorKeysEnabled and core.Settings.AreDefaultContextMenusEnabled
        assert str(core.Profile.PreferredColorScheme) == 'Dark'
        assert str(core.Profile.PreferredTrackingPreventionLevel) == 'Strict'  # most ad frames never load
        filters = [c.args[0] for c in core.AddWebResourceRequestedFilter.call_args_list]
        assert '*://nitropay.com/*' in filters and '*://*.nitropay.com/*' in filters and '*' not in filters
        respond = mock.Mock(return_value='403')
        args = NS(Response=None)  # a request to an ad host: only those have a filter
        hooks.on_web_resource_request(None, NS(Environment=NS(CreateWebResourceResponse=respond)), args)
        assert args.Response == '403' and respond.call_args.args[1:3] == (403, 'Blocked')
        args = NS(Uri='nxm://skyrimspecialedition/mods/266/files/1?key=k&expires=1', Cancel=False)
        core.FrameNavigationStarting.handlers[0](NS(Source='https://www.nexusmods.com/skyrimspecialedition/mods/266'), args)
        assert args.Cancel and job.call_args[0][0]['key'] == 'k'
        assert len(core.LaunchingExternalUriScheme.handlers) == 1

        op = NS(Uri='https://files.gamebanana.com/mods/cool.zip', StateChanged=Event(), State='InProgress')
        args = NS(DownloadOperation=op, ResultFilePath=r'C:\Users\x\Downloads\cool.zip', Handled=False)
        hooks.on_download_starting(None, NS(Source='https://gamebanana.com/mods/750839'), args)
        assert args.Handled and Path(args.ResultFilePath).parent.parent == Path(t) / 'browser'
        assert job.call_count == 2  # queued only once the download is complete
        assert hooked() == 3  # but taken now: a big download is no broken hook
        op.State = 'Completed'
        op.StateChanged.handlers[0](op, None)
        assert job.call_args[0][0] == {'source': 'gamebanana', 'mod': '750839', 'path': args.ResultFilePath}

        args = NS(DownloadOperation=NS(Uri='https://example.com/a.zip'), ResultFilePath='a.zip', Handled=False)
        hooks.on_download_starting(None, NS(Source='https://example.com/'), args)  # not a mod: as before
        assert originals['on_download_starting'].called and not args.Handled and hooked() == 3


if __name__ == '__main__':
    for name, test in list(globals().items()):
        if name.startswith('test_'):
            test()
            print('ok', name)
