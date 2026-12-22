#!/usr/bin/python
# -*- coding: utf-8 -*-

"""
plugin.audio.spotify
Unofficial Spotify client for Kodi
"""

import sys
from time import perf_counter

STARTED_AT = perf_counter()

if __name__ == "__main__":
    import os
    import xbmcaddon

    version = xbmcaddon.Addon().getAddonInfo("version")
    if getattr(sys, "_spotify_connect_version", None) != version:
        # Kodi keeps the interpreter across an add-on update: drop the modules of the old version.
        prefix = os.path.dirname(os.path.abspath(__file__)) + os.sep
        for name, module in list(sys.modules.items()):
            if name != "__main__" and (getattr(module, "__file__", None) or "").startswith(prefix):
                del sys.modules[name]
        sys._spotify_connect_version = version

# A song click (handle -1) skips the plugin's heavy imports. PlayMedia resolves through PluginContent.
if __name__ == "__main__" and sys.argv[1] == "-1" and "action=play_in_queue" in sys.argv[2]:
    from resources.lib.play_in_queue import run

    run(sys.argv[2])
else:
    from resources.lib.plugin_content import PluginContent, join_background_threads  # noqa: E402

    if __name__ == "__main__":
        content = PluginContent(started_at=STARTED_AT)
        try:
            join_background_threads()
        finally:
            content.close()
