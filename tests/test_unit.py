"""Fast unit tests (no browser): the compact snapshot/diff engine, find and grep, flag and batch parsing, key
events, settings precedence, help text, `setup` MCP wiring, and the MCP request handler.
Run: python3 -m unittest tests.test_unit -v"""
import json, os, subprocess, sys, tempfile, shutil, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from provenance_browser import actions, args, integrations, mcp_server, snapshot  # noqa: E402
from provenance_browser.util import UserError  # noqa: E402


def item(ref, role, name, **kw):
    return {"ref": ref, "role": role, "name": name, "inView": True, **kw}


def page(items, texts=(), url="https://example.com/a"):
    return {"url": url, "title": "T", "items": list(items), "texts": list(texts), "scroll": [0, 0]}


class Snapshot(unittest.TestCase):
    def test_render_folds_runs_of_plain_links(self):
        items = [{"role": "heading", "name": "Menu", "level": 2, "inView": True}] + [
            item(f"e{i}", "link", f"Item {i}", href=f"/other/{i * 7}") for i in range(1, 6)] + [
            item("e9", "textbox", "Search", value="hi")]
        lines, shown = snapshot.render_view(page(items))
        self.assertEqual(lines[0], "## Menu")
        self.assertIn(" · ", lines[1])
        self.assertIn("e1 Item 1 → /other/7", lines[1])
        self.assertEqual(lines[2], 'e9 textbox "Search" = "hi"')
        self.assertRegex(lines[-1], r"\[6 of 6 elements · whole page fits\]")
        self.assertIn("e9", shown)

    def test_href_that_repeats_the_name_is_dropped(self):
        it = item("e1", "link", "Sponge cake", href="/wiki/Sponge_cake")
        self.assertEqual(snapshot.fmt_item(it, "https://en.wikipedia.org/wiki/Cake"), 'e1 link "Sponge cake"')

    def test_unnamed_control_shows_its_row(self):
        it = item("e4", "button", "", ctx="Granite Pan $30")
        self.assertEqual(snapshot.fmt_item(it), 'e4 button (in: Granite Pan $30)')

    def test_diff_reports_only_changes(self):
        before = page([item("e1", "button", "Go"), item("e2", "textbox", "Q")], ["idle"])
        _, seen = snapshot.render_view(before)
        after = page([item("e1", "button", "Go"), item("e2", "textbox", "Q", value="abc"),
                      item("e3", "link", "New thing", href="/x")], ["idle", "clicked!"])
        lines, _ = snapshot.diff_view(seen, before["texts"], after)
        self.assertIn('~ e2 textbox "Q" = "abc"', lines)
        self.assertTrue(any(ln.startswith("+ e3") for ln in lines), lines)
        self.assertIn("+ text: clicked!", lines)
        self.assertFalse(any("e1" in ln for ln in lines))
        gone, _ = snapshot.diff_view(seen, before["texts"], page([item("e1", "button", "Go")], ["idle"]))
        self.assertEqual(gone, ['- e2 textbox "Q"'])

    def test_find_scores_role_words_and_fuzz(self):
        items = [item("e1", "button", "Submit order"), item("e2", "link", "Order history"),
                 item("e3", "textbox", "Search products")]
        hits = snapshot.find_items(items, "search box")
        self.assertEqual(hits[0][0]["ref"], "e3")
        self.assertEqual(snapshot.find_items(items, "submit button")[0][0]["ref"], "e1")
        self.assertEqual(snapshot.find_items(items, "zebra unicorn"), [])

    def test_grep_text(self):
        text = "Intro\nElevation\n5,895 m\n" + "Filler.\n" * 50 + "\nIts summit elevation was surveyed in 2008."
        g = snapshot.grep_text(text, "elevation")
        self.assertIn("5,895 m", g)
        self.assertIn("surveyed", g)
        self.assertNotIn("Filler", g)
        self.assertIn("no lines with", snapshot.grep_text(text, "zebra"))
        self.assertIn("2008", snapshot.grep_text(text, "zebra|surveyed"))


class Parsing(unittest.TestCase):
    def test_parse_globals_values_and_bools(self):
        g, o, pos = args.parse(["click", "e3", "--tab", "2", "--quiet", "--grep", "a b", "--px=40", "--", "--x"])
        self.assertEqual(g, {"tab": "2"})
        self.assertEqual(o, {"quiet": True, "grep": "a b", "px": "40"})
        self.assertEqual(pos, ["click", "e3", "--x"])

    def test_batch_steps_strings_json_and_apostrophes(self):
        steps = actions.parse_steps(["type e4 don't --submit", "click 'find=go button'"], {})
        self.assertEqual(steps[0], ("type", ["e4", "don't"], {"submit": True}))
        self.assertEqual(steps[1][1], ["find=go button"])
        steps = actions.parse_steps([json.dumps([["click", "e3"], ["press", "Enter", {"quiet": True}]])], {})
        self.assertEqual(steps, [("click", ["e3"], {}), ("press", ["Enter"], {"quiet": True})])
        with self.assertRaises(UserError):
            actions.parse_steps(["text --grep"], {})  # a flag without its value: an error, not an exit

    def test_dialog_flag_and_lines(self):
        g, o, pos = args.parse(["click", "e3", "--dialog", "accept:Ada Lovelace"])
        self.assertEqual(o, {"dialog": "accept:Ada Lovelace"})
        self.assertEqual(actions.dialog_plan(o["dialog"]), {"accept": True, "text": "Ada Lovelace"})
        self.assertEqual(actions.dialog_plan("accept"), {"accept": True, "text": None})
        self.assertEqual(actions.dialog_plan("accept:"), {"accept": True, "text": ""})
        self.assertEqual(actions.dialog_plan("Dismiss"), {"accept": False, "text": None})
        self.assertIsNone(actions.dialog_plan(None))
        with self.assertRaises(UserError):
            actions.dialog_plan("yes")
        self.assertEqual(actions.dialog_line({"type": "confirm", "message": "Delete all demo data?"}, actions.WAITING),
                         "dialog confirm: 'Delete all demo data?' -> waiting; answer with `dialog accept [text]` "
                         "or `dialog dismiss`")
        d = {"type": "prompt", "message": "Name?", "default": "anon"}
        self.assertEqual(actions.dialog_line(d, actions.answered(d, True, "Bo")),
                         "dialog prompt: 'Name?' (default 'anon') -> accepted with 'Bo'")
        self.assertEqual(actions.dialog_line({"type": "beforeunload", "message": ""}, "dismissed"),
                         "dialog beforeunload: leave this page? -> dismissed")
        steps = actions.parse_steps(["click e3 --dialog dismiss", "dialog accept 'two words'"], {})
        self.assertEqual(steps, [("click", ["e3"], {"dialog": "dismiss"}), ("dialog", ["accept", "two words"], {})])

    def test_key_events(self):
        down, up = actions.key_events("Control+a", mac=True)
        self.assertEqual(down["commands"], ["selectAll"])
        self.assertEqual((down["modifiers"], up["type"]), (2, "keyUp"))
        with self.assertRaises(UserError):
            actions.key_events("Hyper+x")


def run_cli(*argv, env=None):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("PROVENANCE_BROWSER_", "BROWSER_PY_"))}
    e.update(env or {})
    code = ("import sys; sys.path.insert(0, %r); from provenance_browser.cli import main; sys.exit(main(sys.argv[1:]))"
            % os.path.join(ROOT, "src"))
    return subprocess.run([sys.executable, "-c", code, *argv], env=e, capture_output=True, text=True, timeout=60)


class Settings(unittest.TestCase):
    def test_env_precedence_and_legacy_names(self):
        code = "import sys; sys.path.insert(0, %r); from provenance_browser import config as c; print(c.HOME, c.IDLE, c.GROUP)"
        base = {k: v for k, v in os.environ.items() if not k.startswith(("PROVENANCE_BROWSER_", "BROWSER_PY_"))}
        out = subprocess.run([sys.executable, "-c", code % os.path.join(ROOT, "src")], capture_output=True, text=True,
                             env={**base, "BROWSER_PY_HOME": "/tmp/legacy", "BROWSER_PY_IDLE": "5",
                                  "PROVENANCE_BROWSER_IDLE": "7"}).stdout.split()
        self.assertEqual(out, ["/tmp/legacy", "7.0", "Provenance"])

    def test_help_is_short_and_generic(self):
        r = run_cli()
        self.assertEqual(r.returncode, 0)
        self.assertLess(len(r.stdout), 2000)
        self.assertIn("provenance-browser batch", r.stdout)
        self.assertNotIn("python3", r.stdout)
        full = run_cli("help", "all").stdout
        self.assertIn("cookies export", full)
        self.assertIn("setup all|claude|codex|provenance|agy|gemini|cursor", full)
        self.assertIn("never falls back to own", full)
        self.assertIn("--target own login", full)
        self.assertIn("provenance-browser setup chrome [--new]", full)
        self.assertRegex(run_cli("--version").stdout, r"^provenance-browser \d+\.\d+")

    def test_no_personal_paths_in_package(self):
        pkg = os.path.join(ROOT, "src", "provenance_browser")
        for dirpath, _, files in os.walk(pkg):
            for f in files:
                if f.endswith((".py", ".js", ".html", ".json", ".md")):
                    text = open(os.path.join(dirpath, f), encoding="utf-8").read()
                    self.assertNotRegex(text, r"/Users/|prominence|browser\.py setup", f)


class SetupMcp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="pb_setup_")
        self.bin, self.apps = os.path.join(self.d, "bin"), os.path.join(self.d, "Applications")
        os.makedirs(self.bin)
        os.makedirs(self.apps)
        # nothing on PATH or in Applications unless a test puts it there: detection sees only this fake machine
        self.env = {"HOME": self.d, "CODEX_HOME": os.path.join(self.d, "codex"),
                    "PROVENANCE_HOME": os.path.join(self.d, "prov"), "CLAUDE_CONFIG_DIR": os.path.join(self.d, "cc"),
                    "PROVENANCE_BROWSER_HOME": os.path.join(self.d, "state"), "PATH": self.bin,
                    "PROVENANCE_BROWSER_APP_DIRS": self.apps}

    def fake_cmd(self, name):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(path, 0o755)

    def read(self, *parts):
        with open(os.path.join(self.d, *parts)) as f:
            return f.read()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_show_then_wire_all_idempotently(self):
        os.makedirs(self.env["CODEX_HOME"])
        with open(os.path.join(self.env["CODEX_HOME"], "config.toml"), "w") as f:
            f.write('model = "x"\n\n[mcp_servers.other]\ncommand = "o"\n')
        r = run_cli("setup", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Claude Code (not wired)", r.stdout)
        self.assertIn("[mcp_servers.provenance-browser]", r.stdout)
        for _ in range(2):
            r = run_cli("setup", "claude", "codex", "provenance", "agy", "--skill", env=self.env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("set up: claude, codex, provenance, agy", r.stdout)
        codex = open(os.path.join(self.env["CODEX_HOME"], "config.toml")).read()
        self.assertEqual(codex.count("[mcp_servers.provenance-browser]"), 1)
        self.assertIn('[mcp_servers.other]\ncommand = "o"', codex)
        self.assertIn('model = "x"', codex)
        self.assertIn("[mcp_servers.provenance-browser.env]", codex)  # the exported state folder rides along
        self.assertIn("tool_timeout_sec = 180", codex)
        prov = open(os.path.join(self.env["PROVENANCE_HOME"], "config.toml")).read()
        self.assertIn('args = ["mcp"]', prov.replace('"-m", "provenance_browser", ', ""))
        with open(os.path.join(self.env["CLAUDE_CONFIG_DIR"], ".claude.json")) as f:
            cc = json.load(f)
        self.assertEqual(cc["mcpServers"]["provenance-browser"]["type"], "stdio")
        for c in ("cc", "codex", "prov", ".gemini/config"):
            self.assertTrue(os.path.exists(os.path.join(self.d, c, "skills", "provenance-browser", "SKILL.md")))
        with open(os.path.join(self.d, ".gemini", "config", "mcp_config.json")) as f:
            self.assertEqual(json.load(f)["mcpServers"]["provenance-browser"]["args"][-1], "mcp")
        self.assertIn("Codex (wired)", run_cli("setup", env=self.env).stdout)
        if sys.version_info >= (3, 11):
            import tomllib
            tomllib.loads(codex)

    def test_agy_merges_backs_up_and_is_idempotent(self):
        cfg_dir = os.path.join(self.d, ".gemini", "config")
        path = os.path.join(cfg_dir, "mcp_config.json")
        os.makedirs(cfg_dir)
        other = {"mcpServers": {"fs": {"command": "npx", "args": ["x"], "disabled": True}}, "extra": 1}
        with open(path, "w") as f:
            json.dump(other, f)
        self.assertIn("Antigravity / agy (not wired)", run_cli("setup", env=self.env).stdout)
        r = run_cli("setup", "agy", "--dry-run", "--skill", env=self.env)
        self.assertIn("would add mcpServers.provenance-browser", r.stdout)
        self.assertEqual(json.load(open(path)), other)
        self.assertFalse(os.path.exists(os.path.join(cfg_dir, "skills")))
        r = run_cli("setup", "agy", "--skill", env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("backup:", r.stdout)
        d = json.load(open(path))
        self.assertEqual(d["mcpServers"]["fs"], other["mcpServers"]["fs"])
        self.assertEqual(d["extra"], 1)
        entry = d["mcpServers"]["provenance-browser"]
        self.assertEqual(entry["args"][-1], "mcp")
        self.assertIn("PROVENANCE_BROWSER_HOME", entry["env"])
        self.assertEqual(json.load(open(path + ".bak")), other)
        skill = os.path.join(cfg_dir, "skills", "provenance-browser", "SKILL.md")
        self.assertTrue(open(skill).read().startswith("---\nname: provenance-browser"))
        before = open(path).read()
        r = run_cli("setup", "agy", "--skill", env=self.env)
        self.assertIn("already wired", r.stdout)
        self.assertIn("skill already", r.stdout)
        self.assertEqual(open(path).read(), before)
        self.assertEqual(json.load(open(path + ".bak")), other)  # no second rewrite, backup untouched
        self.assertIn("Antigravity / agy (wired)", run_cli("setup", env=self.env).stdout)

    def test_agy_empty_file_and_bad_json(self):
        cfg_dir = os.path.join(self.d, ".gemini", "config")
        path = os.path.join(cfg_dir, "mcp_config.json")
        os.makedirs(cfg_dir)
        open(path, "w").close()  # agy ships an empty file
        self.assertEqual(run_cli("setup", "agy", env=self.env).returncode, 0)
        self.assertIn("provenance-browser", json.load(open(path))["mcpServers"])
        self.assertFalse(os.path.exists(path + ".bak"))
        with open(path, "w") as f:
            f.write("{not json")
        r = run_cli("setup", "agy", env=self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not touching", r.stdout)
        self.assertEqual(open(path).read(), "{not json")

    def test_all_sets_up_what_is_installed_and_skips_the_rest(self):
        self.fake_cmd("codex")
        self.fake_cmd("gemini")
        os.makedirs(os.path.join(self.apps, "Antigravity.app"))
        os.makedirs(os.path.join(self.d, ".cursor"))  # a leftover folder, no app: not installed
        r = run_cli("setup", "all", env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Codex: found (codex on PATH)", r.stdout)
        self.assertIn("Antigravity / agy: found (Antigravity.app)", r.stdout)
        self.assertIn("Cursor: not installed, skipping", r.stdout)
        self.assertIn("set up: codex, agy, gemini · skipped (not installed): claude, provenance, cursor", r.stdout)
        self.assertIn("[mcp_servers.provenance-browser]", self.read("codex", "config.toml"))
        gem = json.loads(self.read(".gemini", "settings.json"))["mcpServers"]["provenance-browser"]
        self.assertEqual((gem["args"][-1], gem["timeout"]), ("mcp", 180000))
        self.assertIn("provenance-browser", json.loads(self.read(".gemini", "config", "mcp_config.json"))["mcpServers"])
        for missing in (("cc", ".claude.json"), ("prov",), (".cursor", "mcp.json")):
            self.assertFalse(os.path.exists(os.path.join(self.d, *missing)), missing)
        self.assertIn("Cursor (not wired) [not installed]", run_cli("setup", env=self.env).stdout)
        # Claude Code found through its folder, Cursor through its app
        os.makedirs(self.env["CLAUDE_CONFIG_DIR"])
        os.makedirs(os.path.join(self.apps, "Cursor.app"))
        r = run_cli("setup", "all", "--dry-run", env=self.env)
        self.assertIn("would set up: claude, codex, agy, gemini, cursor · skipped (not installed): provenance",
                      r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.d, ".cursor", "mcp.json")))

    def test_prefer_turns_competitors_off_and_is_idempotent(self):
        os.makedirs(self.env["CLAUDE_CONFIG_DIR"])
        with open(os.path.join(self.env["CLAUDE_CONFIG_DIR"], ".claude.json"), "w") as f:
            json.dump({"claudeInChromeDefaultEnabled": True, "chromeExtension": {"pairedDeviceId": "x"}, "n": 1}, f)
        os.makedirs(self.env["CODEX_HOME"])
        codex_toml = ('model = "m"\n\n[plugins."browser@openai-bundled"]\nenabled = true\n\n'
                      '[plugins."github@openai-curated"]\nenabled = true\n\n[plugins."chrome@openai-bundled"]\n'
                      'enabled = true  # keep me\n\n[features]\njs_repl = false\n\n[agents]\nmax = 3\n')
        with open(os.path.join(self.env["CODEX_HOME"], "config.toml"), "w") as f:
            f.write(codex_toml)
        with open(os.path.join(self.env["CODEX_HOME"], "AGENTS.md"), "w") as f:
            f.write("Be terse.\n")
        os.makedirs(os.path.join(self.d, ".gemini"))
        with open(os.path.join(self.d, ".gemini", "settings.json"), "w") as f:
            json.dump({"ui": {"theme": "x"}, "agents": {"overrides": {"browser_agent": {"enabled": True}}}}, f)
        os.makedirs(os.path.join(self.apps, "Cursor.app"))
        argv = ("setup", "claude", "codex", "agy", "gemini", "cursor", "--prefer")
        r = run_cli(*argv, "--dry-run", env=self.env)
        self.assertIn("would set claudeInChromeDefaultEnabled = false", r.stdout)
        self.assertIn("features.browser_use = false", r.stdout)
        self.assertEqual(self.read("codex", "config.toml"), codex_toml)
        self.assertFalse(os.path.exists(os.path.join(self.d, "cc", "CLAUDE.md")))
        r = run_cli(*argv, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cc = json.loads(self.read("cc", ".claude.json"))
        self.assertIs(cc["claudeInChromeDefaultEnabled"], False)
        self.assertEqual((cc["chromeExtension"], cc["n"]), ({"pairedDeviceId": "x"}, 1))  # nothing uninstalled
        self.assertIn("provenance-browser", cc["mcpServers"])
        self.assertTrue(json.loads(self.read("cc", ".claude.json.bak"))["claudeInChromeDefaultEnabled"])
        codex = self.read("codex", "config.toml")
        for line in ('[plugins."browser@openai-bundled"]\nenabled = false', '[plugins."github@openai-curated"]\nenabled = true',
                     '[plugins."chrome@openai-bundled"]\nenabled = false # keep me',
                     "[features]\njs_repl = false\nbrowser_use = false\nbrowser_use_external = false\n\n[agents]",
                     'model = "m"', "[mcp_servers.provenance-browser]"):
            self.assertIn(line, codex)
        bak = self.read("codex", "config.toml.bak")  # as it was before --prefer changed any setting
        self.assertIn(codex_toml.rstrip("\n"), bak)
        self.assertNotIn("browser_use", bak)
        if sys.version_info >= (3, 11):
            import tomllib
            parsed = tomllib.loads(codex)
            self.assertEqual(parsed["features"], {"js_repl": False, "browser_use": False, "browser_use_external": False})
        gem = json.loads(self.read(".gemini", "settings.json"))
        self.assertIs(gem["agents"]["overrides"]["browser_agent"]["enabled"], False)
        self.assertEqual(gem["ui"], {"theme": "x"})
        agents_md = self.read("codex", "AGENTS.md")
        self.assertTrue(agents_md.startswith("Be terse.\n\n<!-- provenance-browser:prefer -->"))
        self.assertIn("Claude in Chrome", self.read("cc", "CLAUDE.md"))
        self.assertEqual(self.read(".gemini", "GEMINI.md").count("<!-- provenance-browser:prefer -->"), 1)  # agy + gemini
        for skill in (("cc",), ("codex",), (".gemini", "config"), (".gemini",), (".cursor",)):
            self.assertTrue(os.path.exists(os.path.join(self.d, *skill, "skills", "provenance-browser", "SKILL.md")))
        self.assertIn("cursor: its built-in browser is toggled in the app", r.stdout)
        self.assertIn("agy: Antigravity's own browser tools have no settings switch", r.stdout)
        before = {p: self.read(*p) for p in (("cc", ".claude.json"), ("codex", "config.toml"), ("codex", "AGENTS.md"),
                                             (".gemini", "settings.json"), (".gemini", "GEMINI.md"))}
        r = run_cli(*argv, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Claude in Chrome is already off by default", r.stdout)
        self.assertIn("built-in browser already off", r.stdout)
        self.assertIn("already says to use provenance-browser", r.stdout)
        for p, text in before.items():
            if p != ("cc", ".claude.json"):  # rewritten with the same mcpServers entry; same content
                self.assertEqual(self.read(*p), text, p)
        self.assertEqual(json.loads(self.read("cc", ".claude.json")), json.loads(before[("cc", ".claude.json")]))

    def test_provenance_desktop_home_is_wired_too(self):
        env = {k: v for k, v in self.env.items() if k != "PROVENANCE_HOME"}
        app = os.path.join(self.d, "Library", "Application Support", "Provenance", "codex-home")
        os.makedirs(app)
        with open(os.path.join(app, "config.toml"), "w") as f:
            f.write('[projects."/x"]\ntrust_level = "trusted"\n')
        r = run_cli("setup", "provenance", "--prefer", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for home in (os.path.join(self.d, ".provenance"), app):
            with open(os.path.join(home, "config.toml")) as f:
                text = f.read()
            self.assertIn("[mcp_servers.provenance-browser]", text)
            self.assertIn("browser_use = false", text)
            self.assertTrue(os.path.exists(os.path.join(home, "skills", "provenance-browser", "SKILL.md")))
            self.assertTrue(os.path.exists(os.path.join(home, "AGENTS.md")))
        self.assertIn('trust_level = "trusted"', open(os.path.join(app, "config.toml")).read())

    def test_toml_set_edits_in_place(self):
        text = '[a]\nx = true # why\n\n[b]\ny = 1\n'
        self.assertEqual(integrations.toml_set(text, "a", "x", True), (text, False))
        self.assertEqual(integrations.toml_set(text, "a", "x", False)[0], '[a]\nx = false # why\n\n[b]\ny = 1\n')
        self.assertEqual(integrations.toml_set(text, "a", "z", False)[0], '[a]\nx = true # why\nz = false\n\n[b]\ny = 1\n')
        self.assertEqual(integrations.toml_set(text, "c", "k", False)[0], text + '\n[c]\nk = false\n')
        self.assertEqual(integrations.toml_set("", "c", "k", True)[0], '[c]\nk = true\n')
        self.assertEqual(integrations.toml_set('[p."q@r"]\nenabled = true', 'p."q@r"', "enabled", False)[0],
                         '[p."q@r"]\nenabled = false\n')
        block = integrations.with_prefer_block("a\n")
        self.assertEqual(integrations.with_prefer_block(block), block)
        self.assertEqual(integrations.with_prefer_block(block.replace("Browser:", "Old text:")), block)

    def test_dry_run_writes_nothing(self):
        r = run_cli("setup", "codex", "--dry-run", env=self.env)
        self.assertIn("would write", r.stdout)
        self.assertFalse(os.path.exists(self.env["CODEX_HOME"]))
        self.assertEqual(run_cli("setup", "bogus", env=self.env).returncode, 1)

    def test_block_removal_keeps_neighbours(self):
        text = '[a]\nx = 1\n[mcp_servers.provenance-browser]\ncommand = "c"\n[mcp_servers.provenance-browser.env]\n' \
               'K = "v"\n[mcp_servers.z]\ncommand = "z"\n'
        out = integrations.without_block(text, "provenance-browser")
        self.assertEqual(out, '[a]\nx = 1\n[mcp_servers.z]\ncommand = "z"')


class Logins(unittest.TestCase):
    def test_signin_note_sends_the_own_browser_to_chrome(self):
        own = actions.signin_note("own", "https://example.com/account", {"password": True, "title": "Acme"})
        self.assertIn("provenance-browser --target chrome open https://example.com/account", own)
        self.assertIn("Don't sign in here", own)
        self.assertNotIn("login https", own)
        for url, title in (("https://accounts.google.com/v3/signin/identifier", "Sign in - Google Accounts"),
                           ("https://github.com/login", "GitHub"), ("https://x.io/users/sign_in?next=/", ""),
                           ("https://x.io/home", "Sign in to Acme")):
            self.assertIn("--target chrome", actions.signin_note("own", url, {"title": title}), url)
        for url, title in (("https://example.com/blog/login-tips", "Ten tips"), ("https://news.ycombinator.com/", "HN")):
            self.assertEqual(actions.signin_note("own", url, {"title": title}), "", url)
        chrome = actions.signin_note("chrome", "https://x.io/login", {"password": True, "title": "Log in"})
        self.assertIn("password field", chrome)
        self.assertIn("in that tab of their Chrome", chrome)
        self.assertNotIn("--target chrome", chrome)

    def test_login_target_is_chrome_unless_own_is_explicit(self):
        from provenance_browser.daemon import Hub
        from provenance_browser.util import UserError  # this module's own (test_sharing re-imports the package)
        h = Hub("headless", None, 0)  # no bridge
        h.own_target = lambda opts: "own"
        self.assertEqual(h.login_target({"target": "own"}), "own")
        self.assertEqual(h.login_target({"cdp": "http://127.0.0.1:9222"}), "own")
        for opts in ({}, {"target": "chrome"}, {"target": "auto"}, {"headed": True}):
            with self.assertRaises(UserError) as cm:
                h.login_target(opts)
            self.assertIn("EXT_PORT=0", str(cm.exception))

        class Bridge:
            stopped_by_user, error, up = "", "", False

            def connected(self):
                return self.up
        h.bridge, h.chrome = Bridge(), "chrome"
        with self.assertRaises(UserError) as cm:
            h.login_target({})
        self.assertIn("setup chrome", str(cm.exception))
        h.bridge.up = True
        self.assertEqual(h.login_target({}), "chrome")
        self.assertEqual(h.login_target({"headed": True}), "chrome")

    def test_mcp_login_ignores_the_env_default_target(self):
        seen = []
        s = mcp_server.Session()
        s.request = lambda g, cmd, a, opts, timeout: seen.append((cmd, dict(opts))) or {"ok": True, "out": ""}
        old, mcp_server.cfg.TARGET = mcp_server.cfg.TARGET, "own"
        try:
            s.run(["login", "https://example.com"])
            s.run(["open", "https://example.com"])
            s.run(["--target", "own", "login", "https://example.com"])
        finally:
            mcp_server.cfg.TARGET = old
        self.assertEqual([o.get("target") for _, o in seen], [None, "own", "own"])

    def test_agent_facing_text_routes_accounts_to_chrome(self):
        skill = open(os.path.join(ROOT, "src", "provenance_browser", "SKILL.md")).read()
        self.assertIn("Anything that needs an account or login goes through the user's Chrome", skill)
        self.assertIn("instead of Claude in Chrome", skill)
        self.assertIn("--target chrome", mcp_server.CMD_DESC)
        self.assertIn("not other browser tools", mcp_server.CMD_DESC)


class McpHandler(unittest.TestCase):
    def test_initialize_list_and_errors_without_a_daemon(self):
        s = mcp_server.Session()
        r = mcp_server.handle(s, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(r["result"]["protocolVersion"], "2024-11-05")
        self.assertIn("tools", r["result"]["capabilities"])
        tools = mcp_server.handle(s, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["browser", "browser_batch"])
        self.assertLess(len(json.dumps(tools)), 2400)  # the whole tool surface stays a few hundred tokens
        self.assertIsNone(mcp_server.handle(s, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(mcp_server.handle(s, {"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"], -32601)
        r = mcp_server.call_tool(s, "browser", {"cmd": "setup chrome"})
        self.assertTrue(r["isError"])
        self.assertIn("interactive", r["content"][0]["text"])
        r = mcp_server.call_tool(s, "browser", {"cmd": "help"})
        self.assertFalse(r["isError"])
        self.assertIn("find=", r["content"][0]["text"])
        self.assertTrue(mcp_server.call_tool(s, "browser_batch", {"steps": []})["isError"])

    def test_image_detection(self):
        d = tempfile.mkdtemp(prefix="pb_img_")
        try:
            p = os.path.join(d, "a.jpg")
            with open(p, "wb") as f:
                f.write(b"\xff\xd8fake")
            self.assertEqual(len(mcp_server.images("screenshot", f"{p} (200x100 jpeg, ~27 image tokens)")), 1)
            self.assertEqual(len(mcp_server.images("batch", f"2. {p} (200x100 jpeg, ~27 image tokens)")), 1)
            strong = f"vision (canvas): {p} (10x10 jpeg, ~1 image tokens): look at it, then act"
            weak = f"vision (2 control(s) without a name): {p} (10x10 jpeg, ~1 image tokens): Read it if the text"
            self.assertEqual(len(mcp_server.images("click", strong)), 1)
            self.assertEqual(mcp_server.images("click", weak), [])
            self.assertEqual(mcp_server.images("text", "no pictures here"), [])
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
