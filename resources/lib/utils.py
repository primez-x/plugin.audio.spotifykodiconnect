import os
import platform
import signal
import sys
import threading
import time
import unicodedata
import traceback
from typing import Any, Callable, Dict, List, Tuple, Union

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs
from xbmc import LOGDEBUG, LOGINFO, LOGERROR

DEBUG = False
DEBUG_SETTING_ID = "debug_logging"
_DEBUG_SETTING_VALUE = None
_DEBUG_SETTING_CHECKED_AT = 0.0
_DEBUG_SETTING_TTL = 60.0
_CACHED_ADDON = None
_SETTINGS_LOCK = threading.Lock()
_SETTINGS_CALLBACKS: List[Callable[[], None]] = []
_SHARED_SESSION = None
_SHARED_SESSION_LOCK = threading.Lock()

ADDON_ID = "plugin.audio.spotifykodiconnect"
ADDON_DATA_PATH = xbmcvfs.translatePath(f"special://profile/addon_data/{ADDON_ID}")
ADDON_WINDOW_ID = 10000
# Different port so this addon can run alongside plugin.audio.spotify if needed
PROXY_PORT = 52309
# Use 127.0.0.1 instead of "localhost" to avoid IPv6/IPv4 dual-stack resolution
# delays.  WSGIServer defaults to AF_INET (IPv4), so the server always binds to
# 127.0.0.1.  If URLs say "localhost", Kodi's libcurl may try ::1 (IPv6) first,
# wait ~14 s for the timeout, then fall back to IPv4.  On some Linux devices
# (CoreELEC / LibreELEC) localhost resolution can fail entirely.
PROXY_HOST = "127.0.0.1"

KODI_PROPERTY_SPOTIFY_AUTH_TOKEN = "spotifykodiconnect-auth-token"
KODI_PROPERTY_AUTH_TOKEN_EXPIRES_AT = "spotifykodiconnect-auth-token-expires-at"
# Epoch seconds at which an in-progress zeroconf pairing was started by the
# plugin. While set (and not stale) the service must not restore
# credentials.json from the .bak the pairing flow just moved aside.
KODI_PROPERTY_ZEROCONF_PAIRING_SINCE = "Spotify.ZeroconfPairingSince"
ZEROCONF_PAIRING_STALE_SECS = 600
# Epoch seconds until which Spotify told us (429 Retry-After) to back off.
KODI_PROPERTY_RATE_LIMITED_UNTIL = "Spotify.RateLimitedUntil"
# Set by the service while its token renewals keep failing (cleared on success),
# so the plugin can tell a stuck login from a service that is still connecting.
KODI_PROPERTY_AUTH_RENEW_FAILING = "Spotify.AuthRenewFailing"


def get_addon():
    """Return a cached xbmcaddon.Addon handle for this add-on."""
    global _CACHED_ADDON
    addon = _CACHED_ADDON
    if addon is None:
        with _SETTINGS_LOCK:
            if _CACHED_ADDON is None:
                _CACHED_ADDON = xbmcaddon.Addon(id=ADDON_ID)
            addon = _CACHED_ADDON
    return addon


def refresh_addon():
    """Open a fresh add-on handle, cache the handle, and return the handle.

    Each plugin run calls this function once. With reuselanguageinvoker, the plugin
    interpreter survives between runs and gets no onSettingsChanged call, and Kodi
    reloads settings only for the first registered handle. The service keeps the
    cached handle until Monitor.onSettingsChanged.
    """
    global _CACHED_ADDON, _DEBUG_SETTING_VALUE, _DEBUG_SETTING_CHECKED_AT
    addon = xbmcaddon.Addon(id=ADDON_ID)
    with _SETTINGS_LOCK:
        _CACHED_ADDON = addon
        _DEBUG_SETTING_VALUE = None
        _DEBUG_SETTING_CHECKED_AT = 0.0
    return addon


def register_settings_changed_callback(callback: Callable[[], None]) -> None:
    with _SETTINGS_LOCK:
        if callback not in _SETTINGS_CALLBACKS:
            _SETTINGS_CALLBACKS.append(callback)


def invalidate_settings_cache() -> None:
    """Drop cached settings/addon handles (called from Monitor.onSettingsChanged)."""
    global _DEBUG_SETTING_VALUE, _DEBUG_SETTING_CHECKED_AT, _CACHED_ADDON
    with _SETTINGS_LOCK:
        _DEBUG_SETTING_VALUE = None
        _DEBUG_SETTING_CHECKED_AT = 0.0
        _CACHED_ADDON = None
        callbacks = list(_SETTINGS_CALLBACKS)
    for callback in callbacks:
        try:
            callback()
        except Exception:
            pass


def get_shared_requests_session(spotipy_module=None):
    """Return a module-level keep-alive requests.Session whose close() is a no-op."""
    global _SHARED_SESSION
    session = _SHARED_SESSION
    if session is not None:
        return session
    with _SHARED_SESSION_LOCK:
        if _SHARED_SESSION is None:
            import requests

            class _SharedRequestsSession(requests.Session):
                def close(self):
                    # Kept open across Spotify client instances until explicit shutdown.
                    pass

                def force_close(self):
                    super().close()

            session = _SharedRequestsSession()
            retry_cls = None
            if spotipy_module is not None:
                util_mod = getattr(spotipy_module, "util", None)
                retry_cls = getattr(util_mod, "Retry", None)
            if retry_cls is None:
                try:
                    from spotipy.util import Retry as retry_cls
                except Exception:
                    retry_cls = None
            if retry_cls is not None:
                retry = retry_cls(
                    total=3,
                    connect=0,
                    read=False,
                    allowed_methods=frozenset(["GET"]),
                    raise_on_status=False,
                    status=3,
                    backoff_factor=0.3,
                    status_forcelist=(429, 500, 502, 503, 504),
                )
                adapter = requests.adapters.HTTPAdapter(
                    max_retries=retry, pool_connections=8, pool_maxsize=8
                )
            else:
                adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            _SHARED_SESSION = session
        return _SHARED_SESSION


def close_shared_requests_session() -> None:
    """Close the shared keep-alive HTTP session during service shutdown."""
    global _SHARED_SESSION
    with _SHARED_SESSION_LOCK:
        session = _SHARED_SESSION
        _SHARED_SESSION = None
    if session is not None:
        try:
            session.force_close()
        except Exception:
            pass


def create_spotify_client(spotipy_module, auth: str):
    """Construct spotipy.Spotify with the shared keep-alive session."""
    try:
        session = get_shared_requests_session(spotipy_module)
        return spotipy_module.Spotify(auth=auth, requests_session=session)
    except TypeError:
        # Lightweight test stubs accept only auth.
        return spotipy_module.Spotify(auth=auth)


def _debug_logging_enabled() -> bool:
    global _DEBUG_SETTING_VALUE, _DEBUG_SETTING_CHECKED_AT
    if DEBUG:
        return True

    now = time.monotonic()
    if _DEBUG_SETTING_VALUE is not None and now - _DEBUG_SETTING_CHECKED_AT < _DEBUG_SETTING_TTL:
        return _DEBUG_SETTING_VALUE

    try:
        addon = get_addon()
        _DEBUG_SETTING_VALUE = (addon.getSetting(DEBUG_SETTING_ID) or "").strip().lower() == "true"
    except Exception:
        _DEBUG_SETTING_VALUE = False
    _DEBUG_SETTING_CHECKED_AT = now
    return _DEBUG_SETTING_VALUE


def _get_caller_name(depth: int = 2) -> str:
    try:
        frame = sys._getframe(depth)
        return get_formatted_caller_name(frame.f_code.co_filename, frame.f_code.co_name)
    except Exception:
        return ""


def log_msg(msg: str, loglevel: int = LOGDEBUG, caller_name: str = "") -> None:
    if loglevel == LOGDEBUG and not _debug_logging_enabled():
        return
    if not caller_name:
        caller_name = _get_caller_name()

    xbmc.log(f"{ADDON_ID}:{caller_name}: {msg}", level=loglevel)


def log_exception(exc: Exception, exception_details: str) -> None:
    the_caller_name = _get_caller_name()
    log_msg(
        " ".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
        loglevel=LOGERROR,
        caller_name=the_caller_name,
    )
    log_msg(f"Exception --> {exception_details}.", loglevel=LOGERROR, caller_name=the_caller_name)


def get_formatted_caller_name(filename: str, function_name: str) -> str:
    return f"{os.path.splitext(os.path.basename(filename))[0]}:{function_name}"


def get_time_str(raw_time: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(raw_time)))


def get_username() -> str:
    """
    Best-effort Spotify username for display/logging.

    Older versions stored a dedicated "username" setting; newer flows may not.
    Treat a missing value as empty instead of raising so callers can still
    show generic messages without failing.
    """
    addon = get_addon()
    return addon.getSetting("username") or ""


def kill_this_plugin() -> None:
    sys.exit(1)


def kill_process_by_pid(pid: int) -> None:
    try:
        if platform.system() == "Windows":
            os.kill(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


def bytes_to_megabytes(byts: int) -> float:
    return (byts / 1024.0) / 1024.0


def get_chunks(data, chunk_size: int):
    return [data[x : x + chunk_size] for x in range(0, len(data), chunk_size)]


def try_encode(text, encoding="utf-8"):
    try:
        return text.encode(encoding, "ignore")
    except UnicodeEncodeError:
        return text


def try_decode(text, encoding="utf-8"):
    try:
        return text.decode(encoding, "ignore")
    except UnicodeDecodeError:
        return text


def normalize_string(text):
    text = text.replace(":", "")
    text = text.replace("/", "-")
    text = text.replace("\\", "-")
    text = text.replace("<", "")
    text = text.replace(">", "")
    text = text.replace("*", "")
    text = text.replace("?", "")
    text = text.replace("|", "")
    text = text.replace("(", "")
    text = text.replace(")", "")
    text = text.replace('"', "")
    text = text.strip()
    text = text.rstrip(".")
    text = unicodedata.normalize("NFKD", try_decode(text))

    return text


def cache_auth_token(auth_token: str) -> None:
    cache_value_in_kodi(KODI_PROPERTY_SPOTIFY_AUTH_TOKEN, auth_token)


def get_cached_auth_token() -> str:
    return get_cached_value_from_kodi(KODI_PROPERTY_SPOTIFY_AUTH_TOKEN)


def cache_auth_token_expires_at(auth_token: str) -> None:
    cache_value_in_kodi(KODI_PROPERTY_AUTH_TOKEN_EXPIRES_AT, auth_token)


def get_cached_auth_token_expires_at() -> str:
    return get_cached_value_from_kodi(KODI_PROPERTY_AUTH_TOKEN_EXPIRES_AT)


def peek_cached_auth_token_expires_at() -> str:
    """Non-blocking read of the cached token expiry ("" when unset)."""
    return xbmcgui.Window(ADDON_WINDOW_ID).getProperty(KODI_PROPERTY_AUTH_TOKEN_EXPIRES_AT) or ""


def cached_auth_token_is_unexpired(now: float = None) -> bool:
    """True when a cached token exists and its expiry is still in the future."""
    win = xbmcgui.Window(ADDON_WINDOW_ID)
    if not win.getProperty(KODI_PROPERTY_SPOTIFY_AUTH_TOKEN):
        return False
    try:
        expires_at = int(float(win.getProperty(KODI_PROPERTY_AUTH_TOKEN_EXPIRES_AT) or 0))
    except (TypeError, ValueError):
        return False
    return expires_at > (time.time() if now is None else now)


def get_valid_cached_auth_token(now: float = None) -> str:
    """Non-blocking read of the cached token; "" when missing or expired.

    Plugin invocations must never wait for the service: an empty or expired
    token is reported immediately so callers can end the listing (widgets) or
    tell the user Spotify is connecting (interactive navigation).
    """
    win = xbmcgui.Window(ADDON_WINDOW_ID)
    token = win.getProperty(KODI_PROPERTY_SPOTIFY_AUTH_TOKEN) or ""
    if not token:
        return ""
    try:
        expires_at = int(float(win.getProperty(KODI_PROPERTY_AUTH_TOKEN_EXPIRES_AT) or 0))
    except (TypeError, ValueError):
        return ""
    if expires_at <= (time.time() if now is None else now):
        return ""
    return token


def clear_expired_cached_auth_token(now: float = None) -> bool:
    """Drop a cached token that is past its expiry. Returns True if it was cleared.

    A failed renewal keeps a still-valid token, but once it expires consumers
    would only get 401s; clearing it makes them treat Spotify as connecting.
    """
    win = xbmcgui.Window(ADDON_WINDOW_ID)
    if not win.getProperty(KODI_PROPERTY_SPOTIFY_AUTH_TOKEN):
        return False
    if cached_auth_token_is_unexpired(now):
        return False
    win.setProperty(KODI_PROPERTY_SPOTIFY_AUTH_TOKEN, "")
    win.setProperty(KODI_PROPERTY_AUTH_TOKEN_EXPIRES_AT, "")
    return True


def set_auth_renew_failing(failures: int) -> None:
    win = xbmcgui.Window(ADDON_WINDOW_ID)
    if failures > 0:
        win.setProperty(KODI_PROPERTY_AUTH_RENEW_FAILING, str(int(failures)))
    else:
        win.setProperty(KODI_PROPERTY_AUTH_RENEW_FAILING, "")


def auth_renew_failing() -> bool:
    """True once the service has reported at least one failed token renewal."""
    try:
        return bool(xbmcgui.Window(ADDON_WINDOW_ID).getProperty(KODI_PROPERTY_AUTH_RENEW_FAILING))
    except Exception:
        return False


def mark_zeroconf_pairing(active: bool) -> None:
    win = xbmcgui.Window(ADDON_WINDOW_ID)
    if active:
        win.setProperty(KODI_PROPERTY_ZEROCONF_PAIRING_SINCE, str(int(time.time())))
    else:
        win.clearProperty(KODI_PROPERTY_ZEROCONF_PAIRING_SINCE)


def zeroconf_pairing_in_progress(now: float = None) -> bool:
    value = xbmcgui.Window(ADDON_WINDOW_ID).getProperty(KODI_PROPERTY_ZEROCONF_PAIRING_SINCE)
    if not value:
        return False
    try:
        started = float(value)
    except (TypeError, ValueError):
        return False
    return ((time.time() if now is None else now) - started) < ZEROCONF_PAIRING_STALE_SECS


def set_rate_limited_until(until_epoch: float) -> None:
    """Record a long Spotify 429 back-off so background work can skip itself."""
    try:
        win = xbmcgui.Window(ADDON_WINDOW_ID)
        current = float(win.getProperty(KODI_PROPERTY_RATE_LIMITED_UNTIL) or 0)
        if until_epoch > current:
            win.setProperty(KODI_PROPERTY_RATE_LIMITED_UNTIL, str(int(until_epoch)))
    except Exception:
        pass


def is_rate_limited(now: float = None) -> bool:
    """True while a recorded Spotify 429 back-off window is still in the future."""
    try:
        value = xbmcgui.Window(ADDON_WINDOW_ID).getProperty(KODI_PROPERTY_RATE_LIMITED_UNTIL)
        if not value:
            return False
        return float(value) > (time.time() if now is None else now)
    except Exception:
        return False


def install_spotipy_rate_limit_hook(spotipy_module) -> None:
    """Route long-429 notifications from the vendored spotipy Retry into Kodi."""
    try:
        util_module = getattr(spotipy_module, "util", None)
        if util_module is not None and hasattr(util_module, "on_long_rate_limit"):
            util_module.on_long_rate_limit = set_rate_limited_until
    except Exception:
        pass


def cache_value_in_kodi(kodi_property_id: str, value: Any):
    win = xbmcgui.Window(ADDON_WINDOW_ID)
    win.setProperty(kodi_property_id, value)


def get_cached_value_from_kodi(kodi_property_id: str, wait_ms: int = 100) -> Any:
    win = xbmcgui.Window(ADDON_WINDOW_ID)
    for _ in range(50):
        value = win.getProperty(kodi_property_id)
        if value:
            return value
        xbmc.sleep(wait_ms)
    return None


def get_user_playlists(
    spotipy, limit: int = 50, offset: int = 0
) -> Tuple[List[Dict[str, Any]], List[str]]:
    userid = spotipy.me()["id"]
    playlists = spotipy.user_playlists(userid, limit=limit, offset=offset)

    own_playlists = []
    own_playlist_names = []
    for playlist in playlists["items"]:
        if playlist["owner"]["id"] == userid:
            own_playlists.append(playlist)
            own_playlist_names.append(playlist["name"])

    return own_playlists, own_playlist_names


def get_user_playlist_id(spotipy, playlist_name: str) -> Union[str, None]:
    offset = 0
    while True:
        own_playlists, own_playlist_names = get_user_playlists(spotipy, limit=50, offset=offset)
        if len(own_playlists) == 0:
            break
        for playlist in own_playlists:
            if playlist_name == playlist["name"]:
                return playlist["id"]
        offset += 50

    return None
