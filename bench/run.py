"""Head-to-head benchmark: Provenance Browser vs the agent's own Chrome tool, same model, same tasks.

  python3 bench/run.py run [--suite S] [--configs pb,cic] [--reps N] [--tag T] [task ...]
  python3 bench/run.py table [--suite S] [--tag T,...]   default: the published set (PUBLISHED below)

Suites: public (5 live public sites), gate (11-category capability gate), hard (multi-step), image (image-heavy),
cap (8 realistic tasks where success differs; private, cap_tasks.py), miniwob (12 MiniWoB++ tasks; public, bench/),
webvoyager (6 WebVoyager tasks on live sites; public, bench/), om2w and odysseys (public hard benchmarks: 30-task
read-only subsets of Online-Mind2Web and Odysseys on the live web, judged by each benchmark's own LLM judge prompt
through `claude -p`; see bench/public_hard.py).
The task fixtures (pages, prompts, checkers) are kept private so they can't leak into training data or be tuned
against; this file is only the harness. It imports them from $PB_BENCH_TASKS (default
~/Desktop/Development/provenance-bench-private), which must contain hard_tasks.py and image_tasks.py (hard, image),
public_tasks.py and gate_tasks.py (public, gate). `table` and bench/chart.py only need bench/results/.

Claude Code (model $BENCH_MODEL, default Claude Opus 5.5):
pb   claude -p --no-chrome, WebFetch/WebSearch/Agent off, told to browse only with the `provenance-browser` CLI via
     Bash (SKILL.md appended to the prompt, as if the skill were installed). Own headless target, fresh state dir,
     except on live-site suites (CHROME_SUITES, i.e. webvoyager), where it drives the user's real Chrome through the
     extension (--target chrome), the same browser cic and cxc use. Needs the extension connected to the daemon of
     $PB_CHROME_HOME (default ~/.provenance-browser); the bench leaves that daemon running and closes the tabs the
     run opened on the task's sites.
cic  claude -p --chrome: default tools plus the Claude in Chrome extension driving the real Chrome.
pt   PinchTab (release binary + its own `pinchtab` skill from $PT_HOME), like pb but with the `pinchtab` CLI: fresh
     config/state/port per run, private headless Chrome for Testing, no CLAUDE.md, memory, MCP servers or Skill tool.
Both Claude configs run with background tasks off (CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1, Monitor disallowed): in
`claude -p` a command left running in the background when the agent ends its turn dies with the run, unanswered.

Codex CLI (`codex exec`, the CLI bundled in ChatGPT.app; model $CODEX_MODEL at $CODEX_EFFORT reasoning, default
GPT-6.2-Sol at medium, the Codex default on this machine), --ephemeral, approvals and sandbox bypassed:
pbx  Codex with web search, node_repl and the Chrome/browser/computer-use plugins off, told to browse only with the
     `provenance-browser` CLI through its shell; SKILL.md appended as for pb. Same targets as pb.
cxc  Codex in Chrome: the bundled Chrome plugin (ChatGPT for Chrome extension, driven from the node_repl tool through
     the plugin's scripts/browser-client.mjs) in the real Chrome. `codex exec` doesn't list bundled plugin skills, so
     the plugin's control-chrome SKILL.md is appended the same way. Computer-use plugins are off so it can't fall
     back to driving Chrome with the keyboard; tabs it leaves open are closed after the run.

Configs run in parallel (one agent process each); tasks within a config run one at a time. Tokens: Claude = input +
cache creation + cache read + output over every model in the session; Codex = input_tokens (which already includes
cached_input_tokens and cache writes) + output_tokens (which includes reasoning tokens) from turn.completed. Tool
calls: Claude tool_use blocks; Codex completed command/MCP/web-search items. Success is judged by the fixture server
(public: by a checker on the answer), never by the agent's own claim. Published records keep only task name, config,
tag, pass/fail and cost figures; the agent's answer and the checker's verdict go to a log inside the private task
dir."""
import glob, json, os, re, shutil, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TASK_DIR = os.path.expanduser(os.environ.get("PB_BENCH_TASKS") or "~/Desktop/Development/provenance-bench-private")
RESULTS = os.path.join(HERE, "results")
TX = os.path.join(tempfile.gettempdir(), "pb_hard_tx")
MODEL = os.environ.get("BENCH_MODEL", "claude-opus-5-5")
CODEX = os.environ.get("CODEX_BIN") or "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
CODEX_MODEL = os.environ.get("CODEX_MODEL", "gpt-6.2-sol")
CODEX_EFFORT = os.environ.get("CODEX_EFFORT", "medium")
CODEX_CFGS = ("pbx", "cxc")
CFGS = ("pb", "cic", "pbx", "cxc", "pt")
# pt: PinchTab (github.com/pinchtab/pinchtab), added to answer "how does it compare?". Release binary and its own
# `pinchtab` agent skill (the one its npm package installs into ~/.claude/skills), both from PT_HOME.
PT_HOME = os.path.expanduser(os.environ.get("PT_HOME") or "~/.local/pinchtab-bench")
PT_CHROME = os.environ.get("PT_CHROME") or os.path.expanduser(
    "~/Library/Caches/ms-playwright/chromium-1243/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/"
    "Google Chrome for Testing")
# pt runs get stricter isolation than the pb/cic rows needed: the machine's own CLAUDE.md, memory, skills and MCP
# servers all point at Provenance Browser, so they are switched off for pt (no MCP servers, no Skill tool).
PT_ISO_ENV = {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
CHROME_SUITES = ("webvoyager", "om2w", "odysseys")  # pb/pbx drive the user's Chrome through the extension here (see the docstring)
CHROME_HOME = os.path.expanduser(os.environ.get("PB_CHROME_HOME") or "~/.provenance-browser")
SUFFIX = " Finish with one line starting 'ANSWER:' that contains the answer."
# Headless `claude -p` ends the run when the agent ends its turn, so a command it backgrounded (Bash run_in_background,
# Monitor) and meant to come back to dies with no answer. Both Claude configs run with background tasks off.
NOBG_ENV = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
NOBG_TOOLS = "Monitor"
NOFETCH = "Don't use curl, wget, Python HTTP libraries or any other way to fetch pages outside the browser."
LOG_LOCK = threading.Lock()
KEEP = ("time", "tag", "config", "task", "model", "ok", "tokens", "tok_in", "tok_out", "tool_calls", "tools",
        "violations", "secs", "wall", "timed_out", "cost", "score", "judge", "judge_tokens", "judge_votes", "week_pct")
OPEN_WEB = ("om2w", "odysseys")  # judged from the transcript; tasks roam the open web, so tab cleanup can't go by domain
# The published numbers, per suite and config: (default tag, {task: tag override}). Hard suite: Provenance Browser
# from "hard-0.3.1d" (this release; "hard-0.3.1" is the build before faster list scrolling, one-call custom dropdowns
# and modal scoping, "hard-0.3.1b"/"c" partial dev runs of it; the 0.3.0 runs are tagged "hard" and "base-0.3.0", a
# same-day rerun of 0.3.0; "hard-0.3.1e" a 5-run rerun of debounce alone on this build, checking whether its extra
# call was a regression: it wasn't, 197k tokens and 7.0 calls, level with 0.3.0's rerun, so it stays out of the
# 3-runs-per-task published set). Claude in Chrome from "hard", except the iframe task, rerun for both tools as
# "hard-iframe2" after a fixture fix. Every row stays in the log.
# Codex pair (pbx, cxc): every suite from "codex-0.3.2" (3 runs per task each). The Claude pair's public and gate
# numbers are fixed in bench/chart.py (measured earlier with the fable-bot harness these suites were copied from).
# Capability (cap, miniwob, webvoyager): 3 runs per task each, Provenance Browser on 0.3.2. WebVoyager pb and pbx
# from "chrome-wv" (the user's Chrome, CHROME_SUITES); their earlier headless runs stay in the log.
CX = {"pbx": ("codex-0.3.2", {}), "cxc": ("codex-0.3.2", {})}
# PinchTab (pt): v0.15.2 release on the four everyday suites, 3 runs per task ("pt-smoke": the 4 smoke runs before it).
PT = {"pt": ("pinchtab-0.15.2", {})}
PUBLISHED = {
    "public": dict(CX, **PT),
    "gate": dict(CX, **PT),
    "hard": {"pb": ("hard-0.3.1d", {}), "cic": ("hard", {"iframe": "hard-iframe2"}), **CX, **PT},
    "image": {"pb": ("image-0.3.1", {}), "cic": ("image-0.3.1", {}), **CX, **PT},
    "miniwob": {"pb": ("base-mw", {}), "cic": ("base-mw", {}), "pbx": ("base-miniwob", {}), "cxc": ("base-miniwob", {})},
    "webvoyager": {"pb": ("chrome-wv", {}), "cic": ("base-wv", {}), "pbx": ("chrome-wv", {}),
                   "cxc": ("base-webvoyager", {})},
    "cap": {c: ("base-cap", {}) for c in CFGS},
    "om2w": {"pb": ("ph4", {}), "cic": ("ph1", {})},  # bench/public_hard.py PUBLISHED_TAGS
    "odysseys": {"pb": ("ph4", {}), "cic": ("ph1", {})},
}


def tasks(suite="hard"):
    """The private fixture module for a suite (hard_tasks with image_tasks registered into it, public_tasks,
    gate_tasks); each has new_run / prompt_for / check / serve / SUITES."""
    import importlib
    if suite in ("miniwob", "webvoyager") + OPEN_WEB:  # public: live in bench/ (MiniWoB++ needs a checkout)
        sys.path.insert(0, HERE)
        return importlib.import_module(suite + "_tasks")
    mod = {"public": "public_tasks", "gate": "gate_tasks"}.get(suite, "hard_tasks")
    if not os.path.isfile(os.path.join(TASK_DIR, mod + ".py")):
        sys.exit(f"bench tasks not found in {TASK_DIR}: the task fixtures are private and not part of this repo. "
                 f"Point PB_BENCH_TASKS at a directory containing {mod}.py.")
    sys.path.insert(0, TASK_DIR)
    if mod == "hard_tasks":
        importlib.import_module("image_tasks")  # registers the image suite into hard_tasks
        if os.path.isfile(os.path.join(TASK_DIR, "cap_tasks.py")):
            importlib.import_module("cap_tasks")  # and the capability suite
    return importlib.import_module(mod)


def runs_file(suite):
    return os.path.join(RESULTS, f"{suite}_runs.jsonl")


def load(tags=None, suite="hard"):
    f = runs_file(suite)
    recs = [json.loads(l) for l in open(f)] if os.path.exists(f) else []
    if tags:
        return [r for r in recs if r["tag"] in tags]
    pub = PUBLISHED[suite]
    return [r for r in recs if r["config"] in pub and r["tag"] == pub[r["config"]][1].get(r["task"], pub[r["config"]][0])]


def skill():
    t = open(os.path.join(ROOT, "src", "provenance_browser", "SKILL.md")).read()
    return t.split("---", 2)[2].strip()


def pt_skill():
    """PinchTab's own agent skill (skills/pinchtab/SKILL.md at the release tag), body only, with its directory named
    the way Claude Code names an installed skill's base directory, so its relative reference links resolve."""
    d = os.path.join(PT_HOME, "skill", "pinchtab")
    t = open(os.path.join(d, "SKILL.md")).read()
    return f"Base directory for this skill: {d}\n\n" + t.split("---", 2)[2].strip()


def pt_prepare(work, suite):
    """A fresh PinchTab: its own config, state dir, ports and token, a private headless Chrome for Testing (never the
    user's Chrome). Security gates a user would open for these tasks are on (eval, downloads, uploads, cookies);
    the public suite browses live sites, so the domain allowlist is open there and local-only otherwise."""
    import socket
    d = tempfile.mkdtemp(prefix="pt_")
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    env = {"PINCHTAB_CONFIG": os.path.join(d, "config.json"), "PATH": os.path.join(PT_HOME, "bin") + os.pathsep +
           os.environ.get("PATH", "")}
    pt = os.path.join(PT_HOME, "bin", "pinchtab")
    e = dict(os.environ, **env)
    subprocess.run([pt, "config", "init"], env=e, cwd=d, capture_output=True, timeout=60, check=True)
    domains = ["*"] if suite == "public" else ["127.0.0.1", "localhost", "::1"]
    patch = {"server": {"port": str(port), "stateDir": os.path.join(d, "state")},
             "browser": {"binary": PT_CHROME, "extensionPaths": []},
             "instanceDefaults": {"mode": "headless"},
             "multiInstance": {"instancePortStart": port + 1, "instancePortEnd": port + 40},
             "security": {"allowEvaluate": True, "allowDownload": True, "allowUpload": True, "allowCookies": True,
                          "allowedDomains": domains, "downloadAllowedDomains": ["127.0.0.1", "localhost"]}}
    subprocess.run([pt, "config", "patch", json.dumps(patch)], env=e, cwd=d, capture_output=True, timeout=60,
                   check=True)

    def teardown():
        subprocess.run([pt, "server", "stop"], env=e, cwd=d, capture_output=True, timeout=60)
        subprocess.run(["pkill", "-9", "-f", d], capture_output=True, timeout=30)  # anything left on its state dir
        shutil.rmtree(d, ignore_errors=True)
    return env, teardown


def chrome_skill():
    """The Codex Chrome plugin's control-chrome SKILL.md (body), with its plugin root filled in. The plugin cache
    ships the scripts but an empty skills/ dir, so read the bundled marketplace copy (same version)."""
    root = os.path.expanduser("~/.codex/.tmp/bundled-marketplaces/openai-bundled/plugins/chrome")
    if not os.path.isfile(os.path.join(root, "skills", "control-chrome", "SKILL.md")):
        sys.exit(f"Codex Chrome plugin skill not found under {root}")
    t = open(os.path.join(root, "skills", "control-chrome", "SKILL.md")).read()
    return root, t.split("---", 2)[2].strip().replace("<plugin root>", root)


def chrome_tabs():
    """{tab id: url} for every tab in the user's Chrome (read-only, through Chrome's scripting interface)."""
    js = ('const c = Application("Google Chrome"); const o = {}; '
          'c.windows().forEach(w => w.tabs().forEach(t => { o[t.id()] = t.url(); })); JSON.stringify(o)')
    try:
        p = subprocess.run(["osascript", "-l", "JavaScript", "-e", js], capture_output=True, text=True, timeout=20)
        return {int(k): v for k, v in json.loads(p.stdout or "{}").items()}
    except (ValueError, subprocess.SubprocessError):
        return None


def close_new_tabs(before, hosts, rid=None):
    """Close tabs opened during a cic/cxc run (not in `before`) whose URL is on one of the task's hosts, and any tab
    still showing this run's pages."""
    after = chrome_tabs()
    if after is None:
        return 0
    ids = [i for i, u in after.items() if (before is not None and i not in before and any(h in (u or "") for h in hosts))
           or (rid and f"/r/{rid}/" in (u or ""))]
    for i in ids:
        js = (f'const c = Application("Google Chrome"); c.windows().forEach(w => w.tabs().forEach(t => '
              f'{{ if (String(t.id()) === "{i}") t.close(); }}));')
        subprocess.run(["osascript", "-l", "JavaScript", "-e", js], capture_output=True, timeout=20)
    return len(ids)


def close_session_tabs(env):
    """Close the tabs this run's agent session opened in Provenance Browser's group (`close --all` under the run's
    PROVENANCE_BROWSER_SESSION). Tabs of other sessions (other runs, other agents, the user) are never touched."""
    pb = [sys.executable, "-m", "provenance_browser"]
    out = subprocess.run(pb + ["close", "--all", "--target", "chrome"], env=env, capture_output=True, text=True,
                         timeout=60).stdout
    m = re.search(r"closed (\d+) tab|closed tab \d+", out)
    return 0 if not m else int(m.group(1)) if m.group(1) else 1


def group_tab_ids(env):
    """Chrome tab ids of every tab in Provenance Browser's agent group (any session), so a cic cleanup spares them."""
    pb = [sys.executable, "-m", "provenance_browser"]
    out = subprocess.run(pb + ["tabs", "--json", "--target", "chrome"], env=env, capture_output=True, text=True,
                         timeout=60).stdout
    try:
        return {t["id"] for t in json.loads(out)}
    except (ValueError, KeyError, TypeError):
        return set()


def close_cic_tabs(before, env):
    """Open-web suites: close the Chrome tabs that are new since a cic run started, except tabs in Provenance
    Browser's agent group (by Chrome tab id, read just before closing)."""
    after = chrome_tabs()
    if after is None or before is None:
        return 0
    spare = group_tab_ids(dict(env, PROVENANCE_BROWSER_HOME=CHROME_HOME, PYTHONPATH=os.path.join(ROOT, "src")))
    ids = [i for i, u in sorted(after.items(), reverse=True)
           if i not in before and i not in spare and not (u or "").startswith("chrome://")]
    for i in ids:
        js = (f'const c = Application("Google Chrome"); c.windows().forEach(w => w.tabs().forEach(t => '
              f'{{ if (String(t.id()) === "{i}") t.close(); }}));')
        subprocess.run(["osascript", "-l", "JavaScript", "-e", js], capture_output=True, timeout=20)
    return len(ids)


def run_agent(cmd, cwd, env, timeout):
    """Run the agent CLI; stop it once it has printed its result event (a backgrounded shell command or Monitor can
    keep it alive for minutes after the answer). Returns (stdout, timed_out, secs until the result event). The
    result event's own duration_ms covers only the last turn when a background task woke the agent, so it isn't used."""
    import signal
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, text=True, start_new_session=True)
    lines, done, session, t0 = [], threading.Event(), [None], time.time()

    def reader():
        for line in p.stdout:
            lines.append(line)
            if '"result"' not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "result":
                session[0] = time.time() - t0
                done.set()
        done.set()
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    timed_out = not done.wait(timeout)
    try:
        p.wait(3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
    t.join(5)
    return "".join(lines), timed_out, session[0]


def week_pct(out):
    """The seven-day Claude usage the CLI reported at the end of this session (rate_limit_event), in percent."""
    pct = None
    for line in out.splitlines():
        if '"rate_limit_event"' in line:
            try:
                info = json.loads(line).get("rate_limit_info") or {}
            except ValueError:
                continue
            w = (info.get("unifiedWindows") or {}).get("seven_day") or {}
            if w.get("utilization") is not None:
                pct = round(float(w["utilization"]) * 100, 1)
    return pct


FETCH_RE = r"\b(curl|wget|urllib|requests|httpx|http\.client)\b"


def parse_claude(out, config):
    calls, names, viol, result, models = 0, {}, 0, "", {}
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "assistant":
            for b in ev.get("message", {}).get("content", []):
                if b.get("type") == "tool_use":
                    calls += 1
                    n = b.get("name", "")
                    names[n] = names.get(n, 0) + 1
                    c = json.dumps(b.get("input", {}))
                    if n == "Bash" and re.search(FETCH_RE, c):
                        viol += 1
                    elif config == "pb" and n not in ("Bash", "Read", "ToolSearch", "Skill"):
                        viol += 1
                    elif config == "pt" and (n not in ("Bash", "Read", "ToolSearch") or
                                             (n == "Bash" and "provenance-browser" in c)):
                        viol += 1
        elif ev.get("type") == "result":
            result, models = ev.get("result") or "", ev.get("modelUsage") or {}
    tok_in = sum(m.get("inputTokens", 0) + m.get("cacheReadInputTokens", 0) + m.get("cacheCreationInputTokens", 0)
                 for m in models.values())
    tok_out = sum(m.get("outputTokens", 0) for m in models.values())
    return calls, names, viol, result, tok_in, tok_out, round(sum(m.get("costUSD", 0) for m in models.values()), 4)


def parse_codex(out, config):
    """codex exec --json: count completed tool items, take the last agent message as the result, sum turn usage."""
    calls, names, viol, msgs, tok_in, tok_out = 0, {}, 0, [], 0, 0
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "item.completed":
            it = ev.get("item") or {}
            kind = it.get("type", "")
            if kind == "agent_message":
                msgs.append(it.get("text") or "")
            elif kind in ("command_execution", "mcp_tool_call", "web_search", "file_change", "custom_tool_call",
                          "function_call", "collab_tool_call", "image_view"):
                calls += 1
                n = kind if kind != "mcp_tool_call" else f"mcp:{it.get('server')}.{it.get('tool')}"
                names[n] = names.get(n, 0) + 1
                c = json.dumps(it.get("command") or it.get("arguments") or "")
                if kind == "command_execution" and re.search(FETCH_RE, c) and "provenance-browser" not in c:
                    viol += 1
                elif config == "pbx" and kind not in ("command_execution", "image_view"):
                    viol += 1
        elif ev.get("type") == "turn.completed":
            u = ev.get("usage") or {}
            tok_in += u.get("input_tokens", 0)
            tok_out += u.get("output_tokens", 0)
    result = "\n".join(m for m in msgs if not m.startswith("::"))
    return calls, names, viol, result, tok_in, tok_out, 0


def run_one(ht, suite, config, task, tag):
    rid, run = ht.new_run(task)
    prompt = ht.prompt_for(run)
    work = tempfile.mkdtemp(prefix="pbh_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PROVENANCE_BROWSER_", "BROWSER_PY_"))}
    env["PYTHONPATH"] = os.path.join(ROOT, "src")  # this checkout's engine, not whatever is installed
    home, tabs_before = None, None
    turns = getattr(ht, "MAX_TURNS", None)
    if config in ("pb", "pbx") and suite in CHROME_SUITES:
        # its own agent session: its own current tab, and the cleanup closes only the tabs this run opened
        env.update(PROVENANCE_BROWSER_HOME=CHROME_HOME, PROVENANCE_BROWSER_TARGET="chrome",
                   PROVENANCE_BROWSER_SESSION=f"bench-{tag}-{config}-{task}-{rid}")
        tabs_before = chrome_tabs()
    elif config in ("pb", "pbx"):
        home = tempfile.mkdtemp(prefix="pbh_home_")
        env.update(PROVENANCE_BROWSER_HOME=home, PROVENANCE_BROWSER_EXT_PORT="0", PROVENANCE_BROWSER_TARGET="own",
                   PROVENANCE_BROWSER_IDLE="900")
    if config == "pb":
        full = (prompt + " Browse only with the `provenance-browser` CLI through Bash; you may Read the image and "
                "downloaded files it prints. " + NOFETCH + SUFFIX + "\n\n<skill>\n" + skill() + "\n</skill>")
        cmd = ["claude", "-p", full, "--output-format", "stream-json", "--verbose", "--model", MODEL, "--no-chrome",
               "--disallowedTools", "WebFetch,WebSearch,Agent,Task," + NOBG_TOOLS,
               "--permission-mode", "bypassPermissions"]
        cmd += ["--max-turns", str(turns)] if turns else []
        env.update(NOBG_ENV)
    elif config == "pt":
        penv, pt_teardown = pt_prepare(work, suite)
        env = {k: v for k, v in env.items() if not k.startswith("PINCHTAB_")}
        env.update(penv, **PT_ISO_ENV, **NOBG_ENV)
        full = (prompt + " Browse only with the `pinchtab` CLI through Bash; you may Read the image and downloaded "
                "files it prints. " + NOFETCH + SUFFIX + "\n\n<skill name=\"pinchtab\">\n" + pt_skill() + "\n</skill>")
        cmd = ["claude", "-p", full, "--output-format", "stream-json", "--verbose", "--model", MODEL, "--no-chrome",
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "project",
               "--disallowedTools", "WebFetch,WebSearch,Agent,Task,Skill," + NOBG_TOOLS,
               "--permission-mode", "bypassPermissions"]
        cmd += ["--max-turns", str(turns)] if turns else []
    elif config == "cic":
        full = prompt + " Use the Claude in Chrome browser tools; you may read downloaded files from disk. " + \
            NOFETCH + SUFFIX
        cmd = ["claude", "-p", full, "--output-format", "stream-json", "--verbose", "--model", MODEL, "--chrome",
               "--permission-mode", "bypassPermissions"]
        # same restriction as pb on the open web: the browser is the only way to the web; no background tasks anywhere
        cmd += ["--disallowedTools", ("WebFetch,WebSearch,Agent,Task," if suite in OPEN_WEB else "") + NOBG_TOOLS]
        cmd += ["--max-turns", str(turns)] if turns else []
        env.update(NOBG_ENV)
        tabs_before = chrome_tabs()
    else:
        cmd = [CODEX, "exec", "--json", "--skip-git-repo-check", "--ephemeral",
               "--dangerously-bypass-approvals-and-sandbox", "-C", work, "-m", CODEX_MODEL,
               "-c", f"model_reasoning_effort={CODEX_EFFORT}"]
        for plug in ("unified-computer-use", "computer-use"):
            cmd += ["-c", f'plugins."{plug}@openai-bundled".enabled=false']
        if config == "pbx":
            for plug in ("chrome", "browser"):
                cmd += ["-c", f'plugins."{plug}@openai-bundled".enabled=false']
            cmd += ["-c", "mcp_servers.node_repl.enabled=false", "-c", "web_search=disabled"]
            full = (prompt + " Browse only with the `provenance-browser` CLI through your shell; you may view the "
                    "image and downloaded files it prints. " + NOFETCH + SUFFIX + "\n\n<skill>\n" + skill() +
                    "\n</skill>")
        else:
            root, sk = chrome_skill()
            full = (prompt + " Use [@Chrome](plugin://chrome@openai-bundled): the Chrome plugin's browser-client in "
                    f"the Node REPL js tool (plugin root {root}). You may read downloaded files from disk. Close the "
                    "tabs you opened before you answer. " + NOFETCH + SUFFIX +
                    "\n\n<skill name=\"control-chrome\">\n" + sk + "\n</skill>")
            tabs_before = chrome_tabs()
        cmd.append(full)
    t0 = time.time()
    out, timed_out, session_secs = run_agent(cmd, work, env, getattr(ht, "TIMEOUT", 900))
    wall = time.time() - t0
    dur = session_secs if session_secs else wall
    os.makedirs(TX, exist_ok=True)
    with open(os.path.join(TX, f"{tag}-{config}-{task}-{rid}.jsonl"), "w") as f:
        f.write(out)
    parse = parse_codex if config in CODEX_CFGS else parse_claude
    calls, names, viol, result, tok_in, tok_out, cost = parse(out, config)
    m = re.search(r"ANSWER:.*", result, re.S)
    ans = m.group(0) if m else (result.strip().splitlines() or [""])[-1]
    if suite in OPEN_WEB:  # the benchmark's LLM judge reads the whole trajectory, not just the answer
        ok, why, score, jd = ht.check(rid, result, out)
    else:
        (ok, why), score, jd = ht.check(rid, result), None, {}
    ok = ok and bool(result)
    if config == "pt":
        pt_teardown()
    if home:
        subprocess.run(["provenance-browser", "stop"], env=env, capture_output=True, timeout=60)
        shutil.rmtree(home, ignore_errors=True)
    closed = 0
    if config in ("pb", "pbx") and suite in CHROME_SUITES:
        closed = close_session_tabs(env)
    elif suite in OPEN_WEB and config == "cic":
        closed = close_cic_tabs(tabs_before, env)
    elif config in ("cic", "cxc"):
        closed = close_new_tabs(tabs_before, ("127.0.0.1:", "localhost:") + getattr(ht, "DOMAINS", ()), rid)
    for f in glob.glob(os.path.expanduser(f"~/Downloads/*-{rid}*.csv")):  # Chrome's downloads from this run only
        os.remove(f)
    shutil.rmtree(work, ignore_errors=True)
    rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "tag": tag, "config": config, "task": task,
           "model": CODEX_MODEL + "@" + CODEX_EFFORT if config in CODEX_CFGS else MODEL,
           "ok": ok, "tokens": tok_in + tok_out, "tok_in": tok_in, "tok_out": tok_out, "tool_calls": calls,
           "tools": names, "violations": viol, "secs": round(dur), "wall": round(wall), "timed_out": timed_out,
           "cost": cost}
    if suite in OPEN_WEB:
        rec.update(score=round(score or 0, 3), judge=getattr(ht, "JUDGE", ""), judge_tokens=jd.get("judge_tokens", 0),
                   week_pct=week_pct(out))
        if jd.get("votes") is not None:  # every verdict of a majority-of-N judgment (bench/public_hard.py JUDGE_VOTES)
            rec["judge_votes"] = jd["votes"]
    detail = dict(rec, suite=suite, rid=rid, answer=ans[:200].replace(os.path.expanduser("~"), "~"), why=why[:300],
                  tabs_closed=closed, judge_detail=jd)
    with LOG_LOCK:
        os.makedirs(RESULTS, exist_ok=True)
        with open(runs_file(suite), "a") as f:
            f.write(json.dumps({k: rec[k] for k in KEEP if k in rec}) + "\n")
        with open(os.path.join(TASK_DIR, "runs_detail.jsonl"), "a") as f:  # private: answers and verdicts
            f.write(json.dumps(detail) + "\n")
        print(f"{config:3} {task:8} ok={ok!s:5} tok={rec['tokens']:>9,} calls={calls:>3} secs={rec['secs']:>4} "
              f"viol={viol} tabs={closed} | {ans[:80]!r} | {why[:120]}", flush=True)
    return rec


def wilson(k, n, z=1.96):
    """95% Wilson score interval for k passes out of n."""
    if not n:
        return 0.0, 0.0
    p, d = k / n, 1 + z * z / n
    c, h = (p + z * z / (2 * n)) / d, z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return max(0.0, c - h), min(1.0, c + h)


def table(tags, suite):
    recs = load(tags, suite)
    cfgs = [c for c in CFGS if any(r["config"] == c for r in recs)]
    print("| task | " + " | ".join(f"{c} pass | {c} tokens | {c} calls | {c} secs" for c in cfgs) + " |")
    print("|---|" + "---|" * (4 * len(cfgs)))
    for task in list(dict.fromkeys(r["task"] for r in recs)) + ["**all**"]:
        cells = []
        for c in cfgs:
            rs = [r for r in recs if r["config"] == c and (task == "**all**" or r["task"] == task)]
            if not rs:
                cells.append("- | - | - | -")
                continue
            n, k = len(rs), sum(r["ok"] for r in rs)
            ci = " ({:.0%}-{:.0%})".format(*wilson(k, n)) if task == "**all**" else ""
            cells.append(f"{k}/{n}{ci} | {sum(r['tokens'] for r in rs) / n:,.0f} | "
                         f"{sum(r['tool_calls'] for r in rs) / n:.1f} | {sum(r['secs'] for r in rs) / n:.0f}")
        print(f"| {task} | " + " | ".join(cells) + " |")


def main(argv):
    if not argv or argv[0] not in ("run", "table"):
        print(__doc__)
        return 1
    opts, pos, i = {}, [], 1
    while i < len(argv):
        if argv[i].startswith("--"):
            opts[argv[i][2:]] = argv[i + 1]
            i += 2
        else:
            pos.append(argv[i])
            i += 1
    suite = opts.get("suite", "hard")
    if suite not in PUBLISHED:
        sys.exit(f"unknown suite {suite!r}: one of {', '.join(PUBLISHED)}")
    if argv[0] == "table":
        table([t for t in opts.get("tag", "").split(",") if t], suite)
        return 0
    ht = tasks(suite)
    ht.serve()
    if suite in CHROME_SUITES and set(opts.get("configs", "pb,cic").split(",")) & {"pb", "pbx"}:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PROVENANCE_BROWSER_", "BROWSER_PY_"))}
        env.update(PYTHONPATH=os.path.join(ROOT, "src"), PROVENANCE_BROWSER_HOME=CHROME_HOME)
        st = subprocess.run([sys.executable, "-m", "provenance_browser", "status"], env=env, capture_output=True,
                            text=True, timeout=60).stdout
        if "via extension" not in st:
            sys.exit(f"{suite}: pb/pbx drive the user's Chrome here, but the extension isn't connected to the daemon "
                     f"of {CHROME_HOME} (PB_CHROME_HOME): {st.strip()}")
    todo, reps, tag = pos or list(ht.SUITES[suite]), int(opts.get("reps", 1)), opts.get("tag", "dev")

    def worker(cfg):
        # open-web suites: cic starts half way down the list, so the two configs aren't on the same site at once
        order = todo[len(todo) // 2:] + todo[:len(todo) // 2] if suite in OPEN_WEB and cfg == "cic" else todo
        stop = float(os.environ.get("BENCH_STOP_WEEK_PCT") or 101)  # usage cap: stop once the 7-day window hits it
        cap, spent = float(os.environ.get("BENCH_STOP_COST") or 1e9), 0.0  # list-price cap for this invocation
        for _ in range(reps):
            for t in order:
                rec = run_one(ht, suite, cfg, t, tag)
                spent += rec.get("cost") or 0
                if (rec.get("week_pct") or 0) >= stop:
                    print(f"{cfg}: stopping, seven-day usage at or above {stop}%", flush=True)
                    return
                if spent >= cap:
                    print(f"{cfg}: stopping, list-price cost ${spent:.2f} reached BENCH_STOP_COST", flush=True)
                    return

    ths = [threading.Thread(target=worker, args=(c,)) for c in opts.get("configs", "pb,cic").split(",")]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
