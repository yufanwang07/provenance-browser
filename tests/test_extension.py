"""End-to-end tests for the chrome target: Playwright launches Chromium with the unpacked Provenance Browser Bridge
(extension/) loaded, the extension pairs with a daemon over the localhost websocket, and commands run in the
extension's own tab group against a local http.server page.
Run: python3 -m unittest tests.test_extension -v   (temp state folder, ports 18799/18797)"""
import json, os, re, shutil, socket, subprocess, sys, tempfile, time, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_e2e import PAGES, TOOL, Quiet, clean_env, png_bytes  # noqa: E402

import functools, http.server, threading  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXT = os.path.join(ROOT, "src", "provenance_browser", "extension")
EXT_ID = "ebbjnbjjpokmglkojecfbcimhonelopi"
PORT = 18799

EXTRA = {
    "user.html": "<!doctype html><title>User Tab</title><h1>the human's own tab</h1>",
    "console2.html": """<!doctype html><title>Console2</title><button onclick="console.error('clicked error')">Log it</button>
<button onclick="fetch('/nope.json')">Fetch it</button>""",
}



def ref_in(snap, pattern):
    """Ref of the element matching `pattern` (like 'button "Click me"'), whether it's on its own line
    (`e5 button "Click me"`, or a +/~ diff line) or inside a folded run (`… · e5 button Click me · …`)."""
    m = re.search(r"^(?:[+~] )?((?:f\d+)?e\d+) " + pattern, snap, re.M)
    if m:
        return m.group(1)
    p = re.fullmatch(r'(\w+) "(.+)"', pattern)
    if p:
        role = "" if p.group(1) in ("link", "clickable") else p.group(1) + " "
        m = re.search(r"(?:^|· )((?:f\d+)?e\d+) " + role + p.group(2) + r"(?= ·| →| \[|$)", snap, re.M)
        if m:
            return m.group(1)
    return None

class ChromeExtension(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.site = tempfile.mkdtemp(prefix="pb_site_")
        for name, body in {**PAGES, **EXTRA}.items():
            with open(os.path.join(cls.site, name), "w") as f:
                f.write(body)
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=cls.site))
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.home = tempfile.mkdtemp(prefix="pb_home_")
        cls.env = clean_env(PROVENANCE_BROWSER_HOME=cls.home, PROVENANCE_BROWSER_IDLE="300",
                            PROVENANCE_BROWSER_EXT_PORT=str(PORT))
        out = subprocess.run([sys.executable, *TOOL, "pair"], env=cls.env, capture_output=True, text=True).stdout
        cls.token = re.search(r"token[^:]*: (\S+)", out).group(1)
        cls.profile = tempfile.mkdtemp(prefix="pb_chrome_")
        cls.pw = sync_playwright().start()
        cls.ctx = cls.pw.chromium.launch_persistent_context(
            cls.profile, channel="chromium", headless=True, viewport={"width": 1200, "height": 800},
            args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"])
        sw = cls.ctx.service_workers[0] if cls.ctx.service_workers else cls.ctx.wait_for_event("serviceworker")
        cls.sw = sw
        assert EXT_ID in sw.url, sw.url
        sw.evaluate(f"chrome.storage.local.set({{token: {json.dumps(cls.token)}, port: {PORT}}})")
        # the human's own tab, outside the agent group
        cls.user_page = cls.ctx.pages[0] if cls.ctx.pages else cls.ctx.new_page()
        cls.user_page.goto(cls.base + "/user.html")

    @classmethod
    def tearDownClass(cls):
        subprocess.run([sys.executable, *TOOL, "stop"], env=cls.env, capture_output=True, timeout=60)
        try:
            cls.ctx.close()
            cls.pw.stop()
        except Exception:
            pass
        cls.httpd.shutdown()
        for d in (cls.site, cls.home, cls.profile):
            shutil.rmtree(d, ignore_errors=True)

    def b(self, *args, ok=True):
        r = subprocess.run([sys.executable, *TOOL, "--target", "chrome", *args], env=self.env, capture_output=True,
                           text=True, timeout=120)
        if ok:
            self.assertEqual(r.returncode, 0, f"{args} failed:\n{r.stdout}\n{r.stderr}")
        return r.stdout + r.stderr

    def ref(self, snap, pattern):
        r = ref_in(snap, pattern)
        self.assertTrue(r, f"no element matching {pattern!r} in:\n{snap}")
        return r

    def test_01_open_in_group_and_snapshot(self):
        out = self.b("open", self.base + "/index.html")
        self.assertIn("Test Home", out)
        self.assertRegex(out, r'e\d+ textbox "Search box"')
        self.assertRegex(out, r'e\d+ textbox:password "Password" \[password\]')
        tabs = self.b("tabs")
        self.assertIn("Test Home", tabs)
        self.assertNotIn("User Tab", tabs)  # the human's tab isn't the agent's
        groups = self.sw.evaluate("chrome.tabGroups.query({title: 'Provenance'}).then(g => g.length)")
        self.assertEqual(groups, 1)
        status = subprocess.run([sys.executable, *TOOL, "status"], env=self.env, capture_output=True, text=True).stdout
        self.assertIn("user's Chrome via extension", status)
        self.assertIn("default target: chrome", status)

    def test_02_click_type_select_diff(self):
        self.b("open", self.base + "/index.html")
        snap = self.b("snapshot")
        out = self.b("click", self.ref(snap, 'button "Click me"'))
        self.assertIn("+ text: clicked!", out)
        out = self.b("type", self.ref(snap, 'textbox "Search box"'), "hello world", "--submit")
        self.assertIn("sent:hello world", out)
        self.assertIn("sent:hello world", self.b("text", "#out"))
        out = self.b("select", self.ref(snap, 'combobox "Color"'), "Green")
        self.assertIn("selected g", out)
        self.assertEqual(self.b("eval", "document.getElementById('color').value").strip(), "g")
        self.b("click", "text=Click me")
        self.assertIn("Second Page", self.b("click", "text=Go second"))
        self.assertIn("Test Home", self.b("back"))

    def test_02b_find_targets_grep_and_link_wait(self):
        self.b("open", self.base + "/article.html", "--no-snap")
        g = self.b("text", "--grep", "elevation")
        self.assertIn("5,895 m", g)
        self.assertNotIn("Filler sentence", g)
        self.b("open", self.base + "/index.html", "--no-snap")
        out = self.b("batch", "type 'find=search box' 'yo' --submit", "click 'find=go second link'")
        self.assertIn('(textbox "Search box")', out)
        self.assertIn("→ tab", out)
        self.assertIn("Second Page", out)
        self.b("open", self.base + "/check.html", "--no-snap")
        out = self.b("batch", "check 'find=agree terms'", "check 'find=newsletter'")
        self.assertIn("checked e", out)
        self.assertIn("already checked", out)
        self.assertEqual(self.b("eval", "[c1.checked, c2.checked]").strip(), "[true, true]")

    def test_03_guards(self):
        out = self.b("open", self.base + "/index.html")
        self.assertIn("in that tab of their Chrome", out)  # the user's Chrome: they sign in right there
        self.assertNotIn("--target chrome", out)
        self.assertIn("opened in the user's own Chrome", self.b("login", self.base + "/index.html"))
        snap = self.b("snapshot")
        out = self.b("type", self.ref(snap, r'textbox:password "Password"'), "hunter2", ok=False)
        self.assertIn("password field", out)
        self.assertEqual(self.b("eval", "document.getElementById('pw').value").strip(), "")
        self.assertIn("refused", self.b("open", "chrome://settings", ok=False))
        self.assertIn("refused", self.b("open", f"chrome-extension://{EXT_ID}/popup.html", ok=False))
        self.assertIn("CAPTCHA", self.b("open", self.base + "/captcha.html"))
        self.assertIn("own browser only", self.b("cookies", "export", ok=False))

    def test_04_screenshots(self):
        self.b("open", self.base + "/index.html")
        # ensure the user's tab stays active and no tab activation happens while capturing a background agent tab
        before = self.sw.evaluate("""async () => {
            globalThis.__activated = [];
            globalThis.__onAct = info => globalThis.__activated.push(info.tabId);
            chrome.tabs.onActivated.addListener(globalThis.__onAct);
            const tabs = await chrome.tabs.query({active: true});
            return tabs.map(t => ({id: t.id, url: t.url}));
        }""")
        try:
            out = self.b("screenshot")
            m = re.search(r"^(\S+\.jpg) \((\d+)x(\d+) jpeg, ~\d+ image tokens\)", out)
            self.assertTrue(m, out)
            self.assertLessEqual(max(int(m.group(2)), int(m.group(3))), 1024)
            self.assertIn("(200x100 jpeg", self.b("screenshot", "--region", "0,0,200,100"))
            self.assertRegex(self.b("screenshot", "--marks", "--scale", "0.5"), r"\d+ refs marked")
            self.assertEqual(self.b("eval", "document.querySelectorAll('[data-bpy-ui=marks]').length").strip(), "0")
        finally:
            after = self.sw.evaluate("""async () => {
                chrome.tabs.onActivated.removeListener(globalThis.__onAct);
                const tabs = await chrome.tabs.query({active: true});
                return {activated: globalThis.__activated, active: tabs.map(t => ({id: t.id, url: t.url}))};
            }""")
        self.assertEqual(after["activated"], [], f"screenshot flipped tab focus: {after}")
        self.assertEqual(after["active"], before)

    def test_05_find_batch_upload(self):
        self.b("open", self.base + "/long.html")
        hits = self.b("find", "button 150")
        ref = self.ref(hits, 'button "Button 150"')
        self.assertIn("clicked", self.b("click", ref))
        self.b("open", self.base + "/index.html")
        box = self.ref(self.b("snapshot"), 'textbox "Search box"')
        out = self.b("batch", f"type {box} 'hi there' --submit", "click 'text=Click me'")
        self.assertIn("2. clicked text=Click me", out)
        self.assertIn("+ text: clicked!", out)
        path = os.path.join(self.home, "pic.png")
        with open(path, "wb") as f:
            f.write(png_bytes())
        snap = self.b("snapshot", "--all")
        self.b("upload", self.ref(snap, 'file "Attachment"'), path)
        self.assertIn("file:pic.png", self.b("text", "#out"))

    def test_06_console_network(self):
        self.b("open", self.base + "/console2.html")
        self.b("console")  # starts capturing
        snap = self.b("snapshot")
        self.b("click", self.ref(snap, 'button "Log it"'))
        self.b("click", self.ref(snap, 'button "Fetch it"'))
        time.sleep(0.5)
        self.assertIn("[error] clicked error", self.b("console", "--errors"))
        self.assertRegex(self.b("network", "--failed"), r"GET 404 \w+ \S*/nope.json")

    def test_07_popup_tab_joins_group(self):
        self.b("open", self.base + "/index.html")
        snap = self.b("snapshot")
        out = self.b("click", self.ref(snap, 'link "Popup second"'))
        self.assertIn("opened new tab", out)
        self.assertIn("Second Page", self.b("tabs"))
        self.b("close")

    def test_08_wrong_token_and_origin_refused(self):
        s = socket.create_connection(("127.0.0.1", PORT))
        s.sendall(b"GET /ext HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
                  b"Origin: https://evil.example\r\n\r\n")
        self.assertIn(b"403", s.recv(100))
        s.close()
        self.sw.evaluate("chrome.storage.local.set({token: 'wrong-token'})")
        time.sleep(1.5)
        st = self.sw.evaluate("new Promise(r => chrome.runtime.onMessage.hasListeners() && "
                              "chrome.storage.local.get('token').then(() => r(true)))")
        self.assertTrue(st)
        out = subprocess.run([sys.executable, *TOOL, "status"], env=self.env, capture_output=True, text=True).stdout
        self.assertIn("chrome extension: not connected", out)
        self.sw.evaluate(f"chrome.storage.local.set({{token: {json.dumps(self.token)}}})")
        end = time.time() + 15
        while time.time() < end:
            out = subprocess.run([sys.executable, *TOOL, "status"], env=self.env, capture_output=True,
                                 text=True).stdout
            if "user's Chrome via extension" in out:
                break
            time.sleep(0.5)
        self.assertIn("user's Chrome via extension", out)

    def test_09_hard_page(self):
        out = self.b("open", self.base + "/hard.html")
        si, sb = self.ref(out, 'textbox "Shadow input"'), self.ref(out, 'button "Shadow go"')
        self.assertIn("shadow:yo", self.b("batch", f"type {si} yo", f"click {sb}"))
        self.assertRegex(out, r"vision \(canvas 300x150 isn't in the text.*\): \S+\.jpg \(\d+x\d+ jpeg")
        card = self.ref(out, 'draggable "Card A"')
        self.assertIn('now under "Right"', self.b("drag", card, "text=Right"))  # HTML5 drag-and-drop by events
        self.assertIn("dropped in c2", self.b("text", "#log"))
        x, y = json.loads(self.b("eval", "(() => { const r = document.querySelector('.q1').getBoundingClientRect(); "
                                         "return [r.x + r.width / 2, r.y + r.height / 2]; })()"))
        self.assertIn("button", self.b("click", f"@{x:.0f},{y:.0f}", "--css"))
        self.assertIn("alpha icon", self.b("text", "#log"))
        out = self.b("open", self.base + "/overlay.html")
        err = self.b("click", self.ref(out, 'button "Do it"'), ok=False)
        self.assertRegex(err, r'covered by div#ov .*its controls: e\d+ button "Got it"')

    def test_10_cross_origin_frame_click_is_trusted(self):
        port = self.httpd.server_address[1]
        with open(os.path.join(self.site, "inner.html"), "w") as f:
            f.write("""<!doctype html><form onsubmit="event.preventDefault(); out.textContent = 'sent:' + q.value">
<input id=q aria-label=Query><button>Send</button></form><button onclick="out.textContent = 'trusted:' + event.isTrusted"
>Trusted check</button><p id=out>-</p>""")
        with open(os.path.join(self.site, "outer.html"), "w") as f:  # localhost vs 127.0.0.1: another origin
            f.write(f"""<!doctype html><title>Outer</title><div style="height:1500px">tall</div>
<iframe src="http://localhost:{port}/inner.html" width=400 height=200></iframe>""")
        self.b("open", self.base + "/outer.html")
        out = self.b("click", "text=Trusted check")  # below the fold, in a cross-origin frame
        self.assertRegex(out, r"clicked text=Trusted check \(f\d+e\d+ ")
        self.assertNotIn("page event", out)
        self.assertIn("trusted:true", out)  # a real mouse click, translated through the frame
        self.assertIn("hovering", self.b("hover", "text=Trusted check"))  # hover goes through the frame too
        snap = self.b("snapshot", "--all")
        q, send = self.ref(snap, 'textbox "Query"'), self.ref(snap, 'button "Send"')
        out = self.b("batch", f"type {q} hello", f"click {send}")
        self.assertIn("sent:hello", out)

    def test_11_custom_select_modal_scroll_list(self):
        out = self.b("open", self.base + "/combo.html")
        out = self.b("select", self.ref(out, 'combobox "Pick a size"'), "Medium")  # trusted mousedown opens it
        self.assertIn('selected "Medium"', out)
        self.assertIn("size:Medium", self.b("text", "#out"))
        self.assertIn('modal "Really delete?" is open', self.b("click", "text=Delete"))
        self.assertNotIn("Background thing", self.b("snapshot"))
        self.b("open", self.base + "/virtual.html")
        out = self.b("scroll", "--until", "Person 900", "--timeout", "90")
        self.assertIn('until "Person 900": found', out)

    def test_12_calls_sent_together_run_together(self):
        """Calls an agent sends in one turn (separate CLI processes, or MCP tool calls on one server) on different
        tabs overlap; two on the same tab take turns."""
        a = re.search(r"tab (\d+)", self.b("open", self.base + "/index.html", "--new-tab")).group(1)
        b = re.search(r"tab (\d+)", self.b("open", self.base + "/second.html", "--new-tab")).group(1)
        slow = "new Promise(r => setTimeout(() => r(location.pathname), 1500))"

        def together(*calls):
            out, ths = [None] * len(calls), []
            for i, c in enumerate(calls):
                ths.append(threading.Thread(target=lambda i=i, c=c: out.__setitem__(i, self.b(*c))))
            t0 = time.time()
            for th in ths:
                th.start()
            for th in ths:
                th.join()
            return time.time() - t0, out

        secs, out = together(("eval", slow, "--tab", a), ("eval", slow, "--tab", b))
        self.assertEqual([o.strip() for o in out], ["/index.html", "/second.html"])
        self.assertLess(secs, 2.7, "two tabs' evals didn't overlap")
        secs, out = together(("eval", slow, "--tab", a), ("eval", slow, "--tab", a))
        self.assertGreater(secs, 2.9, "two evals on one tab overlapped")
        # actions with diffs, side by side
        snap_a = self.b("snapshot", "--tab", a)
        secs, out = together(("click", self.ref(snap_a, 'button "Click me"'), "--tab", a),
                             ("text", "--tab", b), ("find", "Search", "--tab", a))
        self.assertIn("+ text: clicked!", out[0])
        self.assertIn("You made it", out[1])
        # MCP: tool calls written back to back are answered as each finishes
        p = subprocess.Popen([sys.executable, *TOOL, "mcp"], env=self.env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        try:
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}) + "\n")
            p.stdin.flush()
            p.stdout.readline()
            t0 = time.time()
            for i, tab in ((1, a), (2, b)):
                p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
                    "name": "browser", "arguments": {"cmd": f"--target chrome --tab {tab} eval '{slow}'"}}}) + "\n")
            p.stdin.flush()
            got = {}
            for _ in range(2):
                r = json.loads(p.stdout.readline())
                got[r["id"]] = r["result"]["content"][0]["text"].strip()
            self.assertLess(time.time() - t0, 2.7, "MCP calls didn't overlap")
            self.assertEqual(got, {1: "/index.html", 2: "/second.html"})
        finally:
            p.stdin.close()
            p.wait(30)
        self.b("close", a)
        self.b("close", b)

    def test_13_blank_tabs_and_new_tabs_land(self):
        """A blank tab says so instead of Chrome's permission error; tabs opened together are each on their page when
        `open --new-tab` returns, so a script sent to them right after works."""
        out = self.b("open", "about:blank", "--new-tab")
        blank = re.search(r"tab (\d+)", out).group(1)
        self.assertIn(f"open <url> --tab {blank}", out)
        out = self.b("eval", "1+1", "--tab", blank, ok=False)
        self.assertIn(f"tab {blank} is blank (about:blank)", out)
        self.assertNotIn("manifest", out)
        self.assertIn("--tab takes a tab number from `tabs`", self.b("eval", "1", "--tab", "tt0111161", ok=False))
        outs = [None] * 4

        def opener(i):
            outs[i] = self.b("open", f"{self.base}/second.html?n={i}", "--new-tab", "--no-snap")
        ths = [threading.Thread(target=opener, args=(i,)) for i in range(4)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        tabs = [re.search(r"tab (\d+)", o).group(1) for o in outs]
        for i, t in enumerate(tabs):
            self.assertEqual(self.b("eval", "location.search", "--tab", t).strip(), f"?n={i}")
        for t in tabs + [blank]:
            self.b("close", t)


    def test_14_date_fields_stick_or_say_so(self):
        """A typed date is checked after leaving the field: kept, kept after a retry with a pause (a picker that
        applies typed text on a debounce), or reported as put back."""
        self.b("open", self.base + "/dates.html", "--no-snap")
        self.assertIn("so the date sticks", self.b("type", "#d0", "05/01/2027"))
        self.assertIn("typed again with a pause and it took", self.b("type", "#d1", "05/31/2027"))
        self.assertIn("!! the page put back '12/08/2026'", self.b("type", "#d2", "06/30/2027"))
        self.assertEqual(json.loads(self.b("eval", "[d0.value, d1.value, d2.value]")),
                         ["05/01/2027", "05/31/2027", "12/08/2026"])

    def test_15_new_tab_stays_its_openers_while_another_session_lists_tabs(self):
        """With commands side by side, another session's `tabs` can see a new tab before `open --new-tab` returns;
        the tab is still the opener's, so its `close --all` closes it (the ph4 bench runs left 18 tabs behind)."""
        stop = threading.Event()

        def lister():
            while not stop.is_set():
                self.b("--session", "pb-other", "tabs", ok=False)
        th = threading.Thread(target=lister)
        th.start()
        try:
            for i in range(6):
                self.b("--session", "pb-opener", "open", f"{self.base}/second.html?o={i}", "--new-tab", "--no-snap")
        finally:
            stop.set()
            th.join()
        self.assertIn("closed 6 tab(s)", self.b("--session", "pb-opener", "close", "--all"))

    def test_16_native_dialogs(self):
        self.ctx.on("dialog", lambda d: None)  # keep this Playwright from auto-dismissing them: the extension answers
        self.b("open", self.base + "/dialogs.html")
        out = self.b("click", "text=Delete")
        self.assertIn("dialog confirm: 'Delete all demo data?' -> waiting", out)
        self.assertIn("still open", self.b("snapshot", ok=False))
        out = self.b("dialog", "accept")
        self.assertIn("-> accepted", out)
        self.assertIn("deleted", self.b("text", "#out"))
        self.assertIn("'Your name?' (default 'anon') -> waiting", self.b("click", "text=Name"))
        self.b("dialog", "accept", "Ada")
        self.assertIn("hi Ada", self.b("text", "#out"))
        self.assertIn("dialog alert: 'Saved!' -> accepted", self.b("click", "text=Alert"))
        self.assertIn("after alert", self.b("text", "#out"))
        out = self.b("click", "text=Both", "--dialog", "accept:42")
        self.assertIn("dialog prompt: 'Code?' -> accepted with '42'", out)
        self.assertIn("code 42", self.b("text", "#out"))
        out = self.b("batch", "click text=Late", "dialog dismiss", "text #out")
        self.assertIn("'Later?' -> dismissed", out)
        self.assertIn("later no", out)


def ws_frame(obj):
    """A masked client->server websocket text frame."""
    data = json.dumps(obj).encode()
    mask = os.urandom(4)
    head = bytes([0x81]) + (bytes([0x80 | len(data)]) if len(data) < 126 else bytes([0x80 | 126]) +
                            len(data).to_bytes(2, "big"))
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))



class Pairing(unittest.TestCase):
    """`setup chrome`: the extension (no token) gets the token only after Approve on its own page, once."""
    PORT = 18797

    def test_zero_paste_pairing(self):
        from playwright.sync_api import sync_playwright
        home, profile = tempfile.mkdtemp(prefix="pb_home_"), tempfile.mkdtemp(prefix="pb_chrome_")
        env = clean_env(PROVENANCE_BROWSER_HOME=home, PROVENANCE_BROWSER_IDLE="120",
                        PROVENANCE_BROWSER_EXT_PORT=str(self.PORT))
        pw = sync_playwright().start()
        ctx = pw.chromium.launch_persistent_context(profile, channel="chromium", headless=True,
                                                    args=[f"--disable-extensions-except={EXT}",
                                                          f"--load-extension={EXT}"])
        try:
            sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
            sw.evaluate(f"chrome.storage.local.set({{port: {self.PORT}}})")
            out = subprocess.run([sys.executable, *TOOL, "setup", "chrome", "--no-open", "--no-wait", "--wait", "90"], env=env,
                                 capture_output=True, text=True, timeout=60).stdout
            code = re.search(r"check the code is (\d{4})", out).group(1)
            self.assertIn("Load unpacked", out)
            page, end = None, time.time() + 30
            while time.time() < end and page is None:  # the extension opens its approval page by itself
                page = next((p for p in ctx.pages if p.url.endswith("popup.html#pair")), None)
                sw.evaluate("0")  # lets Playwright process its events (new pages)
                time.sleep(0.3)
            self.assertIsNotNone(page, "no approval tab opened")
            page.wait_for_function(f"document.getElementById('code').textContent === '{code}'", timeout=10000)
            page.click("#approve")
            st, end = "", time.time() + 20
            while time.time() < end and "user's Chrome via extension" not in st:
                st = subprocess.run([sys.executable, *TOOL, "status"], env=env, capture_output=True, text=True).stdout
                time.sleep(0.5)
            self.assertIn("user's Chrome via extension", st)
            tok = json.load(open(os.path.join(home, "pair.json")))["token"]
            self.assertEqual(sw.evaluate("chrome.storage.local.get('token').then(c => c.token)"), tok)
            # the window was one-time: another client asking to pair now is turned away
            s = socket.create_connection(("127.0.0.1", self.PORT))
            s.sendall(b"GET /ext HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
                      b"Origin: chrome-extension://" + EXT_ID.encode() + b"\r\n\r\n")
            s.settimeout(5)
            self.assertIn(b"101", s.recv(200))
            s.sendall(ws_frame({"type": "hello", "cnonce": "x", "pair": True}))
            reply = s.recv(500)
            self.assertIn(b"denied", reply)
            self.assertNotIn(tok.encode(), reply)
            s.close()
        finally:
            subprocess.run([sys.executable, *TOOL, "stop"], env=env, capture_output=True, timeout=60)
            try:
                ctx.close()
                pw.stop()
            except Exception:
                pass
            shutil.rmtree(home, ignore_errors=True)
            shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
