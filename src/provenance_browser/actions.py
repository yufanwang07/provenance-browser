"""Command logic shared by both targets (the user's Chrome and the private Playwright browser): observation
(snapshot/find/text), ref resolution (refs, find=, text=, css, @x,y), actions that print only what changed,
check/uncheck, drag, scroll --until, screenshots, logs, and batch parsing. Subclasses provide the primitives."""
import asyncio, base64, collections, contextlib, json, os, re, shlex, threading, time

from . import config as cfg
from .args import parse
from .snapshot import (REF_RE, diff_view, find_items, fmt_item, fmt_logs, grep_text, item_key, render_view)
from .util import UserError, clip, img_size, img_tokens, nohash, shot_path
from .vision import POINT_RE, VisionMixin

ACTIONS = {"click", "type", "select", "check", "uncheck", "hover", "press", "drag", "upload", "download", "scroll"}
EXPECT_CHANGE = {"click", "check", "uncheck", "select", "drag"}
READS = {"snapshot", "text", "find", "eval", "screenshot", "view", "tabs", "console", "network", "downloads",
         "status"}

CAPTCHA_FRAME = re.compile(r"recaptcha/(?:api2|enterprise)/(?:anchor|bframe)|hcaptcha\.com|challenges\.cloudflare\.com"
                           r"|captcha-delivery\.com|arkoselabs\.com|funcaptcha|geo\.captcha|/px-captcha", re.I)
CAPTCHA_TITLE = re.compile(r"^(just a moment|attention required|access denied|are you a robot|security check"
                           r"|verify(ing)? (you are|you're) (a )?human|human verification|pardon our interruption)", re.I)
CAPTCHA_TEXT = re.compile(r"verify (that )?you are (a )?human|i'?m not a robot|unusual traffic from your computer"
                          r"|press (&|and) hold|checking (if the site connection is secure|your browser)"
                          r"|complete the security check|confirm you are human|are you a robot", re.I)
# a sign-in wall: an identity provider, a /login-style path, or a "Sign in" title (the password field is checked too)
SIGNIN_URL = re.compile(r"^https?://(?:accounts\.google\.com|login\.(?:microsoftonline|live)\.com|appleid\.apple\.com"
                        r"|(?:www\.)?github\.com/(?:login|session)|[^/?#]+/(?:[^?#]*/)?(?:log-?in|sign-?in|sign_in"
                        r"|signin|sso|session/new|users/sign_in|oauth2?/authorize|auth/login)(?:[/?#.]|$))", re.I)
SIGNIN_TITLE = re.compile(r"^\s*(?:sign[ -]?in|log[ -]?in|login)\b|\b(?:sign in to|log in to|log into)\b", re.I)


KEYDEFS = {"enter": ("Enter", "Enter", 13, "\r"), "return": ("Enter", "Enter", 13, "\r"), "tab": ("Tab", "Tab", 9, ""),
           "escape": ("Escape", "Escape", 27, ""), "esc": ("Escape", "Escape", 27, ""),
           "backspace": ("Backspace", "Backspace", 8, ""), "delete": ("Delete", "Delete", 46, ""),
           "arrowup": ("ArrowUp", "ArrowUp", 38, ""), "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
           "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""), "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
           "home": ("Home", "Home", 36, ""), "end": ("End", "End", 35, ""), "pageup": ("PageUp", "PageUp", 33, ""),
           "pagedown": ("PageDown", "PageDown", 34, ""), "space": (" ", "Space", 32, " "), " ": (" ", "Space", 32, " ")}
MODS = {"alt": 1, "option": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4, "command": 4, "shift": 8}
EDIT_COMMANDS = {"a": "selectAll", "c": "copy", "v": "paste", "x": "cut", "z": "undo"}


def key_events(chord, mac=False):
    parts = chord.split("+") if chord not in ("+",) else ["+"]
    key, mods = parts[-1], 0
    for p in parts[:-1]:
        if p.lower() not in MODS:
            raise UserError(f"unknown modifier {p!r} in {chord!r}")
        mods |= MODS[p.lower()]
    if key.lower() in KEYDEFS:
        k, code, vk, text = KEYDEFS[key.lower()]
    elif len(key) == 1:
        up = key.upper()
        k, vk, text = key, ord(up), key
        code = ("Key" + up) if up.isalpha() else ("Digit" + key) if key.isdigit() else ""
        if mods & 8:
            text = k = up
    elif re.fullmatch(r"F\d{1,2}", key):
        k, code, vk, text = key, key, 111 + int(key[1:]), ""
    else:
        raise UserError(f"unknown key {key!r} (Enter, Escape, Tab, Backspace, ArrowDown, a, Control+a ...)")
    if mods & 6:
        text = ""
    down = {"type": "keyDown" if text else "rawKeyDown", "key": k, "code": code, "windowsVirtualKeyCode": vk,
            "modifiers": mods}
    if text:
        down.update(text=text, unmodifiedText=text)
    cmd = EDIT_COMMANDS.get(key.lower())
    if cmd and (mods & 4 or (mac and mods & 2)) and not mods & 9:
        down["commands"] = [cmd]
    return [down, {"type": "keyUp", "key": k, "code": code, "windowsVirtualKeyCode": vk, "modifiers": mods}]


# ---------------------------------------------------------------- native dialogs (alert/confirm/prompt/beforeunload)


class DialogOpen(BaseException):
    """A confirm/prompt/beforeunload is waiting in the page a command was working in: nothing runs there until it's
    answered, so the command stops and says so. A BaseException, so the `except Exception` fallbacks on the way up
    don't swallow it (the own target gets Playwright's cancelled call, asyncio.CancelledError, for the same)."""

    def __init__(self, info=None):
        super().__init__("dialog open")
        self.info = info or {}


DIALOG_STOPS = (DialogOpen, asyncio.CancelledError)
DIALOG_SAFE = {"dialog", "tabs", "tab", "status", "close", "console", "network", "downloads", "cookies", "view"}
WAITING = "waiting; answer with `dialog accept [text]` or `dialog dismiss`"


def dialog_line(d, how):
    if d.get("type") == "beforeunload":  # its text is the browser's own; accept = leave the page
        s = "dialog beforeunload: leave this page?"
        if d.get("message"):
            s += f" ({clip(d['message'], 100)!r})"
    else:
        s = f"dialog {d.get('type') or '?'}: {clip(d.get('message') or '', 300)!r}"
    if d.get("type") == "prompt" and d.get("default"):
        s += f" (default {clip(d['default'], 80)!r})"
    return f"{s} -> {how}"


def answered(d, accept, text):
    if not accept:
        return "dismissed"
    return f"accepted with {clip(text or '', 80)!r}" if d.get("type") == "prompt" else "accepted"


def dialog_plan(v):
    """`--dialog accept|accept:<text>|dismiss` -> {"accept", "text"}: how to answer dialogs during that command."""
    if v in (None, False, ""):
        return None
    how, sep, text = str(v).partition(":")
    how = how.strip().lower()
    if how not in ("accept", "dismiss"):
        raise UserError("--dialog takes accept, accept:<prompt text> or dismiss")
    return {"accept": how == "accept", "text": text if sep else None}


# ---------------------------------------------------------------- shared target logic



def signin_note(kind, url, info):
    """What to say about a sign-in wall or password field. In the user's Chrome the human signs in in that tab; in
    the private browser nobody signs in at all: the task moves to the user's Chrome, where they're logged in."""
    pw = bool(info.get("password"))
    wall = pw or bool(SIGNIN_URL.search(url or "") or SIGNIN_TITLE.search((info.get("title") or "").strip()))
    if not wall:
        return ""
    if kind == "chrome":
        what = "has a password field" if pw else "looks like a sign-in page"
        return (f"note: this page {what}. Don't type passwords yourself; if it's a sign-in, ask the human to log in "
                "in that tab of their Chrome.")
    what = "has a password field (a sign-in?)" if pw else "wants a sign-in"
    return (f"note: this page {what}, and this is the private browser, which has none of the user's logins. Don't "
            f"sign in here: retry in the user's own Chrome, where they're already logged in: "
            f"`{cfg.PROG} --target chrome open {url}` (if the extension isn't connected, ask the human to run "
            f"`{cfg.setup_cmd()}` once). Never type passwords yourself.")

# A cheap "is the page still changing?" probe: elements added or removed since the page was first probed (a
# MutationObserver it installs once), the document's readyState, and the length of its text.
QUIET_JS = r"""(() => { const w = window; let q = w.__pbQuiet;
  if (!q) { q = w.__pbQuiet = {n: 0};
    try { new MutationObserver(ms => { for (const m of ms) for (const x of m.addedNodes) if (x.nodeType === 1) { q.n++; return; }
                                       for (const m of ms) for (const x of m.removedNodes) if (x.nodeType === 1) { q.n++; return; } })
            .observe(document, {childList: true, subtree: true}); } catch (e) {} }
  const b = document.body; return [q.n, document.readyState, b ? b.textContent.length : 0]; })()"""


# A cheap "is the page still changing?" probe: elements added or removed since the page was first probed (a
# MutationObserver it installs once), the document's readyState, and the length of its text.
QUIET_JS = r"""(() => { const w = window; let q = w.__pbQuiet;
  if (!q) { q = w.__pbQuiet = {n: 0};
    try { new MutationObserver(ms => { for (const m of ms) for (const x of m.addedNodes) if (x.nodeType === 1) { q.n++; return; }
                                       for (const m of ms) for (const x of m.removedNodes) if (x.nodeType === 1) { q.n++; return; } })
            .observe(document, {childList: true, subtree: true}); } catch (e) {} }
  const b = document.body; return [q.n, document.readyState, b ? b.textContent.length : 0]; })()"""


class PerCall:
    """An attribute with one value per thread: what the current command is doing (its session, what it acted on, the
    tabs it opened). The Chrome target runs commands for different tabs at the same time, one thread each, so these
    can't be shared."""

    def __init__(self, default):
        self.default = default

    def __set_name__(self, owner, name):
        self.name = name

    def __get__(self, obj, owner=None):
        if obj is None:
            return self
        d = obj._call.__dict__
        if self.name not in d:
            d[self.name] = self.default() if callable(self.default) else self.default
        return d[self.name]

    def __set__(self, obj, value):
        obj._call.__dict__[self.name] = value


class Target(VisionMixin):
    """Command logic shared by both targets. Subclasses provide the primitives at the top."""
    kind = "?"
    session = PerCall("default")
    gone_note = PerCall("")
    new_tabs = PerCall(list)
    extra = PerCall(list)
    acted = PerCall(list)    # refs the current command acted on (for a crop around them)
    last_at = PerCall(None)  # what the last @x,y landed on
    unchanged = PerCall(False)
    closing = PerCall(False)  # set while this session's own `close` runs
    dialog_notes = PerCall(list)  # dialog lines for this command's output
    did = PerCall("")             # what the command did before a dialog cut it short
    plan = PerCall(None)          # --dialog: how to answer dialogs that open during this command

    def turn(self):
        """Hold the target for one command (the Chrome target lets commands on other tabs run meanwhile)."""
        return contextlib.nullcontext()

    def nap(self, secs):
        """Sleep inside a command (polling a page); the Chrome target lets other commands run meanwhile."""
        time.sleep(secs)

    def __init__(self):
        self._call = threading.local()
        self.refs = {}      # (pid, ref) -> {"fkey", "local", "role", "name", "doc"}
        self.prefixes = {}  # pid -> {fkey: "f1"}
        self.views = {}     # pid -> {"url", "seen": {key: line}, "texts": [...]} = what the agent last saw
        self.last_img = {}  # pid -> {"x0", "y0" (page css px of the image's top left), "s" (image px per css px), "url"}
        self.vis_seen = {}  # pid -> (doc, set of visual/unnamed keys already offered as a picture)
        self.shots = collections.OrderedDict()  # "shot#3" -> (path, pid, last_img entry): pictures, fetched on demand
        self.shot_n = 0
        # tab ownership: several agents share one daemon, each with its own current tab. A tab belongs to the
        # session that opened it (a popup to the owner of the tab that opened it); commands without --tab only use
        # the session's own tabs, and `close` only closes them. Tabs nobody here opened (the user's, or another
        # daemon's) are never picked implicitly and never closed.
        self.gone_cur = {}  # session -> its current tab that went away without it closing it
        self.owner = {}     # pid -> session that opened it
        self.cur = {}       # session -> its current pid
        self.dialogs = {}   # pid -> the confirm/prompt/beforeunload waiting there {"type", "message", "default", "since"}
        self.seen = {}      # pid -> when a command last used the tab (or it appeared)
        self.reaped = {}    # session -> why its tabs were closed by the reaper (told on its next command)

    # --- primitives
    def pid_for(self, opts):
        raise NotImplementedError

    def frames_call(self, pid, fn, arg=None):  # -> [(fkey, frame url, is_main, result)], main frame first
        raise NotImplementedError

    def frame_call(self, pid, fkey, fn, arg=None):
        raise NotImplementedError

    def main_key(self, pid):
        raise NotImplementedError

    def try_call(self, pid, fkey, fn, arg=None):
        """frame_call for page helpers an older extension build may not have yet: None instead of an error."""
        try:
            return self.frame_call(pid, fkey, fn, arg)
        except Exception:
            return None

    def cdp(self, pid, method, params=None):
        raise NotImplementedError

    def settle(self, pid, secs=8.0):
        raise NotImplementedError

    def head(self, pid):
        raise NotImplementedError

    def keep_shot(self, path, pid, img=None):
        """Remember a picture under a short handle (`view shot#3` shows it again, and makes @x,y refer to it)."""
        self.shot_n += 1
        h = f"shot#{self.shot_n}"
        self.shots[h] = (path, pid, img)
        while len(self.shots) > 50:
            self.shots.popitem(last=False)
        return h

    def cmd_view(self, args, opts):
        if not args:
            raise UserError("usage: view shot#N   (a picture this tool gave earlier)")
        h = args[0] if args[0].startswith("shot#") else f"shot#{args[0].lstrip('#')}"
        if h not in self.shots:
            raise UserError(f"no {h} (kept: the last {len(self.shots)} pictures, " +
                            (f"{next(iter(self.shots))}..{next(reversed(self.shots))})" if self.shots else "none)"))
        path, pid, img = self.shots[h]
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            raise UserError(f"{h} is gone from disk ({path})")
        if img and pid in self.live_pids():
            self.last_img[pid] = img
        W, H = img_size(data)
        fmt = "png" if path.lower().endswith(".png") else "jpeg"
        return f"{path} ({W}x{H} {fmt}, ~{img_tokens(W, H)} image tokens) {h}"

    # --- sessions and tab ownership
    def begin(self, opts):
        self.session = str(opts.get("_session") or "default")
        self.gone_note = ""

    def touch(self, pid):
        if pid is not None:
            self.seen[pid] = time.time()

    # --- orphaned tabs: the tabs agent sessions opened and won't come back for (see reaper.py)
    user_browser = False  # True: the user's own browser (their Chrome): closing is rare and cautious

    def visible(self):
        """A window someone may be looking at (a headed private browser, e.g. a human signing in): idle tabs stay."""
        return False

    def orphans(self, reg, opts=None, now=None, table=None):
        """[(pid, session, why)] of the tabs to close. Only tabs an agent session opened here are ever candidates
        (never the user's, never tabs taken into the group by hand).
          private browser: the owning session ended (its process exited) and the tab has been idle `grace`
            seconds, or nobody used the tab for TAB_IDLE seconds;
          the user's browser: the owning session ended AND nothing used the tab for USER_IDLE seconds.
        opts: "session" / "sessions" = close every tab of those sessions instead (private browser; the user's only
        with "chrome"); "idle" overrides TAB_IDLE; "grace" overrides the dead-session grace."""
        from .reaper import fmt_age
        opts = opts or {}
        now = now or time.time()
        out, states = [], {}

        def state(s):
            if s not in states:
                states[s] = reg.state(s, table)
            return states[s]
        only = set(opts.get("sessions") or ())
        tab_idle = float(opts["idle"]) if opts.get("idle") is not None else cfg.TAB_IDLE
        grace = float(opts["grace"]) if opts.get("grace") is not None else cfg.DEAD_GRACE
        busy = {p for s, p in self.cur.items() if s not in only and state(s) == "alive"}
        for pid in sorted(self.live_pids()):
            s = self.owner.get(pid)
            if not s:
                continue  # not opened by an agent here: never touched
            self.seen.setdefault(pid, now)  # first seen by this daemon: idle from now on, not since forever
            idle = now - max(self.seen.get(pid, 0.0), reg.seen(s))
            if only:
                if s in only and (not self.user_browser or opts.get("chrome")):
                    out.append((pid, s, "its session was closed"))
                continue
            st = state(s)
            if self.user_browser:
                if st == "dead" and pid not in busy and cfg.USER_IDLE and idle >= cfg.USER_IDLE:
                    out.append((pid, s, f"its session ended and it was idle {fmt_age(idle)}"))
            elif st == "dead" and pid not in busy and idle >= grace:
                out.append((pid, s, "its session ended"))
            elif tab_idle and idle >= tab_idle and not self.visible():
                out.append((pid, s, f"idle {fmt_age(idle)}"))
        return out

    def reap(self, found):
        """Close the tabs orphans() found; the sessions hear why on their next command. -> pids closed."""
        done = []
        for pid, s, why in found:
            if pid not in self.live_pids():
                continue
            self.reaped[s] = why
            try:
                self.drop_tab(pid)
            except Exception:  # noqa: BLE001 (a tab that won't close is retried on the next pass)
                continue
            done.append(pid)
        return done

    def drop_tab(self, pid):
        raise NotImplementedError

    def claim(self, pid, session=None):
        self.owner[pid] = session or self.session
        self.touch(pid)
        self.owner_changed()

    def owner_changed(self):
        pass  # the chrome target persists ownership

    def mine(self, pid):
        return self.owner.get(pid) == self.session

    def own_tabs(self):
        return sorted(p for p in self.live_pids() if self.owner.get(p) == self.session)

    def set_current(self, pid):
        if self.cur.get(self.session) != pid:
            self.cur[self.session] = pid
            self.owner_changed()

    def my_current(self):
        p = self.cur.get(self.session)
        if p in self.live_pids():
            return p
        lost = self.gone_cur.pop(self.session, None)
        why = self.reaped.pop(self.session, None) if lost is not None else None
        how = f"was closed automatically ({why})" if why else "was closed outside this session"
        mine = self.own_tabs()
        if mine:
            self.cur[self.session] = mine[-1]
            if lost is not None:
                self.gone_note = f"(your tab {lost} {how}; now on your tab {mine[-1]})"
            return mine[-1]
        if lost is not None:
            self.gone_note = f"(your tab {lost} {how})"
        return None

    def whose(self, pid):
        """'' for this session's tabs, else a short note for listings."""
        if self.mine(pid):
            return ""
        return " [another agent session's]" if pid in self.owner else " [not opened by an agent here]"

    def new_tab_owner(self, pid, opener):
        """A tab that appeared during this command: the owner of the tab that opened it, else this session."""
        if opener is not None:
            return self.owner.get(opener)
        return self.session

    def closable(self, pid):
        if not self.mine(pid):
            who = "another agent session" if pid in self.owner else "the user or another program"
            raise UserError(f"tab {pid} belongs to {who}, not this session: not closing it (close only closes tabs "
                            "this session opened)")

    def close_targets(self, args, opts):
        """Which tabs `close` closes: --all = every tab this session opened, else the one given or the current."""
        if opts.get("all"):
            return self.own_tabs()
        if args or opts.get("tab") is not None:
            pid = self.pid_for({"tab": args[0] if args else opts["tab"]})
        else:
            pid = self.my_current()
            if pid is None:
                raise UserError("this session has no tab to close (`tabs` lists the group)")
        self.closable(pid)
        return [pid]

    def forget(self, pid):
        if self.owner.pop(pid, None) is not None:
            self.owner_changed()
        for s in [s for s, p in self.cur.items() if p == pid]:
            if not (s == self.session and self.closing):
                self.gone_cur[s] = pid  # that session hears about it on its next command
            del self.cur[s]
        for k in [k for k in self.refs if k[0] == pid]:
            del self.refs[k]
        self.prefixes.pop(pid, None)
        self.views.pop(pid, None)
        self.last_img.pop(pid, None)
        self.vis_seen.pop(pid, None)
        self.dialogs.pop(pid, None)
        self.seen.pop(pid, None)


    # --- observation
    def snap(self, pid, margin=0, background=False):
        items, meta, urls, texts = [], {"url": "", "title": "", "scroll": [0, 0]}, [], []
        pre = self.prefixes.setdefault(pid, {})
        for fkey, furl, main, res in self.frames_call(pid, "snapshot", {"margin": margin, "background": background}):
            if not isinstance(res, dict):
                continue
            urls.append(furl or res.get("url", ""))
            if main:
                p = ""
                meta = {"url": res["url"], "title": res["title"], "scroll": res["scroll"],
                        "visuals": res.get("visuals") or [], "doc": res.get("doc"), "vw": res.get("vw") or 1280,
                        "vh": res.get("vh") or 900, "modal": res.get("modal")}
            else:
                if fkey not in pre:
                    pre[fkey] = f"f{len(pre) + 1}"
                p = pre[fkey]
                if res["items"]:
                    items.append({"role": "frame", "name": clip(furl or res["url"], 100), "key": "frame:" + p,
                                  "inView": any(i.get("inView") for i in res["items"])})
            if main or res["items"]:  # subframes without controls are mostly ads and trackers
                texts += [t for t in (res.get("texts") or []) if t not in texts][:60]
            for it in res["items"]:
                if it.get("ref"):
                    local = it["ref"]
                    it["ref"] = p + local
                    self.refs[(pid, it["ref"])] = {"fkey": fkey, "local": local, "role": it["role"],
                                                   "name": it["name"], "doc": res.get("doc")}
                items.append(it)
        return {**meta, "items": items, "texts": texts, "frame_urls": urls}

    def challenge(self, pid, frame_urls=None):
        what = ""
        try:
            if frame_urls is None:
                frame_urls = [u for _, u, _, _ in self.frames_call(pid, "check", {"ref": "_"})]
            for u in frame_urls:
                if CAPTCHA_FRAME.search(u or "") and "size=invisible" not in (u or ""):
                    what = re.sub(r"^https?://([^/]+).*", r"\1", u)
                    break
            info = self.frame_call(pid, self.main_key(pid), "challenge") or {}
        except UserError:
            raise
        except Exception:
            return ""
        if not what and (info.get("widget") or CAPTCHA_TITLE.search(info.get("title", "").strip())
                         or CAPTCHA_TEXT.search(info.get("body", ""))):
            what = "challenge page"
        url = self.url_of(pid)
        if what:
            how = ("the human can solve it in that tab of their Chrome" if self.kind == "chrome"
                   else f"in their own Chrome: `{cfg.PROG} --target chrome open {url}`")
            return (f"!! CAPTCHA / bot check on this page ({what}). Don't try to solve or bypass it: ask the human "
                    f"to solve it ({how}), then continue.")
        return signin_note(self.kind, url, info)

    def url_of(self, pid):
        return ""

    def head_of(self, pid, st):
        return f"tab {pid} · {clip(st.get('title') or '(no title)', 80)} · {clip(st.get('url', ''), 160)}"

    def show(self, pid, st, full=False, limit=None):
        lines, shown = render_view(st, full, limit)
        self.views[pid] = {"url": st["url"], "seen": shown, "texts": st.get("texts") or []}
        return lines

    def baseline(self, pid):
        """A page opened without printing it (batch steps, --no-snap): remember it as it was on arrival, so later
        actions print what they changed (incl. new messages) rather than the whole page."""
        try:
            st = self.snap(pid)
        except Exception:
            return
        lines, shown = render_view(st)
        self.views[pid] = {"url": st["url"], "seen": shown, "texts": st.get("texts") or [], "blind": True}

    def update(self, pid, st=None, head_always=False):
        """After an action: the full view on a new page, else only what changed since the agent last looked."""
        st = st or self.snap(pid)
        v = self.views.get(pid)
        if not v or nohash(v["url"]) != nohash(st["url"]):
            out = [("→ " if v and not head_always else "") + self.head_of(pid, st)]
            note = self.challenge(pid, st.get("frame_urls"))
            if note:
                out.append(note)
            out += self.show(pid, st, limit=100)
            pic = self.visual_note(pid, st)
            return out + ([pic] if pic else [])
        lines, seen = diff_view(v["seen"], v["texts"], st)
        v.update(seen=seen, texts=st.get("texts") or [], url=st["url"])
        self.unchanged = not lines
        lines = lines or ["(nothing changed in view)"]
        if v.get("blind"):
            lines.append("(changes since the page opened; `snapshot` lists all its elements)")
        pic = "" if self.unchanged else self.visual_note(pid, st)
        return ([self.head_of(pid, st)] if head_always else []) + lines + ([pic] if pic else [])

    def main_eval(self, pid, js, timeout=10):
        raise NotImplementedError

    def quiet(self, pid, cap=3.0, hold=0.4):
        """Wait, at most `cap` s, until the page stops changing: no elements added or removed and the same text
        length for `hold` s, with the document past loading. Pages that fill in after load (SPAs, lazy lists,
        results that arrive after a click) are shown finished, so agents don't need fixed waits. Returns seconds
        waited."""
        t0 = time.time()
        end, last, since = t0 + cap, None, t0
        while True:
            try:
                n, rs, tl = self.main_eval(pid, QUIET_JS, timeout=5)
            except Exception:
                return time.time() - t0
            now = time.time()
            if (n, tl) != last:
                last, since = (n, tl), now
            elif rs != "loading" and now - since >= hold:
                return now - t0
            if now >= end:
                return now - t0
            self.nap(0.1)

    def wait_busy(self, pid, secs=6.0):
        """Give a page that says it's still working ("Loading…", aria-busy, a progressbar) up to `secs` to finish, so
        the agent sees the result instead of the spinner and doesn't need a separate wait call. An indicator that
        stays while nothing on the page changes for a second is decoration (some sites keep an aria-busy element
        forever): stop waiting on it."""
        end = time.time() + secs
        last, since = None, time.time()
        try:
            while time.time() < end and self.frame_call(pid, self.main_key(pid), "busy"):
                try:
                    n, _, tl = self.main_eval(pid, QUIET_JS, timeout=5)
                    q = (n, tl)
                except Exception:
                    q = None
                now = time.time()
                if q is None or q != last:
                    last, since = q, now
                elif now - since >= 1.0:
                    return
                self.nap(0.3)
        except Exception:
            pass

    def after(self, pid, before_url, what, opts, href=""):
        self.settle(pid, 8)
        if pid not in self.live_pids():
            return what
        if href and nohash(href) != nohash(before_url) and nohash(self.url_of(pid)) == nohash(before_url):
            end = time.time() + 5  # a link click on a client-side router (GitHub/Turbo, SPAs) changes the url late
            while time.time() < end and nohash(self.url_of(pid)) == nohash(before_url):
                self.nap(0.2)
            self.settle(pid, 8)
        if pid in self.live_pids():
            self.quiet(pid, cap=2.5, hold=0.3)
        self.wait_busy(pid)
        if opts.get("quiet") or opts.get("no-snap"):
            lines = [what]
            url = self.url_of(pid)
            if url != before_url:
                lines.append("→ " + self.head(pid))
                note = self.challenge(pid)
                if note:
                    lines.append(note)
            return "\n".join(lines)
        self.unchanged = False
        lines = [what] + self.update(pid)
        cmd = what.split(" ", 1)[0]
        if self.unchanged and ("(now under" in what or "(order now:" in what):  # a drag that moved it: the change
            lines = [ln for ln in lines if ln != "(nothing changed in view)"]
        elif self.unchanged and (cmd in ("clicked", "checked", "unchecked", "selected", "dragged") or "+ Enter" in what
                               or what.startswith("pressed Enter")):
            pic = self.vision(pid, "the page didn't change in view; check it worked", refs=self.acted or None,
                              opts=opts)
            if pic:
                lines.append(pic)
        return "\n".join(lines)

    def live_pids(self):
        raise NotImplementedError

    def resolve(self, pid, ref):
        info = self.refs.get((pid, ref))
        if info is None:
            raise UserError(f"unknown ref {ref} for tab {pid}: run `snapshot` (or `find`) first (refs are per tab)")
        try:
            chk = self.frame_call(pid, info["fkey"], "check", {"ref": info["local"]})
        except UserError:
            raise
        except Exception:
            chk = None
        if chk and chk.get("has") and (not info.get("doc") or chk.get("doc") == info["doc"]):
            self.acted = [ref]
            return info, f'{ref} ({info["role"]} "{clip(info["name"], 40)}")'
        if info["name"] and info["role"] not in ("clickable", "file"):
            st = self.snap(pid)
            hits = [it for it in st["items"] if it.get("ref") and it["role"] == info["role"]
                    and it["name"] == info["name"]]
            if len(hits) == 1:
                new = hits[0]["ref"]
                self.acted = [new]
                return self.refs[(pid, new)], f'{new} ({info["role"]} "{clip(info["name"], 40)}", re-found; was {ref})'
        raise UserError(f"ref {ref} is stale (the page changed): run `snapshot` again")

    # --- shared commands
    def cmd_snapshot(self, args, opts):
        pid = self.pid_for(opts)
        st = self.snap(pid, int(opts.get("margin") or 0), background=bool(opts.get("background")))
        if opts.get("diff") and pid in self.views and nohash(self.views[pid]["url"]) == nohash(st["url"]):
            return "\n".join(self.update(pid, st, head_always=True))
        lines = [self.head_of(pid, st)]
        note = self.challenge(pid, st.get("frame_urls"))
        if note:
            lines.append(note)
        full = bool(opts.get("all"))
        limit = None if full and not opts.get("max") else int(opts.get("max") or 100)
        lines += self.show(pid, st, full=full, limit=limit)
        pic = self.visual_note(pid, st, opts)
        return "\n".join(lines + ([pic] if pic else []))

    def cmd_find(self, args, opts):
        if not args:
            raise UserError('usage: find "<words describing the element>" [--max N]')
        pid = self.pid_for(opts)
        st = self.snap(pid)
        q = " ".join(args)
        hits = find_items(st["items"], q, int(opts.get("max") or 5))
        if not hits:
            pic = self.vision(pid, "no element matches", opts=opts)
            return (f'no element matches "{q}" (other words, `snapshot --all`, or `text` for plain content)'
                    + ("\n" + pic if pic else ""))
        out = []
        v = self.views.get(pid)
        for it, s in hits:
            where = "in view" if it.get("inView") else "above" if it.get("above") else "below"
            line = fmt_item(it, st["url"], ctx=True)
            out.append(f"{line}  ({where})")
            if v and nohash(v["url"]) == nohash(st["url"]):
                v["seen"][item_key(it)] = line
        if hits[0][1] < 0.75:
            pic = self.vision(pid, "no close match", refs=[it["ref"] for it, _ in hits if it.get("ref")] or None,
                              opts=opts)
            if pic:
                out.append(pic)
        return "\n".join(out)

    def cmd_text(self, args, opts):
        pid = self.pid_for(opts)
        n = int(opts.get("max") or 6000)
        extra = ""
        try:
            text = self.text_of(pid, args[0]) if args else self.frame_call(pid, self.main_key(pid), "text")
        except UserError as e:  # `text 'price|total'`: not an element, so search the page's text for it instead
            if not args or REF_RE.fullmatch(args[0].strip()) or not re.match(r"bad selector|nothing matches", str(e)):
                raise
            opts = {**opts, "grep": opts.get("grep") or args[0]}
            extra = f"(no element matches {clip(args[0], 60)!r}; searched the page text for it instead)"
            text = self.frame_call(pid, self.main_key(pid), "text")
        lines = [self.head(pid)] + ([extra] if extra else [])
        note = self.challenge(pid)
        if note:
            lines.append(note)
        text = text or ""
        if len(text.strip()) < 40 and not args:
            hint = self.empty_hint(pid)
            if hint:
                lines.append(hint)
        if opts.get("grep"):
            lines.append(grep_text(text, str(opts["grep"]), int(opts.get("max") or 1500)))
            return "\n".join(lines)
        if len(text) > n:
            text = text[:n] + f"\n… [{len(text) - n} more chars: text --max {len(text)}, or --grep \"<words>\"]"
        lines.append(text or "(no text)")
        return "\n".join(lines)

    def empty_hint(self, pid):
        return ""

    def text_of(self, pid, target):
        info, _ = self.target_ref(pid, target)
        return self.frame_call(pid, info["fkey"], "text", info["local"])

    def fuzzy(self, pid, target):
        """`find=<words>` -> the ref of the one clearly best match (same scoring as `find`), else a UserError that
        lists the candidates so the next call can use a ref."""
        target = target.strip()
        if not re.match(r"(?i)find[=:]", target):
            return target
        q = target[5:].strip().strip("'\"")
        st = self.snap(pid)
        hits = [(it, sc) for it, sc in find_items(st["items"], q, 4) if it.get("ref")]
        if not hits:
            raise UserError(f"nothing matches find={q} (other words, `find`, or `snapshot`)")
        if len(hits) > 1 and hits[0][1] - hits[1][1] < 0.1:
            raise UserError(f"find={q} is ambiguous; pick a ref: " + " | ".join(fmt_item(it, st["url"], ctx=True)
                                                                                 for it, _ in hits[:3]))
        v = self.views.get(pid)
        if v and nohash(v["url"]) == nohash(st["url"]):
            v["seen"][item_key(hits[0][0])] = fmt_item(hits[0][0], st["url"])
        return hits[0][0]["ref"]

    def frame_ref(self, pid, fkey, local):
        """The agent-facing ref of a frame-local one (e5 in the main frame, f2e5 in a subframe)."""
        if fkey == self.main_key(pid):
            return local
        pre = self.prefixes.setdefault(pid, {})
        if fkey not in pre:
            pre[fkey] = f"f{len(pre) + 1}"
        return pre[fkey] + local

    def target_ref(self, pid, target):
        target = self.fuzzy(pid, target)
        if target.startswith("css="):
            target = target[4:].strip().strip("'\"")
        if REF_RE.fullmatch(target):
            return self.resolve(pid, target)
        main = self.main_key(pid)
        if target.startswith("text="):  # visible text in any frame: the tightest match, main frame on a tie
            q = {"text": target[5:].strip().strip('"')}
            hits = [(r.get("score", 0), not is_main, fk, r) for fk, _, is_main, r in self.frames_call(pid, "tag", q)
                    if isinstance(r, dict) and r.get("ref")]
            fkey, r = (min(hits, key=lambda h: h[:2])[2:] if hits else (main, None))
        else:
            fkey, r = main, self.frame_call(pid, main, "tag", {"css": target})
        if isinstance(r, dict) and r.get("error"):
            raise UserError(f"bad selector {target!r}: {clip(r['error'], 200)}")
        if not r:
            raise UserError(f"nothing matches {target!r} (use a ref from `snapshot`/`find`, a css selector, or text=...)")
        ref = self.frame_ref(pid, fkey, r["ref"])
        info = {"fkey": fkey, "local": r["ref"], "role": r["role"], "name": r["name"], "doc": r["doc"]}
        self.refs[(pid, ref)] = info
        self.acted = [ref]
        return info, f'{target} ({ref} {r["role"]} "{clip(r["name"], 40)}")'

    def cmd_screenshot(self, args, opts):
        pid = self.pid_for(opts)
        if args:
            path = os.path.abspath(os.path.expanduser(args[0]))
        else:
            path = shot_path("shot-%Y%m%d-%H%M%S", pid, "png" if opts.get("png") else "jpg")
        fmt = "png" if path.lower().endswith(".png") or opts.get("png") else "jpeg"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        main = self.main_key(pid)
        m = self.frame_call(pid, main, "metrics")
        dpr = float(m.get("dpr") or 1)
        full = bool(opts.get("full"))
        zoom = False
        if opts.get("ref"):
            info, _ = self.target_ref(pid, opts["ref"])
            if info["fkey"] != main:
                raise UserError("--ref works for elements in the main frame (screenshot the page or a --region)")
            self.frame_call(pid, main, "point", info["local"])
            m = self.frame_call(pid, main, "metrics")
            b = self.frame_call(pid, main, "box", info["local"])
            x, y = max(0, b["x"] - 4), max(0, b["y"] - 4)
            w, h = min(b["w"] + 8, m["vw"] - x), min(b["h"] + 8, m["vh"] - y)
            x, y, zoom = x + m["sx"], y + m["sy"], True
        elif opts.get("region"):
            try:
                x0, y0, x1, y1 = [float(v) for v in str(opts["region"]).split(",")]
            except ValueError:
                raise UserError("--region wants x0,y0,x1,y1 in viewport css pixels, e.g. --region 0,0,640,400")
            x0, x1 = sorted((max(0, x0), min(m["vw"], x1)))
            y0, y1 = sorted((max(0, y0), min(m["vh"], y1)))
            x, y, w, h, zoom = m["sx"] + x0, m["sy"] + y0, x1 - x0, y1 - y0, True
        elif full:
            x, y, w, h = 0, 0, m["cw"], min(m["ch"], 16000)
        else:
            x, y, w, h = m["sx"], m["sy"], m["vw"], m["vh"]
        if w < 1 or h < 1:
            raise UserError("that area is empty")
        if opts.get("scale"):
            s = max(0.05, min(4.0, float(opts["scale"])))
        elif full:
            s = min(1.0, cfg.SHOT_MAX / w)
        else:  # zooms keep up to device resolution; whole views are capped at cfg.SHOT_MAX on the long side
            s = min(dpr if zoom else 1.0, cfg.SHOT_MAX / max(w, h))
        marks = 0
        if opts.get("marks"):
            self.snap(pid)
            marks = self.frame_call(pid, main, "marks", {}) or 0
        params = {"format": fmt, "captureBeyondViewport": full, "fromSurface": True,
                  "clip": {"x": x, "y": y, "width": w, "height": h, "scale": s}}
        if fmt == "jpeg":
            params["quality"] = int(opts.get("quality") or 70)
        try:
            res = self.cdp(pid, "Page.captureScreenshot", params)
        finally:
            if opts.get("marks"):
                try:
                    self.frame_call(pid, main, "marks", {"off": True})
                except Exception:
                    pass
        data = base64.b64decode(res["data"])
        with open(path, "wb") as f:
            f.write(data)
        W, H = img_size(data)
        img = None
        if not full:
            img = self.last_img[pid] = {"x0": x, "y0": y, "s": W / w if w else 1, "url": nohash(self.url_of(pid))}
        note = f", {marks} refs marked" if opts.get("marks") else ""
        return f"{path} ({W}x{H} {fmt}, ~{img_tokens(W, H)} image tokens{note}) {self.keep_shot(path, pid, img)}"

    def cmd_check(self, args, opts, want=True):
        """Make a checkbox/radio/switch checked (or unchecked): clicks only if it isn't already, so it's safe to
        batch without looking first."""
        if not args:
            raise UserError(f"usage: {'check' if want else 'uncheck'} <target>")
        pid = self.pid_for(opts)
        t = self.fuzzy(pid, args[0])
        info, desc = self.target_ref(pid, t)
        state = self.frame_call(pid, info["fkey"], "checked", info["local"])
        word = "checked" if want else "unchecked"
        if state is None:
            raise UserError(f"{desc} isn't a checkbox, radio or switch (use click)")
        if state == want:
            return f"{desc} was already {word}"
        out = self.cmd_click([t if REF_RE.fullmatch(t) else info["local"]], opts)
        out = out.replace("clicked ", word + " ", 1)
        if self.frame_call(pid, info["fkey"], "checked", info["local"]) not in (want, None):
            out += f"\n(still not {word}: something on the page reverted it)"
        return out

    def cmd_uncheck(self, args, opts):
        return self.cmd_check(args, opts, want=False)

    # --- native dialogs
    def answer_dialog(self, pid, d, accept, text):
        raise NotImplementedError

    def set_plan(self, plan):
        pass  # the chrome target tells the extension

    def dialog_gate(self, cmd, opts):
        """Before a command: a dialog still waiting in its tab blocks the page, so the command is refused until it's
        answered; one left unanswered for DIALOG_TIMEOUT is dismissed (and said so) instead."""
        if cmd in DIALOG_SAFE or not self.dialogs or opts.get("new-tab"):
            return
        try:
            pid = self.pid_for(opts)
        except Exception:
            return
        d = self.dialogs.get(pid)
        if not d:
            return
        if time.time() - d.get("since", time.time()) >= cfg.DIALOG_TIMEOUT:
            self.dialogs.pop(pid, None)
            try:
                self.answer_dialog(pid, d, False, None)
            except Exception:
                pass
            self.dialog_notes.append(dialog_line(d, f"dismissed (unanswered for {cfg.DIALOG_TIMEOUT:g}s)"))
            return
        raise UserError(dialog_line(d, "still open, so nothing else runs in this tab: answer it first with "
                                       "`dialog accept [text]` or `dialog dismiss`"))

    def run_cmd(self, cmd, fn, args, opts):
        """guarded() plus native dialogs: a dialog that blocks the page stops the command, which then prints what it
        did and the dialog (waiting for `dialog accept|dismiss`); alerts and --dialog answers are just reported."""
        self.dialog_notes, self.did = [], ""
        self.plan = dialog_plan(opts.get("dialog"))
        if self.plan:
            self.set_plan(self.plan)
        try:
            self.dialog_gate(cmd, opts)
            out = self.guarded(cmd, fn, args, opts)
        except DIALOG_STOPS as e:
            if isinstance(e, asyncio.CancelledError) and not self.dialog_notes:
                raise
            out = self.did or " ".join([cmd, *(clip(str(a), 60) for a in args)])
            if not self.dialog_notes:  # it was open already (the extension refused to touch the page)
                self.dialog_notes.append(dialog_line(e.info, WAITING))
        finally:
            if self.plan:
                self.plan = None
                self.set_plan(None)
        notes, self.dialog_notes = self.dialog_notes, []
        if not notes:
            return out
        first, _, rest = (out or "").partition("\n")
        return "\n".join(x for x in [first, *notes, rest] if x)

    def cmd_dialog(self, args, opts):
        pid = self.pid_for(opts)
        d = self.dialogs.get(pid)
        how = str(args[0]).lower() if args else ""
        if how not in ("", "accept", "dismiss"):
            raise UserError("usage: dialog accept [text] | dialog dismiss   (bare `dialog`: what's open)")
        if not how:
            return dialog_line(d, WAITING) if d else f"no dialog open in tab {pid}"
        if not d:
            raise UserError(f"no dialog open in tab {pid}, nothing to {how} (an action that opens one says so)")
        accept = how == "accept"
        text = " ".join(str(a) for a in args[1:]) if len(args) > 1 else None
        if accept and text is None and d.get("type") == "prompt":
            text = d.get("default") or ""
        before = self.url_of(pid)
        self.dialogs.pop(pid, None)
        self.did = what = dialog_line(d, answered(d, accept, text))
        self.answer_dialog(pid, d, accept, text if accept else None)
        return self.after(pid, before, what, opts)

    def guarded(self, cmd, fn, args, opts):
        """Run a command; when an action fails, the error comes with a marked crop of where it happened."""
        self.acted = []
        try:
            return fn(args, opts) or ""
        except UserError as e:
            raise UserError(self.with_vision(cmd, str(e), opts))
        except Exception as e:
            if cmd not in ACTIONS or not type(e).__module__.startswith("playwright"):
                raise
            raise UserError(self.with_vision(cmd, pw_message(e), opts))

    def with_vision(self, cmd, msg, opts):
        if cmd not in ACTIONS or "vision (" in msg or re.search(
                r"^usage:|no such file|refused|password|payment|isn't connected|unknown (modifier|key|command)"
                r"|didn't answer|disconnected|no tab \d|no agent tab|^no shot#|shot#\d+ isn't a picture"
                r"|matches several options|no option matching|no option reading", msg):
            return msg
        try:
            pid = self.pid_for(opts)
        except Exception:
            return msg
        refs = [r for r in re.findall(r"\b((?:f\d+)?e\d+)\b", msg) if (pid, r) in self.refs] or self.acted or None
        pic = self.vision(pid, "that didn't work", refs=refs, opts=opts)
        return msg + ("\n" + pic if pic else "")

    def at_point(self, args, opts, verb):
        """click/hover/type at `@x,y` (pixels of the last picture of this page, else viewport css px)."""
        pid = self.pid_for(opts)
        before = self.url_of(pid)
        x, y, desc = self.point(pid, args[0], opts)
        desc += self.pixel_note(pid, x, y)
        if verb == "hover":
            self.mouse_move(pid, x, y)
            return self.after(pid, before, f"hovering {desc}", opts)
        self.mouse_click(pid, x, y, "right" if opts.get("right") else "left", 2 if opts.get("double") else 1)
        what = f"clicked {desc}"
        if verb == "type":
            self.insert_text(pid, args[1])
            what += f" and typed {len(args[1])} chars"
            if opts.get("submit"):
                self.press_key(pid, "Enter")
                what += " + Enter"
        return self.after(pid, before, what, opts)

    def drag_point(self, pid, target, opts):
        """A viewport point for one end of a drag: `@x,y` or the centre of an element (scrolled into view)."""
        if POINT_RE.fullmatch(target.strip()):
            x, y, desc = self.point(pid, target, opts)
            return x, y, desc, None
        info, desc = self.target_ref(pid, target)
        if info["fkey"] != self.main_key(pid):
            raise UserError("drag works on main-frame elements (or @x,y points)")
        p = self.frame_call(pid, info["fkey"], "point", info["local"])
        if not p:
            raise UserError(f"{desc} is gone: run `snapshot` again")
        return p["x"], p["y"], desc, info

    def cmd_drag(self, args, opts):
        if len(args) < 2:
            raise UserError("usage: drag <from> <to>   (each a ref, find=..., text=..., css or @x,y)")
        pid = self.pid_for(opts)
        before = self.url_of(pid)
        main = self.main_key(pid)
        x0, y0, d0, src = self.drag_point(pid, args[0], opts)
        was = self.frame_call(pid, main, "where", src["local"]) if src else None
        order0 = self.try_call(pid, main, "order", src["local"]) if src else None
        x1, y1, d1, dst = self.drag_point(pid, args[1], opts)
        if src:  # the drop target may have scrolled the source away: re-aim at it
            p = self.frame_call(pid, main, "point", src["local"])
            if p:
                x0, y0 = p["x"], p["y"]
            p = self.frame_call(pid, main, "point", dst["local"]) if dst else None
            if p:
                x1, y1 = p["x"], p["y"]
            # onto an item of the same list: land on its near half, so the source takes that item's place
            o = self.try_call(pid, main, "order", dst["local"]) if dst and order0 else None
            if o and o.get("items") == order0.get("items") and o["index"] != order0["index"]:
                bx, by, bw, bh = o["box"]
                y1 = by + bh * (0.25 if o["index"] < order0["index"] else 0.75)
        self.drag_impl(pid, (x0, y0), (x1, y1), src, dst)
        what = f"dragged {d0} to {d1}"
        if src:
            now = self.frame_call(pid, main, "where", src["local"])
            order1 = self.try_call(pid, main, "order", src["local"]) if order0 else None
            if order1 and order1.get("items") != order0.get("items"):
                what += " (order now: " + " · ".join(f"{i + 1}. {t}" for i, t in enumerate(order1["items"])) + \
                    (f" · +{order1['more']} more" if order1.get("more") else "") + ")"
            elif order0 and now == was:
                what += " (the list order didn't change)"
            if now is not None and now != was:
                what += f' (now under "{now}", was "{was}")'
            elif now == was and was and not order0:
                what += f' (still under "{was}")'
        self.acted = [r for r in ((src or {}).get("local"), (dst or {}).get("local")) if r]
        return self.after(pid, before, what, opts)

    def press_ref(self, pid, fkey, ref):
        """A plain left click on a frame-local ref: trusted mouse events in the main frame, synthetic ones elsewhere."""
        if fkey == self.main_key(pid):
            p = self.frame_call(pid, fkey, "point", ref)
            if p and not p.get("covered"):
                self.mouse_click(pid, p["x"], p["y"])
                return True
        return bool(self.frame_call(pid, fkey, "click", {"ref": ref}))

    def select_custom(self, pid, info, desc, values, opts):
        """`select` on a custom dropdown (ARIA combobox / listbox, a button that opens one, shadow DOM included):
        open it, pick the option whose text matches, click it: one call instead of open, look, click."""
        fkey, ref, want = info["fkey"], info["local"], " ".join(str(v) for v in values).strip()
        before = self.url_of(pid)
        o = self.frame_call(pid, fkey, "comboOption", {"ref": ref, "text": want, "mark": True})
        if o is None:
            raise UserError(f"{desc} is gone: run `snapshot` again")
        typed = False
        if not o.get("ref"):
            if not o.get("open"):
                self.press_ref(pid, fkey, ref)
            end = time.time() + 3
            while True:
                self.nap(0.15)
                o = self.frame_call(pid, fkey, "comboOption", {"ref": ref, "text": want}) or {}
                if o.get("ref") or time.time() > end:
                    break
                if (o.get("input") and not typed and fkey == self.main_key(pid)
                        and (not o.get("open") or o.get("options"))):  # a filterable combobox: type to filter it
                    self.frame_call(pid, fkey, "focus", {"ref": ref, "append": False})
                    self.insert_text(pid, want)
                    typed, end = True, time.time() + 4
        if not o.get("ref"):
            if o.get("ambiguous"):
                raise UserError(f'{desc}: "{want}" matches several options: ' + " | ".join(o["ambiguous"])
                                + " (use the full option text)")
            if o.get("options"):
                more = f" … +{o['more']} more" if o.get("more") else ""
                raise UserError(f'{desc}: no option matching "{want}"; it offers: ' + " | ".join(o["options"]) + more)
            raise UserError(f'{desc} isn\'t a <select>; clicked it, but no option reading "{want}" appeared '
                            "(`snapshot` shows what's open now)")
        if o.get("disabled"):
            raise UserError(f'{desc}: option "{o["text"]}" is disabled')
        self.press_ref(pid, fkey, o["ref"])
        self.nap(0.1)
        self.acted = [self.frame_ref(pid, fkey, ref)]
        now = self.try_call(pid, fkey, "comboValue", ref)
        what = f'selected "{clip(o["text"], 60)}" in {desc}'
        if now and o["text"].lower() not in now.lower() and not typed:
            what += f' (it now shows "{clip(now, 50)}")'
        return self.after(pid, before, what, opts)

    def scroll_until(self, pid, text, opts, where="down"):
        """Scroll down (pages that load more as you scroll, and virtualized lists, included) until `text` is on the page;
        stop at the end. Each step runs in the page: it scrolls past what's already rendered (at least 85% of the
        scroller), then waits only until the DOM has settled; a page that doesn't react gets a short, learned wait."""
        main = self.main_key(pid)
        end, n, stuck, lag, height = time.time() + float(opts.get("timeout") or 90), 0, 0, None, None
        multi, last = len(self.frames_call(pid, "exists", {"text": text})) > 1, {}
        while time.time() < end:
            hit = (any(r is True for _, _, _, r in self.frames_call(pid, "exists", {"text": text})) if multi or not n
                   else last.get("found"))
            if hit:
                r = self.frame_call(pid, main, "tag", {"text": text})
                row = ""
                if r and not r.get("error"):
                    self.frame_call(pid, main, "scroll", {"ref": r["ref"]})
                    if r.get("text") and r["text"].lower() != text.strip().lower():
                        row = f' in "{clip(r["text"], 90)}"'
                self.nap(0.1)
                return f'scrolled {where} {n}x until "{clip(text, 40)}": found{row}'
            # nothing changed after the last step: wait longer than the slowest reaction seen so far before giving up
            wait = 1500 if lag is None else min(1500, max(250, 3 * lag))
            last = self.frame_call(pid, main, "scrollStep", {"text": text, "wait": wait if stuck else min(wait, 600),
                                                             "dir": where})
            n += 1
            if last.get("lag") is not None:
                lag = max(lag or 0, last["lag"])
            stuck = 0 if last.get("moved") or last.get("max") != height else stuck + 1  # moved, or more loaded
            height = last.get("max")
            if stuck >= 3 or n >= 600:
                break
        return (f'scrolled {where} {n}x: "{clip(text, 40)}" isn\'t on the page (reached the '
                f'{"top" if where == "up" else "end"} or gave up)')

    def cmd_console(self, args, opts):
        pid = self.pid_for(opts)
        entries, note = self.get_logs(pid, "console", bool(opts.get("clear")))
        return (note + "\n" if note else "") + fmt_logs("console", entries, opts)

    def cmd_network(self, args, opts):
        pid = self.pid_for(opts)
        entries, note = self.get_logs(pid, "network", bool(opts.get("clear")))
        return (note + "\n" if note else "") + fmt_logs("network", entries, opts)


def covered_msg(desc, p, refs, pid, fkey, doc=None):
    """'e3 is covered by div#consent "We value…" (its controls: e7 button "Accept all" | …)' and the controls get refs."""
    ctl = p.get("coverCtl") or []
    for c in ctl:
        refs[(pid, c["ref"])] = {"fkey": fkey, "local": c["ref"], "role": c["role"], "name": c["name"], "doc": doc}
    more = (" (its controls: " + " | ".join(f'{c["ref"]} {c["role"]} "{clip(c["name"], 30)}"' for c in ctl) + ")"
            if ctl else "")
    return f"{desc} is covered by {p['covered']}{more}: close that first, or rerun with --force"


def pw_message(e):
    """A Playwright error as one or two useful lines (not the whole call log)."""
    lines = [ln.strip() for ln in str(e).split("\n") if ln.strip()]
    head = re.sub(r"^\w+\.\w+: ", "", lines[0]) if lines else type(e).__name__
    why = next((ln for ln in reversed(lines) if re.search(r"intercepts pointer events|not visible|not enabled|"
                                                          r"not editable|not stable|outside of the viewport|detached",
                                                          ln)), "")
    why = re.sub(r"^- ", "", why)
    return clip(head + (f" ({why})" if why and why not in head else ""), 400)


def refuse_sensitive(desc, sensitive, opts):
    if sensitive and not opts.get("confirmed"):
        raise UserError(f"{desc} is a {sensitive} field. Don't enter {sensitive} data on your own: ask the human "
                        "to do it. Only if they gave you this exact value for this site and asked you to enter it, "
                        "rerun with --confirmed.")



PCT_RE = re.compile(r"\d{1,3}(?:\.\d+)?%")


def scroll_arg(where, px=0):
    """page.js scroll() argument: down|up|top|bottom, or N% (jump to that fraction of the page or list)."""
    if PCT_RE.fullmatch(where):
        return {"frac": float(where[:-1]) / 100}
    return {"where": where, "px": px}


def join_text_target(cmd, args):
    if cmd in ("click", "hover", "wait", "download") and len(args) > 1 and str(args[0]).startswith("text="):
        return [" ".join(args)]  # an unquoted text=two words
    return args


def split_step(s):
    """shlex, but forgiving about apostrophes in words ("wait text=It's enabled!", "type e4 don't")."""
    try:
        return shlex.split(s)
    except ValueError:
        pass
    try:
        return [t.replace("\x00", "'") for t in shlex.split(re.sub(r"(?<=[A-Za-z])'(?=[A-Za-z])", "\x00", s))]
    except ValueError as e:
        raise UserError(f"couldn't split batch step {clip(s, 80)!r} ({e}): quote arguments that contain quotes")


def parse_steps(args, opts):
    if opts.get("file"):
        with open(os.path.expanduser(opts["file"])) as f:
            raw = json.load(f)
    elif len(args) == 1 and args[0].lstrip().startswith("["):
        try:
            raw = json.loads(args[0])
        except ValueError as e:
            raise UserError(f"batch json didn't parse: {e}")
    else:
        raw = list(args)
    steps = []
    for s in raw:
        if isinstance(s, dict):
            toks = [s.get("cmd", "")] + [str(x) for x in s.get("args", [])]
            extra = s.get("opts") or {}
        elif isinstance(s, list):
            extra = s[-1] if s and isinstance(s[-1], dict) else {}
            toks = [str(x) for x in (s[:-1] if extra else s)]
        else:
            toks, extra = split_step(str(s)), {}
        try:
            g, o, pos = parse(toks)
        except SystemExit as e:  # a flag without its value
            raise UserError(f"batch step {clip(' '.join(toks), 60)!r}: {e}")
        if not pos:
            continue
        o = {**o, **{k: v for k, v in g.items() if k in ("tab", "timeout")}, **extra}
        steps.append((pos[0], pos[1:], o))
    return steps
