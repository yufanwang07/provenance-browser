"""The persistent daemon: one process that keeps the browsers (the user's Chrome via the extension bridge, and the
private Playwright browser) warm, so separate CLI calls, MCP tool calls and Python callers share tabs, logins and
element refs without cold starts.

IPC: newline-delimited JSON over a Unix socket in the 0700 state folder (localhost TCP + token where Unix sockets
aren't available). Connections may stay open for many requests (the MCP server keeps one); each connection has its
own thread. Commands for the user's Chrome run right there, side by side (one at a time per tab, see ChromeTarget),
so calls an agent sends together, or several agents' calls, don't queue behind each other. Everything else (the
private Playwright browser, whose sync API is bound to one thread, and daemon housekeeping) runs on the main thread
in turn. Exits after IDLE seconds without commands unless the extension is connected."""
import json, os, queue, secrets, signal, socket, sys, threading, time, traceback

from . import config as cfg
from .actions import DIALOG_STOPS, READS, join_text_target, parse_steps
from .chrome_bridge import ChromeTarget, ExtBridge
from .pairing import pair_label, save_pair_window
from .util import UserError, cap_out, clip

QUIET = {"ping", "ext_status", "reap"}  # don't count as activity for the idle timer
HUB_CMDS = {"status", "ext_reset", "pair_open", "pair_close", "own_close", "stop", "reap"}


class Hub:
    def __init__(self, mode, cdp, ext_port):
        self.mode, self.cdp_url = mode, cdp
        self.own = None
        self.own_last = 0.0
        self.bridge = ExtBridge(ext_port) if ext_port else None
        self.chrome = ChromeTarget(self.bridge) if self.bridge else None
        from .reaper import Registry
        self.reg = Registry()
        self.chrome_reaped = 0.0

    def note(self, opts):
        """Remember which process a command's session belongs to (for reaping its tabs once it's gone)."""
        try:
            owner = opts.get("_owner")
            self.reg.note(str(opts.get("_session") or "default"), opts.get("_cpid"),
                          int(owner) if str(owner or "").isdigit() else None)
        except Exception:  # noqa: BLE001 (bookkeeping never fails a command)
            traceback.print_exc()

    def reap(self, opts, auto=False):
        """Close orphaned agent tabs (see Target.orphans); `reap --dry-run` only lists them. -> report text."""
        from .reaper import proc_table
        ro, sessions = {}, set()
        if opts.get("reap_session"):
            sessions.add(str(opts["reap_session"]))
        if opts.get("owner") not in (None, True):
            if not str(opts["owner"]).isdigit():
                raise UserError("--owner takes a process id")
            sessions |= set(self.reg.sessions_of(int(opts["owner"])))
        if opts.get("reap_session") or opts.get("owner") not in (None, True):
            ro["sessions"] = sessions
            if not sessions:
                return "no agent session on record for that owner: nothing to close"
        if opts.get("idle") not in (None, True):
            try:
                ro["idle"] = float(opts["idle"]) * 60
            except ValueError:
                raise UserError("--idle takes minutes")
        if not auto:
            ro["grace"] = 0.0
        if opts.get("chrome"):
            ro["chrome"] = True
        dry = bool(opts.get("dry-run") or opts.get("list"))
        table = proc_table()
        lines, closed, n = [], 0, 0
        for name, t in self.reap_targets(auto):
            if t is self.chrome:
                try:
                    with t.turn():
                        t.begin({"_session": "\0reaper"})
                        t.sync()
                        found = t.orphans(self.reg, ro, table=table)
                        done = [] if dry else t.reap(found)
                        heads = {p: f"tab {p} · {clip(t.urls.get(p, ''), 100)}" for p, _, _ in found}
                except UserError as e:
                    lines.append(f"  chrome: {e}")
                    continue
            else:
                found = t.orphans(self.reg, ro, table=table)
                heads = {}
                for p, _, _ in found:
                    try:
                        heads[p] = f"tab {p} · {clip(t.pages[p].url, 100)}"
                    except Exception:  # noqa: BLE001
                        heads[p] = f"tab {p}"
                done = [] if dry else t.reap(found)
            n += len(found)
            closed += len(done)
            for p, sess, why in found:
                mark = "" if dry else (" (closed)" if p in done else " (couldn't close)")
                lines.append(f"  {name} {heads.get(p, f'tab {p}')} · session {clip(sess, 60)}: {why}{mark}")
        if auto:
            if closed:
                print(f"{time.strftime('%H:%M:%S')} reaper closed {closed} tab(s):\n" + "\n".join(lines), flush=True)
            return ""
        if not n:
            return "no orphaned agent tabs"
        head = f"{n} orphaned agent tab(s)" + (" (--dry-run: nothing closed)" if dry else f", closed {closed}")
        return "\n".join([head] + lines)

    def reap_targets(self, auto):
        out = []
        if self.own is not None and not self.own.closed:
            out.append(("cdp" if self.own.user_browser else "own", self.own))
        if self.bridge and self.bridge.connected():
            # one daemon (the one holding the extension port) does the periodic pass over the user's Chrome
            if not auto or (self.bridge.mode == "owner" and time.time() - self.chrome_reaped >= 5 * cfg.REAP_EVERY):
                self.chrome_reaped = time.time()
                out.append(("chrome", self.chrome))
        return out

    def housekeeping(self):
        """The periodic pass (main thread, between commands): close orphaned tabs, pause idle ones."""
        try:
            self.reap({}, auto=True)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        if self.own is not None and not self.own.closed:
            try:
                self.own.freeze_idle()
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def orphan_note(self, target):
        try:
            n = len(target.orphans(self.reg))
        except Exception:  # noqa: BLE001
            return ""
        return f"({n} orphaned agent tab(s): their session ended or went idle; `reap` closes them)" if n else ""

    def own_target(self, opts):
        cdp = opts.get("cdp") or None
        if opts.get("headed"):
            self.mode = "headed"
        elif opts.get("headless"):
            self.mode = "headless"
        if cdp:
            self.cdp_url = cdp
        elif opts.get("headed") or opts.get("headless"):
            self.cdp_url = None
        want = "cdp" if self.cdp_url else self.mode
        o = self.own
        if o is not None and (o.closed or (o.cdp_url and "cdp" or o.mode) != want
                              or (self.cdp_url and o.cdp_url != self.cdp_url)):
            self.close_own()
        if self.own is None:
            from .playwright_backend import OwnTarget  # Playwright loads only when needed
            self.own = OwnTarget(self.mode, self.cdp_url)
        self.own_last = time.time()
        return self.own

    def close_own(self):
        if self.own is not None:
            self.own.close()
            self.own = None

    def pick(self, opts):
        t = (opts.get("target") or "auto").lower()
        if t not in ("auto", "chrome", "own"):
            raise UserError("--target is chrome, own or auto")
        if t == "own" or opts.get("cdp") or opts.get("headed") or opts.get("headless"):
            return self.own_target(opts)
        if t == "chrome":
            if not self.bridge:
                raise UserError(f"the extension bridge is off ({cfg.ENV_NAME}_EXT_PORT=0)")
            if not self.bridge.connected():
                self.bridge.call("info", {})  # raises the helpful error
            return self.chrome
        if self.bridge and self.bridge.connected():
            return self.chrome
        return self.own_target(opts)

    def login_target(self, opts):
        """Signing in happens in the user's real Chrome, never silently in the private profile: `login` goes to the
        extension, and when it isn't connected that's an error saying how to connect it. Only an explicit
        `--target own` (or --cdp) signs in elsewhere."""
        t = (opts.get("target") or "auto").lower()
        if t == "own" or opts.get("cdp"):
            return self.own_target(opts)
        if t not in ("auto", "chrome"):
            raise UserError("--target is chrome, own or auto")
        if self.bridge and self.bridge.connected():
            return self.chrome
        raise UserError(login_needs_chrome(self.bridge))

    def status(self, opts):
        lines = []
        if self.bridge and self.bridge.connected():
            try:
                with self.chrome.turn():
                    self.chrome.begin(opts)
                    note = self.bridge.shared_note()
                    lines.append(self.chrome.cmd_status([], opts) + (f" ({note})" if note else ""))
            except UserError as e:
                lines.append(f"chrome extension: {e}")
        else:
            paired = pair_label()
            if self.bridge and time.time() - self.bridge.knocked < 120:
                paired = f"installed in Chrome but not paired: `{cfg.setup_cmd()}`, then the human clicks Approve"
            why = self.bridge.error if self.bridge and self.bridge.error else (
                self.bridge.stopped_by_user if self.bridge and self.bridge.stopped_by_user else "")
            lines.append(f"chrome extension: not connected ({paired}" + (f"; {why}" if why else "") + ")"
                         if self.bridge else "chrome extension bridge: off")
        if self.own is not None and not self.own.closed:
            lines.append(self.own.cmd_status([], {}))
        else:
            lines.append(f"own browser: not started (profile {cfg.PROFILE})")
        default = "chrome" if self.bridge and self.bridge.connected() else "own"
        lines.append(f"default target: {default} (--target chrome|own to choose)")
        return "\n".join(lines)

    def lane(self, cmd, opts):
        """Where a command runs: "now" (no browser state), "chrome" (its own thread, beside others) or "main" (the
        main thread, in turn: the Playwright browser and daemon housekeeping)."""
        if cmd in ("ping", "ext_status"):
            return "now"
        if cmd in HUB_CMDS or not self.bridge or opts.get("cdp") or opts.get("headed") or opts.get("headless"):
            return "main"
        t = (opts.get("target") or "auto").lower()
        if t == "chrome" or (t == "auto" and self.bridge.connected()):
            return "chrome"
        return "main"

    def run(self, cmd, args, opts):
        if cmd == "ping":
            return "pong"
        if cmd == "status":
            return self.status(opts)
        if cmd == "ext_status":
            b = self.bridge
            return json.dumps({"connected": bool(b and b.connected()), "error": b.error if b else "off",
                               "info": b.info if b else {}, "knocked": b.knocked if b else 0})
        if cmd == "ext_reset":
            if self.bridge:
                self.bridge.drop()
            return "ok"
        if cmd == "pair_open":  # `setup chrome`: let the extension fetch the token after a click on Approve
            if self.bridge and self.bridge.mode == "relay":
                o = self.bridge.owner
                raise UserError(f"another provenance-browser daemon (pid {o.get('pid')}, state {o.get('home')}) holds "
                                f"the extension port {self.bridge.port}: pair from there, or stop it first")
            if not self.bridge or self.bridge.error:
                raise UserError("the extension bridge isn't listening" + (f" ({self.bridge.error})" if self.bridge
                                                                           else f" ({cfg.ENV_NAME}_EXT_PORT=0)"))
            code = f"{secrets.randbelow(9000) + 1000}"
            self.bridge.pair_window = {"code": code, "until": time.time() + float(args[0] if args else 600)}
            save_pair_window(self.bridge.pair_window)
            return json.dumps({"code": code, "port": self.bridge.port})
        if cmd == "pair_close":
            if self.bridge:
                self.bridge.pair_window = None
            save_pair_window(None)
            return "ok"
        if cmd == "own_close":
            self.close_own()
            return "closed"
        if cmd == "reap":
            return self.reap(opts)
        args = join_text_target(cmd, args)
        target = self.login_target(opts) if cmd == "login" else self.pick(opts)
        with target.turn():  # a batch keeps its tabs to itself until its last step
            if cmd == "batch":
                return self.batch(target, args, opts)
            out = target.run(cmd, args, opts)
            if cmd in ("tabs", "tab") and not args and not opts.get("json"):
                note = self.orphan_note(target)
                out = f"{out}\n{note}" if note else out
            return out

    def batch(self, target, args, opts):
        steps = parse_steps(args, opts)
        if not steps:
            raise UserError("usage: batch \"click e3\" \"type e5 'hi' --submit\" ... | batch '<json list>'")
        out, last = [], None
        shared = {k: opts[k] for k in ("target", "tab", "timeout", "headed", "headless", "cdp", "vision", "_session")
                  if k in opts}
        for i, (cmd, a, o) in enumerate(steps, 1):
            if cmd in ("batch", "stop", "pair", "unpair", "login", "status"):
                raise UserError(f"step {i}: {cmd} can't run inside batch")
            last = cmd
            a = join_text_target(cmd, a)
            try:
                res = target.run(cmd, a, {**shared, **o, "quiet": True} if cmd not in READS else {**shared, **o})
            except UserError as e:
                out.append(f"{i}. {cmd} FAILED: {e}")
                if len(steps) > i:
                    out.append(f"(stopped; {len(steps) - i} step(s) not run)")
                break
            except Exception as e:
                out.append(f"{i}. {cmd} FAILED: {type(e).__name__}: {clip(str(e).strip(), 300)}")
                if len(steps) > i:
                    out.append(f"(stopped; {len(steps) - i} step(s) not run)")
                break
            out.append(f"{i}. {res}" if cmd in READS else f"{i}. " + res.replace("\n", "\n   "))
        else:
            last = last if last in READS else None
        if last is None or (out and "FAILED" in out[-1] or out and out[-1].startswith("(stopped")):
            try:
                target.begin(opts)
                pid = target.pid_for({k: v for k, v in opts.items() if k == "tab"})
                if pid in target.live_pids() and pid not in target.dialogs:  # (a waiting dialog freezes the page)
                    now = target.update(pid)
                    if now and now[0].startswith("→ ") and now[0] in "\n".join(out):
                        now = now[1:]
                    out += ["now:"] + now
            except UserError:
                pass
            except DIALOG_STOPS:
                out += target.dialog_notes
                target.dialog_notes = []
        return "\n".join(out)


def login_needs_chrome(bridge):
    why = ("the extension bridge is off: " + cfg.ENV_NAME + "_EXT_PORT=0" if not bridge else
           bridge.stopped_by_user or bridge.error or "")
    return (f"login needs the user's own Chrome (their real profile and logins), and the Chrome extension isn't "
            f"connected{f' ({why})' if why else ''}. Ask the human to connect it once with `{cfg.setup_cmd()}` (they "
            "click Approve in Chrome), or, if it's already set up, to open Chrome / press Resume in the extension "
            "popup; then run login again. Don't sign in on the private browser instead.")


def listen():
    """The daemon's listening socket: a Unix socket in the private state folder when the platform has them (and the
    path fits), else 127.0.0.1 on a free port. Returns (socket, address fields for daemon.json)."""
    if hasattr(socket, "AF_UNIX") and len(cfg.SOCK.encode()) < 100:
        try:
            os.unlink(cfg.SOCK)
        except FileNotFoundError:
            pass
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)  # owner-only socket
        try:
            s.bind(cfg.SOCK)
        finally:
            os.umask(old)
        s.listen(64)
        return s, {"sock": cfg.SOCK}
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(64)
    return s, {"port": s.getsockname()[1]}


def write_state(d):
    tmp = cfg.STATE + f".{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, cfg.STATE)


def handle(hub, token, raw, on_main=None):
    """One request line -> (response dict, stop?). on_main(fn) runs fn on the main thread and returns its result
    (the daemon's connection threads pass it; called without it, everything runs right here)."""
    try:
        req = json.loads(raw)
    except ValueError:
        return {"ok": False, "out": "bad request"}, False
    if not isinstance(req, dict) or not secrets.compare_digest(str(req.get("token", "")), token):
        from . import __version__
        return {"ok": False, "out": (
            f"forbidden: this client's token is for an earlier daemon, not this one (pid {os.getpid()}, "
            f"{cfg.PKG_DIR}, v{__version__}, started {time.strftime('%H:%M:%S', time.localtime(STARTED))}). "
            f"Another client replaced the daemon in {cfg.HOME}; run the command again (it rereads the daemon's "
            "state).")}, False
    cmd = req.get("cmd", "")
    if cmd == "stop":
        return {"ok": True, "out": "stopped"}, True
    args, opts = req.get("args") or [], req.get("opts") or {}
    if cmd not in QUIET and cmd not in HUB_CMDS and isinstance(opts, dict):
        hub.note(opts)
    t0 = time.perf_counter()
    lane = hub.lane(cmd, opts) if on_main else "now"
    if lane == "chrome" and (opts.get("target") or "auto").lower() == "auto":
        opts = {**opts, "target": "chrome"}  # never start the Playwright browser off the main thread

    def work():
        try:
            return cap_out(hub.run(cmd, args, opts)), True
        except UserError as e:
            return str(e), False
        except SystemExit as e:  # never let a stray exit take the daemon down
            return f"error: {e}", False
        except Exception as e:
            traceback.print_exc()
            return f"{type(e).__name__}: {clip(str(e).strip(), 800)}", False

    out, ok = on_main(work) if lane == "main" else work()
    res = {"ok": ok, "out": out, "ms": round((time.perf_counter() - t0) * 1000, 1)}
    b = hub.bridge
    if b and not b.connected() and time.time() - b.knocked < 120:
        res["knock"] = True  # an unpaired extension knocked lately: the CLI says so (saves it a round trip)
    return res, False


STARTED = time.time()


def serve(mode, cdp, idle, ext_port):
    from . import __version__
    os.makedirs(cfg.HOME, mode=0o700, exist_ok=True)
    token = secrets.token_hex(16)
    hub = Hub(mode, cdp, ext_port)
    lsock, addr = listen()
    lsock.settimeout(1.0)
    jobs = queue.Queue()  # (fn, result box, done event): work for the main thread
    st = {"last": time.time(), "stop": False, "busy": 0, "reaped": time.time()}
    st_lock = threading.Lock()
    conns = set()
    write_state({"pid": os.getpid(), **addr, "token": token, "mode": mode, "cdp": cdp, "ext_port": ext_port,
                 "v": cfg.PROTO, "code": cfg.code_stamp(), "started": time.time(), "python": sys.executable,
                 "pkg": cfg.PKG_DIR, "version": __version__})

    def halt(*_):
        st["stop"] = True
        jobs.put(None)  # wake the main loop
    signal.signal(signal.SIGTERM, halt)
    ext = (f"extension bridge 127.0.0.1:{ext_port}" + (
        f" {hub.bridge.shared_note()}" if hub.bridge.mode == "relay" else
        f" FAILED: {hub.bridge.error}" if hub.bridge.error else "") if hub.bridge else "extension bridge off")
    where = addr.get("sock") or f"127.0.0.1:{addr.get('port')}"
    print(f"browser daemon up on {where} mode={mode} cdp={cdp}; {ext}", flush=True)

    def on_main(fn):
        box, done = [], threading.Event()
        jobs.put((fn, box, done))
        done.wait()
        return box[0]

    def client(c):
        """One connection: its requests in order, each answered before the next is read."""
        buf = bytearray()
        try:
            while not st["stop"]:
                c.settimeout(None)
                chunk = c.recv(1 << 20)
                if not chunk:
                    return
                buf += chunk
                if len(buf) > 64 * 1024 * 1024:
                    return
                while b"\n" in buf and not st["stop"]:
                    line, _, rest = bytes(buf).partition(b"\n")
                    buf = bytearray(rest)
                    quiet = False
                    try:
                        quiet = json.loads(line).get("cmd") in QUIET
                    except (ValueError, AttributeError):
                        pass
                    with st_lock:
                        st["busy"] += 1
                        if not quiet:
                            st["last"] = time.time()
                    try:
                        res, quit_ = handle(hub, token, line, on_main)
                    finally:
                        with st_lock:
                            st["busy"] -= 1
                            if not quiet:
                                st["last"] = time.time()
                    c.settimeout(30)
                    c.sendall(json.dumps(res).encode() + b"\n")
                    if quit_:
                        halt()
        except OSError:
            pass
        finally:
            conns.discard(c)
            try:
                c.close()
            except OSError:
                pass

    def accept():
        while not st["stop"]:
            try:
                c, _ = lsock.accept()
            except socket.timeout:
                continue
            except OSError:
                if st["stop"]:
                    return
                time.sleep(0.05)
                continue
            conns.add(c)
            threading.Thread(target=client, args=(c,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    why = "stop"
    try:
        while not st["stop"]:
            try:
                job = jobs.get(timeout=1.0)
            except queue.Empty:
                job = None
            if job is not None:
                fn, box, done = job
                try:
                    box.append(fn())
                except BaseException as e:  # noqa: BLE001 (work() catches its own; this keeps the loop alive)
                    box.append((f"{type(e).__name__}: {e}", False))
                finally:
                    done.set()
            elif hub.own is not None and hub.own.dialogs and not hub.own.closed:
                try:  # a dialog nobody answered: dismiss it after DIALOG_TIMEOUT so the page doesn't stay frozen
                    hub.own.expire_dialogs()
                except BaseException:  # noqa: BLE001
                    pass
            now = time.time()
            if cfg.REAP_EVERY and now - st["reaped"] >= cfg.REAP_EVERY and jobs.empty():
                st["reaped"] = now
                hub.housekeeping()
                now = time.time()
            # only the daemon that owns the extension port stays up for it; daemons relaying through it idle out
            connected = bool(hub.bridge and hub.bridge.connected() and hub.bridge.mode == "owner")
            last = st["last"]
            if hub.own is not None and hub.own.closed:
                hub.own = None
                if not connected:
                    why = "browser closed"
                    break
            if hub.own is not None and now - max(hub.own_last, last if not connected else 0) > idle:
                hub.close_own()
            if (now - last > idle and not st["busy"] and not connected
                    and not (hub.bridge and hub.bridge.pairing_open())):
                why = "idle"
                break
    finally:
        st["stop"] = True
        print(f"browser daemon exiting ({why})", flush=True)
        try:
            with open(cfg.STATE) as f:
                if json.load(f).get("pid") == os.getpid():
                    os.remove(cfg.STATE)
                    if addr.get("sock"):
                        os.unlink(addr["sock"])
        except (OSError, ValueError):
            pass
        for c in list(conns):
            try:
                c.close()
            except OSError:
                pass
        lsock.close()
        if hub.bridge:
            hub.bridge.close()
        hub.close_own()
