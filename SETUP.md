# Setup & Reference

## Install

```sh
pip install "provenance-browser[own]" && playwright install chromium
provenance-browser setup all --prefer  # wires installed clients (Claude Code, Codex, Provenance, agy, Gemini CLI, Cursor)
provenance-browser setup chrome        # optional: drive your logged-in Chrome
```

- Pass specific clients if you don't want all of them: `provenance-browser setup claude codex`.
- `--prefer` installs [SKILL.md](src/provenance_browser/SKILL.md), adds a short preference note to client instructions, and turns off competing built-in browser tools where supported. Edited configs are backed up to `.bak`; preview with `--dry-run`.

## Usage

```sh
provenance-browser open news.ycombinator.com
provenance-browser click find=new
provenance-browser find "comments"
provenance-browser screenshot --region 0,0,800,400
```

Targets can be element refs (`e12`), `find=<words>`, `text=<visible text>`, CSS selectors, or `shot#3@x,y` on a crop. Run `provenance-browser help all` for every command.

- **MCP**: `provenance-browser mcp` exposes two tools (`browser`, `browser_batch`, ~550 tokens total).
- **CLI + Skill**: shell agents can skip MCP and load [SKILL.md](src/provenance_browser/SKILL.md) (~770 tokens).
- **Python**:

```python
from provenance_browser import Browser
with Browser(target="own") as b:
    print(b("open", "example.com"))
```

## Logins & safety

- **Logins**: authenticated sites always use your real Chrome (`login <url>` opens a tab there for you to sign in); the private profile never holds your logins.
- **Safety**: captchas are flagged, never solved; password/payment fields require explicit confirmation; the Chrome extension stays in its own tab group, blocks `chrome://` and extension pages, and pairs locally with mutual HMAC ([details](src/provenance_browser/extension/README.md)).

## Configuration

All environment variables are prefixed `PROVENANCE_BROWSER_`:

| name | default | description |
|---|---|---|
| `TARGET` | `auto` | `chrome`, `own`, or `auto` (Chrome when connected) |
| `HOME` | `~/.provenance-browser` | profile, downloads, screenshots, pairing token, socket |
| `EXT_PORT` | `18765` | extension websocket port (`0` disables bridge) |
| `GROUP` | `Provenance` | Chrome tab group name |
| `IDLE` | `1800` | daemon idle timeout (seconds) |
| `VISION` / `VISION_MAX` | `auto` / `640` | vision fallback and crop size |
| `MAX_OUT` | `12000` | output character cap |
| `MCP_IMAGES` | `auto` | inline images over MCP (`auto`, `all`, `off`) |
| `CDP` | | attach to a Chrome started with `--remote-debugging-port` |
| `TAB_IDLE` | `1200` | private browser: close an agent's tab after this many seconds without a command from its session (`0` = never) |
| `DEAD_GRACE` | `60` | private browser: close a tab this long after its agent session ended |
| `USER_IDLE` | `3600` | your Chrome: close an agent's tab only once its session ended **and** it sat idle this long (`0` = never) |
| `FREEZE` | `180` | private headless browser: pause animation frames and media in tabs idle this long, until the next command |
| `OWNER_PID` | | the process whose exit ends this client's agent session (normally found automatically) |

## Tab cleanup

Every tab an agent opens belongs to its session, and every session to a process: the agent app (found up the process tree, or from `OWNER_PID` / variables like `CLAUDE_PID`), an MCP server, or a Python script using the API. When that process exits, the session has ended. Once a minute the daemon closes ended sessions' tabs and long-idle agent tabs in the private browser, and pauses idle private tabs (WebGL and `requestAnimationFrame` loops stop until the next command uses the tab). In your own Chrome it only closes tabs an agent opened whose session ended and that sat idle for an hour. It never closes tabs you opened or dragged into the group. `tabs` shows how many tabs are orphaned. `reap` closes them now (`--dry-run` lists them), and `reap --session S` / `reap --owner PID` closes one finished job's tabs in the private browser (add `--chrome` for your Chrome too). A job runner can set `OWNER_PID` to its own pid for each job and call `reap --owner <pid>` when the job ends.

## Development

```sh
pip install -e ".[dev]" && playwright install chromium
python3 -m unittest tests.test_unit tests.test_daemon tests.test_mcp   # fast
python3 -m unittest tests.test_e2e tests.test_extension                # real browser + extension
```
