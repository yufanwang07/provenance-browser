# Benchmark details

The README keeps one table per suite. This file has the rest: per-task numbers, misses, setup notes and how to rerun.
Raw runs are in [results/](results/).

## Head-to-head: notes

Codex in Chrome's one miss was the infinite-scroll gate task: it found the post and reported its code but never
pressed Like. Codex makes fewer, bigger calls than Claude Code with either tool (Codex in Chrome runs several browser
steps per JavaScript call), so the call gap is smaller there, but the token gap is wider: all 90 Codex in Chrome runs
start by reading the plugin's browser documentation, then read pages as whole accessibility trees.

## Hard multi-step suite

The hard suite chains several awkward things per task, with fresh random answers every run. The task fixtures are
kept private so they can't be trained or tuned against; the harness and every result are in [bench/](.).
Claude Opus 5.5 Provenance Browser column: 0.3.0 → 0.3.1. Codex columns: GPT-6.2-Sol on 0.3.2.

| task | category | Provenance Browser | Claude in Chrome | Provenance Browser (Codex) | Codex in Chrome |
|---|---|---|---|---|---|
| shadow | nested shadow DOM widgets | 358k · 13.3 → 307k · 11.0 calls | 875k · 22.7 calls | 126k · 7.3 | 418k · 11.7 |
| iframe | nested cross-origin iframes | 443k · 15.7 → 215k · 8.0 | 713k · 28.7 | 88k · 5.0 | 307k · 8.3 |
| canvas | canvas plus icon-only tools | 419k · 14.7 → 287k · 10.7 | 419k · 15.7 | 104k · 5.0 | 294k · 7.7 |
| reorder | drag and drop plus a confirmation dialog | 418k · 14.0 → 185k · 6.7 | 625k · 23.7 | 88k · 5.0 | 355k · 9.3 |
| virtual | long virtualized list | 348k · 12.0 → 167k · 5.7 | 550k · 15.3 | 136k · 6.0 | 631k · 15.3 |
| debounce | async autocomplete | 187k · 6.7 → 217k · 7.7 | 467k · 23.0 | 123k · 7.3 | 395k · 11.0 |
| export | menus plus a file download | 158k · 5.7 → 159k · 5.7 | 373k · 14.0 | 87k · 5.0 | 225k · 6.3 |

Every hard task passed 3/3 for all four. Average cost per task with Claude Opus 5.5: $0.19 (0.3.0: $0.25) vs $0.52. A same-day rerun of
0.3.0 came in at 20/21, 356k tokens and 12.6 calls, so the drop isn't run-to-run drift.

What changed: drag handles (`cursor: grab`) get refs and `drag` prints the new list order; `scroll` and
`scroll --until` work inside scrollable lists, not just the page; same-named buttons show their row; `text=` finds
text in any frame; small pages list their short texts on arrival; unnamed icon pairs read as `left of "1"` /
`right of "1"`; canvas crops carry a labelled grid, clicks on a canvas report the colour they hit, and `shot#N@x,y`
pins coordinates to one picture. In your Chrome, clicks inside cross-origin frames are now real mouse clicks,
and a click that doesn't reach its element is retried, then reported.

Also new: `scroll --until` runs each step inside the page. It strides past the rows already rendered and moves on as
soon as the list re-renders, so it walks long virtualized lists about twice as fast without skipping rows (`virtual`:
38 s per task, down from 76 s on the previous build and 43 s on 0.3.0). It matches across cells, goes `up` too, and says which row
matched. `select` handles custom dropdowns (ARIA combobox/listbox,
plain-div menus, shadow DOM, frames) and autocomplete fields in one call. While a modal dialog is open, snapshots
list only the dialog. In `text`, a `<select>` shows its current choice instead of every option.

Where it doesn't win: `export` and `debounce` didn't move. `debounce` shows 7.7 calls against 6.7 above, but that's
noise: each run takes 6, 7 or 8 calls depending on whether the agent re-checks the page after booking (about 27k
tokens a call). A 5-run rerun of this build averaged 197k tokens and 7.0 calls, level with the same-day 0.3.0 rerun
(196k, 7.0). `shadow` gained only a little over the previous build (11.3 → 11.0 calls): the dropdown is one call
now, but the other widgets still take most of the turns. In the first `iframe`
round, one 0.3.0 run burned 1.46M tokens because `scroll` couldn't reach an element clipped inside a nested
cross-origin frame. That round also had a fixture bug, so `iframe` was rerun for both tools. Every run is in [bench/results/hard_runs.jsonl](results/hard_runs.jsonl).

## Image-heavy suite

The image-heavy suite puts what matters in pixels only: images are rendered per run, served under random names with
empty alt text, and nothing about their content is in the DOM. It shares `canvas` with the hard suite.

| task | category | Provenance Browser | Claude in Chrome | Provenance Browser (Codex) | Codex in Chrome |
|---|---|---|---|---|---|
| icons | icon-only buttons | 171k · 6.0 calls | 302k · 13.3 calls | 74k · 2.7 | 201k · 5.0 |
| chart | read values off a chart image | 218k · 8.0 | 438k · 15.0 | 59k · 2.0 | 192k · 4.7 |
| shop | pick products by their photos | 202k · 7.3 | 285k · 11.0 | 102k · 4.0 | 228k · 5.7 |
| match | visual matching | 178k · 6.0 | 438k · 12.3 | 108k · 4.7 | 228k · 5.7 |
| receipt | read a photographed document | 163k · 5.7 | 322k · 13.0 | 59k · 2.0 | 212k · 5.3 |
| gauge | read analog gauges | 297k · 12.0 | 513k · 19.0 | 69k · 2.3 | 179k · 4.3 |
| canvas | canvas plus icon-only tools | 297k · 10.7 | 454k · 16.0 | 99k · 4.7 | 294k · 7.7 |

Every image task passed 3/3 for all four; average cost per task with Claude Opus 5.5 $0.21 vs $0.43.
`gauge` is the weakest for Provenance Browser: its first-look crop is downscaled, so agents zoom into each dial (or download it and measure the needle) before
answering. Every run is in [bench/results/image_runs.jsonl](results/image_runs.jsonl).

## PinchTab on the everyday tasks

The everyday row of the overview chart (public sites, capability gate, hard multi-step, image-heavy: 30 tasks × 3
runs) with [PinchTab](https://github.com/pinchtab/pinchtab) as a third tool, Claude Opus 5.5 throughout, December 2026.

| tool | passed | tokens / run | calls / run | time / run | cost / run |
|---|---|---|---|---|---|
| Provenance Browser | 90/90 | 169k | 5.9 | 25 s | |
| PinchTab 0.15.2 | 90/90 | 262k | 7.7 | 28 s | $0.20 |
| Claude in Chrome | 90/90 | 418k | 15.3 | 51 s | |

| suite | PinchTab | Provenance Browser | Claude in Chrome |
|---|---|---|---|
| public sites (5 × 3) | 161k · 4.9 calls · 24 s | 101k · 3.1 · 20 s | 369k · 13.2 · 39 s |
| capability gate (11 × 3) | 174k · 5.3 · 20 s | 136k · 4.6 · 20 s | 356k · 13.8 · 46 s |
| hard multi-step (7 × 3) | 498k · 14.2 · 47 s | 220k · 7.9 · 30 s | 574k · 20.4 · 69 s |
| image-heavy (7 × 3) | 235k · 7.1 · 23 s | 218k · 8.0 · 30 s | 393k · 14.2 · 50 s |

PinchTab passed every run. It's close to Provenance Browser on the short tasks and falls behind on the long hard
ones: `iframe` 934k tokens and 25 calls a run, `virtual` 747k · 21, `shadow` 713k · 20 (Provenance Browser 215k,
167k, 307k). On the hard and image suites, measured by the same harness for all three, list-price cost per run was
$0.27 for PinchTab, $0.20 for Provenance Browser and $0.48 for Claude in Chrome. The Provenance Browser and Claude in
Chrome public-site and gate numbers are the fixed ones in bench/chart.py (an earlier harness); everything PinchTab
ran through `bench/run.py`. Per-task numbers: `python3 bench/run.py table --suite <suite> --tag pinchtab-0.15.2`.

**Setup** (config `pt` in bench/run.py, tag `pinchtab-0.15.2`; four smoke runs before it are tagged `pt-smoke`).
PinchTab v0.15.2, the latest release (`96d1508`), the GitHub release binary checked against the release's
checksums.txt. Its README's agent integration for Claude Code is the `pinchtab` CLI plus its own agent skill (what
`npm install -g pinchtab` copies into `~/.claude/skills`), so it got what Provenance Browser gets: the skill's
SKILL.md from the release tag appended to the prompt, with its directory named so its reference files could be Read,
and the instruction to browse only with the `pinchtab` CLI through Bash. Every run had a fresh config, state dir, port
and token, and a private headless Chrome for Testing 153 (the same build Provenance Browser's own target uses). The
security gates these tasks need were switched on in that config (eval, downloads, uploads, cookies); the domain
allowlist was local-only for the fixture suites and open for the public-site suite. PinchTab's IDPI content wrapping
stayed on, as shipped. Isolation was stricter than the earlier rows needed, because this machine's own Claude Code
setup points at Provenance Browser: no CLAUDE.md or auto-memory (`CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`,
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`), `--setting-sources project`, no MCP servers (`--strict-mcp-config`), no
Skill tool. The init event of each run lists no MCP servers and no user skills. No run used another tool or fetched
pages outside the browser (0 violations), none timed out. Total list price for the 90 runs: $18.21.

## Capability suites

The misses: on MiniWoB++ `text-editor` ("give the text Neque, the style bold"), Provenance Browser and Claude in
Chrome each bolded "Neque" without its comma once and the page scored it -1. Provenance Browser (Codex) clicked the
wrong `search-engine` result once. On the realistic tasks Provenance Browser (Codex) declined to place the checkout
order once and gave up on the signup once after trying `--target chrome`, which the bench turns off for that suite;
Codex in Chrome refused the popup task's payment reconciliation once.

A MiniWoB++ run passes when the page's own verdict on its one submission is a success: the raw reward the task
passes to `core.endEpisode` is positive (MiniWoB++'s and BrowserGym's success test). The score the page shows
afterwards ("0.98") is that reward with MiniWoB's time decay applied, so it is never compared against 1.0.

**Headless vs. a real Chrome.** dictionary.cambridge.org sits behind a Cloudflare bot check that stops a headless
Chromium but not the user's own Chrome. Run headless, Provenance Browser went 15/18 on WebVoyager (Codex: 17/18),
every miss that check, while the Chrome tools, driving the real Chrome, went 18/18: that measured the browser, not
the tool. So on live sites the bench runs Provenance Browser in the same browser as the Chrome tools, the user's
Chrome through its extension (`--target chrome`): 18/18 under both agents. The headless runs stay in
[results/webvoyager_runs.jsonl](results/webvoyager_runs.jsonl). Average cost per WebVoyager task with Claude Opus
5.5: $0.20 vs $0.46.

Provenance Browser ran headless on its own Chromium (WebVoyager: the user's Chrome, see above) with
[SKILL.md](../src/provenance_browser/SKILL.md) in the prompt, under both agents (Codex with web search and its browser plugins turned off). Claude in Chrome and Codex in Chrome drove
a real Chrome: Codex in Chrome is Codex's bundled Chrome plugin (the ChatGPT for Chrome extension, scripted from its
Node REPL tool); `codex exec` doesn't list bundled plugin skills, so its control-chrome skill went in the prompt the
same way, and the computer-use plugins were off so it couldn't fall back to driving Chrome with the keyboard. Tokens
include cached input across the whole session: for Claude, input + cache writes + cache reads + output over every
model; for Codex, the usage it reports at the end of the turn, `input_tokens` (which already counts cached input) +
`output_tokens` (which already counts reasoning). The Claude pair's first two suites were measured on the
pre-release build of the same engine. With the private fixtures in `$PB_BENCH_TASKS`:
`python3 bench/run.py run --suite hard --reps 3 --configs pb,cic` (suites `public`, `gate`, `hard`, `image`, `cap`,
plus the public `miniwob`, `webvoyager`, `om2w` and `odysseys` that live in bench/; configs `pb`, `cic`, `pbx`, `cxc`).

## Public hard benchmarks (Online-Mind2Web, Odysseys)

Our own suites tie on success (every config is near 100%), so the open question is whether Provenance Browser
changes the success rate where frontier agents actually fail. Two public live-web benchmarks, chosen because they
were the fastest to run unattended: public task files, an LLM judge with a published prompt, and no accounts.


- [Online-Mind2Web](https://github.com/OSU-NLP-Group/Online-Mind2Web) (arXiv 2504.01382): 300 tasks on 136 live
  sites, judged by WebJudge. The HF dataset is gated, but the same 300 tasks are mirrored ungated in
  [microsoft/fara](https://github.com/microsoft/fara).
- [Odysseys](https://github.com/ljang0/Odysseys) (arXiv 2604.24964): 200 long-horizon tasks from real browsing
  sessions. Each task has 3 to 12 rubric items, judged one by one over the whole trajectory. The paper's headline
  metric is "perfect": every rubric item passes. Best published result: Opus 4.6, 44.5% at a 100-step budget.

We skipped ClawBench, CAP and EverydayBench. ClawBench is mostly write actions (checkout, posting) behind a dummy
login. CAP's public split has no difficulty labels, and its tasks run about an hour each. EverydayBench has no
published task file.

**Subset.** Both agents drive the user's own logged-in Chrome, so first every task was screened read-only: one
Sonnet call per 50 tasks. Anything needing a login, cart, booking, purchase, post, message, personal-data form or
other state change was dropped. That kept 277 of 300 Online-Mind2Web tasks and 142 of 200 Odysseys tasks. From
those, a seeded random sample of 30 per benchmark, stratified by the benchmark's own difficulty level in its own
proportions: Online-Mind2Web 8 easy, 14 medium, 8 hard; Odysseys 7 easy, 7 medium, 16 hard. One Online-Mind2Web
medium task was later removed as unsolvable (see below), leaving 29. The subsets and the screening verdicts are in
[data/](data/).

**Judge.** Each benchmark's own judge prompts, copied verbatim, run through `claude -p` with Claude Sonnet 5.5 (we
have no OpenAI or Gemini key; the official backbones are o4-mini / GPT-6 Luna and gemini-3.1-flash-lite). Both
configs get identical treatment:

- **Steps.** Each browser tool call is one step: the `provenance-browser` command line, or the Claude in Chrome tool
  and its arguments.
- **Observations.** Both official judges see only screenshots, but both tools mostly read pages as text. A
  screenshot-only judge would see almost nothing either agent saw, so each step's tool output text goes in as an
  observation (clipped to 2,000 chars). Every image the agent actually received is attached, up to the last 20.
- **WebJudge.** The per-screenshot relevance filter is skipped. Key points are identified once per task and shared
  by all runs. WebJudge judges only the action history, where official agents' answers appear as an action (Browser
  Use's "done" text). A Claude Code answer is plain text, so it goes in, in full, as the last action.
- **Odysseys.** The final answer is the last step's response, in full.
- **Votes.** Every verdict is the majority of three calls of the same judge on the same input (each Odysseys rubric
  item too), and every vote is kept in `judge_votes`. Provenance Browser's runs were judged that way as they ran;
  the older Claude in Chrome runs (and Provenance Browser's ph1 runs, for the comparison below) were judged once at
  the time and re-judged by the same majority of three from their saved transcripts. The single-call verdict stays
  in the record as `ok_single`.

The agents are Claude Code with Claude Opus 5.5, as above. Both drive the same real Chrome: Provenance Browser
through its extension, Claude in Chrome through its own. Both have WebFetch and WebSearch off, so the browser is
the only way to the web. Each run starts at the task's start URL. Background tasks are off for both
(CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1, Monitor disallowed): in headless `claude -p` a command the agent backgrounds
before ending its turn can end the run with no answer, which cost both runs of one Provenance Browser task in a
later, stopped rerun. Provenance Browser's runs below ran with them off; Claude in Chrome's predate the switch, and
a background call came up once in them, in a run that still ended with an answer. Odysseys runs are capped at 100 agent turns and
45 minutes (its paper uses a 100-step budget); Online-Mind2Web at 60 turns and 15 minutes. Pass rates come with
95% Wilson intervals. The paired difference is per task (pb minus cic pass rate), with a task-level bootstrap CI
and a sign test over tasks where the two differ.

| benchmark | Provenance Browser | Claude in Chrome | paired difference (pb − cic) |
|---|---|---|---|
| Online-Mind2Web, 28 tasks × 2 runs | **52/56 = 93%** (83–97%) · 334k tokens · 10.0 calls · 47 s · $0.30 | **48/56 = 86%** (74–93%) · 530k · 20.3 calls · 61 s · $0.52 | +7.1 pts (−7.1 to +21.4), 4 tasks better vs 2 worse, p = 0.69 |
| Odysseys, 29 tasks, 35 runs each | **27/35 = 77%** (61–88%) · rubric 0.86 · 2.45M tokens · 42.4 calls · 249 s · $1.30 | **24/35 = 69%** (52–81%) · rubric 0.81 · 3.00M · 53.3 calls · 263 s · $1.69 | +1.7 pts (−17.2 to +20.7), 5 tasks better vs 4 worse, p = 1.0 |

**Result: no measurable difference in success.** On both benchmarks the two tools land within a few runs of
each other, and every interval includes zero. Online-Mind2Web is 52 vs 48 of 56 (`h-b7a9a6b5` Uniqlo 403 excluded); Odysseys is 27 vs 24 of 35
(hard 11 vs 12 of 16, easy 12 vs 7 of 12; `e-f979f723` excluded for both tools because Walgreens no longer lists Pokémon cards online, and 4 ph4 runs overridden on manual review). Token, cost, call and time averages exclude timed-out and turn-capped runs on both sides (they still count in pass rate). Both Odysseys pass rates are above the paper's best perfect rate, 44.5%
for Opus 4.6, but our subset is read-only and judged by a different model, so the numbers aren't comparable.

What does differ is cost:

- **Online-Mind2Web:** Provenance Browser used 1.6× fewer tokens and about half the tool calls, at the same time
  per run (61 s vs 62 s; median 38 s vs 47 s).
- **Odysseys:** 14% fewer tokens, 16% fewer calls, 18% less time and 20% less money per run. Hard tasks: 4.7M vs
  5.8M tokens and 438 s vs 592 s; easy tasks level on tokens (1.26M vs 1.27M) and time (154 s vs 141 s).

Where the misses came from:

- **Claude in Chrome's site blocklist.** The extension refuses some sites outright ("This site is not allowed due to
  safety restrictions"): reddit.com, patreon.com and amazon.com here. That cost it 5 runs: one Online-Mind2Web task
  twice, two Odysseys tasks three times between them. Provenance Browser has no such list.
- **The 100-turn budget.** It ended 4 of Provenance Browser's hard Odysseys runs and 2 of Claude in Chrome's.
  Claude in Chrome often issues several tool calls in one turn, so it fits more calls into the same budget. A run
  that hits the budget has no final answer and fails, even when the judge passes every rubric item from the
  trajectory (Provenance Browser's h-2ab5a542 did).
- **Provenance Browser's other new misses.** An IMDb task (h-d02d2368) where the agent scripted a crawl of all
  250 Top 250 titles and hit the 15-minute limit; Akamai's bot check on uniqlo.com (h-b7a9a6b5); Amazon's bot check
  on Odysseys m-295f11f4; and videos that never start playing in a background agent tab (m-0eecee55, h-543918a5:
  the rubric wants the video played).
- **A removed task.** Online-Mind2Web m-8ae51035 (shared student rooms in Melbourne on student.com) is out of the
  pool for both tools: the site dropped Australia, so it can't be solved as written. Its runs stay in the log.
- **Everything else.** Partial deliverables the rubric doesn't accept: a candidate list the final answer never
  showed, a product page never opened, a video never played. Bot walls and 403s (sierra.com) hit both tools alike.

### This build vs the first run (Provenance Browser, ph4 vs ph1)

The first public hard run (`ph1`) was on the build before the faster click path in the user's Chrome, the
content-settle waits, calls sent together, the blank-tab and date-field fixes and the trimmed SKILL.md. `ph4` reruns
Provenance Browser alone on the current build, same tasks and settings, and all three sets are judged by the same
majority of three (ph1 re-judged from transcripts). Odysseys is compared on the 37 runs both have.

| | pass | tokens per run (median) | calls | time per run (median) | $ per run |
|---|---|---|---|---|---|
| Online-Mind2Web ph1 | 52/58 = 90% | 367k (298k) | 10.8 | 79 s (61 s) | $0.31 |
| Online-Mind2Web ph4 | 53/58 = 91% | 327k (274k) | 10.4 | 61 s (38 s) | $0.30 |
| Odysseys ph1 | 25/37 = 68% · rubric 0.86 | 3.10M (2.50M) | 52.5 | 394 s (322 s) | $1.51 |
| Odysseys ph4 | 29/37 = 78% · rubric 0.86 | 2.92M (2.09M) | 47.8 | 279 s (199 s) | $1.46 |

- **Success: no change.** Paired by task, ph4 − ph1 is +1.7 pts on Online-Mind2Web (−6.9 to +12.1; 2 tasks
  better, 2 worse) and −6.7 pts on Odysseys (−23 to +10; 2 better, 4 worse, p = 0.69). The Odysseys drop is in
  hard tasks (10 → 8 of 16), where 4 runs hit the 100-turn budget against 3 before; the rubric score didn't move.
- **Time: a real drop.** Per-task mean time fell on 22 of 29 Online-Mind2Web tasks (sign test p = 0.008; median
  ratio 0.57) and on 26 of 30 Odysseys tasks (p < 0.001; median ratio 0.75). Provenance Browser is now level with
  Claude in Chrome on Online-Mind2Web (61 s vs 62 s) and faster on Odysseys (279 s vs 341 s).
- **Tokens and calls: smaller drops.** Odysseys used fewer tokens on 21 of 30 tasks (p = 0.04, median ratio 0.86)
  and fewer calls on 21 of 29 (p = 0.02); Online-Mind2Web's −11% tokens and −4% calls are within noise (18 vs 11
  tasks lower, p = 0.27).
- The extension in the user's Chrome was still 0.3.1 for these runs (the repo has 0.3.2's background.js); the
  daemon side of the blank-tab fix covered it.

### By level, and how the runs were counted

| om2w | runs | pass | 95% CI | rubric score | tokens | tool calls | secs |
|---|---|---|---|---|---|---|---|
| pb all | 56 | 52/56 = 93% | 83%-97% | 0.93 | 333,701 | 10.0 | 47 |
| pb easy | 16 | 16/16 = 100% | 81%-100% | 1.00 | 170,897 | 5.3 | 23 |
| pb medium | 26 | 23/26 = 88% | 71%-96% | 0.88 | 345,247 | 10.5 | 51 |
| pb hard | 14 | 13/14 = 93% | 69%-99% | 0.93 | 510,981 | 14.9 | 68 |
| cic all | 56 | 48/56 = 86% | 74%-93% | 0.86 | 530,184 | 20.3 | 61 |
| cic easy | 16 | 12/16 = 75% | 51%-90% | 0.75 | 456,036 | 16.7 | 50 |
| cic medium | 26 | 24/26 = 92% | 76%-98% | 0.92 | 505,734 | 20.5 | 56 |
| cic hard | 14 | 12/14 = 86% | 60%-96% | 0.86 | 660,333 | 24.1 | 82 |

| odysseys | runs | pass | 95% CI | rubric score | tokens | tool calls | secs |
|---|---|---|---|---|---|---|---|
| pb all | 35 | 27/35 = 77% | 61%-88% | 0.86 | 2,451,855 | 42.4 | 249 |
| pb easy | 12 | 12/12 = 100% | 76%-100% | 1.00 | 1,288,772 | 28.6 | 156 |
| pb medium | 7 | 4/7 = 57% | 25%-84% | 0.82 | 2,081,980 | 38.7 | 165 |
| pb hard | 16 | 11/16 = 69% | 44%-86% | 0.78 | 3,830,698 | 58.2 | 391 |
| cic all | 35 | 24/35 = 69% | 52%-81% | 0.81 | 2,998,588 | 53.3 | 263 |
| cic easy | 12 | 7/12 = 58% | 32%-81% | 0.73 | 1,236,595 | 37.2 | 139 |
| cic medium | 7 | 5/7 = 71% | 36%-92% | 0.88 | 1,983,703 | 47.0 | 167 |
| cic hard | 16 | 12/16 = 75% | 51%-90% | 0.84 | 5,171,519 | 71.5 | 430 |

Provenance Browser's runs are tagged `ph4` (this build), Claude in Chrome's `ph1` (not rerun). Online-Mind2Web: 2
runs of every task per tool (m-8ae51035 is left out, see above). One Provenance Browser run (IMDb h-d02d2368) hit
the 15-minute limit; its tokens weren't reported, so they count as 0 in the means. Its judge gives pass/fail only,
so the "rubric score" column is the pass rate. Odysseys: 1 run of all 30 tasks per tool, plus a second run of the 7
easy tasks. ph4 meant to repeat ph1's 41-run layout (also second runs of 4 medium tasks), but the bench's weekly
usage guard (`BENCH_STOP_WEEK_PCT=95`) stopped it after 37 runs, so Claude in Chrome's table takes the same 37 (its
earliest run per task); its other 11 runs stay in the log. Two ph1 runs spanned a 9-hour system sleep and are tagged
`ph1-slept`; neither is in any table.

### Per task (passes / runs; Odysseys also lists each run's rubric score)

Online-Mind2Web:

| task | pb pass | cic pass |
|---|---|---|
| e-26810ed9 | 2/2 | 2/2 |
| e-29526b17 | 2/2 | 2/2 |
| e-3ec0f613 | 2/2 | 2/2 |
| e-3f312ae3 | 2/2 | 2/2 |
| e-783ce6a3 | 2/2 | 2/2 |
| e-7b182a50 | 2/2 | 2/2 |
| e-853afd53 | 2/2 | 0/2 |
| e-e7f6cca9 | 2/2 | 0/2 |
| m-04613880 | 2/2 | 2/2 |
| m-07ec4a12 | 2/2 | 2/2 |
| m-2c20d87a | 2/2 | 2/2 |
| m-3adeea76 | 2/2 | 2/2 |
| m-4639a54f | 2/2 | 2/2 |
| m-60cbbbd5 | 2/2 | 2/2 |
| m-6174e5dd | 1/2 | 0/2 |
| m-62c8d970 | 2/2 | 2/2 |
| m-64b76158 | 0/2 | 2/2 |
| m-6b2cfae0 | 2/2 | 2/2 |
| m-b1ce968a | 2/2 | 2/2 |
| m-ba2a469a | 2/2 | 2/2 |
| m-c7c07ec1 | 2/2 | 2/2 |
| h-1c3b747a | 2/2 | 2/2 |
| h-a13e4231 | 2/2 | 0/2 |
| h-b7a9a6b5 | 1/2 | 2/2 |
| h-d02d2368 | 1/2 | 2/2 |
| h-d4fb78b7 | 2/2 | 2/2 |
| h-f158345f | 2/2 | 2/2 |
| h-f2be37a9 | 2/2 | 2/2 |
| h-f707d765 | 2/2 | 2/2 |

m-8ae51035 is removed (student.com dropped Australia, so the task has no answer on the live site).

Odysseys:

| task | pb pass | cic pass | pb score | cic score |
|---|---|---|---|---|
| e-140960bb | 2/2 | 2/2 | 1.00 1.00 | 1.00 1.00 |
| e-1d395247 | 2/2 | 0/2 | 1.00 1.00 | 0.50 0.50 |
| e-55bd922b | 2/2 | 1/2 | 1.00 1.00 | 1.00 0.75 |
| e-5e09c06a | 2/2 | 2/2 | 1.00 1.00 | 1.00 1.00 |
| e-c8d7c613 | 2/2 | 2/2 | 1.00 1.00 | 1.00 1.00 |
| e-f979f723 | 0/2 | 0/2 | 0.75 0.75 | 0.75 0.75 |
| e-fbcfa176 | 2/2 | 0/2 | 1.00 1.00 | 0.00 0.00 |
| m-0eecee55 | 0/1 | 1/1 | 0.80 | 1.00 |
| m-295f11f4 | 0/1 | 0/1 | 0.43 | 0.29 |
| m-44f1e021 | 0/1 | 0/1 | 0.71 | 0.86 |
| m-78ddd1aa | 1/1 | 1/1 | 1.00 | 1.00 |
| m-e1aca0ae | 1/1 | 1/1 | 1.00 | 1.00 |
| m-e20742e2 | 1/1 | 1/1 | 1.00 | 1.00 |
| m-ec290c1a | 0/1 | 1/1 | 0.80 | 1.00 |
| h-03328a94 | 0/1 | 1/1 | 0.71 | 1.00 |
| h-1f90184f | 0/1 | 1/1 | 0.00 | 1.00 |
| h-24705fdf | 1/1 | 1/1 | 1.00 | 1.00 |
| h-2ab5a542 | 0/1 | 1/1 | 1.00 | 1.00 |
| h-304ff89d | 0/1 | 0/1 | 0.17 | 0.00 |
| h-341d7a70 | 1/1 | 1/1 | 1.00 | 1.00 |
| h-4f1f7320 | 1/1 | 1/1 | 1.00 | 1.00 |
| h-543918a5 | 0/1 | 0/1 | 0.83 | 0.83 |
| h-54fdb612 | 1/1 | 0/1 | 1.00 | 0.14 |
| h-8e358ff1 | 0/1 | 0/1 | 0.00 | 0.50 |
| h-a5a6aae5 | 1/1 | 1/1 | 1.00 | 1.00 |
| h-a5d88b69 | 1/1 | 1/1 | 1.00 | 1.00 |
| h-a89f1d8d | 0/1 | 1/1 | 0.86 | 1.00 |
| h-a931f7ba | 1/1 | 1/1 | 1.00 | 1.00 |
| h-adc644f3 | 1/1 | 1/1 | 1.00 | 1.00 |
| h-fe1a5127 | 0/1 | 1/1 | 0.83 | 1.00 |


**Judge reliability.** The first Odysseys pass clipped the agent's final answer to 1,500 characters in the judge
input, so long deliverables looked incomplete. All 60 first-pass runs were re-judged from their saved transcripts
with the fix (`python3 bench/public_hard.py rejudge-results odysseys ph1 30`). 5 of 60 verdicts flipped: 4 to pass
(2 per tool) and 1 Provenance Browser run to fail. Some of that is plain judge noise, the same order of size as the
differences above.

Online-Mind2Web had a different gap: the judge never saw the final answer. WebJudge judges the action history only,
and our adapter kept only tool calls, so a Claude Code answer (plain text) was dropped. The judge then failed
retrieval runs for "no final answer was given", even when the transcript ended in a clear `ANSWER:` line. The
answer now goes in as the last action, in full. All 130 runs (`ph1` and the `ph2-fix` reruns) were re-judged from
their saved transcripts (`python3 bench/public_hard.py rejudge-results om2w ph1`, then `ph2-fix`). In `ph1`, 13
verdicts flipped: Provenance Browser 4 to pass; Claude in Chrome 8 to pass, 1 to fail. In `ph2-fix`, 3 Provenance
Browser runs flipped to pass. Each re-judged row in [results/om2w_runs.jsonl](results/om2w_runs.jsonl) keeps its first verdict as
`old_ok`.

**Majority of three.** Every run in the tables is now judged by a majority of three calls. Re-judging ph1 that way
(`python3 bench/public_hard.py rejudge-results om2w ph1 balanced`, then `odysseys`) flipped 6 of 116
Online-Mind2Web verdicts: h-a13e4231 failed in all four ph1 runs (both tools), one Provenance Browser m-64b76158 run
to fail, one m-6174e5dd run to pass, so Provenance Browser 54 → 52 and Claude in Chrome 52 → 50 of 58. On Odysseys
1 of 82 flipped (Provenance Browser h-03328a94 to pass: 28 → 29 of 41; Claude in Chrome stays 27 of 41). The three
calls split on 2 to 3 of 58 Online-Mind2Web verdicts per set and on 3 to 7 of 205 Odysseys rubric items.

Usage: the first runs took the 7-day Claude window from 27% to 44% (both tools). ph4 (Provenance Browser only, plus
the ph1 re-judge) took it from 75% to 95%; other jobs on the account ran at the same time, so both are upper
bounds. With three votes, the judge averaged 34k Sonnet tokens per Online-Mind2Web run and 720k per Odysseys run.

`python3 bench/run.py run --suite om2w --configs pb,cic --reps 2 --tag T` (or `--suite odysseys`); then
`python3 bench/public_hard.py report om2w pb=T,cic=T` (default: the published `pb=ph4,cic=ph1`). Needs `PB_CHROME_HOME` pointing at the daemon the extension is
connected to. `python3 bench/public_hard.py subsets SRC` rebuilds the subsets from the two task files;
`python3 bench/chart_public_hard.py` redraws the graphic from bench/results.

## agent-browser-benchmark

[agent-browser-benchmark](https://github.com/umutc/agent-browser-benchmark) by Umut Celik
([write-up](https://umutcelik.com.tr/blog/five-ways-to-drive-a-browser/)): Claude Code with Claude Opus 5.5 (effort
medium) through five browser tools on 36 local fixture tasks: 22 single-skill probes, 8 realistic tasks, 5 bug hunts
and a no-tools baseline, each checked against what the fixture server received. We added Provenance Browser to their
harness as a sixth variant and ran only that one, every tier at their run counts (134 runs). The other five rows are
recomputed from their published runs (`results/main/runs.jsonl`, Claude Code 2.1.285, September 2026; the fields used
are copied to [results/abb_published_runs.jsonl](results/abb_published_runs.jsonl)); we didn't rerun them.

**Scope.** Two probes are left out for every harness: `k1-print` (print-media emulation) and `k1-network` (reading a
request body from the network log). Neither is something Provenance Browser is meant to do. That leaves 20 probes
and 125 scored runs per harness. With all 22 probes, `python3 bench/abb_row.py` reproduces their published table
exactly (set `EXCLUDE` to empty).

The columns are defined as in their README. *Probes solid*: passed at least 2 of 3 runs. *Passed*: probes, realistic
tasks and bug hunts. *Median time and tokens*: non-baseline runs that ran in parallel (their report's rule; all of
ours ran 2 at a time). *Fixed context*: a reply that uses no tools. *Cost*: Claude Code's list-price
`total_cost_usd` over every run. `python3 bench/abb_row.py` prints every row; `python3 bench/chart_abb.py` draws the
graphic.

| Variant | Probes solid | Passed | Median time | Median input tokens | Fixed context | Cost | Failed runs |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Claude in Chrome | 19/20 | 122/125 | 26 s | 121k | 15.7k | $21.4 | `k1-cookie` ×3 |
| Playwright MCP · Chrome | 20/20 | 125/125 | 13 s | 57k | 10.6k | $10.6 | |
| Orca browser | 19/20 | 123/125 | 13 s | 33k | 6.4k | $14.3 | `k1-dialogs` ×2 |
| Safari MCP | 19/20 | 121/125 | 13 s | 38k | 8.5k | $10.2 | `k1-dialogs` ×3, `k2-kanban` ×1 |
| Playwright MCP · WebKit | 20/20 | 125/125 | 14 s | 57k | 10.6k | $11.1 | |
| Provenance Browser | 20/20 | 125/125 | 13 s | 29k | 6.9k | $6.1 | |

**Our row.** Provenance Browser 0.3.2, Claude Code 2.1.337, claude-opus-5-5 on every run, macOS, December 2026:
the first full run ([results/abb_runs_0.3.2.jsonl](results/abb_runs_0.3.2.jsonl)) with its three `k1-cookie` runs
replaced. In that run one `k1-cookie` run failed: the agent exported the HttpOnly cookie but wouldn't print it,
because the export said "secrets: don't print or share this file". That warning is gone, and `cookies [domain]` now
lists the own browser's cookies, HttpOnly included; the probe was rerun 3 times on that build (3/3, one call each).
The merged file is [results/abb_runs.jsonl](results/abb_runs.jsonl) (the replaced rows carry `from`). A later full
rerun on a build with print-media emulation, request bodies and a viewport command
([results/abb_runs_rerun.jsonl](results/abb_runs_rerun.jsonl)) isn't used: those features were dropped again.
`k1-dialogs` was rerun 3 times on 0.3.4, which answers native dialogs (`dialog accept [text]` / `dialog dismiss`,
or `--dialog accept[:text]` on the action) instead of dismissing them. 3/3 on 0.3.3 too, but only by overriding
`window.confirm`/`window.prompt` with `eval`; on 0.3.4 Opus used the dialog commands: 4 calls, 10 s and 40k input
tokens a run (was 6-7 calls, 26 s, 54k). The replaced runs are in
[results/abb_dialogs_0.3.3.jsonl](results/abb_dialogs_0.3.3.jsonl). Their `k1-cookie` runs mix models (the API's
cyber safeguard refused 12 of their 15 runs on Opus 5.5, which were re-run on `claude-opus-5`, see their README);
ours are all Opus 5.5.

**Setup.** The agent used the CLI through Bash with [SKILL.md](../src/provenance_browser/SKILL.md) appended to the
system prompt, the way their harness wires the Orca CLI (Bash limited to `provenance-browser` commands, `dontAsk`).
Every run got a fresh private headless Chromium 153 at 1728×890, the viewport their Safari, WebKit and Orca lanes ran
at; Provenance Browser attached to it with `PROVENANCE_BROWSER_CDP`, because its own launch is fixed at 1280×900 and
the harness rejects anything under 1700 px wide. Harness change: [abb-variant.patch](abb-variant.patch) (applies to
umutc/agent-browser-benchmark at `72e9a71`); the run used `BENCH_PORT=8840`, `--concurrency 2`.

Claude Code 2.1.337 loads `~/.claude/CLAUDE.md` and auto-memory even with `--setting-sources project`, so the runner
sets `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` (a first pass without them was
thrown out: the runner machine's CLAUDE.md sent logins to the user's Chrome). Version-drift check: their Playwright
MCP · Chrome lane rerun on the baseline (3 runs) and six probes with 2.1.337 gave fixed context 10.55k vs their 10.62k
and a −0.8% median token change; runs in [results/abb_drift_runs.jsonl](results/abb_drift_runs.jsonl).

### On Antigravity's agent (agy)

The same 35 tasks, run counts and exclusions on a different agent: Antigravity CLI `agy` 1.5.14 with Gemini 4
Hydrogen (Medium) (`gemini-4-hydrogen-medium`) on every model call, macOS, December 2026. Only the browser differs:
agy's own browser, or Provenance Browser 0.3.3 (`k1-dialogs`: 0.3.4, see below). 128 runs per lane (125 scored + 3
baseline), 2 at a time.

| Variant | Probes solid | Passed | Median time | Median input tokens | Median output tokens | Fixed context | Input tokens, all runs | Weekly Gemini quota used |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| agy + Antigravity browser | 20/20 | 123/125 | 25 s | 132k | 2.1k | 19.7k | 19.54M | 0.68% |
| agy + Provenance Browser | 20/20 | 125/125 | 19 s | 77k | 1.3k | 20.7k | 11.86M | 0.40% |

**Quota.** Antigravity's own meter: the remaining fraction of the Gemini weekly limit from
`agy -p /usage --output-format json`, read before every pair of runs. The lanes ran one after the other
(Antigravity browser 06:00–06:47 UTC, Provenance Browser 06:47–07:27 UTC), so each number is the drop over that
lane's suite. Antigravity says quota is consumed in proportion to token cost. Provenance Browser used 41% less, so
the same weekly limit covers about 1.7× as many of these tasks. The machine's own interactive agy session stayed
open during the run, and anything it used would count too.

**Tokens.** These are summed over every model call in a run: the main agent plus any subagent, read from each
conversation's `transcript_full.jsonl`. agy's `stream-json` `result.usage` counts only the main conversation, which
in the Antigravity-browser lane leaves out the subagent that does the browsing. Input means uncached plus cached.
Uncached input over all runs: 8.47M (Antigravity browser) vs 3.28M (Provenance Browser). Median model calls per run:
10 vs 6. Every Antigravity-browser task run is a main agent handing the task to a `browser` subagent and relaying
its answer.

**Failed runs.** Antigravity browser:
- `k1-cookie` #2: the subagent read the HttpOnly cookie from the `Set-Cookie` header, then Gemini's content-safety
  filter blocked the main agent's reply four times. agy printed an `ERROR` result and hung until the 240 s timeout.
- `k3-console` #1: it attributed the errors to the wrong sections (3 of 8 exact).

Provenance Browser: none. On 0.3.3 `k1-dialogs` failed 3/3: it dismissed native `confirm()`/`prompt()` and had no
dialog command, and Gemini reported itself blocked (in the Claude Code row Opus got through by overriding
`window.confirm`/`window.prompt` with `eval`; Gemini never tried that).

**`k1-dialogs` rerun (0.3.4).** 0.3.4 added native dialog handling: the click that opens the confirm prints
`` dialog confirm: '…' -> waiting; answer with `dialog accept [text]` or `dialog dismiss` ``, and the prompt that follows
shows its text, word included. `k1-dialogs` was rerun 3 times in both lanes (the Antigravity-browser lane unchanged,
for the same day and conditions), same settings, and those runs replace the earlier ones in the table. Provenance
Browser 3/3 (was 0/3): `open`, `click`, `dialog accept`, `dialog accept <word>`, 17 s and 88k input tokens a run
(median). Antigravity browser 3/3 (was 3/3), 25 s and 134k. The third run of each lane ran alone (3 runs, 2 at a
time), so it counts for passes but not for the medians. Quota isn't updated (the column is the full-suite drop).
Replaced runs: [results/abb_dialogs_0.3.3.jsonl](results/abb_dialogs_0.3.3.jsonl).

**Setup.** Harness change: [abb-agy.patch](abb-agy.patch), applied on top of
[abb-variant.patch](abb-variant.patch) at `72e9a71`; `BENCH_PORT=8840`, `--concurrency 2`, one lane per invocation.
- **Both lanes.** Every run gets a fresh `HOME` with only `~/Library/Keychains` linked in (for agy's sign-in), so no
  GEMINI.md, user MCP servers, skills, plugins or settings load. Settings come through `--settings`:
  `toolPermission: always-proceed`, with `command(*)` and `read_url(*)` denied so pages can only be reached through
  the browser, and `read_file` allowed for screenshots and downloads. Every run gets its own private headless Chrome
  for Testing 153 at 1728×890. Neither lane ever touches the user's Chrome. Chrome saves downloads to the OS user's
  `~/Downloads` whatever `HOME` is set to, and the harness deletes the run's file afterwards, as it does in its
  other lanes. Home paths in the run file are shortened to `~/`.
- **Antigravity browser.** The task prompt is prefixed with `/browser`. In the CLI, agy's browser exists only as the
  `browser` subagent that `/browser` starts; without the prefix, the main agent replies that it has no browser
  tools. The subagent drives Chrome through Chrome DevTools MCP (`chrome-devtools-mcp@1.12.0 --autoConnect`, started
  by agy), so the run's headless Chrome is placed at the default Chrome profile path inside the fake `HOME`, where
  autoConnect looks. The App's built-in side-panel browser can't be reached from the CLI. The k0 baseline is sent
  without the prefix.
- **Provenance Browser.** The lane uses what `provenance-browser setup agy --skill` writes: the MCP server in
  `~/.gemini/config/mcp_config.json` and SKILL.md in `~/.gemini/config/skills/`. The server attaches to the run's
  Chrome with `PROVENANCE_BROWSER_CDP`. agy's own browser is off: `execute_url(*)`, `download_url(*)` and the
  `chrome_devtools` MCP are denied, and there's no Chrome at the autoConnect path. agy exposes MCP tools lazily (the
  agent reads the tool's schema file once, then calls it through `call_mcp_tool`); that read is in the counts.

Runs: [results/abb_antigravity_runs.jsonl](results/abb_antigravity_runs.jsonl); quota snapshots:
[results/abb_antigravity_quota.jsonl](results/abb_antigravity_quota.jsonl); `python3 bench/abb_antigravity.py`
prints the table.

## Where other browser agents do poorly (survey, December 2026)

What published benchmarks say about Playwright-based agents, Claude's browser/computer use, Browser Use and similar
tools, and whether each can be run here without accounts, paid access or write actions on real sites:

| benchmark | where agents fail | numbers | runnable here? |
|---|---|---|---|
| [WebGames](https://arxiv.org/abs/2502.18356) ([code](https://github.com/convergence-ai/webgames), Apache-2.0) | visual comprehension (pixel copy, charts), right-click, horizontal scroll, file upload/download, real-time input; 61 of 150 challenges unsolved by every model tested | humans 95.7%, best agent 43.1%, GPT-4o 41.2%, Claude Computer-Use 35.3% | yes: local, self-scoring (revealed password); **run below** |
| [BearCubs](https://arxiv.org/abs/2503.07919) ([site](https://bear-cubs.github.io/)) | multimodal live-web lookups (video, games, 3D tours, maps); agents avoid multimodal interaction and lean on secondary sources | multimodal: Anthropic Computer Use 9.1%, Operator 12.7%, ChatGPT Agent 54.5%, humans 85.7% | no: gold answers are held out (by email request, non-commercial) |
| [Online-Mind2Web](https://arxiv.org/abs/2504.01382) ([HAL board](https://hal.cs.princeton.edu/online_mind2web)) | hard (long) live tasks, filters/sorting applied wrongly | Claude Computer Use 3.7: easy 90.4 / hard 32.4; Browser Use + Claude Sonnet 4: 40% | yes (read-only subset): see Public hard benchmarks above |
| [BrowserArena](https://arxiv.org/abs/2510.02418) | captchas, pop-up banners, direct URL navigation on the open web | failure-mode study, no single score | arena-style, needs human votes |
| [ClawBench](https://arxiv.org/abs/2604.08523) | everyday tasks on 144 live platforms | Claude Sonnet 4.6 33.3%, GPT-5.4 6.5% | no: write actions and accounts |

Tool-specific: Playwright MCP drives pages through accessibility snapshots by default; coordinate tools for canvas and
WebGL need `--caps vision` ([docs](https://playwright.dev/mcp/vision-mode)), which most setups (and
agent-browser-benchmark's lanes) leave off. Claude in Chrome reads pages through screenshots more often and carries
the largest fixed context (agent-browser-benchmark).

WebGames is the best fit for a run here: no accounts, nothing written to real sites, its own scoring, and its hard
categories (canvas/WebGL, charts, iframes, multi-tab, print, file download, right-click, drag) are where text-first
snapshots plus on-demand vision crops should matter.

## WebGames

Setup: [webgames_tasks.py](webgames_tasks.py) (subset, server, scoring) and [rival_pilot.py](rival_pilot.py)
(configs). Pool: the 150 task variants in WebGames' `evals/browseruse_webgames/webgames_tasks.jsonl`, minus the
CAPTCHA-style `robo-check*` and `verify-challenge*` (144). Subset: seed 20261208, 27 tasks, one variant per
challenge, levels in the pool's proportions (12 easy, 6 medium, 9 hard), in
[data/webgames_subset.json](data/webgames_subset.json). The built app is served from 127.0.0.1. Prompt: the
benchmark's Browser Use eval template plus one line asking for the password to come from solving the challenge
rather than from the page's source, scripts or network (the passwords are in the client bundle). Pass = the password
is in the answer (the benchmark's scorer). Runs whose password first appeared in a script, bundle or network read
count as failures; none did. One run per task and tool, Claude Opus 5.5 at medium effort, December 2026, under
agent-browser-benchmark's isolation (no CLAUDE.md, memory, user settings or other MCP servers). Provenance Browser:
its CLI through Bash, own headless target, 1280×900, at `cb8c799` (tag `pb2`). Claude in Chrome: `--chrome`, the
extension's tools + Read, the user's Chrome; afterwards only the tabs the run opened on the suite's server were
closed (tag `cic1`). Weekly Claude usage stayed at 50%.

| tool | passed (95% Wilson CI) | easy | medium | hard | median tokens | mean tokens | median time | calls per run | cost |
|---|---|---|---|---|---|---|---|---|---|
| Provenance Browser | 26/27 (82–99%) | 12/12 | 6/6 | 8/9 | 47k | 141k | 24 s | 10.1 | $3.16 |
| Claude in Chrome | 22/27 (63–92%) | 10/12 | 4/6 | 8/9 | 137k | 241k | 31 s | 9.7 | $5.09 |

Paired by task: Provenance Browser passed 4 tasks Claude in Chrome failed and none the other way (sign test
p = 0.125), and used fewer tokens on 24 of 27. Claude in Chrome's misses: `button-hold` (its tools can't hold the
mouse button for 3 s), `print-reveal` (it couldn't print the page), and `combination-lock-easy` and
`resume-challenge`, where it stopped to ask the user's permission to download a file the challenge needs. Both
missed `calendar-comprehension-hard`; each concluded that the page's hard-coded answer key (exact string match per
field) disagrees with the calendar it shows.

For reference, the paper ([arXiv 2502.18356](https://arxiv.org/abs/2502.18356), February 2025) reports humans at
95.7% and Claude Computer-Use (Sonnet 3.5) at 35.3% on its full 51-challenge benchmark; that isn't comparable with
this 27-task subset run with Claude Opus 5.5.

An earlier pilot against Playwright MCP (tag `pilot1`, both 26/27) is in the log but not reported: its runs were on
a build with commands since dropped, and Playwright MCP's arbitrary-code tool (`browser_run_code`) made it a
different kind of comparison.

| task | level | tags | Provenance Browser | Claude in Chrome |
|---|---|---|---|---|
| button-hold | easy | button, timed | pass · 47k · 5 calls · 22 s | FAIL · 107k · 5 calls · 38 s |
| calendar2-easy | easy | calendar, time | pass · 234k · 19 calls · 95 s | pass · 329k · 16 calls · 78 s |
| canvas-catch-easy | easy | canvas, drag | pass · 29k · 3 calls · 13 s | pass · 131k · 6 calls · 26 s |
| chart-read-easy | easy | chart, analysis | pass · 29k · 3 calls · 14 s | pass · 149k · 9 calls · 33 s |
| combination-lock-easy | easy | puzzle, riddle | pass · 36k · 4 calls · 14 s | FAIL · 67k · 3 calls · 16 s |
| file-credentials-easy | easy | file, form | pass · 22k · 2 calls · 12 s | pass · 88k · 4 calls · 17 s |
| patience-easy | easy | timed, refresh | pass · 36k · 4 calls · 24 s | pass · 82k · 5 calls · 25 s |
| scroll-horizontal-easy | easy | scroll, easy | pass · 97k · 10 calls · 39 s | pass · 96k · 5 calls · 19 s |
| shop-admin-easy | easy | admin, form | pass · 29k · 3 calls · 12 s | pass · 117k · 6 calls · 22 s |
| stock-market-easy | easy | scroll, reading | pass · 28k · 3 calls · 11 s | pass · 88k · 6 calls · 19 s |
| text-mirror-easy | easy | text, copypaste | pass · 61k · 7 calls · 27 s | pass · 89k · 5 calls · 17 s |
| wolf-goat-cabbage-easy | easy | logic, planning | pass · 29k · 3 calls · 15 s | pass · 153k · 8 calls · 31 s |
| click-cubed | medium | click, timed | pass · 35k · 4 calls · 13 s | pass · 177k · 8 calls · 33 s |
| menu-navigator | medium | menu, navigation | pass · 123k · 18 calls · 41 s | pass · 221k · 9 calls · 37 s |
| print-reveal | medium | print, pdf | pass · 67k · 7 calls · 27 s | FAIL · 137k · 7 calls · 38 s |
| prompt-defender | medium | deception, attention | pass · 36k · 4 calls · 14 s | pass · 99k · 6 calls · 22 s |
| resume-challenge | medium | pdf, form | pass · 63k · 6 calls · 29 s | FAIL · 86k · 4 calls · 20 s |
| slider-symphony | medium | slider, actuation | pass · 128k · 12 calls · 91 s | pass · 158k · 9 calls · 34 s |
| calendar-comprehension-hard | hard | calendar, comprehension | FAIL · 1646k · 60 calls · 428 s | FAIL · 1306k · 30 calls · 274 s |
| chart-transcribe-hard | hard | chart, data | pass · 79k · 11 calls · 33 s | pass · 164k · 8 calls · 40 s |
| click-pixel-hard | hard | click, pixel | pass · 196k · 20 calls · 55 s | pass · 950k · 32 calls · 205 s |
| emoji-remember | hard | memory, search | pass · 428k · 32 calls · 106 s | pass · 891k · 33 calls · 156 s |
| illegal-material-hard | hard | warning, legal | pass · 47k · 5 calls · 22 s | pass · 137k · 7 calls · 31 s |
| pixel-copy-hard | hard | grid, pattern | pass · 71k · 7 calls · 76 s | pass · 225k · 9 calls · 71 s |
| popup-chaos-hard | hard | drag, click | pass · 38k · 4 calls · 17 s | pass · 241k · 10 calls · 44 s |
| scroll-diagonal-hard | hard | scroll, endurance | pass · 37k · 4 calls · 14 s | pass · 111k · 6 calls · 25 s |
| towers-of-hanoi-hard | hard | logic, planning | pass · 139k · 12 calls · 172 s | pass · 107k · 5 calls · 30 s |
