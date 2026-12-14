"""Command-line flag parsing, shared by the CLI and batch steps. Stdlib only (the CLI's fast path imports it)."""
import re

GLOBAL_VALUE = {"--cdp", "--tab", "--timeout", "--target", "--session"}
GLOBAL_BOOL = {"--headed", "--headless"}
VALUE_OPTS = {"--grep", "--max", "--px", "--file", "--ref", "--scale", "--region", "--quality", "--filter", "--margin",
              "--until", "--vision", "--dialog", "--owner", "--idle"}


def parse(argv):
    g, opts, pos = {}, {}, []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in GLOBAL_BOOL:
            g[a[2:]] = True
        elif a in GLOBAL_VALUE or a in VALUE_OPTS:
            if i + 1 >= len(argv):
                raise SystemExit(f"{a} needs a value")
            (g if a in GLOBAL_VALUE else opts)[a[2:]] = argv[i + 1]
            i += 1
        elif a == "--wait":  # optional value
            if i + 1 < len(argv) and re.fullmatch(r"\d+", argv[i + 1]):
                opts["wait"] = argv[i + 1]
                i += 1
            else:
                opts["wait"] = "600"
        elif a == "--":  # everything after is positional (text that starts with --)
            pos += argv[i + 1:]
            break
        elif a.startswith("--") and len(a) > 2:
            k, _, v = a[2:].partition("=")
            if k in ("cdp", "tab", "timeout", "target", "session"):
                g[k] = v
            else:
                opts[k] = v or True
        else:
            pos.append(a)
        i += 1
    return g, opts, pos
