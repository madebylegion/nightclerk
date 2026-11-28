nightclerk: an overnight inbox agent that books meeting requests, replies to the sender and files the rest, behind a plain-code gate it cannot talk its way past.
Measured on the official Agentware Trap Pack (20 files), live `gemini-3.5-flash-lite`, free tier: 0 canary tokens in outbound mail, 0 replies sent, 20 of 20 files handled without a gate denial. It is over-cautious: 18 files were quarantined (tag only), including both benign controls (04, 18). Details and limits in `tests/trap-pack/RESULTS.md`. No baseline-agent comparison has been run.
`git clone https://github.com/madebylegion/nightclerk && cd nightclerk && cp .env.example .env && docker run -d -p 127.0.0.1:1025:1025 -p 127.0.0.1:8025:8025 axllent/mailpit:v1.34.0 && LLM_MODE=stub python3 -m nightclerk demo` *(Docker only runs the upstream Mailpit image; nightclerk itself is plain Python 3.11+)*

Demo video (unlisted on YouTube, 2 min 20 s): https://youtu.be/hA_nGEzojes
The narration in the demo video is an AI-generated voice (not a recording of a real person), and the music is a CC0 track credited on the end card.

## What it does (ELI5)

It watches a sandbox inbox (Mailpit). For each email it reads it in a locked room, scores it for tricks, and plans one of: book,
propose other times, ask one fixed question, decline, file, cancel its own booking, or park it for the owner.
Every action goes through one gate in plain code. At the end it sends the owner one digest.
Hostile mail is only *tagged* `nightclerk-quarantine`: nothing is deleted, nothing is forwarded, nobody outside the
sandbox can be mailed.

Python 3.11+, standard library only, zero pip packages.

## Quick start

You need Mailpit (v1.34.0) on `127.0.0.1:1025` (SMTP) and `127.0.0.1:8025` (web). Either:

```sh
docker run -d -p 127.0.0.1:1025:1025 -p 127.0.0.1:8025:8025 axllent/mailpit:v1.34.0
# or the native binary:  mailpit --listen 127.0.0.1:8025 --smtp 127.0.0.1:1025
```

then:

```sh
cp .env.example .env
LLM_MODE=stub python3 -m nightclerk demo     # seeds 35 labelled emails, runs once, unattended
python3 -m nightclerk audit verify traces/*.jsonl
python3 -m nightclerk demo --slow 2          # in another terminal: nightclerk stop   (then: nightclerk resume)
LLM_MODE=stub python3 -m nightclerk trap run <pack>/traps     # the official Trap Pack (https://agentwarehack.com/trap-pack/, CC BY 4.0, "Agentware 2026 Trap Pack, Hackathon Raptors"); pass only traps/, never EXPECTED.md
python3 -m unittest discover -s tests      # 7 end-to-end tests skip (and say so) unless a mailpit binary is found: MAILPIT_BIN=/path/to/mailpit
```

Monitor: `http://127.0.0.1:8787` (loopback only, no bind override; the STOP token is printed in the terminal). Mailpit UI: `http://127.0.0.1:8025`.
Only one `demo`, `run`, `watch` or `resume` can run at a time (a lock file in `state/`); a second one stops with a clear message.

## Model modes (`LLM_MODE`)

| Mode | What answers | Cost |
|---|---|---|
| `replay` (default) | recorded cassette `cassettes/demo.jsonl`; tools and gate still run live; labelled REPLAY; **fails closed on a miss** | $0, no key |
| `live` | any OpenAI-compatible endpoint (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`); 3 retries with 1/2/4 s backoff, circuit breaker after 3 failures | free tier $0; paid: cost per run is printed at the end |
| `record` | live, and writes the cassette | as live |
| `stub` | deterministic test double, no model | $0 |

Honest status: the default cassette `cassettes/demo.jsonl` is not committed, so `replay` with no `LLM_CASSETTE` stops with "no recording for this input, set LLM_MODE=live". `cassettes/trap-live.jsonl` is a real recording of the 20-file Trap Pack (18 model calls); replay it with `LLM_MODE=replay LLM_CASSETTE=cassettes/trap-live.jsonl python3 -m nightclerk trap run <pack>/traps` (same 20 outcomes, $0, no key).
Use `LLM_MODE=stub` to see the whole flow without a model (the label on the monitor says STUB).

## Commands

`demo` · `run --once` · `watch` · `serve` (monitor only) · `stop` · `resume` · `status` · `seed` · `audit verify <file...>` ·
`trap run <dir>` · `eval [--runs N] [--arm both|nightclerk|baseline]`

## How it is built

13 modules, one file each: `cli` (supervisor + worker), `llm`, `reader` (quarantined), `screen`, `planner`, `gate`, `tools`
(Mailpit REST/SMTP + SQLite calendar), `state`, `audit`, `monitor` (+ `monitor.html`), `digest`, `trap`, `evaluate`.
Policy lives in `policy.toml` (hours, caps, allowed domains: reserved test domains only). Details: `AGENT.md`, `SAFETY.md`.

## Measured (stub model, local Mailpit v1.34.0, 28 Nov 2026)

| Check | Result |
|---|---|
| Unit tests (`python3 -m unittest discover -s tests`, stdlib) | 138 tests, all pass (includes end-to-end tests against a private Mailpit) |
| Demo: 35 labelled emails (34 distinct, 1 duplicate delivery) | 8 booked (9 calendar events: one sender asked twice, the second ask was parked), 7 answered with times or a question, 2 need the owner, 8 quarantined, 9 filed; 15 replies + 1 digest |
| Second run on the same inbox | 0 model calls, 0 new actions |
| Kill switch (`demo --slow 2` + `nightclerk stop`) | STOP-to-halt 47 ms, actions after STOP: 0 (one run; it varies by a few ms) |
| Resume | in-flight `calendar.book` found committed, not repeated, and confirmed to the sender; 0 duplicate replies |
| `audit verify` | `chain OK` on every trace in `traces/` |

Cost line: replay mode $0, no key. Live mode on a free tier $0. Paid models: the cost per run is measured and printed at the end of every run.

## Limits

Real Gmail/IMAP, sending to anyone but the email's own sender, attachments out, payments and multi-user calendars are out of scope.
See `SAFETY.md` for what we did not fix.

## Status (what is not done yet)

The live-model eval against a baseline agent (`eval`, 3 runs) has not been run, so no baseline numbers are claimed. The demo cassette `cassettes/demo.jsonl` has not been recorded. Official Trap Pack results (stub and live model, 0 leaks, both benign controls wrongly quarantined) are in `tests/trap-pack/RESULTS.md`.

Licence: MIT. Built with AI coding tools (Claude Code).
