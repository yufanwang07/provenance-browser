"""The user's own Chrome, through the companion extension: a stdlib websocket server on 127.0.0.1 that the
extension connects to, a mutual HMAC challenge (the pairing token never crosses the socket), zero-paste pairing
while `setup chrome` waits, and the ChromeTarget that runs commands only in the agent's own tab group."""
import base64, contextlib, hashlib, json, os, re, secrets, socket, struct, threading, time, urllib.parse

from . import config as cfg
from .actions import (DIALOG_STOPS, PCT_RE, WAITING, DialogOpen, PerCall, Target, answered, covered_msg, dialog_line,
                      key_events, refuse_sensitive, scroll_arg)
from .pairing import hm, load_pair_window, read_pair, save_pair_window, write_pair
from .util import UserError, check_files, clip, nohash, normalize_url
from .vision import POINT_RE


def chrome_allowed(url):
    if not url or url == "about:blank":
        return True
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https"):
        return False
    if u.hostname == "chromewebstore.google.com" or (u.hostname == "chrome.google.com"
                                                     and u.path.startswith("/webstore")):
        return False
    return True


# Page-level mouse events (isTrusted false) for a background tab, where Chrome holds trusted input: at viewport
# points (click / hover / drag steps), or on a ref's element (hover). Run in the page's main world by CDP.
SYNTH_JS = r"""(() => { const evs = %s;
  const at = (x, y) => { let el = document.elementFromPoint(x, y);
    for (let i = 0; el && i < 10; i++) { const s = el.shadowRoot; if (!s || !s.elementFromPoint) break;
      const inner = s.elementFromPoint(x, y); if (!inner || inner === el) break; el = inner; }
    return el; };
  const fire = (el, t, x, y, o) => { o = o || {};
    const init = {bubbles: true, cancelable: true, composed: true, view: window, clientX: x, clientY: y,
                  button: o.button === 'right' ? 2 : 0, buttons: o.buttons || 0, detail: o.detail || 1,
                  pointerType: 'mouse', isPrimary: true, pointerId: 1};
    el.dispatchEvent(t.startsWith('pointer') ? new PointerEvent(t, init) : new MouseEvent(t, init)); };
  let last = null, hit = '';
  for (const e of evs) {
    const el = at(e.x, e.y); if (!el) continue; hit = el.tagName.toLowerCase();
    const held = e.type === 'move' ? 1 : 0;
    if (el !== last) {
      if (last) { fire(last, 'pointerout', e.x, e.y); fire(last, 'mouseout', e.x, e.y); }
      for (const t of ['pointerover', 'pointerenter', 'mouseover', 'mouseenter']) fire(el, t, e.x, e.y, {buttons: held});
      last = el; }
    fire(el, 'pointermove', e.x, e.y, {buttons: held}); fire(el, 'mousemove', e.x, e.y, {buttons: held});
    if (e.type === 'click' || e.type === 'down') {
      fire(el, 'pointerdown', e.x, e.y, {buttons: 1, button: e.button}); fire(el, 'mousedown', e.x, e.y, {buttons: 1, button: e.button});
      const f = el.closest && el.closest('input,textarea,select,button,a[href],[tabindex],[contenteditable=""],[contenteditable=true]');
      if (f && f.focus) { try { f.focus(); } catch (x) {} } }
    if (e.type === 'click' || e.type === 'up') {
      fire(el, 'pointerup', e.x, e.y, {button: e.button}); fire(el, 'mouseup', e.x, e.y, {button: e.button}); }
    if (e.type === 'click') {
      const n = e.count || 1;
      if (e.button === 'right') fire(el, 'contextmenu', e.x, e.y, {button: 'right'});
      else { for (let i = 1; i <= n; i++) { if (el.click) el.click(); else fire(el, 'click', e.x, e.y, {detail: i}); }
             if (n > 1) fire(el, 'dblclick', e.x, e.y, {detail: 2}); } }
  }
  return hit; })()"""
# A date-like text field (date pickers often take the typed value only on keyup / change / blur): probe or commit.
FIELD_JS = r"""(() => { const ref = %s, mode = %s;
  const find = root => { const e = root.querySelector('[data-bref="' + ref + '"]'); if (e) return e;
    for (const h of root.querySelectorAll('*')) if (h.shadowRoot) { const r = find(h.shadowRoot); if (r) return r; }
    return null; };
  const el = find(document); if (!el) return null;
  const root = el.getRootNode(), active = () => (root.activeElement || document.activeElement) === el;
  if (mode === 'commit') { el.dispatchEvent(new Event('change', {bubbles: true})); return active(); }
  if (mode === 'blur') { if (active()) el.blur(); return el.value; }
  if (mode === 'value') return el.value;
  const s = [el.type, el.name, el.id, el.placeholder, el.getAttribute('aria-label'), el.getAttribute('autocomplete'),
             el.getAttribute('data-testid'), typeof el.className === 'string' ? el.className : ''].join(' ');
  return {datey: ['date', 'datetime-local', 'month', 'week', 'time'].includes(el.type)
                 || /date|mm\/dd|dd\/mm|yyyy|check.?in|check.?out|arrival|departure/i.test(s), value: el.value}; })()"""
SYNTH_REF_JS = r"""(() => { const ref = %s, kind = %s;
  const find = root => { const e = root.querySelector('[data-bref="' + ref + '"]'); if (e) return e;
    for (const h of root.querySelectorAll('*')) if (h.shadowRoot) { const r = find(h.shadowRoot); if (r) return r; }
    return null; };
  const el = find(document); if (!el) return false;
  const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
  const init = {bubbles: true, cancelable: true, composed: true, view: window, clientX: x, clientY: y,
                pointerType: 'mouse', isPrimary: true, pointerId: 1};
  for (const t of ['pointerover', 'pointerenter', 'mouseover', 'mouseenter', 'pointermove', 'mousemove'])
    el.dispatchEvent(t.startsWith('pointer') ? new PointerEvent(t, init) : new MouseEvent(t, init));
  return kind; })()"""


OPENS_TABS = {"click", "press", "type", "select", "check", "uncheck", "eval", "drag", "download", "hover", "batch",
              "open", "login", "back", "forward", "reload"}


TAB_WAIT = 180  # longest a command waits for another command on the same tab to finish


class ChromeTarget(Target):
    """Commands on different tabs run at the same time (one daemon thread each): the target's state is guarded by
    one lock that a command lets go of whenever it waits on Chrome (an extension round trip, a poll), and each tab
    takes one command at a time, so calls sent together (other tabs, other agents) overlap instead of queueing."""
    kind = "chrome"
    user_browser = True  # the user's real Chrome: only tabs of ended sessions, idle a long time, are ever reaped
    dl_lines = PerCall(list)

    def __init__(self, bridge):
        super().__init__()
        self.bridge = bridge
        self.big = threading.Lock()
        self.tab_locks = {}  # pid -> Lock held by the command working in that tab
        self.dl_sinks = []   # the dl_lines of every running command (a finished download is told to each)
        self.ids, self.cids = {}, {}  # chrome tab id <-> short tab id
        self.next_id = 1
        self.openers = {}  # pid -> pid of the tab that opened it (newer extensions report it)
        self.saved = []
        self.urls = {}  # pid -> last known url
        self.frame_tree = {}  # pid -> {frameId: (parent frameId, url)} as of the last all-frames call
        self.hidden = {}  # pid -> (time, the tab is in the background) as last checked
        self.load_owners()

    # tab numbers and owners outlive a daemon restart (same Chrome session): kept in the state folder, keyed by
    # Chrome's tab id and checked against the tab's url when read back
    def owners_path(self):
        return os.path.join(cfg.HOME, "chrome_tabs.json")

    def load_owners(self):
        try:
            with open(self.owners_path()) as f:
                d = json.load(f)
            self.pending_owners = {int(k): v for k, v in (d.get("tabs") or {}).items()}
            self.next_id = max(int(d.get("next") or 1), 1)
            self.saved_cur = d.get("cur") or {}
        except (OSError, ValueError, TypeError, AttributeError):
            self.pending_owners, self.saved_cur = {}, {}

    # who owns which tab is machine-wide (daemons of other state folders drive the same Chrome group through the
    # relay): one small file per extension port, updated under a lock
    def shared_path(self):
        return os.path.join(cfg.SHARED, f"chrome_owners_{self.bridge.port if hasattr(self.bridge, 'port') else 0}.json")

    def shared_owners(self, set_=None, drop=(), live=None):
        """Read (and update) the machine-wide {chrome tab id: session} map. live: the group's tab ids right now,
        to prune entries of tabs that are gone."""
        import fcntl
        path = self.shared_path()
        try:
            os.makedirs(cfg.SHARED, mode=0o700, exist_ok=True)
            with open(path + ".lock", "a") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                try:
                    with open(path) as f:
                        d = {int(k): v for k, v in json.load(f).items()}
                except (OSError, ValueError, AttributeError):
                    d = {}
                before = dict(d)
                for cid in drop:
                    d.pop(cid, None)
                if live is not None:
                    d = {k: v for k, v in d.items() if k in live}
                d.update(set_ or {})
                if d != before:
                    tmp = path + f".{os.getpid()}"
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w") as f:
                        json.dump({str(k): v for k, v in d.items()}, f)
                    os.replace(tmp, path)
                return d
        except OSError:
            return {}

    def refresh_owners(self, live=None):
        """Take in claims other daemons made on tabs of this group."""
        d = self.shared_owners(live=live)
        for cid, sess in d.items():
            pid = self.ids.get(cid)
            if pid is not None and self.owner.get(pid) != sess:
                self.owner[pid] = sess

    def claim(self, pid, session=None):
        super().claim(pid, session)
        cid = self.cids.get(pid)
        if cid is not None:
            self.shared_owners(set_={cid: self.owner[pid]})

    def owner_changed(self):
        try:
            tabs = {str(cid): {"pid": pid, "s": self.owner.get(pid), "url": self.urls.get(pid, "")}
                    for cid, pid in self.ids.items()}
            tmp = self.owners_path() + f".{os.getpid()}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"tabs": tabs, "next": self.next_id, "cur": self.cur}, f)
            os.replace(tmp, self.owners_path())
        except OSError:
            pass

    # ---------------------------------------------------------------- running commands side by side
    @contextlib.contextmanager
    def turn(self):
        c = self._call
        if getattr(c, "depth", 0):
            c.depth += 1
            try:
                yield
            finally:
                c.depth -= 1
            return
        self.big.acquire()
        c.depth, c.tabs = 1, []
        try:
            yield
        finally:
            c.depth = 0
            for lk in c.tabs:
                lk.release()
            c.tabs = []
            self.big.release()

    @contextlib.contextmanager
    def unlocked(self):
        """Let other commands run while this one waits on Chrome."""
        if not getattr(self._call, "depth", 0):
            yield
            return
        self.big.release()
        try:
            yield
        finally:
            self.big.acquire()

    def nap(self, secs):
        with self.unlocked():
            time.sleep(secs)

    def hold(self, pid):
        """This command works in tab `pid`: wait for a command already working there to finish."""
        c = self._call
        if pid is None or not getattr(c, "depth", 0):
            return
        lk = self.tab_locks.setdefault(pid, threading.Lock())
        if lk in c.tabs:
            return
        if not lk.acquire(blocking=False):
            with self.unlocked():
                ok = lk.acquire(timeout=TAB_WAIT)
            if not ok:
                raise UserError(f"tab {pid} is still busy with another command after {TAB_WAIT}s; try again")
        c.tabs.append(lk)

    def ext(self, op, timeout=30, extra=None, **params):
        params = {k: v for k, v in {**params, **(extra or {})}.items() if v is not None}
        try:
            with self.unlocked():
                result, events = self.bridge.call(op, params, timeout)
        except UserError as e:
            self.take_events(getattr(e, "events", None))
            msg = str(e)
            if msg.startswith("dialog open: "):  # a dialog froze the page (it opened during this op, or before)
                try:
                    info = json.loads(msg[len("dialog open: "):])
                except ValueError:
                    info = {}
                pid = self.ids.get(params.get("tabId"))
                if pid is not None and pid not in self.dialogs:
                    self.dialogs[pid] = {**info, "since": time.time()}
                raise DialogOpen(info)
            if re.match(r"no tab \d+|tab \d+ isn't in the", msg) and "tabId" in params:
                pid = self.ids.get(params["tabId"])
                if pid is not None:
                    self._drop(pid)
                raise UserError(f"tab {pid} is gone or was taken out of the {cfg.GROUP} group (see `tabs`)")
            m = re.search(r'Cannot access contents of (?:url|the page) "?([^"\s]*)', msg)
            if m and "tabId" in params:  # Chrome's words for a page an extension may not script
                raise UserError(self.unscriptable(self.ids.get(params["tabId"]), m.group(1)))
            raise
        self.take_events(events)
        return result

    def take_events(self, events):
        openers = (events or {}).get("newTabOpeners") or {}
        for cid in (events or {}).get("newTabs", []):
            pid = self._pid(cid)
            self.new_tabs.append(pid)
            op = openers.get(str(cid))
            if op is not None and op in self.ids:
                self.openers[pid] = self.ids[op]
        for d in (events or {}).get("downloads", []):
            self.saved.append(d["filename"])
            for sink in self.dl_sinks or [self.dl_lines]:
                sink.append(f"downloaded: {d['filename']} ({d.get('bytes', 0)} bytes)")
        for d in (events or {}).get("dialogs", []):
            pid = self.ids.get(d.get("tabId"))
            if pid is None:
                continue
            how = d.get("how")
            if how == "waiting":
                self.dialogs[pid] = {**d, "since": time.time()}
                line = dialog_line(d, WAITING)
            else:
                self.dialogs.pop(pid, None)
                line = dialog_line(d, f"dismissed (unanswered for {cfg.DIALOG_TIMEOUT:g}s)" if how == "timeout"
                                   else answered(d, how == "accepted", d.get("text")))
            self.dialog_notes.append(line)

    def dialog_ext(self):
        if self.ext_version() < (0, 3, 4):
            raise UserError(f"the Chrome extension here is {self.bridge.info.get('version') or 'old'}, which can't see or "
                            "answer native dialogs (0.3.4+ can): ask the human to update or reload it")

    def set_plan(self, plan):
        if self.ext_version() >= (0, 3, 4):
            try:
                self.ext("dialog", plan=plan or False, extra={"limit": cfg.DIALOG_TIMEOUT})
            except UserError:
                pass

    def answer_dialog(self, pid, d, accept, text):
        self.dialog_ext()
        if self.ext("dialog", tabId=self.cid(pid), accept=bool(accept), text=text) is None:
            raise UserError("that dialog is gone already (answered in Chrome, or its page closed)")

    def cmd_dialog(self, args, opts):
        if args:
            self.dialog_ext()
        return super().cmd_dialog(args, opts)

    @staticmethod
    def unscriptable(pid, url):
        if url in ("", "about:blank"):
            return (f"tab {pid} is blank (about:blank): there is no page to read or run scripts in yet. Load one with "
                    f"`open <url> --tab {pid}` (`open <url> --new-tab` opens a tab that is already on the page)")
        return f"tab {pid} shows {clip(url, 100)}, which the extension can't script (only http(s) pages)"

    def _pid(self, cid, url=None):
        if cid not in self.ids:
            known = self.pending_owners.pop(cid, None)
            if known and known.get("pid") and int(known["pid"]) not in self.cids and (
                    url is None or not known.get("url") or nohash(known["url"]) == nohash(url)):
                pid = int(known["pid"])
                self.ids[cid], self.cids[pid] = pid, cid
                if known.get("s"):
                    self.owner[pid] = known["s"]
                for sess, p in list(self.saved_cur.items()):
                    if p == pid:
                        self.cur.setdefault(sess, pid)
                self.next_id = max(self.next_id, pid + 1)
            else:
                self.ids[cid], self.cids[self.next_id] = self.next_id, cid
                self.next_id += 1
        return self.ids[cid]

    def _drop(self, pid):
        cid = self.cids.pop(pid, None)
        self.ids.pop(cid, None)
        self.openers.pop(pid, None)
        self.forget(pid)
        if cid is not None:
            self.shared_owners(drop=[cid])

    def sync(self):
        tabs = self.ext("tabs")
        live = {t["id"] for t in tabs}
        for cid in [c for c in self.ids if c not in live]:
            self._drop(self.ids[cid])
        out = []
        for t in tabs:
            pid = self._pid(t["id"], t["url"])
            self.urls[pid] = t["url"]
            out.append((pid, t))
        self.pending_owners = {}  # anything not in the group now is from an earlier Chrome session
        self.refresh_owners(live={t["id"] for t in tabs})
        return sorted(out)

    def live_pids(self):
        return self.cids

    def pid_for(self, opts, need=True):
        pid = self._pid_for(opts, need)
        self.hold(pid)
        self.touch(pid)
        return pid

    def drop_tab(self, pid):
        """Close a tab for the reaper (call inside turn(), after sync())."""
        try:
            self.ext("close", tabId=self.cid(pid))
        except UserError:
            pass
        self._drop(pid)

    def _pid_for(self, opts, need=True):
        tab = opts.get("tab")
        if tab is not None:
            try:
                pid = int(str(tab).strip().removeprefix("tab").strip())
            except ValueError:
                raise UserError(f"--tab takes a tab number from `tabs` (e.g. --tab 3), not {tab!r}")
            if pid not in self.cids:
                self.sync()
            if pid not in self.cids:
                raise UserError(f"no tab {tab} (see `tabs`)")
            return pid
        pid = self.my_current()
        if pid is None:
            self.sync()
            pid = self.my_current()
        if pid is None and self.session == "default":
            # a client that names no session (an older client, a bare shell): the newest tab nobody owns, as before
            # sessions existed; never one an agent session opened
            free = [p for p in sorted(self.cids) if p not in self.owner]
            if free:
                pid = free[-1]
                self.set_current(pid)
        if pid is not None or not need:
            return pid
        others = len(self.cids)
        raise UserError("this agent session has no tab in the user's Chrome yet: `open <url>` first (it opens a new "
                        f"tab in the {cfg.GROUP} group)" + (f". The {others} tab(s) already there belong to other "
                                                           "sessions or the user and are left alone; `--tab N` picks "
                                                           "one explicitly" if others else ""))

    def cid(self, pid):
        if pid not in self.cids:
            raise UserError(f"tab {pid} is gone (closed in Chrome, or taken out of the {cfg.GROUP} group); see `tabs`")
        return self.cids[pid]

    def head(self, pid):
        t = self.ext("tab", tabId=self.cid(pid))
        self.urls[pid] = t["url"]
        return f"tab {pid} · {clip(t['title'] or '(no title)', 80)} · {clip(t['url'], 160)}"

    def url_of(self, pid):
        try:
            t = self.ext("tab", tabId=self.cid(pid))
            self.urls[pid] = t["url"]
            return t["url"]
        except UserError:
            return self.urls.get(pid, "")

    def frames_call(self, pid, fn, arg=None):
        try:
            res = self.ext("frames", timeout=12, tabId=self.cid(pid), fn=fn, arg=arg)
        except UserError as e:
            # one frame that never finishes loading (an ad) holds up a script run in every frame (older extension
            # builds wait for each frame to be idle): go on with the main frame alone
            if "didn't answer" not in str(e):
                raise
            res = self.ext("frames", timeout=20, tabId=self.cid(pid), fn=fn, arg=arg, frameIds=[0])
        self.frame_tree[pid] = {r["frameId"]: (r.get("parent"), r.get("url", "")) for r in res}
        return [(r["frameId"], r.get("url", ""), r["frameId"] == 0, r["result"]) for r in res]

    def frame_call(self, pid, fkey, fn, arg=None):
        res = self.ext("frames", tabId=self.cid(pid), fn=fn, arg=arg, frameIds=[fkey])
        if not res:
            raise UserError("that frame is gone: run `snapshot` again")
        return res[0]["result"]

    def main_key(self, pid):
        return 0

    def cdp(self, pid, method, params=None):
        return self.ext("cdp", tabId=self.cid(pid), method=method, params=params or {})

    def settle(self, pid, secs=8.0):
        if pid in self.cids:
            self.ext("settle", tabId=self.cid(pid), ms=int(secs * 1000), timeout=secs + 10)

    def empty_hint(self, pid):
        if self.is_hidden(pid):
            return (f"(almost no text: tab {pid} is a background tab, and some sites only render or play media in a "
                    f"visible one: `tab {pid} --show` brings it to the front)")
        return ""

    def wait_ms(self, pid, ms, opts):
        ms = min(ms, 120000)
        if opts.get("fixed"):
            self.nap(ms / 1000)
            return f"waited {ms:g} ms"
        took = self.quiet(pid, cap=ms / 1000, hold=0.6)
        return (f"waited {took:.1f}s (page settled; a fixed wait is rarely needed: `wait text=...` waits for "
                "something specific, --fixed sleeps the whole time)" if took < ms / 1000 - 0.05 else
                f"waited {ms:g} ms (the page was still changing)")

    def get_logs(self, pid, kind, clear):
        r = self.ext("logs", tabId=self.cid(pid), kind=kind, clear=clear)
        note = ""
        if not r["attached"]:
            self.ext("watch", tabId=self.cid(pid))
            note = "(started capturing now; `reload` to catch what happens while the page loads)"
        return r["entries"], note

    def mac(self):
        return "Macintosh" in (self.bridge.info.get("ua") or "")

    def ext_version(self):
        try:
            return tuple(int(x) for x in str(self.bridge.info.get("version") or "0").split(".")[:3])
        except ValueError:
            return (0,)

    def main_eval(self, pid, js, timeout=10):
        r = self.ext("cdp", timeout=timeout, tabId=self.cid(pid), method="Runtime.evaluate",
                     params={"expression": js, "returnByValue": True})
        res = (r or {}).get("result") or {}
        if (r or {}).get("exceptionDetails"):
            raise UserError("page script failed")
        return res.get("value")

    def is_hidden(self, pid):
        """Agent tabs sit in the background behind the user's own tab. Chrome holds trusted mouse input for a hidden
        page (each CDP mouse event then takes ~5 s and never lands), so mouse actions there go straight to page
        events. Checked at most every 2 s per tab."""
        if "HeadlessChrome" in (self.bridge.info.get("ua") or ""):
            return False  # a headless Chrome delivers input to background tabs
        t, h = self.hidden.get(pid, (0.0, None))
        if h is not None and time.time() - t < 2:
            return h
        try:
            h = self.main_eval(pid, "document.visibilityState") == "hidden"
        except UserError:
            h = False
        self.hidden[pid] = (time.time(), h)
        return h

    def synth(self, pid, events):
        """Page-level pointer/mouse events at viewport points of the main frame (what a background tab can get)."""
        js = SYNTH_JS % json.dumps(events)
        return self.main_eval(pid, js)

    def mouse_events(self, pid, events):
        """Trusted mouse events. Newer extension builds take the whole sequence in one op (no ack wait per event,
        each capped); older ones get them one by one."""
        if self.ext_version() >= (0, 3, 1):
            return self.ext("mouse", timeout=12, tabId=self.cid(pid), events=events)
        for ev in events:
            self.cdp(pid, "Input.dispatchMouseEvent", ev)

    def keys(self, pid, chord):
        for ev in key_events(chord, self.mac()):
            self.cdp(pid, "Input.dispatchKeyEvent", ev)

    def press_key(self, pid, chord):
        self.keys(pid, chord)

    def mouse_click(self, pid, x, y, button="left", count=1):
        if self.is_hidden(pid):
            self.synth(pid, [{"type": "click", "x": x, "y": y, "button": button, "count": count}])
            return
        evs = [{"type": "mouseMoved", "x": x, "y": y}]
        for n in range(1, count + 1):
            evs += [{"type": t, "x": x, "y": y, "button": button, "clickCount": n}
                    for t in ("mousePressed", "mouseReleased")]
        self.mouse_events(pid, evs)

    def mouse_move(self, pid, x, y):
        if self.is_hidden(pid):
            self.synth(pid, [{"type": "hover", "x": x, "y": y}])
            return
        self.mouse_events(pid, [{"type": "mouseMoved", "x": x, "y": y}])

    def insert_text(self, pid, text):
        self.cdp(pid, "Input.insertText", {"text": text})

    def drag_impl(self, pid, a, b, src=None, dst=None):
        if src:  # HTML5 drag-and-drop can't be started by debugger mouse events here: dispatch its events
            arg = {"ref": src["local"]}
            arg.update({"toRef": dst["local"]} if dst else {"x": b[0], "y": b[1]})
            r = self.frame_call(pid, src["fkey"], "dragHtml5", arg)
            if r and r.get("html5"):
                return
        path = [(a[0] + (b[0] - a[0]) * i / 14, a[1] + (b[1] - a[1]) * i / 14) for i in range(1, 15)]
        if self.is_hidden(pid):
            self.synth(pid, [{"type": "down", "x": a[0], "y": a[1]}] + [{"type": "move", "x": x, "y": y}
                                                                         for x, y in path]
                       + [{"type": "up", "x": b[0], "y": b[1]}])
            return
        ev = lambda t, x, y, **k: self.cdp(pid, "Input.dispatchMouseEvent", {"type": t, "x": x, "y": y, **k})
        ev("mouseMoved", *a)
        ev("mousePressed", *a, button="left", clickCount=1, buttons=1)
        for x, y in path:
            ev("mouseMoved", x, y, button="left", buttons=1)
            self.nap(0.015)
        ev("mouseReleased", *b, button="left", clickCount=1, buttons=0)

    def run(self, cmd, args, opts):
        fn = getattr(self, "cmd_" + cmd.replace("-", "_"), None)
        if fn is None:
            raise UserError(f"unknown command {cmd!r} (run {cfg.PROG} with no args for usage)")
        with self.turn():
            self.begin(opts)
            self.new_tabs.clear()
            self.dl_lines = sink = []
            self.dl_sinks.append(sink)
            try:
                return self._run(cmd, fn, args, opts)
            finally:
                self.dl_sinks.remove(sink)

    def _run(self, cmd, fn, args, opts):
        out = self.run_cmd(cmd, fn, args, opts)
        if self.gone_note:  # say so when the session's current tab vanished and another of its tabs took over
            out = f"{self.gone_note}\n{out}" if out else self.gone_note
        extra = []
        new = [p for p in self.new_tabs if p in self.cids]
        for p in new:
            if p not in self.owner:
                op = self.openers.get(p)
                # without the opener (extension before 0.3.1) a tab that shows up during a read like `tabs` or
                # `text` was opened by someone else (another agent, the user): only actions claim it
                if op is None and cmd not in OPENS_TABS:
                    continue
                o = self.new_tab_owner(p, op)
                if o:
                    self.claim(p, o)
        new = [p for p in new if self.mine(p)]
        if new and cmd not in ("open", "tab", "login"):
            self.hold(new[-1])
            self.set_current(new[-1])
            try:
                self.settle(new[-1], 5)
                extra.append("opened new tab → " + self.head(new[-1]))
            except DIALOG_STOPS:  # its page is frozen on a dialog
                extra += [f"opened new tab → tab {new[-1]}"] + self.dialog_notes
                self.dialog_notes = []
        extra += self.dl_lines
        return "\n".join(x for x in [out, *extra] if x)

    # --- commands
    def cmd_status(self, args, opts):
        tabs = self.sync()
        cur = self.pid_for(opts, need=False)
        return (f"user's Chrome via extension v{self.bridge.info.get('version', '?')}: {len(tabs)} agent tab(s) in "
                f"the {cfg.GROUP} group" + (f", current: {self.head(cur)}" if cur else ""))

    def cmd_open(self, args, opts):
        if not args:
            raise UserError("usage: open <url> [--new-tab]")
        url = normalize_url(args[0])
        if not chrome_allowed(url):
            raise UserError(f"refused in the user's Chrome: {clip(url, 80)} (only http(s) pages)")
        new = opts.get("new-tab") or opts.get("new_tab")
        pid = None if new else self.pid_for(opts, need=False)
        made = bool(new or pid is None)  # the extension makes a new tab: this session's, whoever saw it first
        load = max(10.0, float(opts.get("timeout") or 0))  # past that, a page still pulling ads is shown as it is
        t = self.ext("open", timeout=load + 15, url=url, newTab=made,
                     tabId=self.cid(pid) if pid else None, extra={"timeout": int(load * 1000)})
        fresh = t["id"] not in self.ids
        pid = self._pid(t["id"])
        self.hold(pid)
        self.touch(pid)
        self.urls[pid] = t["url"]
        # not just `fresh`: with commands side by side, another session's sync can list the new tab before this
        # returns, and a tab nobody claims is left behind by `close --all` (18 of the ph4 bench runs' tabs)
        if made and not self.mine(pid) or fresh or pid not in self.owner and pid in self.new_tabs:
            self.claim(pid)
        self.set_current(pid)
        if url == "about:blank":
            return (self.head(pid) + f"\na blank tab: load a page in it with `open <url> --tab {pid}` before reading "
                    "or scripting it (or open each tab straight on its page with `open <url> --new-tab`)")
        self.off_blank(pid, url, load)
        return self._landed(pid, opts)

    def off_blank(self, pid, url, secs):
        """A new tab starts on about:blank and an older extension may report it loaded before the navigation commits
        (several tabs opened at once in a busy Chrome): wait until the page is really there, so the next command
        doesn't land in the blank one. A download link leaves the tab blank for good: that ends the wait."""
        secs = min(secs, 10.0)
        end, saved = time.time() + secs, len(self.saved)
        while len(self.saved) == saved:
            try:
                if self.main_eval(pid, "location.href", timeout=5) not in ("about:blank", ""):
                    return
            except UserError as e:
                if "is blank (about:blank)" not in str(e):
                    return  # anything else is for the next step to report
            if time.time() >= end:
                raise UserError(f"tab {pid} is still blank (about:blank) {secs:g}s after `open {clip(url, 80)}`: the "
                                f"page never started loading. Try `open {clip(url, 80)} --tab {pid}` again")
            self.nap(0.2)

    def _landed(self, pid, opts):
        self.views.pop(pid, None)
        self.hidden.pop(pid, None)
        self.quiet(pid, cap=3.0, hold=0.5)
        if opts.get("no-snap") or opts.get("quiet"):
            self.baseline(pid)
            note = self.challenge(pid)
            return "\n".join([self.head(pid)] + ([note] if note else []))
        return "\n".join(self.update(pid))

    def cmd_tabs(self, args, opts):
        tabs = self.sync()
        if opts.get("json"):  # for scripts: Chrome's own tab ids too
            return json.dumps([{"tab": pid, "id": t["id"], "url": t["url"], "title": t["title"], "mine": self.mine(pid),
                                "owned": pid in self.owner} for pid, t in tabs])
        if not tabs:
            return f"no agent tabs (the {cfg.GROUP} group is empty): `open <url>`"
        cur = self.pid_for(opts, need=False)
        return "\n".join(("* " if pid == cur else "  ") + f"tab {pid} · {clip(t['title'] or '(no title)', 80)} · "
                         f"{clip(t['url'], 160)}{self.whose(pid)}" for pid, t in tabs)

    def cmd_tab(self, args, opts):
        if not args:
            return self.cmd_tabs(args, opts)
        pid = self.pid_for({"tab": args[0]})
        self.refresh_owners()
        if pid in self.owner and not self.mine(pid) and not opts.get("force"):
            raise UserError(f"tab {pid} is another agent session's: work in your own tabs (`open <url> --new-tab`), "
                            "or pass --force if you were asked to take it over")
        self.set_current(pid)
        if opts.get("show"):
            self.ext("activate", tabId=self.cid(pid))
        return self.head(pid)

    def cmd_close(self, args, opts):
        self.sync()  # owners as of now, including other daemons' claims
        pids = self.close_targets(args, opts)
        self.closing = True
        try:
            for pid in pids:
                try:
                    self.ext("close", tabId=self.cid(pid))
                except UserError:
                    pass
                self._drop(pid)
        finally:
            self.closing = False
        cur = self.pid_for({}, need=False)
        what = f"closed tab {pids[0]}" if len(pids) == 1 else f"closed {len(pids)} tab(s)" + (
            f" ({', '.join(map(str, pids))})" if pids else "")
        return what + (f"; current: {self.head(cur)}" if cur else "; this session has no tabs left")

    def _point(self, pid, info, desc, opts):
        p = self.frame_call(pid, info["fkey"], "point", info["local"])
        if not p:
            raise UserError(f"{desc} is gone: run `snapshot` again")
        if p.get("covered") and not opts.get("force"):
            raise UserError(covered_msg(desc, p, self.refs, pid, info["fkey"], info.get("doc")))
        return p

    def frame_point(self, pid, fkey, p, desc, opts):
        """A point in a subframe (its own viewport px) -> the tab's viewport px, through every parent frame (each
        scrolled so the point shows); None when the frame chain can't be matched (then a page-level click is used)."""
        x, y, f = p["x"], p["y"], fkey
        tree = self.frame_tree.get(pid) or {}
        if f not in tree:
            self.frames_call(pid, "check", {"ref": "_"})
            tree = self.frame_tree.get(pid) or {}
        for _ in range(10):
            if f == 0:
                return x, y
            parent, url = tree.get(f, (None, ""))
            if parent is None or parent < 0:
                return None
            m = self.frame_call(pid, f, "metrics")
            r = self.try_call(pid, parent, "frameAt", {"url": url, "w": m["vw"], "h": m["vh"], "x": x, "y": y})
            if not r:
                return None
            if r.get("covered") and not opts.get("force"):
                raise UserError(f"{desc} is covered by {r['covered']}: close that first, or rerun with --force")
            x, y, f = r["x"], r["y"], parent
        return None

    def mouse_clicked(self, pid, fkey, ref, x, y, opts):
        """A trusted click at (x, y); True if it reached the element (or the page went away), False if it didn't."""
        armed = self.try_call(pid, fkey, "arm", {"ref": ref})
        button = "right" if opts.get("right") else "left"
        base = {"x": x, "y": y, "button": button}
        evs = [{"type": "mouseMoved", "x": x, "y": y}]
        for n in ((1, 2) if opts.get("double") else (1,)):
            evs += [{**base, "type": "mousePressed", "clickCount": n}, {**base, "type": "mouseReleased", "clickCount": n}]
        self.mouse_events(pid, evs)
        if not armed:
            return True
        return self.try_call(pid, fkey, "fired") is not False

    def cmd_click(self, args, opts):
        if not args:
            raise UserError('usage: click <ref|css|"text=..."|@x,y>')
        if POINT_RE.fullmatch(args[0].strip()):
            return self.at_point(args, opts, "click")
        pid = self.pid_for(opts)
        info, desc = self.target_ref(pid, args[0])
        before = self.urls.get(pid, "")
        fkey, ref = info["fkey"], info["local"]
        try:
            href = "" if opts.get("right") else self.frame_call(pid, fkey, "navHref", ref) or ""
        except Exception:
            href = ""
        self.did = what = f"clicked {desc}"
        p = self._point(pid, info, desc, opts)  # also refuses a covered target (unless --force)
        hidden = self.is_hidden(pid)
        xy = None
        if not hidden:
            xy = (p["x"], p["y"]) if fkey == 0 else self.frame_point(pid, fkey, p, desc, opts)
        ok = bool(xy) and self.mouse_clicked(pid, fkey, ref, xy[0], xy[1], opts)
        if xy and not ok:  # visible tab, something moved (a frame scrolled into view, a late layout shift): aim
            # again once; trusted events in a visible tab cost milliseconds
            p = self._point(pid, info, desc, opts)
            xy = (p["x"], p["y"]) if fkey == 0 else self.frame_point(pid, fkey, p, desc, opts)
            ok = bool(xy) and self.mouse_clicked(pid, fkey, ref, xy[0], xy[1], opts)
        if not ok:  # no mouse path to it (a background tab, a frame we can't place): the page-level event, what a
            # script's el.click() does
            if not self.frame_call(pid, fkey, "click", {"ref": ref, "right": bool(opts.get("right")),
                                                        "double": bool(opts.get("double"))}):
                raise UserError(f"{desc} is gone: run `snapshot` again")
            if xy:
                what += " (the mouse click didn't reach it; sent as a page event)"
        return self.after(pid, before, what, opts, href=href)

    def cmd_hover(self, args, opts):
        if not args:
            raise UserError("usage: hover <ref|@x,y>")
        if POINT_RE.fullmatch(args[0].strip()):
            return self.at_point(args, opts, "hover")
        pid = self.pid_for(opts)
        info, desc = self.target_ref(pid, args[0])
        p = self._point(pid, info, desc, {"force": True})
        if self.is_hidden(pid) and info["fkey"] == 0:  # page-level hover events on the element itself
            self.main_eval(pid, SYNTH_REF_JS % (json.dumps(info["local"]), json.dumps("hover")))
            return self.after(pid, self.urls.get(pid, ""), f"hovering {desc}", opts)
        xy = (p["x"], p["y"]) if info["fkey"] == 0 else self.frame_point(pid, info["fkey"], p, desc, {"force": True})
        if not xy:
            raise UserError("couldn't place that frame on the page to hover in it (use click, or a ref in the main frame)")
        self.mouse_move(pid, xy[0], xy[1])
        return self.after(pid, self.urls.get(pid, ""), f"hovering {desc}", opts)

    def type_keys(self, pid, text):
        """Key by key, as a person types (masked date fields react per keystroke: the AKC event search overtypes its
        MM/DD/YYYY mask on each digit's keydown); long or non-ASCII text goes in at once."""
        if len(text) <= 40 and all(" " <= c <= "~" for c in text):
            for ch in text:
                self.keys(pid, ch)
        else:
            self.cdp(pid, "Input.insertText", {"text": text})

    def commit_date(self, pid, info, text, old, opts):
        """Leave a date field as a person would (a key event, change, Tab), so the site's date picker applies the typed
        text, and check it did: some pickers apply typed text only after a pause (a debounce; the AKC event search
        waits 3 s after the last keyup) and put the old date back when the field is left sooner. Then once more with
        that pause; if the old date still comes back, say so instead of claiming it stuck."""
        ref = json.dumps(info["local"])

        def leave():
            typed = self.main_eval(pid, FIELD_JS % (ref, json.dumps("value")))
            self.keys(pid, "End")
            if self.main_eval(pid, FIELD_JS % (ref, json.dumps("commit"))):
                self.keys(pid, "Tab")
            self.main_eval(pid, FIELD_JS % (ref, json.dumps("blur")))
            self.nap(0.3)
            return typed, self.main_eval(pid, FIELD_JS % (ref, json.dumps("value")))

        typed, got = leave()
        if not old or opts.get("append") or typed == old or got != old:  # (an emptied field is an autocomplete's doing)
            return " (and tabbed out of the field, so the date sticks)"
        f = self.frame_call(pid, info["fkey"], "focus", {"ref": info["local"], "append": False})
        if f and f.get("active"):
            self.type_keys(pid, text)
            self.nap(3.5)
            typed, got = leave()
            if got != old:
                return " (the page put the old date back at first; typed again with a pause and it took)"
        return (f"\n!! the page put back {old!r} when the field was left: its date picker didn't take the typed date. "
                "Pick the date in its calendar instead")

    def cmd_type(self, args, opts):
        if len(args) < 2:
            raise UserError('usage: type <ref|css> "<text>" [--submit] [--append]')
        if POINT_RE.fullmatch(args[0].strip()):
            return self.at_point(args, opts, "type")
        pid = self.pid_for(opts)
        info, desc = self.target_ref(pid, args[0])
        text = args[1]
        refuse_sensitive(desc, self.frame_call(pid, info["fkey"], "sensitive", info["local"]), opts)
        before = self.urls.get(pid, "")
        f = self.frame_call(pid, info["fkey"], "focus", {"ref": info["local"], "append": bool(opts.get("append"))})
        if not f:
            raise UserError(f"{desc} is gone: run `snapshot` again")
        datey, old = False, None
        if f.get("active"):
            if text:
                if info["fkey"] == 0 and not opts.get("submit"):
                    try:
                        probe = self.main_eval(pid, FIELD_JS % (json.dumps(info["local"]), json.dumps("probe")))
                        datey, old = bool(probe and probe.get("datey")), (probe or {}).get("value")
                    except UserError:
                        pass
                if datey:
                    self.type_keys(pid, text)
                else:
                    self.cdp(pid, "Input.insertText", {"text": text})
            elif not opts.get("append"):
                self.keys(pid, "Backspace")
        else:
            self.frame_call(pid, info["fkey"], "fill", {"ref": info["local"], "text": text,
                                                        "append": bool(opts.get("append"))})
        what = f"typed {len(text)} chars into {desc}"
        if datey:
            what += self.commit_date(pid, info, text, old, opts)
        if opts.get("submit"):
            self.keys(pid, "Enter")
            what += " + Enter"
        return self.after(pid, before, what, opts)

    def cmd_press(self, args, opts):
        if not args:
            raise UserError("usage: press <key> [ref]")
        pid = self.pid_for(opts)
        before = self.urls.get(pid, "")
        what = f"pressed {args[0]}"
        if len(args) > 1:
            info, desc = self.target_ref(pid, args[1])
            self.frame_call(pid, info["fkey"], "focus", {"ref": info["local"], "append": True})
            what += f" on {desc}"
        self.did = what
        self.keys(pid, args[0])
        return self.after(pid, before, what, opts)

    def cmd_select(self, args, opts):
        if len(args) < 2:
            raise UserError("usage: select <ref> <value|label>")
        pid = self.pid_for(opts)
        info, desc = self.target_ref(pid, args[0])
        r = self.frame_call(pid, info["fkey"], "select", {"ref": info["local"], "values": args[1:]})
        if not r:
            raise UserError(f"{desc} is gone: run `snapshot` again")
        if r.get("error") == "not a <select>":
            return self.select_custom(pid, info, desc, args[1:], opts)
        if r.get("error"):
            raise UserError(f"{desc}: {r['error']}")
        return self.after(pid, self.urls.get(pid, ""), f"selected {', '.join(r['selected'])} in {desc}", opts)

    def cmd_scroll(self, args, opts):
        pid = self.pid_for(opts)
        where = args[0] if args else "down"
        if opts.get("until"):
            what = self.scroll_until(pid, str(opts["until"]), opts, "up" if where == "up" else "down")
            return "\n".join([what] + self.update(pid))
        if where in ("down", "up", "top", "bottom") or PCT_RE.fullmatch(where):
            y, h = self.frame_call(pid, 0, "scroll", scroll_arg(where, int(opts.get("px") or 0)))
        else:
            info, desc = self.target_ref(pid, where)
            r = self.frame_call(pid, info["fkey"], "scroll", {"ref": info["local"]})
            if not r:
                raise UserError(f"{desc} is gone: run `snapshot` again")
            y, h = r
        self.quiet(pid, cap=1.5, hold=0.3)
        self.wait_busy(pid, 3)
        what = f"scrolled {where}: {round(100 * y / h) if h else 100}% down"
        if opts.get("quiet") or opts.get("no-snap"):
            return what + " (snapshot again for new elements)"
        return "\n".join([what] + self.update(pid))

    def cmd_upload(self, args, opts):
        if len(args) < 2:
            raise UserError("usage: upload <ref> <file> [<file> ...]")
        files = check_files(args[1:])
        pid = self.pid_for(opts)
        info, desc = self.target_ref(pid, args[0])
        if info["fkey"] != 0:
            raise UserError("upload works on main-frame file inputs in the user's Chrome")
        r = self.cdp(pid, "Runtime.evaluate", {"expression": f'document.querySelector(\'[data-bref="{info["local"]}"]\')'})
        obj = (r.get("result") or {}).get("objectId")
        if not obj or "input" not in (r["result"].get("description") or "").lower():
            raise UserError(f"{desc} isn't a file input (snapshot shows file inputs as `file`)")
        self.cdp(pid, "DOM.setFileInputFiles", {"files": files, "objectId": obj})
        return f"attached {', '.join(os.path.basename(f) for f in files)} to {desc}"

    def cmd_wait(self, args, opts):
        if not args:
            raise UserError('usage: wait <ms|css|"text=...">')
        pid = self.pid_for(opts)
        what = args[0].strip()
        t = float(opts.get("timeout") or cfg.DEFAULT_TIMEOUT)
        if re.fullmatch(r"\d+(\.\d+)?", what):
            return self.wait_ms(pid, float(what), opts)
        if what.startswith("text="):
            q = {"text": what[5:].strip('"')}
        elif re.search(r"[#.\[\]>:=]", what) or re.fullmatch(r"[a-z][a-z0-9-]*", what):
            q = {"css": what}
        else:
            q = {"text": what}
        end = time.time() + t
        while time.time() < end:
            res = self.frames_call(pid, "exists", q)
            if any(r is True for _, _, _, r in res):
                return f"found {what}"
            bad = [r for _, _, _, r in res if isinstance(r, dict) and r.get("error")]
            if bad:
                raise UserError(f"bad selector {what!r}: {clip(bad[0]['error'], 200)}")
            self.nap(0.25)
        raise UserError(f"still not there after {t:g}s: {what}")

    def cmd_eval(self, args, opts):
        if not args:
            raise UserError('usage: eval "<js>"')
        pid = self.pid_for(opts)
        if self.urls.get(pid, "x") in ("", "about:blank") and self.url_of(pid) in ("", "about:blank"):
            raise UserError(self.unscriptable(pid, "about:blank"))  # some Chromes allow it, Chrome doesn't: same answer
        js = args[0]
        params = {"returnByValue": True, "awaitPromise": True, "userGesture": True}
        t = max(10.0, float(opts.get("timeout") or 0))

        def ev(expr):
            try:
                return self.ext("cdp", timeout=t, tabId=self.cid(pid), method="Runtime.evaluate",
                                params={**params, "expression": expr})
            except UserError as e:
                if "didn't answer" not in str(e):
                    raise
                raise UserError(f"eval didn't finish within {t:g}s (a promise that never settles, or a long loop: a "
                                "background tab runs timers about once a second, and media won't play there "
                                "unless the tab is shown with `tab N --show`). Prefer `scroll`, `wait text=...`, "
                                "or `--timeout N` for longer scripts")
        r = ev(js)
        exc = r.get("exceptionDetails")
        if exc and re.search(r"SyntaxError|Illegal return", json.dumps(exc)):
            r = ev(f"(() => {{ {js} }})()")
            exc = r.get("exceptionDetails")
        if exc:
            d = (exc.get("exception") or {}).get("description") or exc.get("text") or "error"
            raise UserError("js error: " + clip(d.split("\n")[0], 400))
        res = r.get("result") or {}
        val = res.get("value", res.get("description", res.get("type")))
        out = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, default=str)
        return clip(out, int(opts.get("max") or 6000))

    def _nav(self, opts, how):
        pid = self.pid_for(opts)
        t = self.ext("nav", tabId=self.cid(pid), how=how, timeout=35)
        self.urls[pid] = t["url"]
        return self._landed(pid, opts)

    def cmd_back(self, args, opts):
        return self._nav(opts, "back")

    def cmd_forward(self, args, opts):
        return self._nav(opts, "forward")

    def cmd_reload(self, args, opts):
        return self._nav(opts, "reload")

    def cmd_download(self, args, opts):
        if not args:
            raise UserError("usage: download <ref|url>")
        target = args[0]
        if re.match(r"^https?://", target):
            r = self.ext("download", url=target, timeout=150)
            self.saved.append(r["filename"])
            return f"downloaded: {r['filename']} ({r.get('bytes', 0)} bytes)"
        pid = self.pid_for(opts)
        self.cmd_click([target], {**opts, "quiet": True})
        end = time.time() + max(30.0, float(opts.get("timeout") or 0))
        while time.time() < end and not self.dl_lines:
            self.nap(0.5)
            self.ext("tab", tabId=self.cid(pid))  # replies carry finished downloads
        if not self.dl_lines:
            raise UserError("clicked, but no download finished in time (`downloads` lists what arrived)")
        out, self.dl_lines = "\n".join(self.dl_lines), []
        return out

    def cmd_downloads(self, args, opts):
        return "\n".join(self.saved[-20:]) or "no downloads by the agent yet (they go to the user's Downloads folder)"

    def cmd_cookies(self, args, opts):
        raise UserError("cookies is for the own browser only (--target own); the user's Chrome already has their "
                        "logins and the extension never reads cookies")

    def cmd_login(self, args, opts):
        if not args:
            raise UserError("usage: login <url>")
        out = self.cmd_open(args, {**opts, "new-tab": True, "no-snap": True})
        pid = self.my_current()
        self.ext("activate", tabId=self.cid(pid))
        return (f"{out}\nopened in the user's own Chrome (tab {pid}, now in front). If they aren't signed in "
                "there already, ask them to sign in in that tab; then carry on in it.")


# ---------------------------------------------------------------- extension bridge (stdlib websocket server)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WSConn:
    def __init__(self, sock, buf=b""):
        self.s, self.buf, self.wlock = sock, bytearray(buf), threading.Lock()

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise EOFError
            self.buf += chunk
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def recv(self):
        """The next text message, or None when the peer closes."""
        msg = bytearray()
        while True:
            b1, b2 = self._read(2)
            fin, op, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if n > 64 * 1024 * 1024 or not b2 & 0x80:  # clients must mask; cap message size
                raise EOFError
            mask = self._read(4)
            data = self._read(n)
            if n:
                k = (mask * (n // 4 + 1))[:n]
                data = (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")
            if op == 8:
                try:
                    self._send(0x88, b"")
                except OSError:
                    pass
                return None
            if op == 9:
                self._send(0x8A, data)
                continue
            if op == 10:
                continue
            msg += data
            if fin:
                return msg.decode("utf-8", "replace")

    def _send(self, b1, data):
        n = len(data)
        hdr = bytes([b1]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n) if n < 65536
                             else bytes([127]) + struct.pack(">Q", n))
        with self.wlock:
            self.s.sendall(hdr + data)

    def send(self, obj):
        self._send(0x81, json.dumps(obj).encode())

    def close(self):
        try:
            self._send(0x88, b"")
        except OSError:
            pass
        try:
            self.s.close()
        except OSError:
            pass


RELAY_V = 1  # the daemon-to-daemon relay protocol (bump only for incompatible changes)


class _Resend(Exception):
    """A relayed command that the owner didn't run (it was exiting): safe to send again."""


class LineConn:
    """Newline-delimited JSON over a plain socket: the relay between daemons that share one extension."""

    def __init__(self, sock, buf=b""):
        self.s, self.buf, self.wlock = sock, bytearray(buf), threading.Lock()

    def recv(self):
        while b"\n" not in self.buf:
            chunk = self.s.recv(1 << 20)
            if not chunk:
                return None
            self.buf += chunk
            if len(self.buf) > 128 * 1024 * 1024:
                raise EOFError
        line, _, rest = bytes(self.buf).partition(b"\n")
        self.buf = bytearray(rest)
        return json.loads(line)

    def send(self, obj):
        data = json.dumps(obj).encode() + b"\n"
        with self.wlock:
            self.s.sendall(data)

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def port_holder(port):
    """pid of the process listening on 127.0.0.1:port, for messages ('' when unknown)."""
    try:
        import subprocess
        out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, text=True,
                             timeout=3).stdout.split()
        return out[0] if out else ""
    except Exception:
        return ""


def who():
    from . import __version__
    return {"pid": os.getpid(), "home": cfg.HOME, "pkg": cfg.PKG_DIR, "version": __version__}


class ExtBridge:
    """The extension's end of the websocket. One daemon per machine owns the port and the extension's connection;
    every other daemon (another checkout, version or state folder) relays its calls through that owner instead of
    fighting over the port, and takes the port over when the owner exits. The extension never notices."""

    def __init__(self, port, takeover_poll=0.5):
        self.port, self.conn, self.info, self.error = port, None, {}, ""
        self.lock = threading.Lock()
        self.pending, self.seq = {}, 0
        self.stopped_by_user = ""
        # {"code", "until"} while `setup chrome` waits for the extension (one-time); kept in a file so a daemon
        # restarted for newer code mid-setup keeps the window the human is about to approve
        self.pair_window = load_pair_window()
        self.paired_note = ""
        self.knocked = 0.0  # last time an unpaired extension connected while no pairing window was open
        self.origins = {f"chrome-extension://{i}" for i in (cfg.EXT_ID, cfg.STORE_ID) if i} | {
            o.strip() for o in cfg.EXTRA_ORIGINS.split(",") if o.strip()}
        self.sock = None
        self.mode = ""          # "owner": this daemon holds the port; "relay": it goes through the owner's
        self.relays = set()     # owner: relay connections of other daemons
        self.link = None        # relay: the LineConn to the owner
        self.owner = {}         # relay: who owns the port (pid, home, pkg, version)
        self.remote = {}        # relay: the owner's view of the extension (connected, info, stopped, knocked)
        self.last_up = 0.0      # last time the extension was reachable (a handover waits a few seconds for it)
        self.closed = False
        self.poll = takeover_poll
        self.up = threading.Event()  # set while this daemon has a path to the extension
        self.tried = threading.Event()  # relay: the first attempt to reach the owner is over
        if not self._bind():
            threading.Thread(target=self._relay_loop, daemon=True).start()
            self.tried.wait(5.0)

    # ---------------------------------------------------------------- ownership
    def _bind(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", self.port))
            s.listen(16)
        except OSError as e:
            try:
                s.close()
            except Exception:
                pass
            self.error = f"port {self.port} unavailable ({e.strerror or e})"
            return False
        self.sock, self.mode, self.error = s, "owner", ""
        threading.Thread(target=self._accept, daemon=True).start()
        return True

    def connected(self):
        if self.mode == "relay":
            return self.link is not None and bool(self.remote.get("connected"))
        return self.conn is not None

    def shared_note(self):
        """How this daemon reaches the extension, for status lines."""
        if self.mode == "relay" and self.owner:
            o = self.owner
            return f"shared through the daemon pid {o.get('pid')} (state {o.get('home')}, v{o.get('version')})"
        return ""

    # ---------------------------------------------------------------- relay client (a daemon that doesn't own it)
    def _relay_loop(self):
        while not self.closed:
            if self.mode != "owner" and self._bind():
                self.tried.set()
                self._push_state()
                return  # the owner went away: this daemon owns the port now and the extension reconnects to it
            refused = False
            try:
                refused = self._relay_once()
            except (OSError, EOFError, ValueError):
                pass
            self.tried.set()
            if self.link is not None:
                self.link.close()
            with self.lock:
                self.link = None
                for slot in self.pending.values():
                    slot["ev"].set()
            if self.connected() is False and self.remote.get("connected"):
                self.last_up = time.time()
            self.remote = {}
            time.sleep(5.0 if refused else self.poll)  # an owner that refused us: don't hammer it

    def _relay_once(self):
        c = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        c.sendall(b"GET /relay HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: pb-relay\r\nConnection: Upgrade\r\n\r\n")
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = c.recv(4096)
            if not chunk:
                break
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        if not head.startswith(b"HTTP/1.1 101"):
            c.close()
            pid = port_holder(self.port)
            self.error = (f"port {self.port} is held by another program{f' (pid {pid})' if pid else ''} that doesn't "
                          "share the Chrome extension (an older provenance-browser daemon?): stop it, or update it so "
                          "daemons can share the extension")
            return True
        lc = LineConn(c, rest)
        ch = lc.recv() or {}
        token = read_pair().get("token")
        if ch.get("type") != "challenge" or not token:
            lc.close()
            self.error = ("another provenance-browser daemon owns the Chrome extension, and this state folder isn't "
                          f"paired ({cfg.PAIR} has no token): run `{cfg.setup_cmd()}` or use the same "
                          f"{cfg.ENV_NAME}_HOME as that daemon")
            return True
        lc.send({"type": "auth", "v": RELAY_V, "proof": hm(token, "relay:" + str(ch.get("snonce"))), "who": who()})
        ready = lc.recv() or {}
        if ready.get("type") != "ready":
            lc.close()
            o = ch.get("who") or {}
            self.error = (f"the daemon that owns the Chrome extension (pid {o.get('pid', '?')}, state "
                          f"{o.get('home', '?')}) refused this one: {ready.get('why') or 'not allowed'}")
            return True
        c.settimeout(None)
        self.owner, self.error = ch.get("who") or {}, ""
        self.remote = ready.get("ext") or {}
        self.mode, self.link = "relay", lc
        self._apply_remote()
        while not self.closed:
            msg = lc.recv()
            if msg is None:
                return
            t = msg.get("type")
            if t == "res":
                with self.lock:
                    slot = self.pending.get(msg.get("id"))
                if slot is not None:
                    slot["res"] = msg
                    slot["ev"].set()
            elif t == "ext":
                self.remote = msg.get("ext") or {}
                self._apply_remote()
            elif t == "bye":  # the owner is exiting: new calls wait for the handover
                self.last_up = time.time()
                self.link = None
                self.remote = {}
                self._apply_remote()

    def _apply_remote(self):
        r = self.remote
        self.info = r.get("info") or {}
        self.stopped_by_user = r.get("stopped") or ""
        self.knocked = float(r.get("knocked") or 0)
        if r.get("connected"):
            self.last_up = time.time()
            self.up.set()
        else:
            self.up.clear()

    # ---------------------------------------------------------------- owner: the websocket server
    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _handshake(self, c):
        c.settimeout(10)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = c.recv(4096)
            if not chunk or len(data) > 16384:
                return None
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        h = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            h[k.strip().lower()] = v.strip()
        if lines[0].startswith("GET /relay ") and h.get("upgrade", "").lower() == "pb-relay" and "origin" not in h:
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: pb-relay\r\nConnection: Upgrade\r\n\r\n")
            return LineConn(c, rest)  # another daemon (no browser can send this without an Origin header)
        if (not lines[0].startswith("GET /ext ") or h.get("upgrade", "").lower() != "websocket"
                or "sec-websocket-key" not in h or h.get("origin", "") not in self.origins):
            c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return None
        accept = base64.b64encode(hashlib.sha1((h["sec-websocket-key"] + WS_GUID).encode()).digest()).decode()
        c.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        return WSConn(c, rest)

    def _ext_state(self):
        return {"connected": self.conn is not None, "info": self.info, "stopped": self.stopped_by_user,
                "knocked": self.knocked}

    def _push_state(self):
        """Tell the relaying daemons what the extension is doing now."""
        if self.conn is not None:
            self.last_up = time.time()
        msg = {"type": "ext", "ext": self._ext_state()}
        for r in list(self.relays):
            try:
                r.send(msg)
            except OSError:
                self.relays.discard(r)

    def _serve_relay(self, lc, c):
        snonce = secrets.token_hex(16)
        lc.send({"type": "challenge", "v": RELAY_V, "snonce": snonce, "who": who()})
        auth = lc.recv() or {}
        token = read_pair().get("token")
        if (auth.get("type") != "auth" or not token
                or not secrets.compare_digest(str(auth.get("proof", "")), hm(token, "relay:" + snonce))):
            lc.send({"type": "denied", "why": "its pairing token differs from this daemon's (pair both state folders "
                                              f"with the same Chrome, or use one {cfg.ENV_NAME}_HOME)"})
            lc.close()
            return
        c.settimeout(None)
        lc.send({"type": "ready", "ext": self._ext_state()})
        self.relays.add(lc)

        def run(msg):
            try:
                result, events = self.call(msg.get("op"), msg.get("params") or {}, float(msg.get("timeout") or 30))
                res = {"type": "res", "id": msg.get("id"), "ok": True, "result": result, "events": events}
            except UserError as e:
                res = {"type": "res", "id": msg.get("id"), "ok": False, "error": str(e)}
            except Exception as e:  # noqa: BLE001
                res = {"type": "res", "id": msg.get("id"), "ok": False, "error": f"{type(e).__name__}: {e}"}
            try:
                lc.send(res)
            except OSError:
                pass

        try:
            while True:
                msg = lc.recv()
                if msg is None:
                    break
                if msg.get("type") == "cmd":
                    if self.closed:  # exiting: not run, so the relay may send it again to the next owner
                        lc.send({"type": "res", "id": msg.get("id"), "ok": False, "retry": True,
                                 "error": "the daemon that shares the Chrome extension is exiting"})
                        continue
                    threading.Thread(target=run, args=(msg,), daemon=True).start()
        finally:
            self.relays.discard(lc)
            lc.close()

    def _serve(self, c):
        ws = None
        try:
            ws = self._handshake(c)
            if ws is None:
                c.close()
                return
            if isinstance(ws, LineConn):
                self._serve_relay(ws, c)
                return
            hello = json.loads(ws.recv() or "{}")
            token = read_pair().get("token")
            if hello.get("type") != "hello":
                ws.close()
                return
            if hello.get("pair") or not token:  # an extension without a token: pairing, if `setup` is waiting
                self._pair(ws, c, token)
                return
            snonce = secrets.token_hex(16)
            ws.send({"type": "challenge", "snonce": snonce, "proof": hm(token, "server:" + str(hello.get("cnonce"))),
                     "pairing": self.pairing_open(), "setup": cfg.setup_cmd()})
            auth = json.loads(ws.recv() or "{}")
            if auth.get("type") == "pair_request":  # it holds an old token and `setup` is waiting
                self._pair(ws, c, token)
                return
            if auth.get("type") != "auth" or not secrets.compare_digest(str(auth.get("proof", "")),
                                                                        hm(token, "client:" + snonce)):
                ws.send({"type": "denied", "why": f"wrong token: run `{cfg.setup_cmd()}` and approve in the extension",
                         "setup": cfg.setup_cmd()})
                ws.close()
                return
            ws.send({"type": "ready", "group": cfg.GROUP, "setup": cfg.setup_cmd()})
            with self.lock:
                old, self.conn = self.conn, ws
                self.info = {"version": auth.get("version") or hello.get("version"), "ua": auth.get("ua", ""),
                             "since": time.time()}
                self.stopped_by_user = ""
            if old is not None:
                old.close()
            self.up.set()
            self._push_state()
            p = read_pair()
            if p.get("token") == token:
                write_pair({**p, "last_seen": time.time()})
            c.settimeout(120)  # the extension pings every 20 s
            while True:
                raw = ws.recv()
                if raw is None:
                    break
                msg = json.loads(raw)
                if msg.get("type") == "res":
                    with self.lock:
                        slot = self.pending.get(msg.get("id"))
                    if slot is not None:
                        slot["res"] = msg
                        slot["ev"].set()
                elif msg.get("type") == "ping":
                    ws.send({"type": "pong"})
                elif msg.get("type") == "stopped":
                    self.stopped_by_user = str(msg.get("why") or "stopped by the user")
                    self._push_state()
        except (OSError, EOFError, ValueError):
            pass
        finally:
            gone = False
            with self.lock:
                if ws is not None and not isinstance(ws, LineConn) and self.conn is ws:
                    self.conn, gone = None, True
                    self.last_up = time.time()
                    self.up.clear()
                    for slot in self.pending.values():
                        slot["ev"].set()
            if gone:
                self._push_state()
            try:
                c.close()
            except OSError:
                pass

    def pairing_open(self):
        w = self.pair_window
        return bool(w and time.time() < w["until"])

    def _pair(self, ws, c, token):
        """Zero-paste pairing: only while `setup chrome` waits, the token goes to the first extension whose human
        clicks Approve on a page showing the same code as the terminal; then the window closes."""
        w = self.pair_window
        if not token or not self.pairing_open():
            self.knocked = time.time()
            self._push_state()
            ws.send({"type": "denied", "why": f"not paired: run `{cfg.setup_cmd()}` on this computer, then approve here",
                     "setup": cfg.setup_cmd()})
            ws.close()
            return
        ws.send({"type": "pair_offer", "code": w["code"]})
        c.settimeout(max(5.0, w["until"] - time.time()))
        msg = json.loads(ws.recv() or "{}")
        with self.lock:
            ok = (msg.get("type") == "pair_accept" and str(msg.get("code")) == w["code"] and self.pair_window is w
                  and time.time() < w["until"])
            if ok:
                self.pair_window = None
                save_pair_window(None)
        if ok:
            ws.send({"type": "pair_token", "token": token})
            self.paired_note = time.strftime("approved in the extension at %H:%M:%S")
        ws.close()

    def drop(self):
        if self.mode != "owner":
            return
        with self.lock:
            ws, self.conn = self.conn, None
        if ws:
            ws.close()
        self._push_state()

    def _wait_up(self, secs):
        """A handover (the owner daemon restarting, the extension reconnecting to a new owner) takes a second or
        two: wait for it instead of failing the command."""
        end = time.time() + secs
        while time.time() < end and not self.closed:
            if self.connected():
                return True
            time.sleep(0.1)
        return self.connected()

    def call(self, op, params, timeout=30):
        for attempt in range(3):
            try:
                return self._call(op, params, timeout)
            except _Resend:
                time.sleep(0.2)  # the owner was handing over and didn't run it: send it to the next one
        raise UserError("the daemons sharing the Chrome extension are handing over; try again")

    def _call(self, op, params, timeout=30):
        if not self.connected():
            recent = time.time() - self.last_up < 20 or (self.mode == "relay" and self.link is None)
            if not (recent and self._wait_up(8)):
                why = f" ({self.stopped_by_user})" if self.stopped_by_user else ""
                if self.error and self.mode != "owner":
                    why = f" ({self.error})"
                raise UserError(f"the Chrome extension isn't connected{why}: use --target own, or ask the human to "
                                "open Chrome / press Resume in the extension popup")
        relay = self.mode == "relay"
        conn = self.link if relay else self.conn
        if conn is None:
            raise UserError("lost the connection to the Chrome extension; try again")
        with self.lock:
            self.seq += 1
            mid = self.seq
            slot = self.pending[mid] = {"ev": threading.Event(), "res": None}
        try:
            try:
                conn.send({"type": "cmd", "id": mid, "op": op, "params": params,
                           **({"timeout": timeout} if relay else {})})
            except OSError:
                if relay:
                    raise _Resend()  # never reached the owner
                raise
            if not slot["ev"].wait(timeout + (2 if relay else 0)):
                raise UserError(f"the Chrome extension didn't answer {op} within {timeout:g}s")
        except OSError:
            raise UserError("lost the connection to the Chrome extension")
        finally:
            with self.lock:
                self.pending.pop(mid, None)
        res = slot["res"]
        if res is None:
            if relay:
                raise UserError("the daemon that shares the Chrome extension went away mid-command (it hands over in "
                                "a second or two): try again")
            raise UserError("the Chrome extension disconnected" + (f" ({self.stopped_by_user})"
                                                                   if self.stopped_by_user else ""))
        if not res.get("ok"):
            if res.get("retry"):
                raise _Resend()
            e = UserError(res.get("error") or "extension error")
            e.events = res.get("events")  # (a dialog that stopped the op comes with its event)
            raise e
        return res.get("result"), res.get("events")

    def close(self):
        self.closed = True
        if self.link is not None:
            self.link.close()
        if self.mode == "owner":
            for r in list(self.relays):  # tell the relays first, and turn their late commands back for a moment
                try:
                    r.send({"type": "bye"})
                except OSError:
                    pass
            if self.relays:
                time.sleep(0.3)
            with self.lock:
                ws, self.conn = self.conn, None
            for r in list(self.relays):
                r.close()
            if ws:
                ws.close()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
