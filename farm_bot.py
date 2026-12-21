#!/usr/bin/env python3
"""Lightweight Twitch farm/harvest bot.

Workflow:
  1. Sends `!farm` in the configured channel.
  2. Waits for the alert bot's reply, e.g.
        "@r0u5, your oranges are still growing! ~4m 59s."
     and parses the remaining grow time out of it.
  3. Sleeps exactly that long (+1s) and sends `!harvest flip`.
  4. Repeats forever, re-learning the real cycle time from chat every
     round so it never has to guess or spam.

Safety rails:
  - Never sends two messages closer together than `min_send_interval_seconds`.
  - Hard cap of `max_messages_per_hour` outgoing messages.
  - If chat doesn't reply, it backs off for `fallback_wait_seconds`
    (default 5 min) instead of retrying in a tight loop.
  - Every cycle is appended to a CSV log so you can audit exactly what
    was sent and when.

Stdlib only - no dependencies. See README.md for setup.
"""

import base64
import csv
import ctypes
import http.server
import json
import os
import random
import re
import socket
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime

try:
    kernel32 = ctypes.windll.kernel32
    kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
except (AttributeError, OSError):
    pass

_VERBOSE = False

IRC_HOST = "irc.chat.twitch.tv"
IRC_PORT = 6697

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# Writable state: config.json lives in %APPDATA%\Flip, token_cache.json in
# %LOCALAPPDATA%\Flip. Falls back to the script directory when APPDATA is
# unset (source checkout / non-Windows). FLIP_CONFIG_DIR / FLIP_LOCAL_DIR
# override the locations; the launcher sets them when needed.
CONFIG_DIR = os.environ.get("FLIP_CONFIG_DIR") or (
    os.path.join(os.environ["APPDATA"], "Flip") if os.environ.get("APPDATA") else SCRIPT_DIR)
LOCAL_DIR = os.environ.get("FLIP_LOCAL_DIR") or (
    os.path.join(os.environ["LOCALAPPDATA"], "Flip") if os.environ.get("LOCALAPPDATA") else SCRIPT_DIR)
for _d in (CONFIG_DIR, LOCAL_DIR):
    try:
        os.makedirs(_d, exist_ok=True)
    except OSError:
        pass
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
TOKEN_CACHE_FILE = os.path.join(LOCAL_DIR, "token_cache.json")
TWITCH_ID_BASE = "https://id.twitch.tv/oauth2"
CHAT_SCOPES = "chat:read chat:edit"

DEFAULT_CONFIG = {
    "username": "",
    "token": "",
    "channel": "quicksandgm",
    "alert_bot": "citrus_alerts",
    "farm_command": "!farm",
    "harvest_command": "!harvest flip",
    "harvest_delay_seconds": 3.0,
    "post_harvest_delay_seconds": 2.0,
    "reply_timeout_seconds": 20.0,
    "harvest_reply_timeout_seconds": 6.0,
    "fallback_wait_seconds": 300.0,
    "min_send_interval_seconds": 2.0,
    "max_messages_per_hour": 40,
    "max_wait_seconds": 3600,
    "ignore_phrases": ["steal", "stole", "stomp", "duel", "wager", "coin flip"],
    "log_file": "harvest_log.csv",
    "dry_run": False,
    "verbose": False,
    "require_live": True,
    "live_check_interval_seconds": 300,
    # For automatic token refresh: your Twitch app's credentials
    # (dev.twitch.tv/console/apps) and a refresh token. See README.
    "client_id": "",
    "client_secret": "",
    "refresh_token": "",
    # Auto-apply shop power-ups after each !harvest. Auth comes from your
    # logged-in app.citrus.fyi browser session (see README).
    "citrus": {
        "enabled": False,
        "cookie": "",
        "auth_header": "",
        "headers": {},
        "platform": "twitch",
        "realm": "subathon",
        "powerups": ["golden_seeds", "fertilizer"],
        # Repeatable upgrades bought whenever the shop says they're
        # affordable (canPurchase), one level per cycle.
        "upgrades": ["land_upgrade"],
        "purchase_url": "",
        "purchase_body": None,
        "timeout_seconds": 8,
        "buy_cooldown_seconds": 0,
    },
}

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

DURATION_RE = re.compile(
    r"(\d+)\s*(h(?:ours?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?)\b", re.I
)
UNIT_SECONDS = {"h": 3600, "m": 60, "s": 1}

GROWING_PHRASES = ("still growing", "not ready", "aren't ready", "isn't ready", "growing")
READY_PHRASES = ("ready", "fully grown", "harvest now")
NO_FARM_PHRASES = ("don't have a farm", "no farm yet", "plant your first tree",
                   "need to plant a tree", "not growing anything")
# Harvest-amount extraction from harvest confirmations. The primary pattern
# needs a verb so steal/duel amounts can't be mistaken for a harvest; the
# fallback accepts any number followed by a non-space character in a message
# we already know is a harvest reply.
# Numbers may use comma thousands separators, e.g.
# "@r0u5 harvested 86,751 oranges🍊! ✨ (🌟2x)"
_NUM = r"(\d{1,3}(?:,\d{3})+|\d+)"
HARVEST_RE = re.compile(
    r"(?:harvest\w*|g[eo]t|earned|collected|received|gained|won|yield\w*|\+)"
    r"[^\d]{0,12}" + _NUM,
    re.I)
ORANGE_COUNT_RE = re.compile(_NUM + r"\s*\S")


def parse_harvest_count(text):
    """Extract the harvested orange count from a reply, or None."""
    m = HARVEST_RE.search(text) or ORANGE_COUNT_RE.search(text)
    return int(m.group(1).replace(",", "")) if m else None


class T:
    END = '\033[0m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    GREY = '\033[90m'
    RED = '\033[91m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    BLUE = '\033[94m'
    MAGENTA = '\033[95m'
    CYAN = '\033[96m'
    WHITE = '\033[97m'

_IS_TTY = sys.stdout.isatty()
if not _IS_TTY or os.environ.get("NO_COLOR"):
    for _name in [n for n in vars(T) if not n.startswith('_')]:
        setattr(T, _name, '')

_ICONS = {
    'snd': '\u2192',
    'rcv': '\u2190',
    'harvest': '\u2726',
    'wait': '\u23F3',
    'warn': '\u26A0',
    'err': '\u2716',
    'info': '\u25C6',
    'cycle': '\u27F3',
    'ok': '\u2713',
    'bull': '\u2022',
}

_STYLES = {
    's': (T.CYAN, _ICONS['snd']),
    'r': (T.GREY, _ICONS['rcv']),
    'h': (f'{T.BOLD}{T.GREEN}', _ICONS['harvest']),
    'o': (T.GREEN, _ICONS['ok']),
    'i': (f'{T.DIM}{T.WHITE}', _ICONS['info']),
    'w': (T.YELLOW, _ICONS['warn']),
    'e': (T.RED, _ICONS['err']),
    'n': (T.GREY, _ICONS['bull']),
    't': (T.DIM, _ICONS['wait']),
}


ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')

_status_text = ""


def visible_width(s):
    """Display width of a string: ANSI codes are 0, emoji/wide chars are 2."""
    s = ANSI_RE.sub('', s)
    width = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        if unicodedata.east_asian_width(ch) in ('W', 'F'):
            width += 2
        elif '\U0001F000' <= ch <= '\U0001FAFF' or '\u2600' <= ch <= '\u27bf':
            width += 2
        else:
            width += 1
    return width


def _redraw_status():
    if _IS_TTY and _status_text:
        sys.stdout.write(f"\r\x1b[2K  {T.DIM}{_status_text}{T.END}")
        sys.stdout.flush()


def set_status(text):
    """Update the persistent countdown line at the bottom of the console."""
    global _status_text
    if text == _status_text:
        return
    _status_text = text
    _redraw_status()


def clear_status():
    global _status_text
    _status_text = ""
    if _IS_TTY:
        sys.stdout.write("\r\x1b[2K")
        sys.stdout.flush()


def emit(line=''):
    """Print a full line without corrupting the status bar."""
    if _IS_TTY:
        sys.stdout.write("\r\x1b[2K")
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    _redraw_status()


def debug(msg):
    if _VERBOSE:
        emit(f"           {T.DIM}{_ICONS['info']} {msg}{T.END}")


def log(msg, style=''):
    c, icon = _STYLES.get(style, ('', ''))
    stamp = f"{T.DIM}{datetime.now().strftime('%H:%M:%S')}{T.END}"
    emit(f" {stamp}  {c}{icon} {msg}{T.END}")


def separator(title=''):
    c = T.DIM
    line = '\u2500'
    if title:
        sep = f" {title} "
        fill = line * max(1, (62 - visible_width(sep)) // 2)
        emit()
        emit(f" {c}{fill}{T.END}{T.BOLD}{sep}{T.END}{c}{fill}{T.END}")
    else:
        emit(f" {c}{line * 62}{T.END}")


def format_duration(seconds):
    parts = []
    seconds = int(round(seconds))
    h, seconds = divmod(seconds, 3600)
    m, s = divmod(seconds, 60)
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    parts.append(f"{s}s")
    return ' '.join(parts)


def show_banner(cfg):
    mode = (f"{T.BOLD}{T.YELLOW}DRY RUN{T.END}" if cfg["dry_run"]
            else f"{T.BOLD}{T.GREEN}LIVE{T.END}")
    live_check = "on" if cfg.get("require_live", True) else f"{T.DIM}off{T.END}"
    cit = cfg.get("citrus") or {}
    has_auth = bool(os.environ.get("CITRUS_AUTH") or os.environ.get("CITRUS_COOKIE")
                    or "eyJ" in (cit.get("auth_header") or "")
                    or "=" in (cit.get("cookie") or ""))
    if not cit.get("enabled"):
        powerups = f"{T.DIM}off{T.END}"
    elif has_auth:
        powerups = f"{T.GREEN}{', '.join(cit.get('powerups') or [])}{T.END}"
    else:
        powerups = f"{T.YELLOW}enabled, NO TOKEN yet{T.END}"
    log(f"Flip started — #{cfg['channel']}", 'o')
    log(f"Channel         {T.CYAN}#{cfg['channel']}{T.END}", 'i')
    log(f"Commands        {T.MAGENTA}{cfg['farm_command']} → {cfg['harvest_command']}{T.END}", 'i')
    log(f"Alert bot       {T.YELLOW}{cfg['alert_bot']}{T.END}", 'i')
    log(f"Mode            {mode}", 'i')
    log(f"Live check      {live_check}", 'i')
    log(f"Power-ups       {powerups}", 'i')


def stream_is_live(channel, timeout=10):
    """True if the channel is live, False if offline, None if unknown.

    Uses the public channel page's schema.org markup ("isLiveBroadcast"),
    which only appears while a stream is live — no API credentials needed.
    """
    url = f"https://www.twitch.tv/{channel}"
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html = resp.read(1_500_000).decode("utf-8", errors="replace")
        return bool(re.search(r"isLiveBroadcast[\"']?\s*(?:content=)?[\"':\s]*true",
                              html, re.I))
    except Exception as e:
        debug(f"Live check failed: {e}")
        return None


class StreamOffline(Exception):
    """Raised to unwind the main loop when the stream stops."""


def jitter(lo=2.0, hi=4.0):
    """Random delay in [lo, hi] for human-like timing."""
    return random.uniform(lo, hi)


def parse_duration(text):
    """Return total seconds found in text, or None if no time is mentioned."""
    total, found = 0, False
    for num, unit in DURATION_RE.findall(text):
        total += int(num) * UNIT_SECONDS[unit[0].lower()]
        found = True
    return total if found else None


def load_config(require_token=True):
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            try:
                cfg.update(json.load(f))
            except ValueError as e:
                sys.exit(
                    f"config.json is not valid JSON: {e}\n"
                    "Usual causes: a missing comma or closing brace (does the "
                    "file end with two '}'?), or a trailing comma after the "
                    "last item. Compare against config.example.json."
                )
    cfg["username"] = os.environ.get("TWITCH_USERNAME", cfg["username"]).lower()
    cfg["token"] = os.environ.get("TWITCH_OAUTH_TOKEN", cfg["token"])
    cfg["channel"] = os.environ.get("TWITCH_CHANNEL", cfg["channel"]).lstrip("#").lower()
    cfg["alert_bot"] = cfg["alert_bot"].lower()
    cfg["client_id"] = os.environ.get("TWITCH_CLIENT_ID", cfg.get("client_id", ""))
    cfg["client_secret"] = os.environ.get("TWITCH_CLIENT_SECRET", cfg.get("client_secret", ""))
    if not cfg["username"]:
        sys.exit(f"Missing username. Set it in {CONFIG_FILE} or export TWITCH_USERNAME.")
    # A stored token is optional when the bot can mint one itself (client
    # credentials plus a refresh token in config, env, or the token cache).
    refreshable = (cfg["client_id"] and cfg["client_secret"]
                   and (cfg.get("refresh_token")
                        or os.environ.get("TWITCH_REFRESH_TOKEN")
                        or os.path.exists(TOKEN_CACHE_FILE)))
    if require_token and not cfg["token"] and not refreshable:
        sys.exit(
            f"No token and no way to mint one. Either set token in {CONFIG_FILE} "
            "(twitch token -u -s 'chat:read chat:edit'), or set client_id + "
            "client_secret and run: python3 farm_bot.py --login  (see README)."
        )
    if cfg["token"] and not cfg["token"].startswith("oauth:"):
        cfg["token"] = "oauth:" + cfg["token"]
    if not os.path.isabs(cfg["log_file"]):
        cfg["log_file"] = os.path.join(CONFIG_DIR, cfg["log_file"])
    cfg["ignore_phrases"] = [str(p).lower() for p in cfg["ignore_phrases"]]
    return cfg


class LoginFailed(Exception):
    """Twitch rejected the IRC login (bad or expired token)."""


def _id_api(path, data=None, headers=None, timeout=10):
    """Call the Twitch identity API, returning parsed JSON."""
    req = urllib.request.Request(f"{TWITCH_ID_BASE}/{path}", data=data,
                                 headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


class TokenManager:
    """Keeps a working chat token with automatic OAuth refresh.

    Access tokens expire after a few hours; with the app's client_id +
    client_secret and a refresh token, new ones are minted automatically
    and persisted to token_cache.json (refresh tokens rotate, so the
    newest pair always lives in the cache).
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.cache = {}
        if os.path.exists(TOKEN_CACHE_FILE):
            try:
                with open(TOKEN_CACHE_FILE, encoding="utf-8") as f:
                    self.cache = json.load(f)
            except (ValueError, OSError):
                self.cache = {}
        self.refresh_token = (os.environ.get("TWITCH_REFRESH_TOKEN")
                              or self.cache.get("refresh_token")
                              or cfg.get("refresh_token", ""))

    def can_refresh(self):
        return bool(self.cfg.get("client_id") and self.cfg.get("client_secret")
                    and self.refresh_token)

    def _candidates(self):
        """Known access tokens, freshest source first, deduped, bare form."""
        raw = [os.environ.get("TWITCH_OAUTH_TOKEN", ""),
               self.cache.get("access_token", ""),
               self.cfg.get("token", "")]
        seen, out = set(), []
        for t in raw:
            t = t.strip()
            if t.lower().startswith("oauth:"):
                t = t[6:]
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        return out

    def validate(self, token):
        """Return the validate-info dict, None if rejected, 'network' if unknown."""
        try:
            return _id_api("validate", headers={"Authorization": f"OAuth {token}"})
        except urllib.error.HTTPError as e:
            return None if e.code == 401 else "network"
        except Exception:
            return "network"

    def _use(self, token):
        self.cfg["token"] = "oauth:" + token

    def ensure_valid(self, min_remaining=900):
        """Make cfg['token'] a working token, refreshing if needed.

        Prefers a token with comfortable lifetime left; refreshes when the
        best available is expired or nearly so; falls back to a soon-to-
        expire token only if the refresh fails.
        """
        expiring = None
        for tok in self._candidates():
            info = self.validate(tok)
            if info == "network":
                # id.twitch.tv unreachable - can't verify, so just try it.
                self._use(tok)
                return True
            if info:
                login = (info.get("login") or "").lower()
                if login and login != self.cfg["username"]:
                    log(f"Token belongs to '{login}', not "
                        f"'{self.cfg['username']}' - wrong account?", 'w')
                if info.get("expires_in", 0) > min_remaining:
                    self._use(tok)
                    return True
                expiring = expiring or tok
        if self.can_refresh() and self.refresh():
            return True
        if expiring:
            log("Using a token that expires soon (refresh unavailable).", 'w')
            self._use(expiring)
            return True
        return False

    def refresh(self):
        if not self.can_refresh():
            return False
        log("Refreshing the Twitch token...", 'i')
        data = urllib.parse.urlencode({
            "client_id": self.cfg["client_id"],
            "client_secret": self.cfg["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
        }).encode("utf-8")
        try:
            info = _id_api("token", data=data)
        except urllib.error.HTTPError as e:
            body = e.read(300).decode("utf-8", errors="replace")
            log(f"Token refresh failed (HTTP {e.code}): {body}", 'e')
            log("The refresh token may have been revoked - run: "
                "python3 farm_bot.py --login", 'w')
            return False
        except Exception as e:
            log(f"Token refresh error: {e}", 'e')
            return False
        access = info.get("access_token", "")
        if not access:
            log(f"Token refresh returned no access token: {info}", 'e')
            return False
        # Twitch rotates refresh tokens - always keep the newest pair.
        self.refresh_token = info.get("refresh_token", self.refresh_token)
        saved = self.save_tokens(access)
        self._use(access)
        mins = int(info.get("expires_in", 0)) // 60
        if saved:
            log(f"Token refreshed (valid ~{mins} min), saved to token_cache.json.", 'o')
        else:
            log(f"Token refreshed (valid ~{mins} min) but NOT cached; fix the "
                "token cache path and re-run to persist it.", 'w')
        return True

    def save_tokens(self, access):
        self.cache = {
            "access_token": access,
            "refresh_token": self.refresh_token,
            "saved_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
        }
        parent = os.path.dirname(TOKEN_CACHE_FILE)
        if parent:
            try:
                os.makedirs(parent, exist_ok=True)
            except OSError as e:
                log(f"Couldn't create token cache directory {parent}: {e}", 'e')
                return False
        try:
            with open(TOKEN_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(self.cache, f, indent=2)
        except OSError as e:
            log(f"Couldn't write token_cache.json: {e}", 'e')
            return False
        return True


def interactive_login(cfg):
    """Browser OAuth flow: mints access + refresh tokens and caches them.

    Requires client_id/client_secret and the app's OAuth redirect URL list
    to contain http://localhost:3000 (the Twitch CLI default).
    """
    if not cfg.get("client_id") or not cfg.get("client_secret"):
        sys.exit(
            "client_id and client_secret must be set in config.json first.\n"
            "Get them from your app at https://dev.twitch.tv/console/apps\n"
            "(the same app you created for the Twitch CLI works)."
        )
    port = int(cfg.get("oauth_redirect_port", 3000))
    redirect = f"http://localhost:{port}"
    state = ''.join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=24))
    auth_url = (f"{TWITCH_ID_BASE}/authorize"
                f"?client_id={urllib.parse.quote(cfg['client_id'])}"
                f"&redirect_uri={urllib.parse.quote(redirect, safe='')}"
                f"&response_type=code"
                f"&scope={urllib.parse.quote(CHAT_SCOPES)}"
                f"&state={state}")
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] != state:
                self.send_error(400)
                return
            if "code" in q:
                result["code"] = q["code"][0]
                msg = "Authorized! You can close this tab and return to the bot."
            else:
                result["error"] = q.get("error_description", q.get("error", ["denied"]))[0]
                msg = f"Authorization failed: {result['error']}"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<h2>{msg}</h2>".encode("utf-8"))

        def log_message(self, *args):
            pass

    try:
        server = http.server.HTTPServer(("localhost", port), Handler)
    except OSError as e:
        sys.exit(f"Can't listen on {redirect} ({e}). Close whatever is using "
                 f"port {port} and retry.")
    server.timeout = 5
    log("Opening the Twitch authorization page in your browser...", 'i')
    log(f"If nothing opens, visit: {auth_url}", 'n')
    webbrowser.open(auth_url)
    deadline = time.time() + 180
    while "code" not in result and "error" not in result and time.time() < deadline:
        server.handle_request()
    server.server_close()
    if "code" not in result:
        sys.exit("No authorization received (timed out or denied). Try again.")

    data = urllib.parse.urlencode({
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": redirect,
    }).encode("utf-8")
    try:
        info = _id_api("token", data=data)
    except urllib.error.HTTPError as e:
        sys.exit(f"Token exchange failed (HTTP {e.code}): "
                 f"{e.read(300).decode('utf-8', errors='replace')}")
    tm = TokenManager(cfg)
    tm.refresh_token = info["refresh_token"]
    if not tm.save_tokens(info["access_token"]):
        sys.exit(f"Couldn't write {TOKEN_CACHE_FILE}; check the path/permissions "
                 "and try again.")
    who = tm.validate(info["access_token"])
    login = who.get("login", "?") if isinstance(who, dict) else "?"
    log(f"Logged in as '{login}'. Tokens saved to token_cache.json.", 'o')
    log("From now on the bot refreshes tokens automatically - just run it.", 'o')


CITRUS_API_BASE = "https://app.citrus.fyi/api"
_ACTIVE_KEYS = ("active", "is_active", "isactive", "enabled", "equipped",
                "applied", "activated")
_EXPIRY_KEYS = ("expires_at", "expiresat", "active_until", "activeuntil",
                "ends_at", "endsat", "expiry", "expires", "expiration")


def _parse_ts(v):
    """Best-effort timestamp (epoch seconds) from a JSON value, or None."""
    if isinstance(v, (int, float)) and v > 1_000_000_000:
        return v / 1000 if v > 100_000_000_000 else v
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _walk_json(node):
    yield node
    if isinstance(node, dict):
        for v in node.values():
            yield from _walk_json(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_json(v)


def _dict_active_signal(d):
    """True/False from active/expiry fields of a dict, None if no signal."""
    low = {str(k).lower().replace("-", "_"): v for k, v in d.items()}
    for k in _ACTIVE_KEYS:
        if isinstance(low.get(k), bool):
            return low[k]
    for k in _EXPIRY_KEYS:
        ts = _parse_ts(low.get(k))
        if ts is not None:
            return ts > time.time()
    return None


def _norm_key(s):
    return re.sub(r'[^a-z0-9]', '', s.lower())


def find_shop_item(data, item_id):
    """First dict in arbitrary shop JSON whose id/itemId matches."""
    want = item_id.lower()
    for node in _walk_json(data):
        if isinstance(node, dict):
            for key in ("id", "itemId", "item_id"):
                if str(node.get(key, "")).lower() == want:
                    return node
    return None


def shop_item_active(node):
    """Active state of a shop item node: True/False, or None if unknown.

    The shop lists each power-up with an authoritative `active` flag (and an
    `expiresAt` for timed buffs like Super Fertilizer), so this is far more
    reliable than scanning inventory/me, which can keep stale entries after
    a timed buff expires.
    """
    if not isinstance(node, dict):
        return None
    if isinstance(node.get("active"), bool):
        return node["active"]
    for key in ("expiresAt", "expires_at", "activeUntil", "active_until",
                "endsAt", "ends_at"):
        ts = _parse_ts(node.get(key))
        if ts is not None:
            return ts > time.time()
    return None


def item_active_in(data, item_id):
    """Scan arbitrary JSON for a power-up's active state.

    Returns True/False when determinable, None when the item never
    appears. The citrus API schema isn't documented, so this accepts the
    common shapes: {"itemId": "golden_seeds", "active": true}, an expiry
    timestamp, {"golden_seeds": {...}} keying, or {"golden_seeds": true}.
    """
    want = item_id.lower()
    want_norm = _norm_key(want)
    found = None
    for node in _walk_json(data):
        if not isinstance(node, dict):
            continue
        for k, v in node.items():
            ks = str(k).lower()
            if ks == want:
                if isinstance(v, bool):
                    return v
                if isinstance(v, dict):
                    sig = _dict_active_signal(v)
                    if sig is not None:
                        return sig
                found = False if found is None else found
            elif want_norm and isinstance(v, bool):
                kn = _norm_key(ks)
                if kn.startswith(want_norm) or kn.endswith(want_norm):
                    return v
        idish = [str(v).lower() for v in node.values()
                 if isinstance(v, str)]
        if want in idish:
            sig = _dict_active_signal(node)
            if sig is True:
                return True
            if sig is False:
                found = False
            elif found is None:
                found = False
    return found


def _jwt_exp(header_value):
    """Expiry epoch from a 'Bearer eyJ...' value, or None."""
    m = re.search(r"eyJ[\w-]+\.([\w-]+)\.[\w-]+", header_value or "")
    if not m:
        return None
    try:
        part = m.group(1) + "=" * (-len(m.group(1)) % 4)
        return json.loads(base64.urlsafe_b64decode(part)).get("exp")
    except Exception:
        return None


class CitrusAPI:
    """Authenticated client for the app.citrus.fyi JSON API."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.block = dict(cfg.get("citrus") or {})
        self.block["cookie"] = os.environ.get("CITRUS_COOKIE",
                                              self.block.get("cookie", ""))
        self.block["auth_header"] = os.environ.get("CITRUS_AUTH",
                                                   self.block.get("auth_header", ""))
        # Never send placeholder text from the example config as real
        # credentials: a citrus token is a JWT (contains "eyJ"), a real
        # cookie contains "=".
        if self.block["auth_header"] and "eyJ" not in self.block["auth_header"]:
            self.block["auth_header"] = ""
        if self.block["cookie"] and "=" not in self.block["cookie"]:
            self.block["cookie"] = ""
        self.recent_buys = {}  # item_id -> epoch of last purchase attempt
        self._expiry_warned = False
        self._noauth_warned = False

    def auth_ready(self):
        return bool(self.block.get("cookie") or self.block.get("auth_header"))

    def token_ok(self):
        """False only when the configured JWT is definitely expired."""
        exp = _jwt_exp(self.block.get("auth_header", ""))
        if exp is None:
            return True
        if exp < time.time():
            if not self._expiry_warned:
                self._expiry_warned = True
                log("The citrus.fyi token has EXPIRED - power-up checks are "
                    "paused. Run: python3 get_citrus_auth.py", 'e')
            return False
        if exp - time.time() < 86400 and not self._expiry_warned:
            self._expiry_warned = True
            when = datetime.fromtimestamp(exp).strftime("%a %H:%M")
            log(f"Heads up: the citrus.fyi token expires {when} - rerun "
                "get_citrus_auth.py before then.", 'w')
        return True

    def enabled(self):
        return bool(self.block.get("enabled"))

    def _headers(self):
        h = {"User-Agent": BROWSER_UA, "Accept": "application/json",
             "Origin": "https://app.citrus.fyi",
             "Referer": "https://app.citrus.fyi/shop"}
        if self.block.get("cookie"):
            h["Cookie"] = self.block["cookie"]
        if self.block.get("auth_header"):
            v = self.block["auth_header"]
            h["Authorization"] = v if " " in v else f"Bearer {v}"
        h.update(self.block.get("headers") or {})
        return h

    def _request(self, path, body=None):
        url = path if path.startswith("http") else f"{CITRUS_API_BASE}/{path}"
        # The oranges API is realm-scoped: GET calls without platform/realm
        # can return the wrong game instance (e.g. main instead of subathon).
        # For POST requests the realm is already in the body.
        if body is None and "/oranges/" in url and "platform=" not in url:
            sep = "&" if "?" in url else "?"
            url += (f"{sep}platform={self.block.get('platform', 'twitch')}"
                    f"&realm={self.block.get('realm', 'subathon')}")
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
        with urllib.request.urlopen(
                req, timeout=self.block.get("timeout_seconds", 8)) as resp:
            raw = resp.read(500_000).decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except ValueError:
            return {"_raw": raw[:400]}

    def get_json(self, path):
        """GET a JSON endpoint; None on any failure (logged at debug)."""
        try:
            return self._request(path)
        except urllib.error.HTTPError as e:
            body = e.read(200).decode("utf-8", errors="replace")
            log(f"citrus GET {path} failed (HTTP {e.code}): {body}", 'w')
            if e.code in (401, 403):
                log("citrus auth rejected - run: python3 get_citrus_auth.py "
                    "to grab a fresh token from your browser.", 'w')
            return None
        except Exception as e:
            log(f"citrus GET {path} error: {e}", 'w')
            return None

    def powerup_states(self, items):
        """{item: True/False/None}, or None if every fetch failed.

        The shop's per-item `active`/`expiresAt` is authoritative; only when
        an item is absent from the shop do we fall back to scanning
        inventory/me (which can report a timed buff as active past its
        real expiry).
        """
        shop = self.get_json("oranges/shop")
        others = [self.get_json("oranges/inventory"), self.get_json("oranges/me")]
        others = [s for s in others if s is not None]
        if shop is None and not others:
            return None
        states = {}
        for item in items:
            state = shop_item_active(find_shop_item(shop, item)) if shop else None
            if state is None:
                for src in others:
                    got = item_active_in(src, item)
                    if got is True:
                        state = True
                        break
                    if got is False:
                        state = False
            states[item] = state
        return states

    def purchase(self, item, silent=False):
        """Buy/apply a power-up. Endpoint/body are config-overridable."""
        url = self.block.get("purchase_url") or "oranges/shop/purchase"
        body = self.block.get("purchase_body") or {
            "itemId": "{item}",
            "platform": self.block.get("platform", "twitch"),
            "realm": self.block.get("realm", "subathon"),
        }
        body = json.loads(json.dumps(body).replace("{item}", item))
        try:
            resp = self._request(url, body=body)
            if not silent:
                snippet = json.dumps(resp)[:200]
                log(f"Bought/applied {item}: {snippet}", 'o')
            return True
        except urllib.error.HTTPError as e:
            detail = e.read(300).decode("utf-8", errors="replace")
            log(f"Buying {item} failed (HTTP {e.code}): {detail}", 'e')
            if e.code == 404:
                log("The purchase endpoint is a guess. Capture the real POST "
                    "with WebProbe/DevTools while buying once in the shop, then "
                    "set citrus.purchase_url and citrus.purchase_body.", 'w')
            return False
        except Exception as e:
            log(f"Buying {item} error: {e}", 'e')
            return False

    def ensure_powerups(self, dry_run=False):
        """Check configured power-ups; buy whatever isn't active."""
        items = self.block.get("powerups") or []
        if not items:
            return
        if not self.auth_ready():
            if not self._noauth_warned:
                self._noauth_warned = True
                log("Power-up auto-buy is enabled but there's no citrus token "
                    "yet - run: python3 get_citrus_auth.py  "
                    "(harvesting normally in the meantime)", 'w')
            return
        if not self.token_ok():
            return
        states = self.powerup_states(items)
        if states is None:
            log("Couldn't read power-up status from citrus.fyi - "
                "harvesting without the check.", 'w')
            return
        now = time.time()
        cooldown = self.block.get("buy_cooldown_seconds", 0)
        results = []
        log("Power-ups", 'n')
        for item, state in states.items():
            if state is True:
                results.append(f"{item} \u2713")
                log(f"  {item}         active \u2713", 'n')
                continue
            since_buy = now - self.recent_buys.get(item, 0)
            if since_buy < cooldown:
                results.append(f"{item} \u2713")
                log(f"  {item}         active (recently bought) \u2713", 'n')
                continue
            log(f"  {item}         not active — purchasing...", 'n')
            if not dry_run:
                self.recent_buys[item] = now
                ok = self.purchase(item, silent=True)
                results.append(f"{item} \u2713" if ok else f"{item} \u2716")
                mark = '\u2713' if ok else '\u2716'
                log(f"  {item}         purchased {mark}", 'n')
            else:
                results.append(f"{item} \u2713")
                log(f"  {item}         would purchase (dry run) \u2713", 'n')
            time.sleep(1)
        return results

    def ensure_upgrades(self, dry_run=False):
        """Buy repeatable upgrades (e.g. Expand Grove) when affordable.

        The shop item itself says whether it's buyable right now -
        canPurchase is computed server-side against the balance - so no
        local cost math is needed. One level per cycle; the escalating
        cost is re-read from the shop each time.
        """
        upgrades = self.block.get("upgrades") or []
        if not upgrades or not self.auth_ready() or not self.token_ok():
            return []
        shop = self.get_json("oranges/shop")
        if shop is None:
            return []
        results = []
        for uid in upgrades:
            info = find_shop_item(shop, uid)
            if info is None:
                log(f"  {uid}         not found in the shop response", 'n')
                continue
            cost = info.get("cost")
            level = info.get("currentLevel")
            max_level = info.get("maxLevel")
            lvl = (f" (level {level}/{max_level})"
                   if level is not None and max_level is not None else "")
            cost_s = f"{cost:,}" if isinstance(cost, (int, float)) else "?"
            if info.get("disabled") or (level is not None and max_level is not None
                                        and level >= max_level):
                debug(f"{uid} disabled or maxed out; skipping.")
                continue
            if info.get("canPurchase") is not True:
                log(f"  {uid}         costs {cost_s} - can't afford yet{lvl}", 'n')
                continue
            log(f"  {uid}         affordable at {cost_s}{lvl} - purchasing...", 'n')
            if dry_run:
                log(f"  {uid}         would purchase (dry run) ✓", 'n')
                results.append(f"{uid} ✓")
                continue
            ok = self.purchase(uid, silent=True)
            mark = '✓' if ok else '✖'
            log(f"  {uid}         purchased {mark}", 'n')
            results.append(f"{uid} {mark}")
            time.sleep(1)
        return results


def citrus_test(cfg):
    """Dump the citrus API endpoints with the configured auth (--citrus-test)."""
    api = CitrusAPI(cfg)
    if not api.block.get("cookie") and not api.block.get("auth_header"):
        sys.exit("No citrus auth configured. Run: python3 get_citrus_auth.py")
    exp = _jwt_exp(api.block.get("auth_header", ""))
    if exp:
        log(f"Token expires: {datetime.fromtimestamp(exp)}", 'i')
    for path in ("user", "oranges/me", "oranges/inventory", "oranges/shop"):
        separator(f"GET /api/{path}")
        data = api.get_json(path)
        if data is None:
            continue
        pretty = json.dumps(data, indent=2)
        emit(pretty[:3000] + ("\n... (truncated)" if len(pretty) > 3000 else ""))
    items = api.block.get("powerups") or ["golden_seeds", "fertilizer"]
    separator("parser verdicts")
    states = api.powerup_states(items)
    if states is None:
        log("Could not fetch inventory/me at all - check the auth.", 'e')
        return
    for item, state in states.items():
        verdict = {True: "ACTIVE", False: "INACTIVE"}.get(state, "NOT FOUND")
        log(f"{item}: {verdict}", 'o' if state else 'w')
    upgrades = api.block.get("upgrades") or []
    if upgrades:
        separator("upgrade status")
        shop = api.get_json("oranges/shop")
        for uid in upgrades:
            info = find_shop_item(shop or {}, uid)
            if not info:
                log(f"{uid}: not found in the shop response", 'w')
                continue
            log(f"{uid}: cost={info.get('cost')} "
                f"level={info.get('currentLevel')}/{info.get('maxLevel')} "
                f"canPurchase={info.get('canPurchase')} "
                f"disabled={info.get('disabled')}", 'i')
    log("If these verdicts don't match the shop page, send this output so "
        "the parser can be adjusted.", 'i')


class TwitchIRC:
    """Minimal Twitch IRC client over TLS."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.sock = None
        self.buffer = b""
        self.last_recv = 0.0
        self.last_send = 0.0
        self.send_times = []
        self.total_sent = 0

    def connect(self):
        log(f"Connecting to {IRC_HOST} as {self.cfg['username']}...", 'o')
        raw = socket.create_connection((IRC_HOST, IRC_PORT), timeout=15)
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw, server_hostname=IRC_HOST)
        self.buffer = b""
        self.last_recv = time.time()
        self._send_raw(f"PASS {self.cfg['token']}")
        self._send_raw(f"NICK {self.cfg['username']}")
        # Twitch only delivers WHISPERs over IRC with this capability.
        self._send_raw("CAP REQ :twitch.tv/commands")
        deadline = time.time() + 15
        while time.time() < deadline:
            for line in self.read_lines(timeout=2.0):
                if "Login authentication failed" in line or "Improperly formatted auth" in line:
                    raise LoginFailed(
                        f"Twitch rejected the login for '{self.cfg['username']}'")
                if re.search(r"\s001\s", line):
                    self._send_raw(f"JOIN #{self.cfg['channel']}")
                    log(f"Joined #{self.cfg['channel']}", 'o')
                    return
        raise ConnectionError("Timed out waiting for Twitch welcome")

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _send_raw(self, line):
        self.sock.sendall((line + "\r\n").encode("utf-8"))

    def send_chat(self, text):
        now = time.time()
        self.send_times = [t for t in self.send_times if now - t < 3600]
        if len(self.send_times) >= self.cfg["max_messages_per_hour"]:
            return self.send_times[0] + 3600
        wait = self.last_send + self.cfg["min_send_interval_seconds"] - now
        if wait > 0:
            time.sleep(min(wait, 10))
        if self.cfg["dry_run"]:
            log(f"[dry-run] would send: {text}", 'n')
        else:
            self._send_raw(f"PRIVMSG #{self.cfg['channel']} :{text}")
            log(text, 's')
        self.last_send = time.time()
        self.send_times.append(self.last_send)
        self.total_sent += 1
        return None

    def read_lines(self, timeout=1.0):
        """Yield complete IRC lines, waiting at most `timeout` for data."""
        self.sock.settimeout(max(timeout, 0.1))
        try:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("Twitch closed the connection")
            self.buffer += chunk
            self.last_recv = time.time()
        except socket.timeout:
            pass
        if time.time() - self.last_recv > 400:
            raise ConnectionError("No data from Twitch for 400s")
        while b"\r\n" in self.buffer:
            raw, self.buffer = self.buffer.split(b"\r\n", 1)
            line = raw.decode("utf-8", errors="replace")
            if line.startswith("PING"):
                self._send_raw("PONG" + line[4:])
                continue
            yield line

    def poll_alert_replies(self, timeout=1.0):
        """Return alert-bot messages addressed to us.

        Channel messages must mention our username; whispers from the alert
        bot are accepted as-is since they're addressed to us by definition
        (some games confirm harvests privately instead of in chat).
        """
        replies = []
        me = self.cfg["username"]
        for line in self.read_lines(timeout=timeout):
            m = re.match(r"^:(\w+)!\S+\s+(PRIVMSG|WHISPER)\s+#?(\S+)\s+:(.*)$", line)
            if not m:
                continue
            sender, kind, target, text = (m.group(1).lower(), m.group(2),
                                          m.group(3).lower(), m.group(4))
            if sender != self.cfg["alert_bot"]:
                continue
            if kind == "WHISPER":
                log(f"{sender} (whisper): {text}", 'r')
                replies.append(text)
                continue
            if target != self.cfg["channel"]:
                continue
            if me in text.lower():
                log(f"{sender}: {text}", 'r')
                replies.append(text)
            else:
                # Not addressed to us, but visible in --verbose so unknown
                # message formats (e.g. harvest confirmations that phrase
                # the name differently) can be discovered.
                debug(f"[not for us] {sender}: {text}")
        return replies


class FarmBot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tokens = TokenManager(cfg)
        self.irc = TwitchIRC(cfg)
        self.citrus = CitrusAPI(cfg)
        self._buff_check_at = 0.0
        self.next_send = {"kind": "farm", "at": time.time() + 2}
        self.awaiting = None
        self.cycle = {}
        self._cycle_number = 1
        self._cycle_powerups = []
        self._start_time = time.time()
        self._total_harvested = 0
        self._live_last_check = time.time()
        self._live_strikes = 0

    def _show_harvest_card(self, harvested=None):
        farm_sent = self.cycle.get("farm_sent")
        harvest_sent = self.cycle.get("harvest_sent")

        if harvested is not None:
            log(f"Bounty          {T.BOLD}{T.GREEN}{harvested:,} \U0001F34A{T.END}", '')
        else:
            log(f"Bounty          {T.GREEN}\u2713 Harvested{T.END}", '')

        if farm_sent and harvest_sent:
            log(f"Duration        {format_duration(harvest_sent - farm_sent)}", '')

        elapsed = time.time() - self._start_time
        cycles = self._cycle_number
        avg = elapsed / cycles
        log(f"Avg cycle       {format_duration(avg)}", '')
        if self._total_harvested:
            log(f"Session         {T.GREEN}{self._total_harvested:,} \U0001F34A{T.END}", '')

        if self._cycle_powerups:
            pws = ", ".join(self._cycle_powerups)
            log(f"Power-ups       {T.DIM}{pws}{T.END}", '')

    def show_summary(self, reason):
        elapsed = time.time() - self._start_time
        cycles = self._cycle_number - 1
        log(f"Session ended — {reason}", 'n')
        log(f"Duration        {format_duration(elapsed)}", 'n')
        log(f"Cycles done     {cycles}", 'n')
        log(f"Oranges         {T.GREEN}{self._total_harvested:,} \U0001F34A{T.END}", 'n')
        if cycles:
            log(f"Avg cycle       {format_duration(elapsed / cycles)}", 'n')
        log(f"Msgs sent       {self.irc.total_sent}", 'n')

    def log_cycle(self, result, harvested=None):
        if harvested is not None:
            harvested = int(harvested)
            self._total_harvested += harvested
        path = self.cfg["log_file"]
        new_file = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(
                    ["farm_sent_at", "reported_wait_s", "harvest_sent_at",
                     "observed_cycle_s", "result"]
                )
            farm_sent = self.cycle.get("farm_sent")
            harvest_sent = self.cycle.get("harvest_sent")
            w.writerow([
                datetime.fromtimestamp(farm_sent).isoformat(sep=" ") if farm_sent else "",
                self.cycle.get("reported_wait", ""),
                datetime.fromtimestamp(harvest_sent).isoformat(sep=" ") if harvest_sent else "",
                round(harvest_sent - farm_sent, 1) if farm_sent and harvest_sent else "",
                result,
            ])
        if farm_sent and harvest_sent:
            self._show_harvest_card(harvested)
            self._cycle_number += 1
        self.cycle = {}

    def schedule(self, kind, delay):
        self.next_send = {"kind": kind, "at": time.time() + delay}
        self.awaiting = None
        at = datetime.fromtimestamp(self.next_send["at"]).strftime('%H:%M:%S')
        log(f"{kind} \u2192 {at}  ({format_duration(delay)})", 't')

    def handle_reply(self, text):
        self.cycle.setdefault("last_alert", text)
        lower = text.lower()
        if any(p in lower for p in self.cfg["ignore_phrases"]):
            debug("Ignoring steal/stomp/duel-style game event.")
            return
        wait = parse_duration(text)
        if wait is not None and wait > self.cfg["max_wait_seconds"]:
            debug(f"Ignoring message: parsed wait {wait}s exceeds max_wait_seconds.")
            return
        growing = any(p in lower for p in GROWING_PHRASES)
        ready = any(p in lower for p in READY_PHRASES) and "not ready" not in lower and not growing
        was_awaiting = self.awaiting["kind"] if self.awaiting else None

        if any(p in lower for p in NO_FARM_PHRASES):
            if was_awaiting == "harvest" and self.cycle.get("harvest_sent"):
                self.log_cycle("(no farm on harvest reply)")
            log("No active farm detected; scheduling !farm to start one.", 'w')
            self.schedule("farm", jitter())
            return

        if was_awaiting is None:
            if ready:
                if (self.next_send and self.next_send["kind"] == "harvest"
                        and self.next_send["at"] - time.time() < 30):
                    debug("Ready announcement, but harvest already due soon; keeping schedule.")
                else:
                    self.schedule("harvest", jitter())
            elif wait is not None and growing:
                debug("Resyncing harvest time from crop status message.")
                self.cycle.setdefault("farm_sent", time.time())
                self.cycle["reported_wait"] = wait
                self.schedule("harvest", wait + jitter())
            else:
                debug("Not a crop status update; keeping current schedule.")
            return

        if wait is not None:
            if was_awaiting == "harvest" and not growing:
                self.cycle["harvest_sent"] = self.cycle.get("harvest_sent", time.time())
                count = parse_harvest_count(text)
                if count is not None:
                    log(f"{count:,} \U0001F34A", 'h')
                else:
                    log("Harvested", 'h')
                self.log_cycle(text, harvested=count)
                self.cycle = {"farm_sent": time.time(), "reported_wait": wait}
            else:
                self.cycle.setdefault("farm_sent", time.time())
                self.cycle["reported_wait"] = wait
            self.schedule("harvest", wait + jitter())
            return

        if was_awaiting == "harvest":
            self.cycle["harvest_sent"] = self.cycle.get("harvest_sent", time.time())
            count = parse_harvest_count(text)
            if count is not None:
                log(f"{count:,} \U0001F34A", 'h')
            else:
                log("Harvested", 'h')
            self.log_cycle(text, harvested=count)
            self.schedule("farm", jitter())
            return

        if ready:
            self.schedule("harvest", jitter())
            return

        debug("Reply not recognized; still waiting for the real reply.")

    def handle_timeout(self):
        kind = self.awaiting["kind"]
        if kind == "farm":
            log(
                f"No reply to {self.cfg['farm_command']} within "
                f"{self.cfg['reply_timeout_seconds']:.0f}s; backing off "
                f"{self.cfg['fallback_wait_seconds']:.0f}s.", 'w'
            )
            self.schedule("farm", self.cfg["fallback_wait_seconds"])
        else:
            log("Harvested", 'h')
            self.log_cycle("(no reply to harvest)")
            self.schedule("farm", jitter())


    def perform_send(self):
        kind = self.next_send["kind"]
        cmd = self.cfg["farm_command"] if kind == "farm" else self.cfg["harvest_command"]
        if kind == "farm":
            emit()
            c = T.DIM
            fill = '\u2500' * 30
            emit(f" {c}{fill}{T.END} {T.BOLD}Cycle {self._cycle_number}{T.END} {c}{fill}{T.END}")
            debug(f"Starting farm cycle #{self._cycle_number}")
        retry_at = self.irc.send_chat(cmd)
        if retry_at is not None:
            delay = max(retry_at - time.time(), 60)
            log(f"Hourly message cap reached; delaying {kind} by {delay:.0f}s.", 'w')
            self.next_send["at"] = time.time() + delay
            return
        now = time.time()
        if kind == "farm":
            self.cycle = {"farm_sent": now}
            self._buff_check_at = 0.0
            self._cycle_powerups = []
        else:
            self.cycle["harvest_sent"] = now
            self._buff_check_at = time.time() + 3
        self.next_send = None
        # The game answers !farm reliably but often sends nothing back for a
        # successful !harvest, so use a short window there instead of
        # stalling reply_timeout_seconds every cycle.
        timeout_key = ("reply_timeout_seconds" if kind == "farm"
                       else "harvest_reply_timeout_seconds")
        self.awaiting = {"kind": kind, "deadline": now + self.cfg[timeout_key]}

    def maybe_apply_buffs(self, now):
        """A few seconds after !harvest flip, check and buy power-ups.

        Runs once per cycle shortly after the harvest command is sent,
        buying whatever isn't active. Any failure is logged and the next
        cycle goes ahead regardless.
        """
        if self._buff_check_at == 0.0 or now < self._buff_check_at:
            return
        self._buff_check_at = 0.0
        cit = self.cfg.get("citrus") or {}
        if not cit.get("enabled"):
            return
        results = self.citrus.ensure_powerups(dry_run=self.cfg["dry_run"]) or []
        results += self.citrus.ensure_upgrades(dry_run=self.cfg["dry_run"]) or []
        self._cycle_powerups = results

    def check_stream_live(self, now):
        """Every few minutes, confirm the stream is still up.

        Two consecutive offline results are required before shutting down,
        so one flaky page fetch can't kill a healthy session. Check errors
        (None) are ignored entirely.
        """
        if not self.cfg.get("require_live", True):
            return
        if now - self._live_last_check < self.cfg.get("live_check_interval_seconds", 300):
            return
        self._live_last_check = now
        live = stream_is_live(self.cfg["channel"])
        if live is False:
            self._live_strikes += 1
            if self._live_strikes >= 2:
                raise StreamOffline(f"#{self.cfg['channel']} went offline")
            log(f"#{self.cfg['channel']} looks offline; will confirm on the "
                "next check before exiting.", 'w')
        elif live is True:
            self._live_strikes = 0

    def _update_status(self, now):
        oranges = f" \U0001F34A {self._total_harvested:,}" if self._total_harvested else ""
        if self.next_send:
            kind = self.next_send["kind"]
            cmd = (self.cfg["farm_command"] if kind == "farm"
                   else self.cfg["harvest_command"])
            left = self.next_send["at"] - now
            if left > 0:
                set_status(f"{_ICONS['wait']} {cmd} in {T.BOLD}"
                           f"{format_duration(max(0, left))}{T.END}"
                           f"  |  cycle {self._cycle_number}{oranges}")
            else:
                set_status(f"{_ICONS['wait']} {cmd} due now"
                           f"  |  cycle {self._cycle_number}{oranges}")
        elif self.awaiting:
            set_status(f"{_ICONS['wait']} waiting for {self.cfg['alert_bot']} "
                       f"({self.awaiting['kind']} reply)"
                       f"  |  cycle {self._cycle_number}{oranges}")

    def run_loop(self):
        while True:
            now = time.time()
            if self.next_send:
                timeout = min(max(self.next_send["at"] - now, 0.1), 5.0)
            elif self.awaiting:
                timeout = min(max(self.awaiting["deadline"] - now, 0.1), 5.0)
            else:
                timeout = 1.0

            self._update_status(now)
            for text in self.irc.poll_alert_replies(timeout=timeout):
                self.handle_reply(text)

            now = time.time()
            self.check_stream_live(now)
            self.maybe_apply_buffs(now)
            if self.awaiting and now >= self.awaiting["deadline"]:
                self.handle_timeout()
            if self.next_send and now >= self.next_send["at"]:
                self.perform_send()

    def _token_help(self):
        log("Couldn't get a working Twitch token.", 'e')
        if self.tokens.can_refresh():
            log("The refresh token may have been revoked. Re-authorize with: "
                "python3 farm_bot.py --login", 'w')
        else:
            log("To never deal with tokens manually again: set client_id and "
                "client_secret in config.json (from dev.twitch.tv/console/apps) "
                "and run: python3 farm_bot.py --login", 'w')
            log("One-off alternative: twitch token -u -s 'chat:read chat:edit' "
                "and paste the new token into config.json.", 'n')

    def run_forever(self):
        backoff = 5
        login_failures = 0
        while True:
            try:
                if not self.tokens.ensure_valid():
                    raise LoginFailed("no valid token available")
                self.irc.connect()
                backoff = 5
                login_failures = 0
                if self.awaiting:
                    self.schedule("farm", jitter())
                self.run_loop()
            except KeyboardInterrupt:
                clear_status()
                self.irc.close()
                self.show_summary("stopped with Ctrl-C")
                return
            except StreamOffline as e:
                clear_status()
                log(f"{e}. Shutting down gracefully.", 'w')
                self.irc.close()
                self.show_summary("stream went offline")
                return
            except LoginFailed as e:
                clear_status()
                self.irc.close()
                login_failures += 1
                log(str(e), 'w')
                if login_failures <= 2 and self.tokens.can_refresh() and self.tokens.refresh():
                    log("Retrying with the refreshed token...", 'i')
                    continue
                self._token_help()
                return
            except (ConnectionError, OSError, ssl.SSLError) as e:
                clear_status()
                self.irc.close()
                log(f"Connection problem: {e}. Reconnecting in {backoff}s...", 'e')
                time.sleep(backoff)
                backoff = min(backoff * 2, 300)


USAGE = """usage: python3 farm_bot.py [--login] [--citrus-test] [--verbose]

  (no flags)     run the farm/harvest loop
  --login        authorize with Twitch in the browser once; after that the
                 bot refreshes expiring tokens automatically, forever
  --citrus-test  dump the citrus.fyi API responses with your configured
                 auth and show what the power-up checker concludes
  --verbose      show debug detail (same as "verbose": true in config.json)
  --config PATH  read config.json from PATH (default: %APPDATA%\\Flip\\config.json)
  --token-cache PATH  read/write token_cache.json at PATH (default: %LOCALAPPDATA%\\Flip)
"""


def main():
    global _VERBOSE, CONFIG_FILE, TOKEN_CACHE_FILE
    args = sys.argv[1:]
    for _flag, _name in (("--config", "CONFIG_FILE"), ("--token-cache", "TOKEN_CACHE_FILE")):
        if _flag in args:
            _i = args.index(_flag)
            if _i + 1 >= len(args):
                sys.exit(f"{_flag} requires a path")
            globals()[_name] = os.path.abspath(args[_i + 1])
            if _name == "CONFIG_FILE":
                # Logs follow the config location (relative log_file + migration).
                globals()["CONFIG_DIR"] = os.path.dirname(globals()[_name])
            del args[_i:_i + 2]
    if "--help" in args or "-h" in args:
        print(USAGE)
        return
    unknown = [a for a in args if a not in ("--verbose", "--login", "--citrus-test")]
    if unknown:
        sys.exit(f"Unknown option(s): {' '.join(unknown)}\n\n{USAGE}")
    if "--login" in args:
        interactive_login(load_config(require_token=False))
        return
    if "--citrus-test" in args:
        citrus_test(load_config(require_token=False))
        return
    cfg = load_config()
    _VERBOSE = cfg.get("verbose", False) or "--verbose" in args


    show_banner(cfg)
    if cfg["dry_run"]:
        log("Nothing will actually be sent to chat. Set dry_run to false when ready.", 'w')
    if cfg.get("require_live", True):
        live = stream_is_live(cfg["channel"])
        if live is False:
            log(f"#{cfg['channel']} is not live right now - exiting. "
                "(Set require_live to false to farm offline channels.)", 'w')
            return
        if live is None:
            log("Couldn't determine live status; continuing anyway.", 'w')
        else:
            log(f"#{cfg['channel']} is live.", 'o')
    FarmBot(cfg).run_forever()


if __name__ == "__main__":
    main()
