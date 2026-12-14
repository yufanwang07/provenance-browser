"""agent-browser-benchmark on the Antigravity CLI (agy): the same agent and model with its own browser (the `/browser`
subagent, Chrome DevTools MCP) and with Provenance Browser (MCP + SKILL.md). Same tasks, run counts and exclusions
as the Claude Code rows in bench/abb_row.py (k1-print and k1-network left out).

  python3 bench/abb_antigravity.py [--json]

Columns as in abb_row.py, except tokens: agy reports per-call token counts in each conversation's transcript, and a
run is the main agent plus any subagents it starts, so tokens are summed over every model call of the run
(input = uncached + cached input; output includes thinking). Quota is Antigravity's own meter: the drop in the
remaining fraction of the Gemini weekly limit (`agy -p /usage`) from the first to the last snapshot of each lane's
suite; the two lanes ran one after the other, each 2 runs at a time.
Data: results/abb_antigravity_runs.jsonl, results/abb_antigravity_quota.jsonl."""
import json, os, statistics, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from abb_row import EXCLUDE, row  # noqa: E402

LANES = [("agy-builtin", "agy + Antigravity browser"), ("agy-pb", "agy + Provenance Browser")]
RUNS = os.path.join(HERE, "results", "abb_antigravity_runs.jsonl")
QUOTA = os.path.join(HERE, "results", "abb_antigravity_quota.jsonl")


def load():
    rows = [json.loads(l) for l in open(RUNS) if l.strip()]
    return [r for r in rows if r.get("status") in ("ok", "timeout", "error") and r["task"] not in EXCLUDE]


def quota(lane):
    snaps = [q for q in (json.loads(l) for l in open(QUOTA) if l.strip()) if q.get("lane") == lane and "weekly" in q]
    if len(snaps) < 2:
        return None
    return {"weekly_used": snaps[0]["weekly"] - snaps[-1]["weekly"], "from": snaps[0]["at"], "to": snaps[-1]["at"]}


def lanes():
    rs = load()
    out = []
    for v, label in LANES:
        mine = [r for r in rs if r["variant"] == v]
        nb = [r for r in mine if r["tier"] != "k0"]
        base = row(mine)
        out.append({"variant": v, "label": label, **base,
                    "median_output": statistics.median(r["usage"]["output"] for r in nb),
                    "median_calls": statistics.median(r["modelCalls"] for r in nb),
                    "suite_input": sum(r["totalInputTokens"] for r in mine),
                    "suite_output": sum(r["usage"]["output"] for r in mine),
                    "models": sorted({m for r in mine for m in (r.get("model") or "").split(",") if m}),
                    "quota": quota(v)})
    return out


def fmt(r):
    q = r["quota"]
    qs = f"{q['weekly_used'] * 100:.2f}%" if q else "?"
    return (f"| {r['label']} | {r['solid']}/{r['probes']} | {r['passed']}/{r['runs']} | {r['secs']:.0f} s | "
            f"{r['tokens'] / 1000:.0f}k | {r['median_output'] / 1000:.1f}k | {r['fixed'] / 1000:.1f}k | "
            f"{r['suite_input'] / 1e6:.2f}M | {qs} |")


if __name__ == "__main__":
    if sys.argv[1:] == ["--json"]:
        print(json.dumps(lanes(), indent=1))
    else:
        print("| Variant | Probes solid | Passed | Median time | Median input tokens | Median output tokens | Fixed context "
              "| Input tokens, all runs | Weekly Gemini quota used |")
        print("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in lanes():
            print(fmt(r))
