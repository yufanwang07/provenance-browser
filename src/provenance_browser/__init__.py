"""Provenance Browser: a fast, token-efficient browser harness for AI agents.

A persistent daemon keeps the browser warm (the user's own Chrome through the companion extension, working only in
its own tab group, or a private Playwright Chromium); the CLI, the stdio MCP server and this Python API all talk to
it over a local socket and share tabs, logins and element refs.

    from provenance_browser import Browser
    b = Browser()
    print(b("open", "example.com"))
    print(b("click", "find=more information"))
"""
__version__ = "0.3.5"
__all__ = ["Browser", "BrowserError", "__version__"]


class BrowserError(Exception):
    """A command failed; the message is the tool's own output (what to do next)."""


class Browser:
    """Run browser commands from Python on the shared daemon (started on demand), over one persistent socket.
    `b(cmd, *args, **opts)` returns the output text or raises BrowserError; opts are the CLI flags without
    dashes (target="own", tab=2, quiet=True, ...)."""

    def __init__(self, **defaults):
        import os
        from .client import owner_pid, session_id
        # each Browser is its own agent session (own current tab) unless session= or the environment names one
        own = f"py:{os.getpid()}:{id(self):x}"
        defaults.setdefault("session", session_id(own))
        if defaults["session"] == own and not owner_pid():
            defaults["_owner"] = os.getpid()  # its tabs are orphans once this process exits
        self.defaults, self._conn = defaults, None

    def __call__(self, cmd, *args, timeout=None, **opts):
        import socket
        from .client import Conn, ensure
        from . import config as cfg
        o = {**self.defaults, **{k.replace("_", "-"): v for k, v in opts.items()}}
        if "session" in o:
            o["_session"] = str(o.pop("session"))
        g = {k: o[k] for k in ("target", "cdp", "headed", "headless") if k in o}
        t = float(o.get("timeout") or cfg.DEFAULT_TIMEOUT)
        for attempt in (0, 1):
            try:
                if self._conn is None:
                    self._conn = Conn(ensure(g))
                res = self._conn.request(cmd, [str(a) for a in args], o, timeout or max(90, t * 4 + 60))
                break
            except (OSError, ValueError) as e:  # redial a dropped connection once; never resend after a timeout
                self.close()
                if attempt or isinstance(e, socket.timeout):
                    raise
        if not res.get("ok"):
            raise BrowserError(res.get("out", ""))
        return res.get("out", "")

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
