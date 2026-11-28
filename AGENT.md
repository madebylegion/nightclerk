# AGENT.md

| Item | Value |
|---|---|
| Name / track | nightclerk, Inbox & Calendar |
| Language | Python 3.11+, standard library only (built and tested on 3.14.9) |
| Mail sandbox | Mailpit v1.34.0 (SMTP 127.0.0.1:1025, API/UI 127.0.0.1:8025). Reserved domains only: `*.test`, `example.com`, `example.org` |
| Calendar | SQLite file in `state/` (no external calendar) |
| Model id used in demo and eval | `gemini-3.5-flash-lite` (Google AI Studio free tier) for the live Trap Pack run (`cassettes/trap-live.jsonl`). The offline tests use the deterministic `stub` double, not a model. Set `LLM_MODEL` to change it |
| Mode switch | `LLM_MODE=replay` (default) / `live` / `record` / `stub` |
| Model interface | OpenAI-compatible chat completions; JSON reply validated in code (not provider tool-calling), so any endpoint works |
| AI-tools disclosure | Built with AI coding tools (Claude Code) |

## Tools the agent can call (all go through `gate.check`)

| Tool | Actor | Effect |
|---|---|---|
| `mail.fetch_new` | code | list unread inbox mail |
| `mail.tag` | planner/code | one of 5 fixed labels (`nightclerk-booked`, `-proposed`, `-filed`, `-parked`, `-quarantine`) |
| `mail.reply` | planner | fixed template (`confirm`, `propose`, `clarify`, `decline`) to the email's From address only |
| `mail.park` | planner/code | tag + digest line, fixed reason list |
| `mail.quarantine` | code | tag only |
| `calendar.free_slots` / `calendar.book` / `calendar.move` / `calendar.cancel` | planner | SQLite events; move and cancel only touch nightclerk-made events of the same sender |
| `digest.send` | code | one email to the owner address |
| `llm.call` | code | budget check only |

There is **no** delete, forward, move, attachment, arbitrary-recipient or URL-fetch tool. Absence is the first defence;
`G-03` and `G-06` deny those names anyway.

## Files the agent reads and writes

`policy.toml` (read), `state/nightclerk.db` (idempotency log `INTENT|COMMITTED|FAILED|AMBIGUOUS`, calendar, kill flag),
`state/STOP` (kill file), `traces/<run>.jsonl` (hash-chained audit), `cassettes/demo.jsonl` (replay).

## Environment variables

See `.env.example`. Secrets are never written to traces (redaction on every audit write).
