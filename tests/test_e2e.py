"""End-to-end tests against a tiny local http.server (no internet needed), own (Playwright) target, through the
real CLI (`python -m provenance_browser`). Run: python3 -m unittest tests.test_e2e -v   (temp state folder)"""
import functools, http.server, json, os, re, shutil, struct, subprocess, sys, tempfile, threading, time, unittest
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
TOOL = ["-c", "import sys; sys.path.insert(0, %r); from provenance_browser.cli import main; sys.exit(main(sys.argv[1:]))"
        % SRC]


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PROVENANCE_BROWSER_", "BROWSER_PY_"))}
    env.update(extra)
    if "PROVENANCE_BROWSER_HOME" in env:  # the machine-wide tab owner map too stays inside the test's folder
        env.setdefault("PROVENANCE_BROWSER_SHARED_DIR", env["PROVENANCE_BROWSER_HOME"])
    return env

PAGES = {
    "index.html": """<!doctype html><title>Test Home</title>
<h1>Hello tests</h1>
<form id="f" onsubmit="event.preventDefault(); document.getElementById('out').textContent = 'sent:' + q.value">
  <label for="q">Search box</label><input id="q" name="q">
  <select id="color" aria-label="Color"><option value="r">Red</option><option value="g">Green</option></select>
  <input type="file" id="up" aria-label="Attachment"
         onchange="document.getElementById('out').textContent = 'file:' + this.files[0].name">
  <input type="password" id="pw" aria-label="Password">
  <button type="submit">Send it</button>
</form>
<button onclick="document.getElementById('out').textContent = 'clicked!'">Click me</button>
<a href="/second.html">Go second</a>
<a href="/second.html" target="_blank">Popup second</a>
<a href="/file.txt" download>Get file</a>
<div id="out">idle</div>
<script>setTimeout(() => { const p = document.createElement('p'); p.id = 'late'; p.textContent = 'Late arrival';
document.body.appendChild(p); }, 700);</script>""",
    "second.html": "<!doctype html><title>Second Page</title><h1>Second</h1><p>You made it.</p>",
    "captcha.html": """<!doctype html><title>Just a moment...</title>
<p>Checking if the site connection is secure</p><div class="cf-turnstile" data-sitekey="x"></div>""",
    "file.txt": "hello download\n",
    "long.html": "<!doctype html><title>Long</title><h1>Long page</h1>" + "".join(
        f"<h2>Section {i}</h2>" + "".join(f"<button>Button {i * 10 + j}</button><br>" for j in range(10))
        for i in range(20)),
    "article.html": """<!doctype html><title>Peak</title><main><h1>Peak</h1>
<table><tr><th>Elevation</th><td>5,895 m</td></tr><tr><th>Range</th><td>Rift</td></tr></table>
<p>""" + "Filler sentence about nothing. " * 80 + """</p><p>Its summit elevation was surveyed in 2008.</p>
<ul><li><a href="/wiki/Alpha">Alpha</a></li><li><a href="/wiki/Beta">Beta</a></li><li><a href="/wiki/Gamma">Gamma</a></li>
<li><a href="/wiki/Delta">Delta</a></li><li><a href="/other/x1">Epsilon</a></li></ul></main>""",
    "check.html": """<!doctype html><title>Prefs</title><label><input type=checkbox id=c1> Agree to terms</label>
<input type=checkbox id=c2 checked> Newsletter<br><div role=switch aria-checked=false tabindex=0 aria-label="Dark mode"
onclick="this.setAttribute('aria-checked', this.getAttribute('aria-checked') !== 'true')">dark</div>""",
    "console.html": """<!doctype html><title>Console</title><p>logs</p>
<script>console.log('hello log'); console.error('boom error'); fetch('/missing.json');</script>""",
    # what text-only control tends to miss: shadow DOM, script-only clickables, icon buttons, drag-and-drop, canvas
    "hard.html": """<!doctype html><meta charset="utf-8"><title>Hard</title><h1>Hard page</h1><x-box></x-box>
<div id=dd style="cursor:pointer;width:140px">Pick fruit ▾</div>
<div id=menu hidden><div class=o style="cursor:pointer">Apple</div><div class=o style="cursor:pointer">Pear</div></div>
<table><tr><td>Alpha row</td><td><button class=q1><svg width=16 height=16><path d="M0 0h16v16H0z"/></svg></button></td>
</tr><tr><td>Beta row</td><td><button class=q2 data-icon="trash"><svg width=16 height=16><circle cx=8 cy=8 r=8 /></svg>
</button></td></tr></table>
<div style="display:flex;gap:20px"><div id=c1 style="width:150px;min-height:70px;background:#eee"><h3>Left</h3>
<div draggable=true id=card style="background:#fff">Card A</div></div>
<div id=c2 style="width:150px;min-height:70px;background:#eee"><h3>Right</h3></div></div>
<canvas id=cv width=300 height=150></canvas><div id=log>idle</div>
<script>customElements.define('x-box', class extends HTMLElement { constructor() { super();
  const r = this.attachShadow({mode: 'open'});
  r.innerHTML = '<input id=si placeholder="Shadow input"><button id=sb>Shadow go</button>';
  r.getElementById('sb').onclick = () => { log.textContent = 'shadow:' + r.getElementById('si').value; }; } });
dd.addEventListener('click', () => { menu.hidden = !menu.hidden; });
document.querySelectorAll('.o').forEach(o => o.addEventListener('click', () => {
  log.textContent = 'fruit:' + o.textContent; menu.hidden = true; }));
document.querySelector('.q1').onclick = () => { log.textContent = 'alpha icon'; };
card.addEventListener('dragstart', e => e.dataTransfer.setData('text/plain', 'card'));
for (const c of [c1, c2]) { c.addEventListener('dragover', e => e.preventDefault());
  c.addEventListener('drop', e => { e.preventDefault(); c.appendChild(card); log.textContent = 'dropped in ' + c.id; }); }
const g = cv.getContext('2d'); g.fillStyle = '#c00'; g.fillRect(10, 10, 200, 100);</script>""",
    "feed.html": """<!doctype html><title>Feed</title><h1>Feed</h1><div id=f></div><p id=more>Loading…</p>
<script>let n = 0; function add() { for (let i = 0; i < 10 && n < 100; i++, n++) { const d = document.createElement('p');
  d.style.height = '60px'; d.textContent = n === 77 ? 'Needle item' : 'Item ' + n; f.appendChild(d); }
  if (n >= 100) more.textContent = 'The end'; }
add(); new IntersectionObserver(es => { if (es[0].isIntersecting) setTimeout(add, 150); }).observe(more);</script>""",
    "cards.html": """<!doctype html><title>Cards</title><style>.c{display:flex;gap:8px;border:1px solid #ccc;margin:4px;
width:300px;padding:6px}.h{cursor:grab;width:14px;height:14px;background:#999}</style><div id=ls>""" + "".join(
        f"<div class=c><span class=h></span><span>Card {n}</span></div>" for n in "CABD") + """</div>
<div><button><svg width=10 height=10><path d="M0 5h10"/></svg></button><span>3</span><button><svg width=10 height=10>
<path d="M5 0v10M0 5h10"/></svg></button></div>
<script>let d = null;
ls.addEventListener('pointerdown', e => { if (e.target.closest('.h')) { e.preventDefault(); d = e.target.closest('.c'); } });
document.addEventListener('pointermove', e => { if (!d) return; let b = null;
  for (const c of [...ls.children].filter(c => c !== d)) { const r = c.getBoundingClientRect();
    if (e.clientY < r.top + r.height / 2) { b = c; break; } } ls.insertBefore(d, b); });
document.addEventListener('pointerup', () => { d = null; });</script>""",
    "virtual.html": """<!doctype html><title>Virtual</title><div id=vp style="height:300px;width:400px;overflow-y:auto">
<div id=sp style="position:relative;height:68000px"></div></div><script>
function draw() { const a = Math.floor(vp.scrollTop / 34); sp.innerHTML = '';
  for (let i = a; i < a + 12 && i < 2000; i++) sp.insertAdjacentHTML('beforeend',
    `<div style="position:absolute;top:${i * 34}px">Person ${i} <button>Grant</button></div>`); }
let t; vp.addEventListener('scroll', () => { clearTimeout(t); t = setTimeout(draw, 60); }); draw();</script>""",
    "frames.html": """<!doctype html><title>Frames</title><h1>Host</h1><p>Order <b>ORD-42</b> shipped</p>
<canvas id=cv width=200 height=100></canvas><script>const x = cv.getContext('2d'); x.fillStyle = '#d62728';
x.fillRect(0, 0, 100, 100); x.fillStyle = '#1f77b4'; x.fillRect(100, 0, 100, 100);</script>
<iframe srcdoc="<div id=dd onclick=&quot;ls.hidden=false&quot;>Choose ▾</div><div id=ls hidden>
<div onclick=&quot;dd.textContent=this.textContent&quot;>Too big</div><div onclick=&quot;dd.textContent=this.textContent&quot;>
Too small</div></div><button>Go</button>" width=300 height=150></iframe>""",
    # custom dropdowns: a shadow-DOM combobox that opens on click, a filterable input combobox (aria-controls);
    # modals: an aria-modal dialog and a <dialog> opened with showModal()
    "combo.html": """<!doctype html><meta charset="utf-8"><title>Combo</title><h1>Order</h1><x-pick></x-pick>
<label for=ci>City</label><input id=ci role=combobox aria-controls=cl aria-expanded=false autocomplete=off>
<ul id=cl role=listbox hidden></ul><p id=out>none</p>
<button onclick="md.hidden=false">Delete</button><button>Background thing</button>
<div id=md hidden><div role=dialog aria-modal=true aria-label="Really delete?"><p>This can't be undone.</p>
<button onclick="out.textContent='deleted';md.hidden=true">Yes, delete</button><button onclick="md.hidden=true">Keep</button>
</div></div><dialog id=dl><h2>Native box</h2><button onclick="dl.close()">Close box</button></dialog>
<button onclick="dl.showModal()">Open box</button>
<script>
customElements.define('x-pick', class extends HTMLElement { connectedCallback() {
  const r = this.attachShadow({mode: 'open'});
  r.innerHTML = '<div class=f role=combobox tabindex=0 style="cursor:pointer;border:1px solid #888;width:200px">Pick a size</div>' +
    '<div role=listbox hidden></div>';
  const f = r.querySelector('.f'), lb = r.querySelector('[role=listbox]');
  f.addEventListener('mousedown', () => { lb.hidden = !lb.hidden;
    lb.innerHTML = lb.hidden ? '' : ['Small', 'Medium', 'Large', 'Extra Large'].map(x => `<div role=option>${x}</div>`).join(''); });
  lb.onclick = e => { const o = e.target.closest('[role=option]'); if (!o) return; f.textContent = o.textContent;
    lb.hidden = true; document.getElementById('out').textContent = 'size:' + o.textContent; };
}});
const CITIES = ['Paris, France', 'Paris, Texas', 'Portland, Oregon', 'Portland, Maine'];
ci.oninput = () => setTimeout(() => { const q = ci.value.toLowerCase();
  cl.innerHTML = CITIES.filter(c => c.toLowerCase().startsWith(q)).map(c => `<li role=option>${c}</li>`).join('');
  cl.hidden = !q; }, 150);
cl.onclick = e => { const o = e.target.closest('[role=option]'); if (!o) return; ci.value = o.textContent; cl.hidden = true;
  out.textContent = 'city:' + o.textContent; };
</script>""",
    # date fields: d0 takes typed text, d1 only 1 s after the last keyup (and puts the old date back when left
    # sooner, like the AKC event search's picker), d2 never
    "dates.html": """<!doctype html><title>Dates</title>
<label>From <input id=d0 placeholder="MM/DD/YYYY" value="12/08/2026"></label>
<label>To <input id=d1 placeholder="MM/DD/YYYY" value="12/08/2026"></label>
<label>Until <input id=d2 placeholder="MM/DD/YYYY" value="12/08/2026"></label>
<script>let applied = d1.value, t;
d1.addEventListener('keyup', () => { clearTimeout(t); t = setTimeout(() => applied = d1.value, 1000); });
d1.addEventListener('blur', () => setTimeout(() => d1.value = applied, 30));
d2.addEventListener('blur', () => setTimeout(() => d2.value = '12/08/2026', 30));</script>""",
    # native dialogs: confirm, prompt, alert, a confirm then a prompt, and one that opens after the click returned
    "dialogs.html": """<!doctype html><title>Dialogs</title>
<button onclick="out.textContent = confirm('Delete all demo data?') ? 'deleted' : 'kept'">Delete</button>
<button onclick="const n = prompt('Your name?', 'anon'); out.textContent = n === null ? 'no name' : 'hi ' + n">Name</button>
<button onclick="alert('Saved!'); out.textContent = 'after alert'">Alert</button>
<button onclick="if (confirm('Sure?')) { const n = prompt('Code?'); out.textContent = 'code ' + n }">Both</button>
<button onclick="setTimeout(() => { out.textContent = confirm('Later?') ? 'later yes' : 'later no' }, 300)">Late</button>
<div id=out>idle</div>""",
    "overlay.html": """<!doctype html><title>Overlay</title><button onclick="out.textContent='did it'">Do it</button>
<div id=out>idle</div><div id=ov style="position:fixed;inset:0;background:#0007;display:flex;align-items:center;
justify-content:center"><div style="background:#fff;padding:20px"><p>Cookies?</p>
<button onclick="ov.remove()">Got it</button></div></div>""",
}


def png_bytes():
    raw = b"\x00\xff\x00\x00"
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))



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

class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class BrowserTool(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = tempfile.mkdtemp(prefix="pb_site_")
        for name, body in PAGES.items():
            with open(os.path.join(cls.site, name), "w") as f:
                f.write(body)
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=cls.site))
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.home = tempfile.mkdtemp(prefix="pb_home_")
        cls.env = clean_env(PROVENANCE_BROWSER_HOME=cls.home, PROVENANCE_BROWSER_IDLE="300",
                            PROVENANCE_BROWSER_EXT_PORT="0")

    @classmethod
    def tearDownClass(cls):
        subprocess.run([sys.executable, *TOOL, "stop"], env=cls.env, capture_output=True, timeout=60)
        cls.httpd.shutdown()
        shutil.rmtree(cls.site, ignore_errors=True)
        shutil.rmtree(cls.home, ignore_errors=True)

    def b(self, *args, ok=True, env=None):
        r = subprocess.run([sys.executable, *TOOL, *args], env=env or self.env, capture_output=True, text=True,
                           timeout=120)
        if ok:
            self.assertEqual(r.returncode, 0, f"{args} failed:\n{r.stdout}\n{r.stderr}")
        return r.stdout + r.stderr

    def state(self, home=None):
        with open(os.path.join(home or self.home, "daemon.json")) as f:
            return json.load(f)

    def ref(self, snap, pattern):
        r = ref_in(snap, pattern)
        self.assertTrue(r, f"no element matching {pattern!r} in:\n{snap}")
        return r

    def test_01_open_snapshot_and_daemon_reuse(self):
        out = self.b("open", self.base + "/index.html")
        self.assertIn("Test Home", out)
        pid = self.state()["pid"]
        snap = self.b("snapshot")
        self.assertIn("# Hello tests", snap)
        self.assertRegex(snap, r'e\d+ textbox "Search box"')
        self.assertRegex(snap, r'e\d+ combobox "Color" = "Red" options: Red \| Green')
        self.assertRegex(snap, r'e\d+ textbox:password "Password" \[password\]')
        self.assertRegex(snap, r'e\d+ (link "Go second"|Go second) → /second.html')
        # refs are stable across snapshots of the same page
        self.assertEqual(self.ref(snap, 'button "Click me"'), self.ref(self.b("snapshot"), 'button "Click me"'))
        self.assertEqual(self.state()["pid"], pid, "separate CLI calls should share one daemon")

    def test_02_click_type_select(self):
        self.b("open", self.base + "/index.html")
        snap = self.b("snapshot")
        self.b("click", self.ref(snap, 'button "Click me"'))
        self.assertIn("clicked!", self.b("text", "#out"))
        self.b("type", self.ref(snap, 'textbox "Search box"'), "hello world", "--submit")
        self.assertIn("sent:hello world", self.b("text", "#out"))
        out = self.b("select", self.ref(snap, 'combobox "Color"'), "Green")
        self.assertIn("selected g", out)
        self.assertEqual(self.b("eval", "document.getElementById('color').value").strip(), "g")
        page = self.b("text")
        self.assertIn("Green ▾", page)  # a dropdown reads as its current choice, not its option list
        self.assertNotIn("Red", page)
        self.b("click", "text=Click me")  # text= and css targets work too
        self.b("click", "#f button")

    def test_03_password_refused_without_confirmation(self):
        out = self.b("open", self.base + "/index.html")
        self.assertIn("--target chrome open", out)  # own browser + password field: go to the user's Chrome
        self.assertNotIn("login http", out)
        snap = self.b("snapshot")
        out = self.b("type", self.ref(snap, r'textbox:password "Password"'), "hunter2", ok=False)
        self.assertIn("password field", out)
        self.assertEqual(self.b("eval", "document.getElementById('pw').value").strip(), "")

    def test_04_upload(self):
        self.b("open", self.base + "/index.html")
        snap = self.b("snapshot")
        path = os.path.join(self.home, "pic.png")
        with open(path, "wb") as f:
            f.write(png_bytes())
        self.b("upload", self.ref(snap, 'file "Attachment"'), path)
        self.assertIn("file:pic.png", self.b("text", "#out"))

    def test_05_screenshot(self):
        self.b("open", self.base + "/index.html")
        out = self.b("screenshot").strip().splitlines()[-1]
        path = out.split(" (")[0]
        self.assertTrue(path.endswith(".jpg") and os.path.getsize(path) > 1000, out)
        with open(path, "rb") as f:
            self.assertEqual(f.read(2), b"\xff\xd8")
        self.assertRegex(out, r"\(1024x720 jpeg, ~\d+ image tokens\) shot#\d+")  # 1280x900 viewport capped at 1024
        full = os.path.join(self.home, "full.png")
        self.assertTrue(self.b("screenshot", full, "--full").startswith(full + " ("))
        with open(full, "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")

    def test_06_tabs_popup_close(self):
        self.b("open", self.base + "/index.html")
        out = self.b("open", self.base + "/second.html", "--new-tab")
        self.assertIn("Second Page", out)
        tabs = self.b("tabs")
        self.assertRegex(tabs, r"\* tab \d+ · Second Page")
        first = re.search(r"tab (\d+) · Test Home", tabs).group(1)
        self.assertIn("Test Home", self.b("tab", first))
        snap = self.b("snapshot")
        out = self.b("click", self.ref(snap, 'link "Popup second"'))
        self.assertIn("opened new tab", out)
        self.assertIn("Second Page", self.b("text"))
        n = len(self.b("tabs").strip().splitlines())
        self.b("close")
        self.assertEqual(len(self.b("tabs").strip().splitlines()), n - 1)
        self.b("tab", first)
        self.assertIn("Second Page", self.b("click", "text=Go second"))
        self.assertIn("Test Home", self.b("back"))

    def test_07_wait_and_download_and_cookies(self):
        self.b("open", self.base + "/index.html")
        self.assertIn("found", self.b("wait", "#late"))
        self.assertIn("found", self.b("wait", "text=Late arrival"))
        self.b("wait", "#never-there", "--timeout", "1", ok=False)
        snap = self.b("snapshot")
        out = self.b("download", self.ref(snap, 'link "Get file"'))
        path = re.search(r"downloaded: (.+?) \(", out).group(1)
        with open(path) as f:
            self.assertEqual(f.read(), "hello download\n")
        self.b("eval", "document.cookie = 'k=v; path=/'")
        out = self.b("cookies", "export", "127.0.0.1")
        cfile = re.search(r"to (\S+\.json)", out).group(1)
        with open(cfile) as f:
            self.assertTrue(any(c["name"] == "k" for c in json.load(f)))
        self.assertIn("imported", self.b("cookies", "import", cfile))
        self.b("eval", "document.cookie = 'vis=1; path=/'")
        self.assertRegex(self.b("cookies"), r"(?m)^vis=1  \(127\.0\.0\.1/")
        self.assertNotIn("secret", out)

    def test_08_captcha_flagged(self):
        out = self.b("open", self.base + "/captcha.html")
        self.assertIn("CAPTCHA", out)
        self.assertIn("ask the human", self.b("snapshot"))

    def test_09_stale_and_unknown_refs(self):
        self.b("open", self.base + "/index.html")
        out = self.b("click", "e999", ok=False)
        self.assertIn("unknown ref", out)


    def test_10_viewport_snapshot_and_find(self):
        out = self.b("open", self.base + "/long.html")
        self.assertIn("# Long page", out)
        self.assertRegex(out, r"\[\d+ of 200 elements · scrolled 0% · \d+ below")
        self.assertNotIn("Button 150", out)  # only what's in view
        full = self.b("snapshot", "--all")
        self.assertTrue(ref_in(full, 'button "Button 150"'), full)
        hits = self.b("find", "button 150")
        ref = self.ref(hits, 'button "Button 150"')
        self.assertIn("(below)", hits.splitlines()[0])
        self.assertIn("clicked", self.b("click", ref))

    def test_11_diff_after_actions(self):
        self.b("open", self.base + "/index.html")
        snap = self.b("snapshot")
        out = self.b("click", self.ref(snap, 'button "Click me"'))
        self.assertIn("+ text: clicked!", out)
        self.assertLess(len(out.splitlines()), 5, out)  # changes only, not the whole page again
        out = self.b("type", self.ref(snap, 'textbox "Search box"'), "abc")
        self.assertRegex(out, r'~ e\d+ textbox "Search box" = "abc"')
        self.assertIn("(nothing changed in view)", self.b("snapshot", "--diff"))
        out = self.b("click", "text=Go second")
        self.assertIn("→ tab", out)
        self.assertIn("# Second", out)  # a new page gets the full view
        out = self.b("click", "text=Go second", "--quiet", ok=False)  # failed action: one line + a marked crop
        self.assertEqual(out.count("\n"), 2, out)
        self.assertRegex(out.splitlines()[1], r"^vision \(that didn't work\): \S+\.jpg \(\d+x\d+ jpeg")
        self.assertEqual(self.b("click", "text=Go second", "--vision", "off", ok=False).count("\n"), 1)

    def test_12_batch(self):
        self.b("open", self.base + "/index.html")
        snap = self.b("snapshot")
        box = self.ref(snap, 'textbox "Search box"')
        out = self.b("batch", f"type {box} 'hi there' --submit", "click text=Click me")
        self.assertRegex(out, r"^1\. typed 8 chars into e\d+ .*\+ Enter", )
        self.assertIn("2. clicked text=Click me", out)
        self.assertIn("now:", out)
        self.assertIn("+ text: clicked!", out)
        out = self.b("batch", json.dumps([["click", "e999"], ["click", "text=Click me"]]), ok=False)
        self.assertIn("1. click FAILED: unknown ref e999", out)
        self.assertIn("1 step(s) not run", out)

    def test_13_screenshot_scale_region_marks(self):
        self.b("open", self.base + "/index.html")
        h = int(self.b("eval", "innerHeight").strip())
        self.assertRegex(self.b("screenshot", "--scale", "0.5"), rf"\(640x({h // 2}|{(h + 1) // 2}) jpeg")
        self.assertIn("(200x100 jpeg", self.b("screenshot", "--region", "0,0,200,100"))
        out = self.b("screenshot", "--marks", "--scale", "0.5")
        self.assertRegex(out, r"\d+ refs marked")
        self.assertEqual(self.b("eval", "document.querySelectorAll('[data-bpy-ui]').length").strip(), "0")

    def test_14_console_network(self):
        self.b("open", self.base + "/console.html")
        self.b("wait", "500")
        out = self.b("console")
        self.assertIn("[log] hello log", out)
        self.assertIn("[error] boom error", out)
        self.assertNotIn("hello log", self.b("console", "--errors"))
        net = self.b("network", "--failed")
        self.assertRegex(net, r"GET 404 fetch \S*/missing.json")
        self.b("console", "--clear")
        self.assertIn("no console messages", self.b("console"))

    def test_15_stale_ref_after_navigation(self):
        self.b("open", self.base + "/index.html")
        ref = self.ref(self.b("snapshot"), 'button "Click me"')
        self.b("open", self.base + "/second.html")
        self.assertIn("stale", self.b("click", ref, ok=False))

    def test_16_grep_find_targets_and_folding(self):
        out = self.b("open", self.base + "/article.html")
        # a run of plain links folds onto one line; hrefs that just repeat the name are dropped
        self.assertIn("e", out)
        line = [ln for ln in out.splitlines() if "Alpha" in ln][0]
        self.assertIn(" · ", line)
        self.assertNotIn("/wiki/Alpha", line)
        self.assertIn("Epsilon → /other/x1", line)
        g = self.b("text", "--grep", "elevation")
        self.assertIn("Elevation 5,895 m", g.replace("\t", " "))
        self.assertIn("summit elevation was surveyed", g)
        self.assertNotIn("Filler sentence", g)
        self.assertLess(len(g), 400, g)
        self.assertIn("no lines with", self.b("text", "--grep", "zebra"))
        # find= picks the one clear best match; an action can run without a prior snapshot
        self.b("open", self.base + "/index.html", "--no-snap")
        out = self.b("batch", "type 'find=search box' 'hello' --submit", "click 'find=click me button'")
        self.assertIn('typed 5 chars into e', out)
        self.assertIn('(textbox "Search box")', out)
        self.assertIn('clicked e', out)
        self.assertIn("clicked!", self.b("text", "--grep", "clicked"))
        self.assertIn("nothing matches", self.b("click", "find=zebra unicorn", ok=False))
        # apostrophes inside a batch step; text= prefers the interactive element over prose that contains the words
        out = self.b("batch", "click text=Click me", "wait text=clicked!", "type e1 don't")
        self.assertIn('clicked text=Click me (button "Click me")', out)
        self.assertIn("found text=clicked!", out)
        self.assertIn("typed 5 chars", out)

    def test_16b_check_uncheck_idempotent(self):
        self.b("open", self.base + "/check.html", "--no-snap")
        out = self.b("batch", "check 'find=agree terms'", "check 'find=newsletter'", "check 'find=dark mode'")
        self.assertIn('checked e', out)
        self.assertIn('(checkbox "Newsletter") was already checked', out)
        self.assertEqual(self.b("eval", "[c1.checked, c2.checked, document.querySelector('[role=switch]')"
                                        ".getAttribute('aria-checked')]").strip(), '[true, true, "true"]')
        self.assertIn("unchecked e", self.b("uncheck", "find=newsletter"))
        self.assertIn("already unchecked", self.b("uncheck", "find=newsletter"))
        self.assertIn("isn't a checkbox", self.b("check", "body", ok=False))

    def test_17_compact_help(self):
        short = self.b()
        self.assertLess(len(short), 2000)
        self.assertIn("find=", short)
        self.assertIn("help all", short)
        self.assertIn("cookies export", self.b("help", "all"))

    def test_20_hard_page(self):
        out = self.b("open", self.base + "/hard.html")
        si, sb = self.ref(out, 'textbox "Shadow input"'), self.ref(out, 'button "Shadow go"')  # inside a shadow root
        self.assertIn("shadow:hi", self.b("batch", f"type {si} hi", f"click {sb}"))
        dd = self.ref(out, 'clickable "Pick fruit ▾"')  # script-only click handler, found by cursor: pointer
        self.assertRegex(self.b("click", dd), r"\+ e\d+ clickable \"Apple\"|Apple · ")
        self.b("click", "text=Pear")
        self.assertIn("fruit:Pear", self.b("text", "#log"))
        self.assertIn('selected "Apple"', self.b("select", dd, "Apple"))  # plain-div dropdown: opens it, clicks
        self.assertIn("fruit:Apple", self.b("text", "#log"))
        self.assertRegex(out, r"e\d+ button \(no name, in: Alpha row\)")  # unnamed icon button: its row's text
        self.assertRegex(out, r'e\d+ button "?trash \(icon\)')            # named from data-icon
        m = re.search(r"vision \(canvas 300x150 isn't in the text.*?\): (\S+\.jpg) \((\d+)x(\d+) jpeg", out)
        self.assertTrue(m, out)
        self.assertTrue(os.path.getsize(m.group(1)) > 500)
        self.assertLessEqual(max(int(m.group(2)), int(m.group(3))), 640)
        self.assertNotIn("vision (canvas", self.b("snapshot"))  # offered once per page, not on every look
        card = self.ref(out, 'draggable "Card A"')
        self.assertIn('now under "Right", was "Left"', self.b("drag", card, "text=Right"))
        self.assertIn("dropped in c2", self.b("text", "#log"))
        find = self.b("find", "zebra unicorn")
        self.assertIn("no element matches", find)
        self.assertRegex(find, r"vision \(no element matches\): \S+\.jpg")
        self.assertNotIn("vision", self.b("find", "zebra unicorn", "--vision", "off"))

    def test_21_click_at_point(self):
        self.b("open", self.base + "/index.html")
        x, y = json.loads(self.b("eval", "(() => { const r = [...document.querySelectorAll('button')].find(b => "
                                         "b.textContent === 'Click me').getBoundingClientRect(); "
                                         "return [r.x + r.width / 2, r.y + r.height / 2]; })()"))
        out = self.b("click", f"@{x:.0f},{y:.0f}", "--css")
        self.assertRegex(out, r'clicked @\d+,\d+ \(e\d+ button "Click me"\)')
        self.assertIn("clicked!", self.b("text", "#out"))
        self.b("reload")
        shot = self.b("screenshot", "--region", "0,0,640,450", "--scale", "0.5")  # @x,y = pixels of that picture
        self.assertIn("(320x225 jpeg", shot)
        self.b("click", f"@{x * 0.5:.0f},{y * 0.5:.0f}")
        self.assertIn("clicked!", self.b("text", "#out"))

    def test_22_scroll_until_and_covered(self):
        self.b("open", self.base + "/feed.html")
        out = self.b("scroll", "--until", "Needle item")
        self.assertRegex(out, r'scrolled down \d+x until "Needle item": found')
        self.assertIn("Needle item", self.b("text", "--grep", "needle"))
        out = self.b("scroll", "--until", "nonexistent words", "--timeout", "8")
        self.assertIn("isn't on the page", out)
        out = self.b("open", self.base + "/overlay.html")
        do = self.ref(out, 'button "Do it"')
        err = self.b("click", do, ok=False)
        self.assertRegex(err, r'is covered by div#ov .*its controls: (e\d+) button "Got it"')
        self.assertRegex(err, r"vision \(that didn't work\): \S+\.jpg")
        got = re.search(r'its controls: (e\d+) button "Got it"', err).group(1)
        self.b("click", got)
        self.b("click", do)
        self.assertIn("did it", self.b("text", "#out"))


    def test_23_drag_handles_and_list_order(self):
        out = self.b("open", self.base + "/cards.html")
        self.assertIn("draggable (in: Card C)", out)  # cursor: grab handles get refs, named by their card
        self.assertIn('button (no name, right of "3")', out)  # icon-only stepper: which side of the value
        self.assertNotIn("vision (", out)  # paired icons and drag handles read fine as text
        a, b = re.search(r"(e\d+) draggable \(in: Card A\)", out).group(1), re.search(
            r"(e\d+) draggable \(in: Card C\)", out).group(1)
        out = self.b("drag", a, b)  # onto an item above: takes its place
        self.assertIn("order now: 1. Card A · 2. Card C · 3. Card B · 4. Card D", out)
        self.assertNotIn("vision (", out)

    def test_24_scroll_inside_a_list(self):
        self.b("open", self.base + "/virtual.html")
        out = self.b("scroll", "down")
        self.assertRegex(out, r"scrolled down: [1-9]\d*% down|scrolled down: 0% down")
        self.assertIn("Grant (in: Person", out)  # same-named buttons say which row they're in
        out = self.b("scroll", "50%")
        self.assertIn("scrolled 50%: 50% down", out)
        self.b("scroll", "top")
        out = self.b("scroll", "--until", "Person 1500", "--timeout", "90")
        self.assertIn('until "Person 1500": found in "Person 1500 Grant"', out)  # the matching row
        seen = json.loads(self.b("eval", "window.__seen = new Set(); new MutationObserver(() => sp.querySelectorAll("
                                         "'div').forEach(d => __seen.add(d.textContent))).observe(sp, {childList: "
                                         "true}); 0") or "0")
        self.assertEqual(seen, 0)
        out = self.b("scroll", "up", "--until", "Person  1300\nGrant", "--timeout", "90")  # whitespace-insensitive
        self.assertIn("scrolled up", out)
        self.assertIn('found in "Person 1300 Grant"', out)
        rows = set(re.findall(r"Person (\d+)", self.b("eval", "[...__seen].join(',')")))
        self.assertTrue({str(i) for i in range(1301, 1490)} <= rows, "skipped rows on the way up")

    def test_26_custom_select_and_modal_scope(self):
        out = self.b("open", self.base + "/combo.html")
        size = self.ref(out, 'combobox "Pick a size"')
        out = self.b("select", size, "Large")
        self.assertIn('selected "Large"', out)  # exact match wins over "Extra Large"
        self.assertIn("size:Large", self.b("text", "#out"))
        err = self.b("select", size, "Huge", ok=False)
        self.assertIn("no option matching", err)
        self.assertIn("Extra Large", err)
        self.assertNotIn("vision (", err)
        out = self.b("select", "#ci", "Portland, Maine")  # filterable: types, waits for options, clicks
        self.assertIn('selected "Portland, Maine"', out)
        self.assertIn("city:Portland, Maine", self.b("text", "#out"))
        out = self.b("click", "text=Delete")
        self.assertIn('modal "Really delete?" is open', out)
        snap = self.b("snapshot")
        self.assertIn('button "Yes, delete"', snap)
        self.assertNotIn("Background thing", snap)
        self.assertIn("Background thing", self.b("snapshot", "--background"))
        out = self.b("click", self.ref(snap, 'button "Keep"'))
        self.assertNotIn("Background thing", out)  # the page behind wasn't gone, so it isn't re-listed
        out = self.b("click", "text=Open box")
        self.assertIn('modal "Native box" is open', out)
        self.assertNotIn("Background thing", self.b("snapshot"))

    def test_25_text_in_frames_canvas_pixel_view(self):
        out = self.b("open", self.base + "/frames.html")
        self.assertIn("text: Order ORD-42 shipped", out)  # small page: its texts come along
        shot = re.search(r"shot#\d+", out)
        self.assertIn('selected "Too big"', self.b("select", "text=Choose", "Too big"))  # a dropdown in a frame
        out = self.b("click", "text=Too small")  # a plain div in a frame, by its text
        self.assertIn('clicked text=Too small (clickable "Too small")', out)
        self.assertRegex(out, r'~ f\d+e\d+ clickable "Too small"')
        out = self.b("click", "@150,50", "--css")
        self.assertNotRegex(out, r"\) on \w+ #")  # not on the canvas: no pixel note
        box = json.loads(self.b("eval", "JSON.stringify(cv.getBoundingClientRect())").strip())
        out = self.b("click", f"@{box['x'] + 50},{box['y'] + 50}", "--css")
        self.assertIn("on red #d62728", out)
        out = self.b("screenshot", "--region", "0,0,200,100")
        h = re.search(r"shot#\d+", out).group(0)
        out = self.b("view", h)
        self.assertRegex(out, r"\.jpg \(\d+x\d+ jpeg, ~\d+ image tokens\) " + h + "$")
        self.assertIn("no shot#999", self.b("view", "shot#999", ok=False))
        del shot


    def test_27_date_fields_stick_or_say_so(self):
        """A typed date is checked after leaving the field: kept, kept after a retry with a pause (a picker that
        applies typed text on a debounce), or reported as put back."""
        self.b("open", self.base + "/dates.html", "--no-snap")
        self.assertIn("so the date sticks", self.b("type", "#d0", "05/01/2027"))
        self.assertIn("typed again with a pause and it took", self.b("type", "#d1", "05/31/2027"))
        self.assertIn("!! the page put back '12/08/2026'", self.b("type", "#d2", "06/30/2027"))
        self.assertEqual(json.loads(self.b("eval", "[d0.value, d1.value, d2.value]")),
                         ["05/01/2027", "05/31/2027", "12/08/2026"])

    def test_28_native_dialogs(self):
        self.b("open", self.base + "/dialogs.html")
        out = self.b("click", "text=Delete")
        self.assertIn("clicked text=Delete", out)
        self.assertIn("dialog confirm: 'Delete all demo data?' -> waiting; answer with `dialog accept [text]`", out)
        out = self.b("snapshot", ok=False)  # the page is frozen: other commands are refused, not hung
        self.assertIn("still open", out)
        self.assertIn("'Delete all demo data?' -> waiting", self.b("dialog"))
        out = self.b("dialog", "accept")
        self.assertIn("dialog confirm: 'Delete all demo data?' -> accepted", out)
        self.assertIn("deleted", out)
        out = self.b("click", "text=Name")
        self.assertIn("dialog prompt: 'Your name?' (default 'anon') -> waiting", out)
        out = self.b("dialog", "accept", "Ada Lovelace")
        self.assertIn("-> accepted with 'Ada Lovelace'", out)
        self.assertIn("hi Ada Lovelace", self.b("text", "#out"))
        out = self.b("click", "text=Alert")  # alerts are just reported
        self.assertIn("dialog alert: 'Saved!' -> accepted", out)
        self.assertIn("after alert", self.b("text", "#out"))
        out = self.b("click", "text=Both", "--dialog", "accept:42")  # answered up front: nothing waits
        self.assertIn("dialog confirm: 'Sure?' -> accepted", out)
        self.assertIn("dialog prompt: 'Code?' -> accepted with '42'", out)
        self.assertIn("code 42", self.b("text", "#out"))
        out = self.b("click", "text=Both")  # one answer at a time: the prompt shows up after the confirm
        self.assertIn("'Sure?' -> waiting", out)
        out = self.b("dialog", "accept")
        self.assertIn("dialog prompt: 'Code?' -> waiting", out)
        self.assertIn("code null", self.b("dialog", "dismiss"))
        out = self.b("batch", "click text=Late", "dialog dismiss", "text #out")
        self.assertIn("'Later?' -> waiting", out)
        self.assertIn("'Later?' -> dismissed", out)
        self.assertIn("later no", out)
        self.assertIn("no dialog open", self.b("dialog", "dismiss", ok=False))
        self.assertIn("--dialog takes", self.b("click", "text=Delete", "--dialog", "maybe", ok=False))

    def test_29_forgotten_dialog_is_dismissed(self):
        home = tempfile.mkdtemp(prefix="pb_home_")
        env = clean_env(PROVENANCE_BROWSER_HOME=home, PROVENANCE_BROWSER_IDLE="300", PROVENANCE_BROWSER_EXT_PORT="0",
                        PROVENANCE_BROWSER_DIALOG_TIMEOUT="2")
        try:
            self.b("open", self.base + "/dialogs.html", "--no-snap", env=env)
            self.assertIn("-> waiting", self.b("click", "text=Delete", env=env))
            time.sleep(4)  # the daemon dismisses it while idle; the tab's next command says so
            out = self.b("text", "#out", env=env)
            self.assertIn("'Delete all demo data?' -> dismissed (unanswered for 2s)", out)
            self.assertIn("kept", out)
        finally:
            subprocess.run([sys.executable, *TOOL, "stop"], env=env, capture_output=True, timeout=60)
            shutil.rmtree(home, ignore_errors=True)


class IdleShutdown(unittest.TestCase):
    def test_idle_exit_and_restart(self):
        home = tempfile.mkdtemp(prefix="pb_idle_")
        env = clean_env(PROVENANCE_BROWSER_HOME=home, PROVENANCE_BROWSER_IDLE="3", PROVENANCE_BROWSER_EXT_PORT="0")
        try:
            r = subprocess.run([sys.executable, *TOOL, "open", "about:blank"], env=env, capture_output=True,
                               text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            with open(os.path.join(home, "daemon.json")) as f:
                pid = json.load(f)["pid"]
            end = time.time() + 30
            while time.time() < end:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.5)
            else:
                self.fail("daemon didn't exit when idle")
            self.assertFalse(os.path.exists(os.path.join(home, "daemon.json")))
            r = subprocess.run([sys.executable, *TOOL, "status"], env=env, capture_output=True, text=True, timeout=60)
            self.assertIn("not running", r.stdout)
            r = subprocess.run([sys.executable, *TOOL, "tabs"], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)  # auto-starts again
        finally:
            subprocess.run([sys.executable, *TOOL, "stop"], env=env, capture_output=True, timeout=60)
            shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
