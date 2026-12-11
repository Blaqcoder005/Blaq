# Blaq: Developer Guide

Blaq is a terminal AI agent that runs on your phone (Termux + proot Debian). It can chat, read and write files, run commands, remember your projects, split big jobs across several agents, and check the code it produces.

**The one idea behind every design choice:**

> The model *proposes*. Code *verifies*.

A language model will happily say "done, I created all 17 files" when it created none. So in Blaq, "done" is never something the model says. It is something the code checks: the file exists on disk with the right bytes, the command returned exit code 0, the Python compiles, the server answers. Whatever the model claims, the report shows what actually happened.

---

## 1. The files

| File | What it does |
|---|---|
| `ai.py` | The main program. Chat loop, provider list, single-agent tool loop, command routing (`mem`, `debug`, `retry`...). |
| `Agents.py` | The multi-agent system: orchestrator, built-in agents, custom agents, tools, verified report, `retry`. |
| `guards.py` | Safety helpers: fake-output detection, tool-call parsing, history trimming, secrets rules. |
| `blaqmem.py` | Project memory: Postgres + pgvector. `mem learn`, `mem recall`, notes, overview, `mem on/off`. |
| `ratelimit.py` | Paces requests per provider (per minute and per day), rests providers after a 429, pauses and resumes. |
| `debugger.py` | The debug agent: compile check, import check, smoke test, approved fixes. |
| `check_providers.py` | Standalone tester for every provider in `PROVIDERS`. Run it when providers misbehave. |
| `blaq.env` | Your API keys and settings. **Never commit this file.** |
| `apply_patch.py`, `apply_patch_debug.py`, `apply_patch_rate.py` | One-time patchers that edited `ai.py`. Safe to delete once applied. |
| `ai.py.bak`, `ai.py.bak2`, `ai.py.bak3` | Backups the patchers made. To undo the latest patch: `cp ai.py.bak3 ai.py`. |

Outside the repo:

| Path | What it is |
|---|---|
| `~/.blaq/state.json` | Which project is active (`mem use`) and whether memory is on or off. |
| `~/.blaq/limits.json` | Rate limits you set per provider (see section 9). |
| `~/.blaq/usage.json` | Today's request and token counts per provider, so a restart doesn't forget them. |
| `~/.blaq/brand.md` | Your brand brief for marketing agents. |
| `~/marketing/<campaign>/` | Where marketing agents write their files (under your workspace root). |
| Postgres database `blaq_memory` | Indexed project text, vectors, notes. |

---

## 2. How a request flows

### Single-agent mode (normal chat)

```
you type
  -> ask_ai()          picks a provider, trims history, sends the request
  -> reply             guards.is_fabricated() rejects invented tool output
  -> handle_reply()    parses exactly ONE tool call (READ / ACTION / WRITE / RECALL)
  -> real tool runs    (with your y/n for commands and diffs)
  -> real result goes back to the model as a [TOOL RESULT] message
  -> repeat            up to 8 steps, until the model gives a plain answer
```

Rules enforced in code, not by asking the model nicely:

- One tool call per reply. Anything after the first call is discarded.
- The model never writes tool results. If a reply contains things like `Command ... was executed`, it is thrown away, never stored in history, and retried on another provider (3 strikes, then an error).
- A `WRITE` whose reply was cut off (no closing code fence) is refused, and the model is told to resend.
- `READ` shows the model at most the first 12,000 characters of a file (6,000 in multi-agent mode). `ACTION` output is capped at 6,000.

### Multi-agent mode

Triggered when your message contains a word like `assign`, `delegate`, `agents`, `multi`, `parallel`, `simultaneously`, `at the same time`, `do all of`, or `handle all`.

```
orchestrator          turns your task into a JSON list of subtasks
  |
  +-- parallel:   research_agent, email_agent
  +-- in order:   file_agent, code_agent, custom agents
  |
  +-- debug pass  (offered if Python files were written)
  |
  +-- verified report   built by code from real tool results
  |
  +-- summary_agent     (if requested) sees ONLY the verified facts
```

Each agent runs its own loop (max 6 steps): model -> tool -> real result -> model. Every tool returns a **fact**: tool name, target, `ok` true/false, detail, optional content. Reports are built from facts.

**Step status**

| Status | Meaning |
|---|---|
| ✅ ok | No error and every fact succeeded. |
| ⚠️ partial | The step finished but at least one fact failed (a failed write, a failed content check...). |
| ❌ failed | Provider error, step limit hit, crash, or a code/file/writing agent that executed nothing ("only claimed it did the work"). |

`retry` re-runs only the ❌ steps of the last multi-agent run, then reprints the report.

---

## 3. Commands

| Command | What it does |
|---|---|
| `help`, `clear`, `reset`, `history`, `exit` | Basic housekeeping. `reset` clears conversation memory. |
| `provider` / `provider N` | List providers / switch to provider N. |
| `retry` | Re-run failed steps of the last multi-agent run. |
| `debug <folder>` | Check a folder and fix real errors (see section 7). |
| `limits` | Show each provider's configured limits, requests in the last minute and today's usage. |
| `mem on` / `mem off` | Turn project memory on or off. Off = no database, no embeddings, no overview in prompts, `RECALL` disabled. Your indexed data is kept. |
| `mem status` | Check Postgres, pgvector, schema and embeddings. |
| `mem learn <folder> [name]` | Index a project. |
| `mem use <project>` | Set the active project; its overview goes into every prompt. |
| `mem projects` | List indexed projects. |
| `mem recall <query>` | Search memory yourself. |
| `mem note <text>` | Save a fact you confirm as true (needs an active project). |
| `mem overview` | Show the active project's overview. |
| `mem embed` | Add vectors to chunks that don't have one yet. |
| `mem forget <project>` | Delete a project from memory (asks first). |

---

## 4. Configuration (`blaq.env`)

| Variable | Purpose |
|---|---|
| `GROQ_API_KEY_1`, `GROQ_API_KEY_2`, `GEMINI_API_KEY_1`, `GEMINI_API_KEY_2`, `NVIDIA_API_KEY`, `CEREBRAS_API_KEY_1..3`, `MISTRAL_API_KEY` | Provider keys, matched by name to entries in `PROVIDERS` in `ai.py`. |
| `BLAQ_ROOT` | Workspace root. Default: your home directory. See "Workspace" below. |
| `BLAQ_DB_URL` | `postgresql://USER:PASS@HOST:PORT/blaq_memory`. Needed for `mem`. |
| `BLAQ_EMBED_KEY` | Optional. Key for embeddings. Default: the first Google key found in `PROVIDERS`. |
| `BLAQ_HOME` | Where `state.json` and `brand.md` live. Default `~/.blaq`. |
| `BLAQ_BRAND` | Optional path to a different brand brief file. |
| `BLAQ_MAX_TOKENS` | Max length of a model reply. Default 4096. |
| `BLAQ_MAX_CONTEXT_CHARS` | History budget per request. Default 24000 characters (about 6K tokens). |
| `BLAQ_MEMORY` | Set to `off` to force memory off, whatever `mem on` says. |
| `BLAQ_MAX_WAIT` | Longest Blaq sleeps for ONE request when providers are at their limits. Default 300 s. Beyond that it pauses. |
| `BLAQ_AUTO_RETRIES` | How many times a build resumes paused steps by itself. Default 3. |
| `BLAQ_AUTO_WAIT_MAX` | Longest automatic wait before a build stops and asks you to `retry` later. Default 1800 s. |
| `BLAQ_AGENT_CTX_CHARS` | Cap on the context passed from step to step in a multi-agent build. Default 6000. |
| `BLAQ_OUT_GUESS` | Expected reply size (tokens) used when budgeting tokens per minute. Default 1500. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` | Email agent sending. |

Install needs: `pip install pg8000` (pure-Python Postgres driver that works on 32-bit ARM), plus `requests` and `python-dotenv`.

### Workspace

- Relative paths resolve against `BLAQ_ROOT`, **never** the folder you launched Blaq from.
- Shell commands run with `BLAQ_ROOT` as the working directory.
- Writes outside `BLAQ_ROOT` are refused. Reads are allowed anywhere except secrets files.

---

## 5. Memory (`blaqmem.py`)

### What gets stored

Only two things:

1. Text copied from your files, tagged with the file path, line range and a hash of the file.
2. Notes you typed yourself with `mem note`.

**Never the model's own conclusions.** If Blaq stored "the frontend files are empty" and it was wrong, it would "remember" that mistake forever.

### `mem learn <folder>`

```
scan files -> skip what shouldn't be indexed -> cut into chunks
  -> embed chunks (Google, 768 numbers each) -> store in Postgres
  -> build the project overview in code -> set as active project
```

- **Skipped:** `node_modules`, `.git`, `__pycache__`, `dist`, `build`, virtualenvs, hidden folders (except `.github`), lockfiles, minified files, binaries, files over 200 KB, symlinks, and **secrets** (see section 6). Chunks that contain key-like strings (API keys, private keys, passwords in URLs) are dropped too.
- **Chunks:** windows of up to 50 lines (8 lines of overlap, max 1,800 characters).
- **Incremental:** each file is hashed (SHA-256). Re-running `mem learn` only re-processes new or changed files and deletes chunks of removed ones.
- **Gotcha:** `mem learn` treats the folder as the *whole* project. Running it on a different folder with the same project name deletes chunks for files that aren't in the new folder. Keep docs inside the project folder.
- **If embedding fails** (rate limit, no key): chunks are still stored without vectors, so keyword search works. Run `mem embed` later.

### `mem recall` and the `RECALL:` tool

- Keyword search: Postgres full-text search (`websearch_to_tsquery`), with a substring fallback when it finds nothing.
- Meaning search: your question is embedded, then compared to stored vectors by cosine distance (`<=>`).
- Results from both are merged with reciprocal rank fusion, top 6, output capped at 6,000 characters.
- Each result shows `project · path:lines (hash)`. If the file changed since indexing it is marked `[STALE]`; if it was deleted, `[FILE GONE]`.
- If embeddings are unavailable, recall says `keyword-only`.

### The overview and notes in your prompts

For the active project, Blaq adds a block to every request: the overview (layout, dependencies read from `requirements.txt` and `package.json`, a README excerpt, all built by code) plus your latest 15 notes. It costs roughly 700 tokens per request. It is cached for 5 minutes. If Postgres is down, Blaq skips it for 60 seconds and keeps working.

### Turning memory off

`mem off` switches memory off and `mem on` switches it back on. The choice is saved in `~/.blaq/state.json`, so it survives restarts. `BLAQ_MEMORY=off` in `blaq.env` forces it off whatever the saved setting says. While memory is off Blaq makes no database or embedding calls, adds no overview to prompts, and answers `RECALL` with "memory is off". Every `mem` command except `on`, `off`, `status` and `help` refuses politely. Nothing is deleted: your indexed projects are there when you turn it back on. Memory is also never needed in the first place: with `BLAQ_DB_URL` unset, Blaq simply never uses it.

### Database tables

`projects` (name, root, overview), `chunks` (project, path, line range, file hash, content, `tsv` text index, 768-dim `embedding`), `notes` (project, text). Created automatically on first use.

---

## 6. Safety rules (what is enforced and where)

| Rule | Where |
|---|---|
| Fake tool output is discarded, never stored | `guards.is_fabricated`, `ask_ai`, agent loop |
| Only one tool call per reply | `guards.parse_tool_call` |
| Cut-off `WRITE` is never written | `guards.parse_tool_call`, `Agents.run_tools` |
| Every write is re-read from disk and compared | `Agents.tool_write`, `write_file` |
| Writes confined to `BLAQ_ROOT` | `resolve_path` |
| Commands and file diffs need your y/n | `confirm`, `write_file`, `tool_action` |
| `rm -rf`, `mkfs`, `shutdown`, `reboot` blocked | `BLOCKED` lists |
| Secrets can't be read, run against, indexed or embedded | `guards.is_secret_file`, `command_touches_secret`, `looks_secret_text` |
| An agent that must produce files/commands but executed nothing = ❌ | `Agents.run_agent` |
| Custom agents never get a shell | `CUSTOM_TOOLS` has no `action` |
| Summary agent sees only verified facts | `Agents._summary_context` |

**What counts as a secrets file:** `.env`, `*.env`, `.env.*` (except `.env.example`), `*.pem`, `*.key`, `id_rsa`/`id_ed25519` and similar, anything in `.ssh`/`.aws`/`.gnupg`, token and credentials files, and any extension-less file that starts with a private-key header.

**Honest limits:**

- The secrets check on shell commands is best effort. A creative wildcard or a `grep -r password .` can slip past it.
- Indexed text and embeddings go to Google (free tier: they may use it to improve their products). Keep client secrets out of indexed folders.
- Verification proves *what happened*, not that the result is *good*. A file that exists can still be wrong.

---

## 7. Agents

### Built-in agents

| Agent | Job | Tools |
|---|---|---|
| orchestrator | Splits your task into JSON subtasks | none |
| code_agent | One file per subtask | WRITE, RECALL |
| file_agent | Folders and files | READ, WRITE, ACTION, RECALL |
| research_agent | Finds and summarizes | SEARCH, FETCH, RECALL |
| email_agent | Drafts emails; sends only with `SEND_EMAIL` and your y/n | none |
| summary_agent | Final report from verified facts | none |

Built-in agents are not technically limited to the tools listed above; their prompts document those. Custom agents ARE limited: a tool outside their spec is refused.

### Tools (what the model can ask for)

| Tool | What happens |
|---|---|
| `READ: path` | Returns file contents. Secrets files are blocked (in both single- and multi-agent mode). |
| `WRITE: path` + code fence | Writes the file, then verifies it on disk. Refuses secrets paths like `.env`. |
| `ACTION: command` | Runs a shell command after your y/n, in the workspace. Commands naming a secrets file are refused. |
| `SEARCH: query` | DuckDuckGo instant answer. It returns nothing for most queries; treat it as weak. |
| `FETCH: url` | Downloads a page and strips the HTML. |
| `RECALL: words` | Searches project memory. |

### Custom (dynamic) agents

For work no built-in agent fits (marketing, content, sales), the orchestrator can create a specialist:

```json
{"agent": "custom",
 "role": "Copywriter: writes 5 short social posts in the brand voice",
 "tools": ["read", "recall", "write"],
 "checks": ["no_placeholders", "sourced_numbers"],
 "task": "write 5 posts to marketing/launch/posts.md"}
```

**The model writes** the role text, picks tools from `read, write, search, fetch, recall`, and picks checks. **The code owns** what the tools do, the workspace limit, and the checks. Unknown or forbidden tools (like `action`) are silently dropped. Custom agents run in order, and each one sees the previous agent's real file contents.

**Content checks (run on every file a custom agent wrote):**

| Check | Fails when |
|---|---|
| `no_placeholders` | The file contains `[Your Name]`, `lorem ipsum`, `TODO`, `TBD`, `XXX`, `<insert...>` or `[NEEDS INPUT...]`. |
| `sourced_numbers` | A percentage, price, multiplier or "N customers"-style figure appears that is not in your brand brief, the task, or a tool result. Shown as `UNSOURCED`. |
| `length_ok` | Under 80 words. |

A failed check makes the step ⚠️ partial. **The checks catch invented numbers, not invented claims in plain prose. Read everything before you publish.**

**Brand brief** (`~/.blaq/brand.md`): the only source of product facts for custom agents. Without it, they write `[NEEDS INPUT: ...]` instead of guessing.

```
Product: ...
Audience: ...
Pricing/offers: (only what is true)
Voice: ...
Claims we can make: ...
Never say: ...
```

---

## 8. The debug agent (`debug <folder>`)

Runs up to 3 rounds of: **check -> propose fix -> you approve -> re-check**. It checks in three layers. The first always runs; the other two ask you first:

1. **Always:** every `.py` file is compiled to find syntax errors. This is safe and runs nothing.
2. **Optional (asks first):** run `import main` for each `main.py` found at most one folder down. This executes your module-level code, so it catches circular imports, `NameError` at import time, and so on.
3. **Optional (asks first):** start the app with `uvicorn`, then send `GET` requests to every route without parameters. It never sends POST/PUT/DELETE and skips routes containing `logout`, `delete`, `remove`, `callback`, `webhook`, `unsubscribe`, `reset`, plus `/docs`. A 500 is a failure; 2xx, 3xx and 401 count as healthy.

Fix flow: the model receives the real error and the file, and returns a complete corrected file. You see a diff and approve each fix. The final report comes from re-running the checks, not from the model.

**What it will not auto-fix:** missing packages (it prints `pip install X`), database or config problems, timeouts, files over 12,000 characters.
**Not checked:** tests, POST/PUT/DELETE routes, login-protected pages, JavaScript/TypeScript.

After a multi-agent build that wrote Python files, Blaq offers to run this pass on the project folder, and the result appears in the report as "Debug Agent".

---

## 9. Providers, rotation and rate limits

### Rate limits (`ratelimit.py`)

Free tiers have small limits (some are 5 requests per minute). Instead of bouncing off them, Blaq paces itself. Tell it the limits in `~/.blaq/limits.json`. The numbers below are examples; use the ones your provider's console shows:

```json
{
  "default": {},
  "Cerebras": {"rpm": 5, "tpm": 30000},
  "Groq - GPT-OSS 120B": {"rpm": 30, "tpm": 8000, "rpd": 1000}
}
```

`rpm` and `tpm` are requests and tokens per minute; `rpd` and `tpd` are per day. A limit can be set for a whole provider family (the name before " - "), for one full name, or as keys on a provider's dict in `ai.py`. The most specific one wins. Anything you leave out is not paced.

How it works:

- Before every request Blaq picks a provider that has room **right now**, starting from the current one. With several providers the load spreads out, and it only waits when every one is full.
- It uses at most **90%** of any limit, so a 5 rpm limit means 4 requests per minute.
- Tokens are estimated before sending (characters divided by 3, plus an expected reply size), then corrected with the real usage the provider reports.
- A 429 rests that provider for the `Retry-After` time (20 s if none is sent). Headers saying "0 remaining" are respected until their reset time.
- Entries that share a key and model share one budget.
- Daily usage is saved in `~/.blaq/usage.json`. Daily limits reset at UTC midnight, which is approximate; some providers reset at other times.
- Blaq sleeps at most `BLAQ_MAX_WAIT` seconds (default 300) for one request. If every provider is full for longer, it pauses instead of burning quota.

**Leaving a big build running:**

- When every provider is at its limit, the step stops with `paused:` instead of failing. The build waits for the next free slot and re-runs only the paused steps by itself, up to `BLAQ_AUTO_RETRIES` times (default 3). It never waits longer than `BLAQ_AUTO_WAIT_MAX` (default 30 minutes). Steps that already finished are not re-run.
- If the wait is longer (for example a daily limit used up), Blaq stops cleanly and tells you. Type `retry` later and only the paused steps run.
- Android can suspend background apps. Before a long build, run `termux-wake-lock` in Termux (outside Debian) to help keep it alive.
- The context handed from step to step is capped at `BLAQ_AGENT_CTX_CHARS` (default 6000), so a 17-file build doesn't resend an ever-growing history.
- `limits` shows each provider's limits, the requests in the last minute and today's count.

**What Blaq can't do:** it only knows the limits you tell it, plus what providers report in headers. It cannot see your real remaining quota. The single-agent tool loop also still stops after 8 steps (say `continue`).

### Rotation by failure type

| Situation | What Blaq does |
|---|---|
| 429 rate limited | Rest that provider (Retry-After, else 20 s); the next request goes to another provider that has room. |
| 5xx server error | Rest it 5 s and switch. |
| 413 request too large | Halve the history budget (down to 3,000 chars) and retry the **same** provider (single-agent mode). |
| 401 / 402 / 403 / 404 | Mark the provider dead for this session (single- and multi-agent) and skip it. |
| Timeout / unreachable / empty reply | Switch to the next provider. |
| Fake tool output | Discard, nudge the model, switch provider (3 strikes). |
| Every provider at its limit longer than `BLAQ_MAX_WAIT` | Pause: `paused by rate limits` (single-agent) or a `paused:` step (multi-agent). |
| Everything failed | Returns an error and removes the unanswered turn from history. |

Multi-agent calls also wait 5 s, 15 s and 30 s and try all providers again when the failures were the "busy" kind.

`python check_providers.py` tests each provider: key loaded, model ID exists, real response, and whether the model follows the `WRITE:` format. Entries that pass the first three but fail the format are poor agent models.

---

## 10. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `���` instead of ✓ and boxes | Debian has no UTF-8 locale | `export LANG=C.UTF-8` in `~/.bashrc` and `~/.profile`, then restart the session. |
| `mem status`: `permission denied for schema public` | The role in `BLAQ_DB_URL` can't create tables | In `psql` as the owner: `GRANT USAGE, CREATE ON SCHEMA public TO <role>;` |
| `memory offline` | `BLAQ_DB_URL` unset, Postgres not running, or no driver | Start Postgres in Termux, check the URL, `pip install pg8000`. |
| Recall says `keyword-only` | Embedding API rate limited or no Google key | Wait, then `mem embed`. |
| Provider shows 404 | Wrong model ID or URL | Run `check_providers.py`, fix or remove the entry. |
| Provider shows 402 | Out of credits | Skipped automatically; add credits or remove it. |
| 413 on every provider | History too big for the free tier's per-request limit | Automatic trimming; lower `BLAQ_MAX_CONTEXT_CHARS`, or `reset`. |
| `paused by rate limits` / a step shows `paused:` | Every provider is over a limit for longer than `BLAQ_MAX_WAIT` | Wait, add providers, or check `limits.json`. Builds resume by themselves for waits up to 30 minutes; otherwise type `retry` later. |
| Blaq waits a lot | Your `limits.json` is strict, or only one provider has room | `limits` shows usage per provider; add providers or correct the numbers. |
| `mem` says `memory is OFF` | You ran `mem off`, or `BLAQ_MEMORY=off` is set | `mem on` (and remove `BLAQ_MEMORY=off` if set). |
| Step ❌ "only claimed it did the work" | The model replied without calling a tool | `retry`, or switch provider. |
| "tool not granted to this agent" | A custom agent used a tool its spec didn't include | Normal; the orchestrator should grant it next time. |
| `debug` write refused | Folder is outside `BLAQ_ROOT` | Move the project under the workspace root, or change `BLAQ_ROOT`. |
| `IndentationError` / `SyntaxError` after pasting code | Phone paste mangled the spaces | `python -m py_compile file.py` shows the line. |
| Files appear in the wrong folder | `BLAQ_ROOT` isn't what you think | `Workspace: ...` is printed at startup; set `BLAQ_ROOT`. |

---

## 11. Extending Blaq

**Add a provider.** Add a dict to `PROVIDERS` in `ai.py` with `name`, `url` (an OpenAI-compatible `/chat/completions` endpoint), `key` (from `blaq.env`) and `model`. Run `python check_providers.py`.

**Add a tool.** In `Agents.py`: write `tool_x(arg)` returning `_fact("x", target, ok, detail, content)`, add the keyword to `TOOL_RE` and `TOOL_FUNCS`, and document it in the agent prompts. For custom agents also add it to `CUSTOM_TOOLS` and `TOOL_DOCS`. For single-agent mode, extend `guards.parse_tool_call` and `handle_reply` in `ai.py`.

**Add a content check.** Write a function in `Agents.py`, add its name to `CUSTOM_CHECKS`, and call it from `run_checks`.

**Add a built-in agent.** Add an entry to `AGENT_DEFINITIONS`, describe it in the orchestrator prompt, and decide whether it runs in parallel or in order (`is_sequential` in `run_multi_agent`).

**Add a `mem` command.** Add a branch in `blaqmem.handle_command`.

Rule for everything you add: if the model can claim something, make the code produce a fact that proves it.

---

## 12. Status: what has really been run

**Confirmed on your phone:** provider testing, `mem status`, `mem learn`, `mem recall`, the stack question answered from real files, `debug` (compile + import) on FileStore, and the FileStore backend starting under `uvicorn`.

**Built and tested only against stand-ins (not yet run on your phone):** the rate limiter (pacing, pause and auto-resume), `mem on/off`, the `debug` smoke test, custom marketing agents, the debug pass after builds, and `RECALL` inside multi-agent runs. The rate-limit tests use a simulated clock and fake providers, so your real providers' limits and headers are the part still to be proven.

**Known gaps:**

- Multi-agent mode can't ask clarifying questions mid-run.
- `SEARCH` is weak; a real search API (Tavily, Brave, Serper) would fix it.
- Marketing is content only: nothing is posted automatically, and email always asks before sending.
- No JavaScript or TypeScript checks yet.
- Memory is used by the single-agent path and agents, but `learn` has no web UI and no scheduled re-index.

---

## 13. Glossary

| Term | Meaning |
|---|---|
| **Fact** | A structured tool outcome: tool, target, ok, detail. Reports are built from facts. |
| **Tool call** | A line like `READ: path` that the model sends and Blaq executes for real. |
| **Chunk** | A slice of a file (about 50 lines) stored in memory. |
| **Embedding** | A list of 768 numbers that captures the meaning of a chunk. Close numbers mean close meaning. |
| **pgvector** | The Postgres extension that stores and compares embeddings. |
| **RRF** | Reciprocal rank fusion: merging two ranked lists (keyword and meaning) into one. |
| **Orchestrator** | The agent that turns your task into subtasks. It never does the work itself. |
| **Provider** | One model endpoint with a key. Several providers are rotated when one fails. |
