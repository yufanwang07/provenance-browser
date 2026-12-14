"""The private browser: a Playwright Chromium with its own persistent profile (headless by default, headed for a
human to sign in once), or any Chrome started with --remote-debugging-port (--cdp)."""
import asyncio, collections, json, os, re, time, urllib.parse, urllib.request

from . import config as cfg
from .actions import (DIALOG_STOPS, PCT_RE, REF_RE, WAITING, Target, answered, covered_msg, dialog_line,
                      refuse_sensitive, scroll_arg)
from .util import UserError, check_files, clip, normalize_url, page_js, page_js_version
from .vision import POINT_RE



# Whether a field takes a date (same test as the chrome target's FIELD_JS probe), its value, and whether it's a plain
# text box (per-key typing and select_text work there; a native date input gets fill).
DATE_PROBE_JS = r"""el => { const s = [el.type, el.name, el.id, el.placeholder, el.getAttribute('aria-label'),
  el.getAttribute('autocomplete'), el.getAttribute('data-testid'),
  typeof el.className === 'string' ? el.className : ''].join(' ');
  return {datey: el.tagName === 'INPUT' && (['date', 'datetime-local', 'month', 'week', 'time'].includes(el.type)
                 || /date|mm\/dd|dd\/mm|yyyy|check.?in|check.?out|arrival|departure/i.test(s)),
          texty: el.tagName === 'INPUT' && ['text', 'search', 'tel', ''].includes(el.type), value: el.value}; }"""


# Pausing an idle tab (no command for cfg.FREEZE s): its requestAnimationFrame loops and playing media stop until the
# next command uses the tab, which resumes them where they were. A headless page is always "visible", so Chromium
# never throttles it by itself, and a WebGL page left open keeps the GPU busy for nobody.
FREEZE_JS = """() => { const w = window; if (w.__pbFrozen) return 0; const q = new Map(); let id = 2e9;
  const media = [...document.querySelectorAll('video,audio')].filter(m => !m.paused); media.forEach(m => m.pause());
  w.__pbFrozen = {raf: w.requestAnimationFrame, caf: w.cancelAnimationFrame, q, media};
  w.requestAnimationFrame = function (cb) { q.set(++id, cb); return id; };
  w.cancelAnimationFrame = function (h) { if (!q.delete(h)) w.__pbFrozen.caf.call(w, h); };
  return 1; }"""
THAW_JS = """() => { const w = window, f = w.__pbFrozen; if (!f) return 0; delete w.__pbFrozen;
  w.requestAnimationFrame = f.raf; w.cancelAnimationFrame = f.caf;
  for (const cb of f.q.values()) f.raf.call(w, cb); f.media.forEach(m => m.play().catch(() => {})); return 1; }"""


class OwnTarget(Target):
    kind = "own"

    def __init__(self, mode, cdp=None):
        super().__init__()
        from playwright.sync_api import sync_playwright
        self.mode, self.cdp_url = mode, cdp
        self.pw = sync_playwright().start()
        self.pages = {}       # id -> Page
        self.page_ids = {}    # id(Page) -> id
        self.next_id = 1
        self.pending_dl = []
        self.saved = []
        self.closed = False
        self.user_browser = bool(cdp)  # --cdp drives a Chrome someone started: treat it as the user's
        self.frozen = set()   # pids whose animation frames / media are paused (idle)
        self.sessions = {}    # pid -> CDPSession
        self.logs = {}        # pid -> {"console": deque, "network": OrderedDict}
        self.expired = {}     # pid -> lines about dialogs dismissed after DIALOG_TIMEOUT, for that tab's next command
        self.call_js = ("([n, a]) => (globalThis.__bpy && globalThis.__bpy.v === %d) ? globalThis.__bpy[n](a) "
                        ": {__missing: 1}" % page_js_version())
        if cdp:
            self.browser = self.pw.chromium.connect_over_cdp(cdp)
            self.ctx = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        else:
            self.browser = None
            os.makedirs(cfg.PROFILE, mode=0o700, exist_ok=True)
            kw = dict(headless=(mode != "headed"), viewport={"width": 1280, "height": 900}, accept_downloads=True,
                      args=["--disable-blink-features=AutomationControlled"],
                      ignore_default_args=["--enable-automation"])
            try:
                self.ctx = self.pw.chromium.launch_persistent_context(cfg.PROFILE, channel="chromium", **kw)
            except Exception as e:  # bundled Chromium missing: fall back to an installed Chrome
                if "Executable doesn't exist" not in str(e):
                    raise
                self.ctx = self.pw.chromium.launch_persistent_context(cfg.PROFILE, channel="chrome", **kw)
        self.ctx.on("page", self._on_page)
        self.ctx.on("close", lambda *_: setattr(self, "closed", True))
        for p in self.ctx.pages:
            self._register(p)
        if not self.pages:
            self._register(self.ctx.new_page())
        self.new_tabs.clear()

    # --- bookkeeping
    def _register(self, page):
        key = id(page)
        if key in self.page_ids:
            return self.page_ids[key]
        pid = self.next_id
        self.next_id += 1
        self.pages[pid], self.page_ids[key] = page, pid
        self.touch(pid)
        logs = self.logs[pid] = {"console": collections.deque(maxlen=300), "network": collections.OrderedDict()}
        page.on("download", lambda d: self.pending_dl.append(d))
        page.on("dialog", lambda d: self._on_dialog(pid, d))
        page.on("close", lambda *_: self._forget(pid))

        def on_console(msg):
            try:
                loc = msg.location or {}
                at = f"{loc.get('url', '')}:{loc.get('lineNumber', 0) + 1}" if loc.get("url") else ""
                logs["console"].append({"level": msg.type, "text": clip(msg.text, 2000), "at": at})
            except Exception:
                pass

        def on_request(req):
            net = logs["network"]
            net[req] = {"method": req.method, "url": req.url, "type": req.resource_type}
            while len(net) > 300:
                net.popitem(last=False)

        def on_response(resp):
            e = logs["network"].get(resp.request)
            if e is not None:
                e["status"] = resp.status

        def on_failed(req):
            e = logs["network"].get(req)
            if e is not None:
                e["failed"] = clip(req.failure or "failed", 60)

        page.on("console", on_console)
        page.on("pageerror", lambda err: logs["console"].append({"level": "error", "text": clip(err, 2000)}))
        page.on("request", on_request)
        page.on("response", on_response)
        page.on("requestfailed", on_failed)
        return pid

    def _on_dialog(self, pid, dlg):
        """A native dialog (runs while the main code waits on a Playwright call). An alert is accepted and reported;
        a confirm/prompt/beforeunload gets this command's --dialog answer, else it waits for `dialog accept|dismiss`:
        the page is frozen until then, so the call in progress is cancelled and the command reports the dialog
        (with a listener, Playwright no longer auto-dismisses; without this the call would hang)."""
        d = {"type": dlg.type, "message": dlg.message, "default": dlg.default_value, "since": time.time()}
        try:
            plan = self.plan
            if d["type"] == "alert" or plan:
                accept = d["type"] == "alert" or plan["accept"]
                text = (plan or {}).get("text")
                if accept and text is None and d["type"] == "prompt":
                    text = d["default"] or ""
                self.dialog_notes.append(dialog_line(d, answered(d, accept, text)))
                self.answer_dialog(pid, {"obj": dlg}, accept, text)
                return
        except BaseException:  # the dialog went away on its own, or the page closed
            return
        self.dialogs[pid] = {**d, "obj": dlg}
        self.dialog_notes.append(dialog_line(d, WAITING))
        for t in asyncio.all_tasks():  # the main code's Playwright calls (not another dialog handler's)
            st = getattr(t, "__pw_stack__", None)
            if st is not None and not t.done() and not any(f.function == "_on_dialog" for f in st):
                t.cancel()

    def answer_dialog(self, pid, d, accept, text):
        dlg = d.get("obj")
        try:
            if not accept:
                dlg.dismiss()
            elif text is not None:
                dlg.accept(text)
            else:
                dlg.accept()
        except DIALOG_STOPS:
            raise
        except Exception as e:
            raise UserError(f"couldn't answer the dialog (it may be gone already): {clip(str(e).split(chr(10))[0], 200)}")

    def expire_dialogs(self):
        """Called by the daemon when idle: dismiss dialogs nobody answered within DIALOG_TIMEOUT."""
        for pid, d in list(self.dialogs.items()):
            if time.time() - d.get("since", 0) >= cfg.DIALOG_TIMEOUT:
                self.dialogs.pop(pid, None)
                self.expired.setdefault(pid, []).append(
                    dialog_line(d, f"dismissed (unanswered for {cfg.DIALOG_TIMEOUT:g}s)"))
                try:
                    self.answer_dialog(pid, d, False, None)
                except BaseException:
                    pass

    def _on_page(self, page):
        self.new_tabs.append(self._register(page))

    def _forget(self, pid):
        page = self.pages.pop(pid, None)
        if page is not None:
            self.page_ids.pop(id(page), None)
        self.sessions.pop(pid, None)
        self.logs.pop(pid, None)
        self.frozen.discard(pid)
        self.forget(pid)

    def live_pids(self):
        return self.pages

    def page(self, tab=None):
        if tab is not None:
            try:
                pid = int(str(tab).strip().removeprefix("tab").strip())
            except ValueError:
                raise UserError(f"--tab takes a tab number from `tabs` (e.g. --tab 3), not {tab!r}")
            if pid not in self.pages:
                raise UserError(f"no tab {tab} (see `tabs`)")
            self.use(pid)
            return pid, self.pages[pid]
        pid = self.my_current()
        if pid is None:  # this session's first tab: an untouched blank tab nobody owns, else a new one
            blank = [p for p in sorted(self.pages) if p not in self.owner and self.pages[p].url == "about:blank"]
            if blank:
                pid = blank[0]
            else:
                pid = self._register(self.ctx.new_page())
                if pid in self.new_tabs:
                    self.new_tabs.remove(pid)
            self.claim(pid)
            self.set_current(pid)
        self.use(pid)
        return pid, self.pages[pid]

    def visible(self):
        return self.mode == "headed"

    def use(self, pid):
        """A command works in this tab: it's not idle, and a paused one runs again."""
        self.touch(pid)
        if pid in self.frozen:
            self.thaw(pid)

    def freeze_idle(self, now=None):
        """Pause the tabs nobody used for cfg.FREEZE seconds (headless private browser only). Paused ones are gone
        over again (a no-op unless the page loaded a new document meanwhile). -> pids newly paused."""
        if not cfg.FREEZE or self.mode == "headed" or self.user_browser or self.closed:
            return []
        now = now or time.time()
        done = []
        for pid, page in list(self.pages.items()):
            if pid in self.dialogs or now - self.seen.setdefault(pid, now) < cfg.FREEZE:
                continue
            try:
                if not page.url.startswith(("http:", "https:", "file:", "data:")):
                    continue
                for fr in page.frames:
                    try:
                        fr.evaluate(FREEZE_JS)
                    except Exception:  # noqa: BLE001 (a frame that went away)
                        pass
            except Exception:  # noqa: BLE001
                continue
            if pid not in self.frozen:
                self.frozen.add(pid)
                done.append(pid)
        return done

    def thaw(self, pid):
        self.frozen.discard(pid)
        page = self.pages.get(pid)
        if page is None:
            return
        for fr in page.frames:
            try:
                fr.evaluate(THAW_JS)
            except Exception:  # noqa: BLE001
                pass

    def drop_tab(self, pid):
        """Close a tab for the reaper (whoever owns it), keeping the browser alive with one blank tab."""
        page = self.pages.get(pid)
        if page is None:
            return
        if len(self.pages) <= 1:
            self._register(self.ctx.new_page())
            self.new_tabs.clear()
        page.close()
        self._forget(pid)

    def pid_for(self, opts):
        return self.page(opts.get("tab"))[0]

    def head(self, pid):
        page = self.pages[pid]
        try:
            title = page.title()
        except Exception:
            title = ""
        return f"tab {pid} · {clip(title or '(no title)', 80)} · {clip(page.url, 160)}"

    def url_of(self, pid):
        return self.pages[pid].url if pid in self.pages else ""

    # --- primitives
    def _fcall(self, frame, fn, arg):
        r = frame.evaluate(self.call_js, [fn, arg])
        if isinstance(r, dict) and r.get("__missing"):
            frame.evaluate(page_js())
            r = frame.evaluate(self.call_js, [fn, arg])
        return r

    def frames_call(self, pid, fn, arg=None):
        out = []
        page = self.pages[pid]
        for i, fr in enumerate(page.frames):
            if fr.is_detached():
                continue
            try:
                out.append((fr, fr.url, i == 0, self._fcall(fr, fn, arg)))
            except Exception:
                continue
        return out

    def frame_call(self, pid, fkey, fn, arg=None):
        if fkey.is_detached():
            raise UserError("that frame is gone: run `snapshot` again")
        return self._fcall(fkey, fn, arg)

    def main_key(self, pid):
        return self.pages[pid].main_frame

    def cdp(self, pid, method, params=None):
        if pid not in self.sessions:
            self.sessions[pid] = self.ctx.new_cdp_session(self.pages[pid])
        return self.sessions[pid].send(method, params or {})

    def main_eval(self, pid, js, timeout=10):
        return self.pages[pid].evaluate(js)

    def settle(self, pid, secs=8.0):
        page = self.pages.get(pid)
        if page is None:
            return
        try:
            page.wait_for_timeout(250)
            page.wait_for_load_state("domcontentloaded", timeout=secs * 1000)
        except Exception:
            pass
        try:
            page.wait_for_load_state("networkidle", timeout=1500)
        except Exception:
            pass

    def get_logs(self, pid, kind, clear):
        logs = self.logs.get(pid) or {"console": [], "network": {}}
        entries = list(logs[kind]) if kind == "console" else list(logs[kind].values())
        if clear:
            logs[kind].clear()
        return entries, ""

    def flush_downloads(self):
        lines = []
        while self.pending_dl:
            lines.append(self._save_download(self.pending_dl.pop(0)))
        return lines

    def _save_download(self, dl):
        os.makedirs(cfg.DOWNLOADS, exist_ok=True)
        name = re.sub(r"[/\\\x00]", "_", dl.suggested_filename or "download") or "download"
        base, ext = os.path.splitext(name)
        path, n = os.path.join(cfg.DOWNLOADS, name), 1
        while os.path.exists(path):
            path, n = os.path.join(cfg.DOWNLOADS, f"{base} ({n}){ext}"), n + 1
        try:
            dl.save_as(path)
        except Exception as e:
            return f"download failed: {clip(e, 200)}"
        self.saved.append(path)
        return f"downloaded: {path} ({os.path.getsize(path)} bytes)"

    def locate(self, pid, page, target):
        target = self.fuzzy(pid, target)
        if REF_RE.fullmatch(target):
            info, desc = self.resolve(pid, target)
            return info["fkey"].locator(f'[data-bref="{info["local"]}"]').first, desc
        if target.startswith("text="):  # same pick as the chrome target: tightest match in any frame
            info, _ = self.target_ref(pid, target)
            return (info["fkey"].locator(f'[data-bref="{info["local"]}"]').first,
                    f'{target} ({info["role"]} "{clip(info["name"], 40)}")')
        loc = page.locator(target)
        if not loc.count():
            raise UserError(f"nothing matches {target!r} (use a ref from `snapshot`, a css selector, or text=...)")
        return loc.first, target

    def mouse_click(self, pid, x, y, button="left", count=1):
        self.pages[pid].mouse.click(x, y, button=button, click_count=count)

    def mouse_move(self, pid, x, y):
        self.pages[pid].mouse.move(x, y)

    def insert_text(self, pid, text):
        self.pages[pid].keyboard.insert_text(text)

    def press_key(self, pid, chord):
        self.pages[pid].keyboard.press(chord)

    def drag_impl(self, pid, a, b, src=None, dst=None):
        m = self.pages[pid].mouse
        m.move(*a)
        m.down()
        m.move(a[0] + 6, a[1] + 6, steps=2)
        m.move(*b, steps=14)
        m.up()

    def covered(self, pid, target, desc, opts):
        """Fail fast (instead of Playwright's 15 s retry) when something lies on top of the element."""
        if opts.get("force") or not REF_RE.fullmatch(target):
            return
        info = self.refs.get((pid, target))
        if not info:
            return
        try:
            p = self.frame_call(pid, info["fkey"], "point", info["local"])
        except Exception:
            return
        if p and p.get("covered"):
            raise UserError(covered_msg(desc, p, self.refs, pid, info["fkey"], info.get("doc")))

    def text_of(self, pid, target):
        target = self.fuzzy(pid, target)
        if REF_RE.fullmatch(target):
            return super().text_of(pid, target)
        loc, _ = self.locate(pid, self.pages[pid], target)
        return loc.evaluate("el => (el.innerText || el.textContent || '').replace(/[ \\t]+/g, ' ')"
                            ".replace(/\\n\\s*\\n+/g, '\\n\\n').trim()")

    # --- commands
    def run(self, cmd, args, opts):
        t = float(opts.get("timeout") or cfg.DEFAULT_TIMEOUT)
        self.ctx.set_default_timeout(t * 1000)
        fn = getattr(self, "cmd_" + cmd.replace("-", "_"), None)
        if fn is None:
            raise UserError(f"unknown command {cmd!r} (run {cfg.PROG} with no args for usage)")
        self.begin(opts)
        self.new_tabs.clear()
        out = self.run_cmd(cmd, fn, args, opts)
        if self.expired:
            try:
                gone = self.expired.pop(self.pid_for(opts), None) if cmd != "open" or not opts.get("new-tab") else None
            except Exception:
                gone = None
            if gone:
                out = "\n".join(gone + [out])
        if self.gone_note:
            out = f"{self.gone_note}\n{out}" if out else self.gone_note
        extra = []
        new = [n for n in self.new_tabs if n in self.pages]
        for n in new:
            if n not in self.owner:
                o = self.new_tab_owner(n, self.opener_of(n))
                if o:
                    self.claim(n, o)
        new = [n for n in new if self.mine(n)]
        if new and cmd not in ("open", "tab", "login"):
            self.set_current(new[-1])
            if new[-1] in self.dialogs:  # its page is frozen on a dialog (already in the output)
                extra.append(f"opened new tab → tab {new[-1]} · {clip(self.pages[new[-1]].url, 160)}")
            else:
                try:
                    self.settle(new[-1], 5)
                    extra.append("opened new tab → " + self.head(new[-1]))
                except DIALOG_STOPS:
                    extra.append(f"opened new tab → tab {new[-1]}")
                    extra += self.dialog_notes
                    self.dialog_notes = []
        extra += self.flush_downloads()
        return "\n".join(x for x in [out, *extra] if x)

    def opener_of(self, pid):
        try:
            op = self.pages[pid].opener()
        except Exception:
            return None
        return self.page_ids.get(id(op)) if op is not None else None

    def cmd_status(self, args, opts):
        mode = f"cdp {self.cdp_url}" if self.cdp_url else self.mode
        pid = self.my_current()
        return (f"own browser running ({mode}), {len(self.pages)} tab(s), current: "
                f"{self.head(pid) if pid else '(none for this session yet)'}\n"
                f"profile: {cfg.PROFILE if not self.cdp_url else '(the attached Chrome)'}\ndownloads: {cfg.DOWNLOADS}")

    def cmd_open(self, args, opts):
        if not args:
            raise UserError("usage: open <url> [--new-tab]")
        url = normalize_url(args[0])
        if opts.get("new-tab") or opts.get("new_tab"):
            page = self.ctx.new_page()
            pid = self._register(page)
            if pid in self.new_tabs:
                self.new_tabs.remove(pid)
            self.claim(pid)
        else:
            pid, page = self.page(opts.get("tab"))
        self.set_current(pid)
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=max(30.0, float(opts.get("timeout") or 0))
                             * 1000)
        except Exception as e:
            msg = str(e).split("\n")[0]
            if "Download is starting" in msg:
                return "that url is a download"
            raise UserError(f"couldn't open {url}: {clip(msg, 300)}")
        self.settle(pid, 5)
        status = f"http status {resp.status}" if resp is not None and resp.status >= 400 else ""
        return self._landed(pid, status, opts)

    def _landed(self, pid, status, opts):
        self.views.pop(pid, None)
        self.quiet(pid, cap=3.0, hold=0.5)
        if opts.get("no-snap") or opts.get("quiet"):
            self.baseline(pid)
            lines = [self.head(pid)] + ([status] if status else [])
            note = self.challenge(pid)
            return "\n".join(lines + ([note] if note else []))
        out = self.update(pid)
        if status:
            out.insert(1, status)
        return "\n".join(out)

    def cmd_tabs(self, args, opts):
        cur = self.my_current()
        return "\n".join(("* " if pid == cur else "  ") + self.head(pid) + self.whose(pid)
                         for pid in sorted(self.pages)) or "no tabs"

    def cmd_tab(self, args, opts):
        if not args:
            return self.cmd_tabs(args, opts)
        pid, page = self.page(args[0])
        if pid in self.owner and not self.mine(pid) and not opts.get("force"):
            raise UserError(f"tab {pid} is another agent session's: work in your own tabs (`open <url> --new-tab`), "
                            "or pass --force if you were asked to take it over")
        self.set_current(pid)
        try:
            page.bring_to_front()
        except Exception:
            pass
        return self.head(pid)

    def cmd_close(self, args, opts):
        pids = self.close_targets(args, opts)
        if pids and len(self.pages) <= len(pids):  # keep the browser alive with one blank, unowned tab
            self._register(self.ctx.new_page())
            self.new_tabs.clear()
        self.closing = True
        try:
            for pid in pids:
                page = self.pages.get(pid)
                if page is not None:
                    page.close()
                self._forget(pid)
        finally:
            self.closing = False
        cur = self.my_current()
        what = f"closed tab {pids[0]}" if len(pids) == 1 else f"closed {len(pids)} tab(s)" + (
            f" ({', '.join(map(str, pids))})" if pids else "")
        return what + (f"; current: {self.head(cur)}" if cur else "; this session has no tabs left")

    def cmd_click(self, args, opts):
        if not args:
            raise UserError('usage: click <ref|css|"text=..."|@x,y>')
        if POINT_RE.fullmatch(args[0].strip()):
            return self.at_point(args, opts, "click")
        pid, page = self.page(opts.get("tab"))
        target = self.fuzzy(pid, args[0])
        loc, desc = self.locate(pid, page, target)
        self.covered(pid, target, desc, opts)
        before = page.url
        try:
            href = "" if opts.get("right") else loc.evaluate(
                "el => { const a = el.closest('a[href]'); return !a || (a.target && a.target !== '_self') "
                "|| a.hasAttribute('download') || /^javascript:/i.test(a.href) ? '' : a.href; }", timeout=2000)
        except Exception:
            href = ""
        self.did = f"clicked {desc}"
        loc.click(button="right" if opts.get("right") else "left", click_count=2 if opts.get("double") else 1,
                  force=bool(opts.get("force")))
        return self.after(pid, before, f"clicked {desc}", opts, href=href)

    def cmd_hover(self, args, opts):
        if not args:
            raise UserError("usage: hover <ref|@x,y>")
        if POINT_RE.fullmatch(args[0].strip()):
            return self.at_point(args, opts, "hover")
        pid, page = self.page(opts.get("tab"))
        loc, desc = self.locate(pid, page, args[0])
        loc.hover()
        return self.after(pid, page.url, f"hovering {desc}", opts)

    def cmd_type(self, args, opts):
        if len(args) < 2:
            raise UserError('usage: type <ref|css> "<text>" [--submit] [--append]')
        if POINT_RE.fullmatch(args[0].strip()):
            return self.at_point(args, opts, "type")
        pid, page = self.page(opts.get("tab"))
        loc, desc = self.locate(pid, page, args[0])
        text = args[1]
        sensitive = loc.evaluate(r"""el => {
          if (el.type === 'password') return 'password';
          const s = [el.name, el.id, el.getAttribute('autocomplete'), el.getAttribute('aria-label'),
                     el.getAttribute('placeholder')].join(' ');
          if (/^cc-/.test(el.getAttribute('autocomplete') || '') ||
              /card.?num|cc.?num|credit.?card|cvv|cvc|\bcsc\b|security.?code|card.?exp|exp.?date/i.test(s))
            return 'payment';
          return ''; }""")
        refuse_sensitive(desc, sensitive, opts)
        before = page.url
        probe = None
        if text and not opts.get("append") and not opts.get("submit"):
            probe = loc.evaluate(DATE_PROBE_JS)
        if opts.get("append"):
            loc.press("End")
            loc.press_sequentially(text)
        elif probe and probe["datey"] and probe["texty"] and len(text) <= 40:
            loc.select_text()
            loc.press_sequentially(text)  # key by key: masked date fields react per keystroke
        else:
            loc.fill(text)
        what = f"typed {len(text)} chars into {desc}"
        if probe and probe["datey"]:
            what += self.commit_date(page, loc, text, probe)
        if opts.get("submit"):
            loc.press("Enter")
            what += " + Enter"
        return self.after(pid, before, what, opts)

    def commit_date(self, page, loc, text, probe):
        """Same as the chrome target: leave the field with a key event, change and Tab so the site's date picker takes
        the typed text; if it puts the old date back, once more with a pause (pickers that apply typed text after a
        debounce), and say so if it still does."""
        old = probe["value"]

        def leave():
            typed = loc.input_value()
            loc.press("End")
            loc.dispatch_event("change")
            if loc.evaluate("el => document.activeElement === el"):
                loc.press("Tab")
            page.wait_for_timeout(300)
            return typed, loc.input_value()

        typed, got = leave()
        if not old or typed == old or got != old:  # (an emptied field is an autocomplete's doing, not a picker's)
            return " (and tabbed out of the field, so the date sticks)"
        if probe["texty"] and len(text) <= 40:
            loc.select_text()
            loc.press_sequentially(text)
        else:
            loc.fill(text)
        page.wait_for_timeout(3500)
        typed, got = leave()
        if got != old:
            return " (the page put the old date back at first; typed again with a pause and it took)"
        return (f"\n!! the page put back {old!r} when the field was left: its date picker didn't take the typed date. "
                "Pick the date in its calendar instead")

    def cmd_press(self, args, opts):
        if not args:
            raise UserError("usage: press <key> [ref]")
        pid, page = self.page(opts.get("tab"))
        before = page.url
        if len(args) > 1:
            loc, desc = self.locate(pid, page, args[1])
            self.did = what = f"pressed {args[0]} on {desc}"
            loc.press(args[0])
        else:
            self.did = what = f"pressed {args[0]}"
            page.keyboard.press(args[0])
        return self.after(pid, before, what, opts)

    def cmd_select(self, args, opts):
        if len(args) < 2:
            raise UserError("usage: select <ref> <value|label>")
        pid, page = self.page(opts.get("tab"))
        loc, desc = self.locate(pid, page, args[0])
        values = args[1:]
        before = page.url
        if not loc.evaluate("e => e.tagName === 'SELECT'"):
            info, desc = self.target_ref(pid, args[0])
            return self.select_custom(pid, info, desc, values, opts)
        try:
            got = loc.select_option(label=values, timeout=3000)
        except Exception:
            got = loc.select_option(values, timeout=3000)
        return self.after(pid, before, f"selected {', '.join(got)} in {desc}", opts)

    def cmd_scroll(self, args, opts):
        pid, page = self.page(opts.get("tab"))
        where = args[0] if args else "down"
        px = int(opts.get("px") or 0)
        if opts.get("until"):
            what = self.scroll_until(pid, str(opts["until"]), opts, "up" if where == "up" else "down")
            return "\n".join([what] + self.update(pid))
        if where in ("down", "up", "top", "bottom") or PCT_RE.fullmatch(where):
            y, h = self.frame_call(pid, page.main_frame, "scroll", scroll_arg(where, px))
        else:
            loc, desc = self.locate(pid, page, where)
            loc.scroll_into_view_if_needed()
            y, h = page.evaluate("[Math.round(scrollY), Math.max(0, document.documentElement.scrollHeight - innerHeight)]")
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
        pid, page = self.page(opts.get("tab"))
        loc, desc = self.locate(pid, page, args[0])
        is_file = loc.evaluate("el => el.tagName === 'INPUT' && el.type === 'file'")
        if is_file:
            loc.set_input_files(files)
        else:  # a button that opens a file chooser
            with page.expect_file_chooser() as fc:
                loc.click()
            fc.value.set_files(files)
        return f"attached {', '.join(os.path.basename(f) for f in files)} to {desc}"

    def cmd_wait(self, args, opts):
        if not args:
            raise UserError('usage: wait <ms|css|"text=...">')
        pid, page = self.page(opts.get("tab"))
        what = args[0].strip()
        t = float(opts.get("timeout") or cfg.DEFAULT_TIMEOUT) * 1000
        if re.fullmatch(r"\d+(\.\d+)?", what):
            ms = min(float(what), 120000)
            if opts.get("fixed"):
                page.wait_for_timeout(ms)
                return f"waited {ms:g} ms"
            took = self.quiet(pid, cap=ms / 1000, hold=0.6)
            return (f"waited {took:.1f}s (page settled; a fixed wait is rarely needed: `wait text=...` waits for "
                    "something specific, --fixed sleeps the whole time)" if took < ms / 1000 - 0.05 else
                    f"waited {ms:g} ms (the page was still changing)")
        try:
            if what.startswith("text="):
                page.get_by_text(what[5:].strip('"'), exact=False).first.wait_for(timeout=t)
            elif re.search(r"[#.\[\]>:=]", what) or re.fullmatch(r"[a-z][a-z0-9-]*", what):
                page.locator(what).first.wait_for(timeout=t)
            else:
                page.get_by_text(what, exact=False).first.wait_for(timeout=t)
        except Exception as e:
            if "Timeout" in type(e).__name__ or "Timeout" in str(e):
                raise UserError(f"still not there after {t / 1000:g}s: {what}")
            raise
        return f"found {what}"

    def cmd_eval(self, args, opts):
        if not args:
            raise UserError('usage: eval "<js>"')
        pid, page = self.page(opts.get("tab"))
        js = args[0]
        try:
            val = page.evaluate(js)
        except Exception as e:
            if "SyntaxError" in str(e) or "Illegal return" in str(e):
                try:
                    val = page.evaluate(f"(() => {{ {js} }})()")  # statements with a `return`
                except Exception as e2:
                    raise UserError("js error: " + clip(str(e2).split("\n")[0], 400))
            else:
                raise UserError("js error: " + clip(str(e).split("\n")[0], 400))
        out = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, default=str)
        return clip(out, int(opts.get("max") or 6000))

    def _nav(self, opts, how):
        pid, page = self.page(opts.get("tab"))
        getattr(page, how)(wait_until="domcontentloaded")
        self.settle(pid, 5)
        return self._landed(pid, "", opts)

    def cmd_back(self, args, opts):
        return self._nav(opts, "go_back")

    def cmd_forward(self, args, opts):
        return self._nav(opts, "go_forward")

    def cmd_reload(self, args, opts):
        return self._nav(opts, "reload")

    def cmd_download(self, args, opts):
        if not args:
            raise UserError("usage: download <ref|url>")
        pid, page = self.page(opts.get("tab"))
        target = args[0]
        if re.match(r"^https?://", target):
            resp = self.ctx.request.get(target, timeout=120000)
            if not resp.ok:
                raise UserError(f"http {resp.status} for {target}")
            name = re.sub(r"[?#].*", "", target.rstrip("/").rsplit("/", 1)[-1]) or "download"
            cd = resp.headers.get("content-disposition", "")
            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd)
            if m:
                name = os.path.basename(urllib.request.unquote(m.group(1)))
            os.makedirs(cfg.DOWNLOADS, exist_ok=True)
            path = os.path.join(cfg.DOWNLOADS, re.sub(r"[/\\\x00]", "_", name))
            with open(path, "wb") as f:
                f.write(resp.body())
            self.saved.append(path)
            return f"downloaded: {path} ({os.path.getsize(path)} bytes)"
        loc, desc = self.locate(pid, page, target)
        with page.expect_download(timeout=max(30.0, float(opts.get("timeout") or 0)) * 1000) as d:
            loc.click()
        if d.value in self.pending_dl:
            self.pending_dl.remove(d.value)
        return self._save_download(d.value)

    def cmd_downloads(self, args, opts):
        files = sorted((os.path.join(cfg.DOWNLOADS, f) for f in os.listdir(cfg.DOWNLOADS)), key=os.path.getmtime) \
            if os.path.isdir(cfg.DOWNLOADS) else []
        return "\n".join(files[-20:]) or f"no downloads yet ({cfg.DOWNLOADS})"

    def cmd_cookies(self, args, opts):
        sub = args[0] if args else "list"
        if sub == "list" or (sub not in ("export", "import") and len(args) == 1):  # `cookies example.com` lists too
            domain = (args[1] if sub == "list" and len(args) > 1 else "" if sub == "list" else sub).lstrip(".").lower()
            if not domain:
                pid, page = self.page(opts.get("tab"))
                domain = (urllib.parse.urlsplit(page.url).hostname or "").lower()
            cookies = [c for c in self.ctx.cookies() if not domain or c["domain"].lstrip(".").lower() == domain
                       or c["domain"].lstrip(".").lower().endswith("." + domain)
                       or domain.endswith("." + c["domain"].lstrip(".").lower())]
            if not cookies:
                return f"no cookies for {domain or 'any site'} in this (own) browser"
            lines = [f"{len(cookies)} cookies for {domain or 'every site'} (this private browser's own, HttpOnly "
                     "included):"]
            for c in cookies:
                flags = [f for f, on in (("HttpOnly", c.get("httpOnly")), ("Secure", c.get("secure"))) if on]
                if c.get("sameSite"):
                    flags.append(f"SameSite={c['sameSite']}")
                lines.append(f"{c['name']}={clip(c['value'], 300)}  ({c['domain']}{c.get('path', '')}"
                             + (", " + ", ".join(flags) if flags else "") + ")")
            return "\n".join(lines)
        if sub == "export":
            domain = (args[1] if len(args) > 1 else "").lstrip(".").lower()
            cookies = [c for c in self.ctx.cookies()
                       if not domain or c["domain"].lstrip(".").lower() == domain
                       or c["domain"].lstrip(".").lower().endswith("." + domain)]
            path = os.path.abspath(os.path.expanduser(opts.get("file") or os.path.join(
                cfg.HOME, f"cookies-{domain or 'all'}.json")))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(cookies, f, indent=1)
            return f"exported {len(cookies)} cookies to {path}"
        if sub == "import":
            if len(args) < 2:
                raise UserError("usage: cookies import <file>")
            with open(os.path.abspath(os.path.expanduser(args[1]))) as f:
                cookies = json.load(f)
            if isinstance(cookies, dict):
                cookies = cookies.get("cookies", [])
            keep = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
            cookies = [{k: c[k] for k in keep if k in c} for c in cookies]
            self.ctx.add_cookies(cookies)
            return f"imported {len(cookies)} cookies"
        raise UserError("usage: cookies [list] [domain] | cookies export [domain] [--file F] | cookies import <file>")

    def cmd_login(self, args, opts):
        if not args:
            raise UserError("usage: login <url>")
        out = self.cmd_open(args, {**opts, "new-tab": True, "no-snap": True})
        pid, page = self.page(None)
        try:
            page.bring_to_front()
        except Exception:
            pass
        return f"{out}\nlogin tab: {pid}"

    def close(self):
        try:
            if self.cdp_url:
                self.pw.stop()  # just disconnect; never close the user's own Chrome
                return
            self.ctx.close()
        except Exception:
            pass
        try:
            self.pw.stop()
        except Exception:
            pass
