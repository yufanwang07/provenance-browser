"""Which agent sessions are still around, so tabs nobody will come back for get closed.

Every command carries its session name (see client.session_id). The daemon also learns the session's *owner*: the
long-lived process behind it (the agent app, an MCP server, a Python script using the API). Clients name it when
they know it (client.owner_pid: PROVENANCE_BROWSER_OWNER_PID, or an agent app's own pid variable); otherwise
the daemon walks up from the calling process past shells and wrappers to the nearest agent app, else the first
process that isn't a shell. A session whose owner process has exited (pid gone, or reused by another process) is
dead, and the tabs it opened are orphans.

The map {session: owner pid, its start time, last command} is machine-wide (one small JSON file in the shared state
folder, under a lock), since several daemons may drive the same Chrome tab group."""
import fcntl, json, os, subprocess, time

from . import config as cfg

# wrappers between an agent and the CLI: never the owner
SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "mksh", "tcsh", "csh", "nu", "pwsh", "env", "timeout",
          "gtimeout", "nohup", "nice", "sudo", "doas", "xargs", "time", "script", "stdbuf", "caffeinate", "login",
          "uv", "uvx", "npx", "npm", "pnpm", "yarn", "bun", "make", "provenance-browser"}
# agent apps (process names): the nearest one up the tree owns the session
AGENT_APPS = {"claude", "codex", "gemini", "cursor-agent", "aider", "opencode", "goose", "amp", "qwen", "crush",
              "droid", "kiro", "copilot", "agy"}
REGISTRY_NAME = "sessions.json"
WRITE_EVERY = 30.0          # refresh a session's "last command" time in the file at most this often
FORGET_AFTER = 3 * 86400    # drop entries of dead sessions not seen for this long


def proc_table():
    """{pid: (ppid, start, name)} for every process (one `ps` call). start = the process's start time as text (pid
    reuse check); name = the executable's base name."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,lstart=,comm="], capture_output=True, text=True,
                             timeout=10, env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in out.splitlines():
        parts = line.split(None, 7)  # pid ppid Dow Mon DD HH:MM:SS YYYY comm (comm may contain spaces)
        if len(parts) < 8 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        table[int(parts[0])] = (int(parts[1]), " ".join(parts[2:7]), os.path.basename(parts[7].strip()))
    return table


def proc_start(pid, table=None):
    if table is not None:
        row = table.get(pid)
        return row[1] if row else None
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True,
                             timeout=10, env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return " ".join(out.split()) or None


def pid_exists(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def alive(pid, start=None, table=None):
    """The process `pid` is still the one that was recorded (same start time when one was recorded)."""
    if not pid or not pid_exists(pid):
        return False
    if not start:
        return True
    now = proc_start(pid, table)
    return now is None or now == start  # can't tell: assume it is


def _name(row):
    n = row[2].lower()
    return n[:-4] if n.endswith(".exe") else n


def find_owner(pid, table=None):
    """The long-lived process a command from process `pid` (the CLI client) belongs to: the nearest agent app up the
    tree, else the first ancestor that isn't a shell or wrapper. None when there is none (reached init)."""
    table = proc_table() if table is None else table
    chain, seen, p = [], set(), pid
    while p in table and p not in seen and len(chain) < 64:
        seen.add(p)
        p = table[p][0]
        if p <= 1 or p not in table:
            break
        chain.append(p)
    for p in chain:
        if _name(table[p]) in AGENT_APPS:
            return p
    for p in chain:
        if _name(table[p]) not in SHELLS:
            return p
    return None


class Registry:
    """The machine-wide {session: {"pid", "start", "seen", "how"}} map."""

    def __init__(self, folder=None):
        self.folder = folder or cfg.SHARED
        self.path = os.path.join(self.folder, REGISTRY_NAME)
        self.cache = {}       # session -> entry as last read or written here
        self.written = {}     # session -> time this process last wrote its entry
        self.read_at = 0.0

    def _update(self, fn):
        try:
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
            with open(self.path + ".lock", "a") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                try:
                    with open(self.path) as f:
                        d = json.load(f)
                    if not isinstance(d, dict):
                        d = {}
                except (OSError, ValueError):
                    d = {}
                before = json.dumps(d, sort_keys=True)
                fn(d)
                if json.dumps(d, sort_keys=True) != before:
                    tmp = self.path + f".{os.getpid()}"
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w") as f:
                        json.dump(d, f)
                    os.replace(tmp, self.path)
                self.cache, self.read_at = d, time.time()
                return d
        except OSError:
            return self.cache

    def load(self, max_age=0.0):
        if max_age and time.time() - self.read_at < max_age:
            return self.cache
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.cache = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            self.cache = self.cache or {}
        self.read_at = time.time()
        return self.cache

    def get(self, session):
        return self.cache.get(session) or self.load(max_age=5).get(session)

    def note(self, session, cpid=None, owner=None, how=""):
        """A command from `session` arrived (from client process `cpid`, naming `owner` if it knows it): remember
        its owner and when it was last heard from. Cheap when nothing changed (no `ps`, no write)."""
        if not session:
            return None
        if session == "default":  # shared by any client that names no session: no single owner
            return None
        now = time.time()
        cur = self.cache.get(session) or self.load(max_age=60).get(session) or {}
        if owner:
            pid, how = int(owner), how or "named"
        elif cur.get("pid") and pid_exists(cur["pid"]) and (now - self.written.get(session, 0) < WRITE_EVERY
                                                           or alive(cur["pid"], cur.get("start"))):
            pid, how = cur["pid"], cur.get("how", "")  # the known owner still runs: no need to look again
        elif cpid:
            pid, how = find_owner(int(cpid)), "walk"
        else:
            pid, how = None, ""
        if cur and pid == cur.get("pid") and now - self.written.get(session, 0) < WRITE_EVERY:
            return cur
        same = pid == cur.get("pid") and cur.get("start")
        entry = {"pid": pid, "start": cur["start"] if same else (proc_start(pid) if pid else None), "seen": now,
                 "how": how}

        def put(d):
            d[session] = entry
            for s in [s for s, e in d.items() if isinstance(e, dict) and now - float(e.get("seen") or 0) > FORGET_AFTER
                      and not alive(e.get("pid"), e.get("start"))]:
                del d[s]
        self._update(put)
        self.written[session] = now
        return entry

    def forget(self, sessions):
        sessions = set(sessions)
        if sessions:
            self._update(lambda d: [d.pop(s, None) for s in sessions])

    def state(self, session, table=None):
        """"alive", "dead" or "unknown" (no owner on record: never treated as dead)."""
        e = self.get(session)
        if not e or not e.get("pid"):
            return "unknown"
        return "alive" if alive(e["pid"], e.get("start"), table) else "dead"

    def seen(self, session):
        e = self.get(session)
        return float(e.get("seen") or 0) if e else 0.0

    def sessions_of(self, pid):
        return [s for s, e in self.load().items() if isinstance(e, dict) and e.get("pid") == int(pid)]


def fmt_age(secs):
    secs = max(0, int(secs))
    if secs < 120:
        return f"{secs}s"
    if secs < 7200:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"
