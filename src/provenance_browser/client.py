"""Thin client for the daemon: find it (or start it), send one JSON line, read one back. Import-light on purpose
(json/os/socket only): this is the CLI's whole hot path, so a warm call costs a Python start plus one local
round trip."""
import json, os, signal, socket, sys, time

from . import config as cfg


def read_state():
    try:
        with open(cfg.STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _connect(st, timeout):
    if st.get("sock"):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(st["sock"])
        except OSError:
            s.close()
            raise
        return s
    return socket.create_connection(("127.0.0.1", int(st["port"])), timeout=timeout)


def _recv_line(s):
    buf = bytearray()
    while True:
        chunk = s.recv(1 << 20)
        if not chunk:
            raise ConnectionError("the daemon closed the connection")
        buf += chunk
        if buf.endswith(b"\n") or b"\n" in chunk:
            return json.loads(bytes(buf).split(b"\n", 1)[0])


# Which agent session a command comes from: each session gets its own current tab, and only closes tabs it opened.
# An explicit PROVENANCE_BROWSER_SESSION (or --session) wins; else the agent app's own session id; else the terminal.
SESSION_VARS = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "GEMINI_SESSION_ID",
                "CURSOR_SESSION_ID", "TERM_SESSION_ID", "ITERM_SESSION_ID")


def session_id(default="default"):
    v = cfg.env("SESSION")
    if v:
        return v
    for k in SESSION_VARS:
        if os.environ.get(k):
            return f"{k.split('_')[0].lower()}:{os.environ[k]}"
    return default


def owner_pid():
    """The process this client's session belongs to, when the environment says (an explicit OWNER_PID, or an agent
    app that exports its own pid); else the daemon works it out from the process tree."""
    for key in (cfg.ENV_PREFIX + "OWNER_PID", cfg.LEGACY_PREFIX + "OWNER_PID", "CLAUDE_PID"):
        v = (os.environ.get(key) or "").strip()
        if v.isdigit() and int(v) > 1:
            return int(v)
    return None


def _req(st, cmd, args, opts):
    opts = dict(opts or {})
    opts.setdefault("_session", session_id())
    opts.setdefault("_cpid", os.getpid())
    if "_owner" not in opts:
        o = owner_pid()
        if o:
            opts["_owner"] = o
    return json.dumps({"token": st["token"], "cmd": cmd, "args": [str(a) for a in args], "opts": opts}
                      ).encode() + b"\n"


def stale_token(res):
    return isinstance(res, dict) and not res.get("ok") and str(res.get("out", "")).startswith("forbidden")


def call(st, cmd, args=(), opts=None, timeout=60):
    """One request on a fresh connection -> {"ok", "out"}. Raises OSError when the daemon isn't there. A daemon
    that was replaced since `st` was read (another client restarted it) is looked up again, once."""
    for attempt in (0, 1):
        s = _connect(st, min(timeout, 10))
        try:
            s.settimeout(timeout)
            s.sendall(_req(st, cmd, args, opts))
            res = _recv_line(s)
        finally:
            s.close()
        if attempt or not stale_token(res):
            return res
        fresh = read_state()
        if not fresh or fresh.get("token") == st.get("token"):
            return res
        st.update(fresh)
    return res


class Conn:
    """A persistent connection: many requests, one socket (the MCP server and the Python API keep one)."""

    def __init__(self, st):
        self.st, self.s = st, _connect(st, 10)

    def request(self, cmd, args=(), opts=None, timeout=60):
        self.s.settimeout(timeout)
        self.s.sendall(_req(self.st, cmd, args, opts))
        res = _recv_line(self.s)
        if stale_token(res):  # the daemon behind this path was replaced: redial with its new token
            raise ConnectionError("the daemon was restarted by another client")
        return res

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def compatible(st):
    """Whether this client can use the running daemon as is. A daemon started from this same package must run its
    current code (edits restart it); one started from another checkout or install that speaks the same protocol is
    shared rather than restarted, so clients of different versions stop killing each other's daemon (and the
    extension connection, tabs and refs with it)."""
    if not st or st.get("v") != cfg.PROTO:
        return False
    return st.get("pkg", cfg.PKG_DIR) != cfg.PKG_DIR or st.get("code") == cfg.code_stamp()


def responds(st):
    """The daemon answers at all (whatever its protocol)."""
    try:
        return call(st, "ping", timeout=5).get("ok", False)
    except (OSError, ValueError, KeyError):
        return False


def alive(st):
    if not st or st.get("v") != cfg.PROTO:
        return False
    try:
        return call(st, "ping", timeout=5).get("ok", False)
    except (OSError, ValueError):
        return False


def warm_state():
    """The running daemon's state when it's current code and its process is up (no round trip), else None."""
    st = read_state()
    if (compatible(st) and pid_alive(st.get("pid")) and (not st.get("sock") or os.path.exists(st["sock"]))):
        return st
    return None


def stop_daemon(st, wait=15):
    try:
        if st.get("v") != cfg.PROTO:
            raise OSError("older daemon")
        call(st, "stop", timeout=10)
    except Exception:
        try:
            os.kill(st["pid"], signal.SIGTERM)
        except (OSError, KeyError, TypeError):
            pass
    end = time.time() + wait
    while time.time() < end:
        if not pid_alive(st.get("pid")):
            return
        time.sleep(0.1)
    try:
        os.kill(st["pid"], signal.SIGKILL)
    except (OSError, KeyError, TypeError):
        pass


def ext_connected(st):
    try:
        return json.loads(call(st, "ext_status", timeout=5)["out"]).get("connected", False)
    except Exception:
        return False


def daemon_cmd(mode, cdp):
    """argv that starts the daemon with this same package, whether installed, editable or on a sys.path entry."""
    parent = os.path.dirname(cfg.PKG_DIR)
    boot = (f"import sys; sys.path.insert(0, {parent!r}); from provenance_browser.cli import main; "
            "sys.exit(main(sys.argv[1:]))")
    return [sys.executable, "-c", boot, "__daemon", mode, cdp or "", str(cfg.IDLE), str(cfg.EXT_PORT)]


def start(g):
    """Start a daemon (stopping one that runs other code), under the start lock. Returns its state."""
    import fcntl, subprocess
    os.makedirs(cfg.HOME, mode=0o700, exist_ok=True)
    cdp = g.get("cdp") or cfg.CDP
    with open(os.path.join(cfg.HOME, ".start.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = read_state()
        if alive(st) and compatible(st):
            return st, False  # someone else started it meanwhile (or it's another checkout's, same protocol)
        if st and pid_alive(st.get("pid")):
            if int(st.get("v") or 0) > cfg.PROTO and responds(st):
                raise SystemExit(
                    f"a newer provenance-browser daemon (protocol {st.get('v')}, from {st.get('pkg', '?')}) runs in "
                    f"{cfg.HOME}; this client ({cfg.PKG_DIR}) speaks protocol {cfg.PROTO}. Update this client, or "
                    f"give it its own state folder with {cfg.ENV_NAME}_HOME. Not restarting the daemon, since that "
                    "would cut off the agents using it.")
            stop_daemon(st)  # a daemon running older code of this package (or an older protocol)
        mode = "headed" if g.get("headed") else "headless"
        with open(cfg.LOG, "a") as log:
            proc = subprocess.Popen(daemon_cmd(mode, cdp), stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True, cwd=cfg.HOME)
        import threading  # a long-lived caller (MCP server, Python API) reaps it when it exits: no zombies
        threading.Thread(target=proc.wait, daemon=True).start()
        end = time.time() + 45
        while time.time() < end:
            s = read_state()
            if s and s.get("pid") == proc.pid and alive(s):
                return s, True
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        tail = ""
        try:
            with open(cfg.LOG) as f:
                tail = f.read()[-1500:]
        except OSError:
            pass
        raise SystemExit("browser didn't start" + (f":\n{tail}" if tail else ""))


def wait_for_ext(st, g, fresh):
    """Give a paired extension a few seconds to (re)connect, so the default target is the user's Chrome when it's
    there. Only for a fresh daemon or an explicit --target chrome."""
    from .pairing import read_pair
    target = (g.get("target") or cfg.TARGET or "auto").lower()
    if target == "own" or g.get("cdp") or cfg.CDP or g.get("headed") or g.get("headless") or not st.get("ext_port"):
        return
    if target != "chrome" and not fresh:
        return
    pair = read_pair()
    wait = 0
    if target == "chrome":
        wait = 12 if pair.get("token") else 0
    elif pair.get("token") and (time.time() - float(pair.get("last_seen") or 0) < 30 * 86400 or (
            not pair.get("last_seen") and time.time() - float(pair.get("created") or 0) < 3 * 86400)):
        wait = 8
    end = time.time() + wait
    while time.time() < end and not ext_connected(st):
        time.sleep(0.2)


def ensure(g):
    """A running daemon with current code (starting it if needed), as its state dict."""
    st = warm_state()
    fresh = False
    if st is None or not alive(st):
        st, fresh = start(g)
    wait_for_ext(st, g, fresh)
    return st


def request(g, cmd, args=(), opts=None, timeout=60):
    """The CLI's hot path: straight to a warm daemon (no ping first); start one only when that fails."""
    st = warm_state()
    target = (g.get("target") or cfg.TARGET or "auto").lower()
    if st is not None and target != "chrome":
        try:
            return st, call(st, cmd, args, opts, timeout)
        except (ConnectionRefusedError, FileNotFoundError, ConnectionError):
            pass  # gone between the check and the call: start a new one
    st = ensure(g)
    return st, call(st, cmd, args, opts, timeout)
