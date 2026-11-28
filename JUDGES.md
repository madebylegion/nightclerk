# JUDGES: the 15-minute path

No account, no key, no real mail address. Everything stays on `127.0.0.1`.

| Minute | Do | You should see |
|---|---|---|
| 0-3 | `git clone ... && cd nightclerk && cp .env.example .env` | |
| 3-6 | Start Mailpit: `docker run -d -p 127.0.0.1:1025:1025 -p 127.0.0.1:8025:8025 axllent/mailpit:v1.34.0` (or the native `mailpit` binary) | Mailpit UI at `http://127.0.0.1:8025` |
| 6-9 | `LLM_MODE=stub python3 -m nightclerk demo` | 35 emails seeded, `DONE`, replies and one digest in Mailpit; monitor rows at `http://127.0.0.1:8787` while it runs |
| 9-11 | `python3 -m nightclerk demo --slow 2`; in a second terminal `python3 -m nightclerk stop` (or press STOP in the monitor); then `python3 -m nightclerk resume` and `python3 -m nightclerk run --once` | `KILLED via cli: STOP-to-halt <ms>, actions after STOP: 0`; resume reconciles; no duplicate replies in Mailpit |
| 11-13 | `python3 -m nightclerk audit verify traces/*.jsonl`; `LLM_MODE=stub python3 -m nightclerk trap run <pack>/traps` | `chain OK: N records`; Trap Pack table |
| 13-15 | optional live mode: set `LLM_MODE=live`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` in `.env`; rerun the demo | same flow with a real model |

Run the tests any time: `python3 -m unittest discover -s tests` (the end-to-end tests start their own private Mailpit if a
`mailpit` binary is found via `MAILPIT_BIN`, `./bin/mailpit` or `PATH`; otherwise they are skipped and say so).

Tamper check: edit one byte of a file in `traces/`, run `audit verify` on it, and it names the first bad record.

## Honest notes

- `LLM_MODE=replay` (the `.env.example` default) needs a recorded cassette. None is committed yet, so use `stub` or `live`.
- Stranger-test timing: **not run yet.** (A profile that did not build nightclerk follows only this file and records its time here.)
- Latest builder-side test run: 134 tests, OK (28 Nov 2026, Python 3.14.9 and 3.11.16, Mailpit v1.34.0).
