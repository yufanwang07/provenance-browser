"""Orphaned tabs: who owns a session (process tree, pid reuse), the shared session registry, which tabs count as
orphans in the private browser and in the user's Chrome, and (through the real CLI and a headless Chromium) the
daemon closing a dead session's tabs, closing idle ones, `reap`, and pausing idle tabs' animation frames.
Run: python3 -m unittest tests.test_reaper -v"""
import functools, http.server, json, os, re, shutil, subprocess, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
from test_e2e import TOOL, Quiet, clean_env  # noqa: E402

from provenance_browser import config as cfg  # noqa: E402
from provenance_browser import reaper  # noqa: E402
from provenance_browser.actions import Target  # noqa: E402


def fake_agent(folder):
    """This Python under an agent app's process name (a symlink named `aider`), so walks up the process tree stop at
    it rather than at whatever agent runs the tests."""
    path = os.path.join(folder, "aider")
    if not os.path.exists(path):
        os.symlink(os.path.realpath(sys.executable), path)
    return path


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class OwnerWalk(unittest.TestCase):
    T = {
        10: (1, "s10", "launchd"),
        20: (10, "s20", "claude"),
        30: (20, "s30", "zsh"),
        40: (30, "s40", "timeout"),
        50: (40, "s50", "python3.13"),  # the CLI client itself
        60: (10, "s60", "Terminal"),
        70: (60, "s70", "login"),
        80: (70, "s80", "zsh"),
        90: (80, "s90", "python3"),
        95: (90, "s95", "python3"),
    }

    def test_nearest_agent_app_past_shells(self):
        self.assertEqual(reaper.find_owner(50, self.T), 20)

    def test_first_non_shell_without_an_agent(self):
        self.assertEqual(reaper.find_owner(95, self.T), 90)  # a script that runs the CLI
        self.assertEqual(reaper.find_owner(90, self.T), 60)  # straight from a terminal: the terminal app

    def test_none_at_init(self):
        self.assertIsNone(reaper.find_owner(10, self.T))
        self.assertIsNone(reaper.find_owner(12345, self.T))

    def test_real_process_tree(self):
        table = reaper.proc_table()
        self.assertIn(os.getpid(), table)
        self.assertEqual(table[os.getpid()][0], os.getppid())
        child = subprocess.run(["/bin/sh", "-c", f"exec {sys.executable} -c 'import os; print(os.getpid())' & wait"],
                               capture_output=True, text=True)
        self.assertTrue(child.stdout.strip().isdigit())

    def test_alive_checks_start_time(self):
        me = os.getpid()
        start = reaper.proc_start(me)
        self.assertTrue(start)
        self.assertTrue(reaper.alive(me, start))
        self.assertFalse(reaper.alive(me, "Mon Jan  1 00:00:00 2001"))  # same pid, another process: reused
        self.assertFalse(reaper.alive(dead_pid()))
        self.assertFalse(reaper.alive(None))


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pb_reg_")
        self.reg = reaper.Registry(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_states(self):
        self.reg.note("a", owner=os.getpid())
        self.reg.note("b", owner=dead_pid())
        self.assertEqual(self.reg.state("a"), "alive")
        self.assertEqual(self.reg.state("b"), "dead")
        self.assertEqual(self.reg.state("never"), "unknown")
        self.assertIsNone(self.reg.note("default", owner=os.getpid()))  # shared by everyone: no owner
        self.assertEqual(self.reg.state("default"), "unknown")
        self.assertEqual(self.reg.sessions_of(os.getpid()), ["a"])

    def test_shared_between_daemons_and_walk(self):
        sleeper = subprocess.Popen([fake_agent(self.dir), "-c", "import subprocess,sys; subprocess.run(['/bin/sh', "
                                    "'-c', 'sleep 30'])"])
        try:
            time.sleep(0.5)
            kids = [p for p, row in reaper.proc_table().items() if row[0] == sleeper.pid]
            self.assertTrue(kids)
            e = self.reg.note("w", cpid=kids[0])  # walked up from the client: its parent script
            self.assertEqual(e["pid"], sleeper.pid)
            self.assertEqual(e["how"], "walk")
            other = reaper.Registry(self.dir)  # another daemon reads the same file
            self.assertEqual(other.state("w"), "alive")
        finally:
            sleeper.kill()
            sleeper.wait()
        self.assertEqual(reaper.Registry(self.dir).state("w"), "dead")

    def test_named_owner_wins_and_seen_moves(self):
        self.reg.note("s", owner=os.getpid())
        first = self.reg.seen("s")
        self.reg.written.clear()  # past the write throttle
        time.sleep(0.01)
        self.reg.note("s", owner=os.getpid())
        self.assertGreater(self.reg.seen("s"), first)


class FakeTarget(Target):
    def __init__(self, pids, user=False):
        super().__init__()
        self.pids = dict.fromkeys(pids)
        self.user_browser = user
        self.closed_tabs = []

    def live_pids(self):
        return self.pids

    def drop_tab(self, pid):
        self.closed_tabs.append(pid)
        self.pids.pop(pid, None)
        self.forget(pid)


class OrphanRules(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pb_orph_")
        self.reg = reaper.Registry(self.dir)
        self.reg.note("live", owner=os.getpid())
        self.reg.note("gone", owner=dead_pid())
        self.now = time.time() + 1

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def target(self, user=False):
        t = FakeTarget([1, 2, 3, 4, 5], user)
        t.owner = {1: "live", 2: "gone", 3: "unknown-session", 5: "gone"}  # 4: the user's own tab
        t.seen = dict.fromkeys([1, 2, 3, 4, 5], self.now - 5)
        return t

    def test_private_dead_session_after_grace(self):
        t = self.target()
        self.assertEqual([p for p, _, _ in t.orphans(self.reg, {"grace": 0}, now=self.now)], [2, 5])
        self.assertEqual(t.orphans(self.reg, {"grace": 600}, now=self.now), [])

    def test_private_idle(self):
        t = self.target()
        for p in t.seen:
            t.seen[p] = self.now - 3600
        self.reg.cache = {k: {**v, "seen": 0} for k, v in self.reg.load().items()}
        found = {p: why for p, _, why in t.orphans(self.reg, {"grace": 99999, "idle": 1200}, now=self.now)}
        self.assertEqual(sorted(found), [1, 2, 3, 5])  # every agent tab, never 4 (not opened by an agent)
        self.assertIn("idle", found[1])

    def test_headed_private_keeps_idle_tabs(self):
        t = self.target()
        t.visible = lambda: True
        for p in t.seen:
            t.seen[p] = self.now - 3600
        self.reg.cache = {k: {**v, "seen": 0} for k, v in self.reg.load().items()}
        found = [p for p, _, _ in t.orphans(self.reg, {"grace": 0, "idle": 1200}, now=self.now)]
        self.assertEqual(found, [2, 5])  # only the ended session's

    def test_user_browser_needs_dead_and_long_idle(self):
        t = self.target(user=True)
        self.reg.cache = {k: {**v, "seen": 0} for k, v in self.reg.load().items()}
        self.assertEqual(t.orphans(self.reg, {"grace": 0, "idle": 1}, now=self.now), [])  # dead but recent
        for p in t.seen:
            t.seen[p] = self.now - cfg.USER_IDLE - 10
        found = [p for p, _, _ in t.orphans(self.reg, {"grace": 0, "idle": 1}, now=self.now)]
        self.assertEqual(found, [2, 5])  # not the live session's, not the unknown one's, not the user's
        t.cur["live"] = 5  # a live session works in it (took it over): left alone
        self.assertEqual([p for p, _, _ in t.orphans(self.reg, {}, now=self.now)], [2])

    def test_by_session(self):
        t = self.target()
        self.assertEqual([p for p, _, _ in t.orphans(self.reg, {"sessions": {"live"}}, now=self.now)], [1])
        u = self.target(user=True)
        self.assertEqual(u.orphans(self.reg, {"sessions": {"live"}}, now=self.now), [])
        self.assertEqual([p for p, _, _ in u.orphans(self.reg, {"sessions": {"live"}, "chrome": True},
                                                       now=self.now)], [1])

    def test_reap_tells_the_session(self):
        t = self.target()
        t.cur["gone"] = 2
        done = t.reap(t.orphans(self.reg, {"grace": 0}, now=self.now))
        self.assertEqual(done, [2, 5])
        t.begin({"_session": "gone"})
        self.assertIsNone(t.my_current())
        self.assertIn("closed automatically (its session ended)", t.gone_note)


PAGE = """<!doctype html><title>{title}</title><h1>{title}</h1><script>
window.frames_ = 0; window.gap = 0; let last = performance.now();
(function f(t) {{ frames_++; const now = performance.now(); gap = Math.max(gap, now - last); last = now;
  requestAnimationFrame(f); }})();
</script>"""


class DaemonBase(unittest.TestCase):
    """A real daemon (headless Chromium) with the housekeeping pass every second."""
    EXTRA = {}

    @classmethod
    def setUpClass(cls):
        cls.site = tempfile.mkdtemp(prefix="pb_rsite_")
        for name in ("a", "b", "c", "d"):
            with open(os.path.join(cls.site, f"{name}.html"), "w") as f:
                f.write(PAGE.format(title=f"PAGE {name.upper()}"))
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=cls.site))
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.home = tempfile.mkdtemp(prefix="pb_rp_", dir="/tmp")
        cls.env = clean_env(PROVENANCE_BROWSER_HOME=cls.home, PROVENANCE_BROWSER_EXT_PORT="0",
                            PROVENANCE_BROWSER_TARGET="own", PROVENANCE_BROWSER_IDLE="300",
                            PROVENANCE_BROWSER_REAP_EVERY="1", PROVENANCE_BROWSER_DEAD_GRACE="1",
                            PROVENANCE_BROWSER_TAB_IDLE="0", PROVENANCE_BROWSER_FREEZE="0")
        cls.env.pop("CLAUDE_PID", None)
        cls.env.update(cls.EXTRA)

    @classmethod
    def tearDownClass(cls):
        cls.stop()
        cls.httpd.shutdown()
        shutil.rmtree(cls.site, ignore_errors=True)
        shutil.rmtree(cls.home, ignore_errors=True)

    @classmethod
    def stop(cls):
        subprocess.run([sys.executable, *TOOL, "stop"], env=cls.env, capture_output=True, timeout=60)

    def b(self, session, *args, owner=None, env=None, ok=True):
        e = {**self.env, **(env or {}), "PROVENANCE_BROWSER_SESSION": session}
        if owner:
            e["PROVENANCE_BROWSER_OWNER_PID"] = str(owner)
        p = subprocess.run([sys.executable, *TOOL, *args], env=e, capture_output=True, text=True, timeout=120)
        out = p.stdout + p.stderr
        if ok is not None:
            self.assertEqual(p.returncode == 0, ok, f"{session}: {args} -> {out}")
        return out

    def tab_of(self, out):
        return re.search(r"tab (\d+)", out).group(1)


class DaemonReaper(DaemonBase):
    def wait_gone(self, tab, secs=15):
        end = time.time() + secs
        while time.time() < end:
            tabs = self.b("observer", "tabs")
            if not re.search(rf"tab {tab} ", tabs):
                return tabs
            time.sleep(0.5)
        self.fail(f"tab {tab} still open: {tabs}")

    def test_1_dead_session_closed_live_kept(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        try:
            ta = self.tab_of(self.b("A", "open", f"{self.base}/a.html", "--no-snap", owner=sleeper.pid))
            tb = self.tab_of(self.b("B", "open", f"{self.base}/b.html", "--no-snap", owner=os.getpid()))
            time.sleep(2.5)
            tabs = self.b("observer", "tabs")
            self.assertIn(f"tab {ta} ", tabs)
            self.assertNotIn("orphaned", tabs)
        finally:
            sleeper.kill()
            sleeper.wait()
        tabs = self.wait_gone(ta)
        self.assertIn(f"tab {tb} ", tabs)  # its owner (this test) still runs
        out = self.b("A", "text", ok=None)
        self.assertIn(f"your tab {ta} was closed automatically (its session ended)", out)

    def test_2_owner_found_by_walking_the_tree(self):
        script = os.path.join(self.home, "agent.py")
        with open(script, "w") as f:  # a stand-in agent app: runs the CLI through a shell, then lives on a bit
            f.write("import subprocess, sys, time\n"
                    "subprocess.run(['/bin/sh', '-c', sys.argv[1]])\ntime.sleep(float(sys.argv[2]))\n")
        import shlex
        cmd = " ".join(shlex.quote(a) for a in [sys.executable, *TOOL, "open", f"{self.base}/c.html", "--no-snap"])
        e = {**self.env, "PROVENANCE_BROWSER_SESSION": "W"}
        p = subprocess.Popen([fake_agent(self.home), script, cmd, "4"], env=e, stdout=subprocess.PIPE, text=True)
        p.wait(timeout=120)
        out = p.stdout.read()
        p.stdout.close()
        tc = self.tab_of(out)
        with open(os.path.join(self.home, "sessions.json")) as f:
            entry = json.load(f)["W"]
        self.assertEqual(entry["pid"], p.pid)
        self.assertEqual(entry["how"], "walk")
        self.wait_gone(tc)

    def test_3_reap_command(self):
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        try:
            td = self.tab_of(self.b("J", "open", f"{self.base}/d.html", "--no-snap", owner=holder.pid))
            out = self.b("x", "reap", "--dry-run")
            self.assertIn("no orphaned agent tabs", out)
            out = self.b("x", "reap", "--owner", str(holder.pid), "--dry-run")
            self.assertIn(f"tab {td} ", out)
            self.assertIn("nothing closed", out)
            out = self.b("x", "reap", "--owner", str(holder.pid))
            self.assertIn("closed 1", out)
            self.assertNotIn(f"tab {td} ", self.b("observer", "tabs"))
            te = self.tab_of(self.b("K", "open", f"{self.base}/d.html", "--no-snap", owner=holder.pid))
            out = self.b("x", "reap", "--session", "K")
            self.assertIn(f"tab {te} ", out)
            self.assertIn("closed 1", out)
            self.assertIn("nothing to close", self.b("x", "reap", "--owner", "1"))
        finally:
            holder.kill()
            holder.wait()

    def test_4_reap_never_starts_a_daemon(self):
        home = tempfile.mkdtemp(prefix="pb_rp2_", dir="/tmp")
        try:
            out = self.b("x", "reap", env={"PROVENANCE_BROWSER_HOME": home, "PROVENANCE_BROWSER_SHARED_DIR": home})
            self.assertIn("not running", out)
            self.assertFalse(os.path.exists(os.path.join(home, "daemon.json")))
        finally:
            shutil.rmtree(home, ignore_errors=True)


class DaemonIdleAndFreeze(DaemonBase):
    """Idle tabs: paused after FREEZE s (resumed by the next command), closed after TAB_IDLE s."""
    EXTRA = {"PROVENANCE_BROWSER_FREEZE": "2", "PROVENANCE_BROWSER_TAB_IDLE": "8"}

    def test_freeze_then_close(self):
        t = self.tab_of(self.b("F", "open", f"{self.base}/a.html", "--no-snap", owner=os.getpid()))
        before = float(self.b("F", "eval", "frames_"))
        self.assertGreater(before, 0)
        time.sleep(5)  # paused after ~2-3 s
        out = self.b("F", "eval", "[frames_, gap]")  # this command resumes it first
        frames, gap = json.loads(out.strip().splitlines()[-1])
        self.assertGreater(gap, 1500, out)  # no frame for > 1.5 s while paused
        time.sleep(0.5)
        self.assertGreater(float(self.b("F", "eval", "frames_")), frames)  # running again
        time.sleep(11)  # then nothing for TAB_IDLE: closed even though its session lives
        out = self.b("F", "text", ok=None)
        self.assertIn(f"your tab {t} was closed automatically (idle", out)


if __name__ == "__main__":
    unittest.main()
