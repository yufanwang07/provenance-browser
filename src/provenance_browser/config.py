"""Settings, read once from the environment. Every knob is PROVENANCE_BROWSER_<NAME>; the legacy BROWSER_PY_<NAME>
spelling is accepted too (the first one set wins). Kept import-light: the CLI's fast path imports only this."""
import os

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PREFIX = "PROVENANCE_BROWSER_"
LEGACY_PREFIX = "BROWSER_PY_"


def env(name, default=None, allow_empty=False):
    for key in (ENV_PREFIX + name, LEGACY_PREFIX + name):
        v = os.environ.get(key)
        if v is not None and (v != "" or allow_empty):
            return v
    return default


def _path(p):
    return os.path.abspath(os.path.expanduser(p))


PROG = env("PROG") or "provenance-browser"           # the name used in hints ("`<prog> setup`")
ENV_NAME = env("ENV_NAME") or ENV_PREFIX.rstrip("_")  # the env prefix shown in help
HOME = _path(env("HOME") or "~/.provenance-browser")
# machine-wide state every daemon shares whatever its HOME (which agent session owns which tab of the user's Chrome)
SHARED = _path(env("SHARED_DIR") or "~/.provenance-browser")
EXT_DIR = _path(env("EXT_DIR") or os.path.join(PKG_DIR, "extension"))
PAGE_JS_PATH = os.path.join(EXT_DIR, "page.js")
if not os.path.exists(PAGE_JS_PATH):  # an extension folder without page.js: use the bundled one
    PAGE_JS_PATH = os.path.join(PKG_DIR, "extension", "page.js")
STATE = os.path.join(HOME, "daemon.json")
SOCK = os.path.join(HOME, "daemon.sock")
PAIR = os.path.join(HOME, "pair.json")
PROFILE = os.path.join(HOME, "profile")
DOWNLOADS = os.path.join(HOME, "downloads")
SHOTS = os.path.join(HOME, "shots")
LOG = os.path.join(HOME, "daemon.log")

IDLE = float(env("IDLE") or 30 * 60)
# Orphaned tabs (reaper.py). Private browser: a tab whose agent session ended is closed after DEAD_GRACE seconds,
# any agent tab after TAB_IDLE seconds without a command from its session, and a tab idle FREEZE seconds has its
# animation frames and media paused until the next command (headless only). The user's Chrome: only tabs an agent
# opened whose session ended AND that were idle USER_IDLE seconds. 0 turns a rule off.
TAB_IDLE = float(env("TAB_IDLE") or 20 * 60)
DEAD_GRACE = float(env("DEAD_GRACE") or 60)
USER_IDLE = float(env("USER_IDLE") or 60 * 60)
FREEZE = float(env("FREEZE") or 3 * 60)
REAP_EVERY = float(env("REAP_EVERY") or 60)
EXT_PORT = int(env("EXT_PORT") or 18765)
GROUP = env("GROUP") or "Provenance"  # the Chrome tab group the agent works in (the extension learns it on connect)
# the unpacked extension's id, fixed by the manifest "key" (so pairing survives reinstalls and folder moves)
EXT_ID = "ebbjnbjjpokmglkojecfbcimhonelopi"
# the Chrome Web Store item id once published (empty: `setup chrome` uses Load unpacked)
STORE_ID = env("STORE_ID", "", allow_empty=True)
STORE_UPDATE_URL = "https://clients2.google.com/service/update2/crx"
STORE_LISTING = "https://chromewebstore.google.com/detail/{id}"
EXTRA_ORIGINS = env("EXT_ORIGINS") or ""

MAX_OUT = int(env("MAX_OUT") or 12000)
SHOT_MAX = int(env("SHOT_MAX") or 1024)
VISION = (env("VISION") or "auto").lower()      # auto: a small marked crop when text isn't enough
VISION_MAX = int(env("VISION_MAX") or 640)      # long side of those crops, px
TARGET = (env("TARGET") or "").lower()          # default target: chrome | own | auto
CDP = env("CDP") or None
MCP_IMAGES = (env("MCP_IMAGES") or "auto").lower()  # MCP: attach screenshots / strong vision crops as images

DEFAULT_TIMEOUT = 15.0
# a confirm/prompt/beforeunload left unanswered this long gets dismissed (so a forgotten one doesn't block the page)
DIALOG_TIMEOUT = float(env("DIALOG_TIMEOUT") or 120)
PROTO = 3  # daemon protocol version: a daemon speaking another one gets restarted


def setup_cmd():
    """How the human pairs Chrome, as shown in hints."""
    return f"{PROG} setup" if PROG.endswith(".py") else f"{PROG} setup chrome"


def code_stamp():
    """Changes whenever the package or page.js is edited, so a daemon running older code gets restarted."""
    newest = 0.0
    try:
        with os.scandir(PKG_DIR) as it:
            for e in it:
                if e.name.endswith(".py"):
                    newest = max(newest, e.stat().st_mtime)
        newest = max(newest, os.path.getmtime(PAGE_JS_PATH))
    except OSError:
        return ""
    return f"{newest:.0f}"
