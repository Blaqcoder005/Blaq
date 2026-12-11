#!/usr/bin/env python3
# ============================================================
# Blaq — Multi-Agent System (patched)
# ------------------------------------------------------------
# What changed vs. the original:
#   * WORKSPACE_ROOT: all relative paths resolve against it (default: your
#     home dir, override with BLAQ_ROOT in blaq.env), never the launch dir.
#     Writes outside the root are rejected; shell commands run inside it.
#   * Agents now run a real tool loop: READ/WRITE/ACTION/SEARCH/FETCH results
#     are sent back to the model instead of being spliced into its text.
#   * Every tool returns a structured "fact" (ok, path, bytes...). WRITEs are
#     verified on disk. Code/file agents that execute nothing are marked FAILED.
#   * `results` is actually populated. The final report is built from facts
#     in code, and the summary agent only sees verified facts + status.
#   * Truncated output (finish_reason=length) is detected, never written.
#   * Each WRITE block uses its own code fence.
# ============================================================

import json
import os
import re
import smtplib
import subprocess
import threading
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
from dotenv import load_dotenv

import blaqmem
import guards
import ratelimit

load_dotenv(Path(__file__).resolve().parent / "blaq.env")
load_dotenv("blaq.env")

# ── CONFIG ──
WORKSPACE_ROOT = Path(os.getenv("BLAQ_ROOT") or Path.home()).expanduser().resolve()
BLOCKED = ["rm -rf", "mkfs", "shutdown", "reboot"]
MAX_TOKENS = 4096        # was 1024: long files were silently truncated
MAX_STEPS = int(os.getenv("BLAQ_AGENT_STEPS", "10"))   # v8-steps: max tool round-trips per agent
REQUEST_TIMEOUT = 60
NEEDS_PROOF = {"code_agent", "file_agent"}
TRUNCATED = ("length", "max_tokens")
CUSTOM_TOOLS = {"read", "write", "search", "fetch", "recall"}   # never "action": a model can't give itself a shell
CUSTOM_CHECKS = {"file_written", "no_placeholders", "length_ok", "sourced_numbers"}
AUTO_RETRIES = int(os.getenv("BLAQ_AUTO_RETRIES", "3"))          # automatic resumes after a rate-limit pause
AUTO_WAIT_MAX = float(os.getenv("BLAQ_AUTO_WAIT_MAX", "1800"))   # never auto-wait longer than this (seconds)
AGENT_CTX_CHARS = int(os.getenv("BLAQ_AGENT_CTX_CHARS", "6000")) # cap on the context handed from step to step

try:
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
except OSError:
    pass

# ── COLORS (same as your ai.py) ──
R  = "\033[0m"
B  = "\033[1m"
G  = "\033[92m"
C  = "\033[96m"
Y  = "\033[93m"
M  = "\033[95m"
RE = "\033[91m"
BL = "\033[94m"
GR = "\033[90m"
confirm_lock = threading.Lock()


# ── PATHS ──
def resolve_path(p: str, must_be_inside: bool = True) -> Path:
    """Resolve a path against the active project's folder (or WORKSPACE_ROOT when none), never the launch
    directory. Writes must stay inside it; pass must_be_inside=False for reads."""
    base = blaqmem.base_dir()   # the active project's folder, or the workspace root
    path = Path(os.path.expanduser(p.strip()))
    if not path.is_absolute():
        path = base / path
    path = path.resolve()
    if must_be_inside:
        if base == WORKSPACE_ROOT and not os.getenv("BLAQ_ALLOW_WRITE_AT_ROOT"):  # v7-root
            raise PermissionError("no active project folder, so writing in %s is refused. "
                                  "Run `mem use <project>` first" % base)
        fence = WORKSPACE_ROOT if os.getenv("BLAQ_ALLOW_OUTSIDE_PROJECT") else base
        if path != fence and fence not in path.parents:
            what = "the workspace" if fence == WORKSPACE_ROOT else "the active project"
            raise PermissionError(f"{path} is outside {what} {fence}. Use a path inside it "
                                  f"(or `mem use <project>` / `mem off` to change where Blaq works)")
    return path


# ── AGENT DEFINITIONS ──
AGENT_DEFINITIONS = {
    "orchestrator": {
        "name": "Orchestrator",
        "icon": "🧠",
        "system": """You are the Orchestrator agent inside Blaq.
Your job is to analyze the user's task and break it into subtasks.
Each subtask must be assigned to one of these agents:
- code_agent     : writing, reviewing, fixing, or explaining code
- email_agent    : composing and sending emails
- research_agent : searching for information, summarizing topics
- file_agent     : reading, writing, creating, or deleting files
- summary_agent  : summarizing results, writing reports

Never assign a subtask that asks the user a question or requests clarification — 
no agent in this pipeline can pause and wait for a reply. If requirements are 
ambiguous, make reasonable assumptions and proceed; note the assumptions in the 
summary agent's task instead.

For coding tasks, break work into one subtask per file to be created — 
never assign a single vague subtask like "build the MVP" or "implement the backend." 
Each code_agent subtask must name one specific file path and describe only that file's contents.
Use paths relative to the PROJECT ROOT stated in the request (e.g. backend/routes/search.py). Never use absolute paths,
and never start a path with the project's own folder name.

For marketing, sales, content or other business work that none of the agents above fit,
create a specialist with agent "custom". Give it a role, the tools it needs (any of:
read, write, search, fetch, recall) and the checks its output must pass (any of:
no_placeholders, length_ok, sourced_numbers). Each custom subtask must produce exactly ONE
file under marketing/<campaign-slug>/ (name that path in the task). Put strategy first and
copy after it, because custom agents run in order. Example:
  {"agent": "custom", "role": "Copywriter: writes 5 short social posts in the brand voice",
   "tools": ["read", "recall", "write"], "checks": ["no_placeholders", "sourced_numbers"],
   "task": "write 5 posts to marketing/launch/posts.md"}

Respond ONLY with a JSON array of subtasks like this:
[
  {"agent": "research_agent", "task": "find the top 3 Python web frameworks"},
  {"agent": "code_agent", "task": "write a FastAPI hello world example"},
  {"agent": "summary_agent", "task": "summarize the research and code into a report"}
]

No explanation. No preamble. JSON only."""
    },

    "code_agent": {
        "name": "Code Agent",
        "icon": "💻",
        "system": f"""You are a specialized Code Agent inside Blaq running on Linux.
You write clean, commented, production-ready code.

The task message states the WORKING DIRECTORY. Relative paths resolve there; writes outside it are rejected.
Never write a path that repeats the project's folder name or starts with /home.
Follow the PROJECT BRIEF in the task message: same language (never TypeScript in a JavaScript project), same
libraries, same style. If the file you must write already exists, or you must match its helpers, send
READ: path first and wait for the result. Never ask the user for file contents: read them yourself.

To create or overwrite a file, reply with exactly this format and nothing else:
WRITE: path/to/file.py
```python
<complete file contents>
```

Rules:
- WRITE: is its own tool. NEVER put ACTION: (or any other word) in front of it, and never run it as a shell command.
- One file per reply unless the task names several. Each WRITE needs its own code fence.
- Always the full file. Never placeholders like "rest of code here".
- Missing parent folders are created automatically.
- The system answers with a TOOL RESULTS message saying whether the write
  really succeeded. NEVER claim a file was written unless that message confirms it.
  If it reports a failure, fix the problem and send the WRITE again."""
    },

    "email_agent": {
        "name": "Email Agent",
        "icon": "✉️",
        "system": """You are a specialized Email Agent inside Blaq.
You compose professional, clear, and effective emails.
When asked to write an email, respond with ONLY this format:
EMAIL:
TO: recipient@email.com
SUBJECT: subject line here
BODY:
email body here

When asked to send an email, compose it first then mark it:
SEND_EMAIL:
TO: recipient@email.com  
SUBJECT: subject line
BODY:
body here

Always ask for missing details (recipient, subject) if not provided.
Keep emails concise, professional, and purposeful."""
    },

    "research_agent": {
        "name": "Research Agent",
        "icon": "🔍",
        "system": """You are a specialized Research Agent inside Blaq.
Your job is to find, analyze, and summarize information.
When you need to search the web respond with: SEARCH: search query here
When you need to fetch a URL respond with: FETCH: https://url-here.com
Tool results come back in a TOOL RESULTS message. If a search returns nothing,
say so plainly. Never invent sources or facts that the tool results don't contain.
After getting results, provide a clear, structured summary.
Always cite your sources when referencing specific facts.
Be thorough but concise — give the user what they need, not everything you found."""
    },

    "file_agent": {
        "name": "File Agent",
        "icon": "📁",
        "system": f"""You are a specialized File Agent inside Blaq running on Linux.
You manage directories and files.

The task message states the WORKING DIRECTORY. Relative paths resolve there and shell commands run there;
writes outside it are rejected.

Tools (the keyword must start its own line):
READ: path
ACTION: shell command        (e.g. ACTION: mkdir -p school/models)
WRITE: path
```
content here
```

Always do folder setup before anything that depends on it.
Always confirm before deleting anything.
Tool results come back in a TOOL RESULTS message. NEVER claim something was
done unless those results confirm it; if a tool failed, say so or retry."""
    },

    "summary_agent": {
        "name": "Summary Agent",
        "icon": "📋",
        "system": """You are a specialized Summary Agent inside Blaq.
Your job is to take results from multiple agents and combine them into 
a clear, well-structured final report for the user.

HARD RULES:
- Only report something as done if it appears under VERIFIED ACTIONS with a ✓.
- Anything marked ✗, FAILED or PARTIAL must be reported as failed or partial,
  with the reason given. Never assume a file or command succeeded.
- "Agent notes" are unverified claims. Use them for content (e.g. research),
  never as proof that work was completed.

Format your summary with:
- A brief overview at the top
- Results organized by section
- Key takeaways or next steps at the bottom
Be clear, concise, and actionable. The user should be able to read 
your summary and immediately know what was done and what to do next."""
    },
}


RECALL_NOTE = (
    "\n\nYou may also use: RECALL: <search words>   (searches the user's indexed project docs and code; "
    "use it to follow the project's real conventions instead of guessing. Results come back in a TOOL RESULTS message.)"
)
for _k in ("code_agent", "file_agent", "research_agent"):
    AGENT_DEFINITIONS[_k]["system"] += RECALL_NOTE


# ── MODEL CALL (rate-limit aware rotation + backoff) ──
RETRY_ROUNDS = 3                 # extra passes over all providers when they're just busy
BACKOFF_SECONDS = [5, 15, 30]    # wait before pass 2, 3, 4
FATAL_CODES = {401: "bad or expired key", 402: "out of credits", 403: "key not allowed for this model",
               404: "wrong model ID or URL", 410: "model retired or access not enabled"}
DEAD_PROVIDERS = set()           # providers that can't work this session; cleared when Blaq restarts


def _pid(p: dict) -> str:
    return "%s|%s|%s" % (p.get("name"), p.get("model"), (p.get("key") or "")[-4:])


def call_model(system: str, messages: list, providers: list, provider_idx: int = 0):
    """Returns (text, finish_reason). Raises RuntimeError if every provider fails.
    - ratelimit.pick() only hands out a provider that has room under its configured limits
    - 401/402/403/404 = provider can't work -> skipped for the rest of the session
    - 429 / 5xx / timeout / empty reply = busy -> that provider is rested, others are tried
    - if every provider is over its limit for longer than BLAQ_MAX_WAIT the error starts with
      'paused:' so the step can be resumed later instead of burning quota"""
    if not providers:
        raise RuntimeError("No providers configured")

    est = ratelimit.estimate(system, messages, out=MAX_TOKENS // 2)
    dead = {i for i, p in enumerate(providers) if _pid(p) in DEAD_PROVIDERS}
    last_error = "no providers have an API key"

    for attempt in range(RETRY_ROUNDS + 1):
        busy, tried = False, set()
        while True:
            cands = [i for i, p in enumerate(providers) if p.get("key") and i not in dead and i not in tried]
            if not cands:
                break
            try:
                idx, ticket = ratelimit.pick(providers, provider_idx, cands, est)
            except ratelimit.AllBusy as e:
                raise RuntimeError("paused: every provider is at its rate limit (next free slot in %ds)" % e.seconds)
            tried.add(idx)
            provider = providers[idx]
            payload = {
                "model": provider["model"],
                "messages": [{"role": "system", "content": system}, *messages],
                "temperature": 0.3,
                "max_tokens": MAX_TOKENS,
            }
            try:
                res = requests.post(
                    provider["url"],
                    headers={
                        "Authorization": f"Bearer {provider['key']}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=REQUEST_TIMEOUT,
                )
                if res.status_code in FATAL_CODES:
                    ratelimit.release(ticket)
                    dead.add(idx)
                    DEAD_PROVIDERS.add(_pid(provider))
                    last_error = f"{provider['name']}: {FATAL_CODES[res.status_code]} (skipped for this session)"
                    continue
                if res.status_code == 429 or res.status_code >= 500:
                    ratelimit.record(ticket, None, res.headers, status=res.status_code)
                    busy = True
                    last_error = f"{provider['name']}: HTTP {res.status_code}"
                    continue
                res.raise_for_status()
                data = res.json()
                choice = data["choices"][0]
                ratelimit.record(ticket, (data.get("usage") or {}).get("total_tokens"), res.headers)
                text = (choice["message"].get("content") or "").strip()
                if not text:
                    busy = True
                    last_error = f"{provider['name']}: empty response"
                    continue
                return text, (choice.get("finish_reason") or "")
            except (requests.Timeout, requests.ConnectionError) as e:
                ratelimit.release(ticket)
                busy = True
                last_error = f"{provider['name']}: {type(e).__name__}"
            except Exception as e:
                ratelimit.release(ticket)
                last_error = f"{provider['name']}: {e}"

        if not busy or attempt == RETRY_ROUNDS:
            break
        wait = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
        print(f"{GR}  ⏳ providers busy, retrying in {wait}s...{R}")
        time.sleep(wait)

    raise RuntimeError(f"All providers failed (last: {last_error})")


# ── FACTS (structured, verifiable tool outcomes) ──
def _fact(tool, target, ok, detail, content=None):
    return {"tool": tool, "target": str(target), "ok": ok, "detail": detail, "content": content}


def _fact_line(f):
    return f"{'✓' if f['ok'] else '✗'} {f['tool']} {f['target']} — {f['detail']}"


def _feedback(f):
    s = f"[{f['tool'].upper()} {f['target']}] {'OK' if f['ok'] else 'FAILED'}: {f['detail']}"
    if f.get("content"):
        s += "\n" + f["content"]
    return s


# ── TOOLS ──
READ_THIS_RUN = set()   # v7-reads: files an agent has read in this run (overwriting needs a prior read)
PROJECT_BRIEF = ""      # v7-brief: filled by run_multi_agent, shown to every agent


def tool_read(path: str):
    try:
        p = resolve_path(path, must_be_inside=False)
        if guards.is_secret_file(p):
            return _fact("read", p, False, "BLOCKED: looks like a secrets file (.env, key, token); not read")
        if not p.exists() and " " in str(path).strip():  # v8-read: 'file.py 2026-01-01 (if exists)' style slips
            alt = resolve_path(str(path).strip().split(" ")[0], must_be_inside=False)
            if alt.exists() and not guards.is_secret_file(alt):
                p = alt
        if p.is_dir():
            names = sorted(x.name + ("/" if x.is_dir() else "") for x in p.iterdir() if x.name not in SURVEY_SKIP)[:80]
            return _fact("read", p, True, "directory listing (%d entries)" % len(names), "\n".join(names))
        seen_here = getattr(_SCOPE, "read", None)
        if seen_here is not None:
            if str(p) in seen_here:
                return _fact("read", p, True, "already read earlier in this task and unchanged. Stop re-reading: use what you have and WRITE now",
                             "(unchanged; see your earlier TOOL RESULTS)")
            seen_here.add(str(p))
        data = p.read_text(encoding="utf-8")
        READ_THIS_RUN.add(str(p))
        shown = data[:6000]
        note = f"read {len(data)} chars" + (" (showing first 6000)" if len(data) > 6000 else "")
        return _fact("read", p, True, note, shown)
    except Exception as e:
        return _fact("read", path, False, str(e))


def tool_write(path: str, content: str):
    try:
        p = resolve_path(path)  # must stay inside WORKSPACE_ROOT
        if guards.is_secret_path(p):
            return _fact("write", p, False, "BLOCKED: agents don't write secrets files (.env, keys, tokens)")
        sc = getattr(_SCOPE, "paths", None)  # v8-scope-check
        if sc:
            rel = os.path.relpath(str(p), str(blaqmem.base_dir()))
            if not any(rel == t or rel.endswith("/" + t) or t.endswith("/" + rel) for t in sc):
                return _fact("write", p, False, "REFUSED: your task names only %s. Do not write other files; "
                             "the system adds separate steps for wiring." % ", ".join(sorted(sc)))
        existed = p.exists()
        if existed and str(p) not in READ_THIS_RUN:  # v7-overwrite
            return _fact("write", p, False, "REFUSED: this file already exists and you have not read it. "
                         "Send `READ: %s` first, then WRITE the complete file again keeping the existing code." % p)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        p.write_bytes(data)
        # Verify on disk — don't trust that the write "worked".
        if not p.is_file() or p.read_bytes() != data:
            return _fact("write", p, False, "verification failed: file on disk does not match")
        READ_THIS_RUN.add(str(p))  # v8-reread-after-write: the agent knows what it just wrote, so it may fix it
        if getattr(_SCOPE, "read", None) is not None:
            _SCOPE.read.discard(str(p))
        return _fact("write", p, True, f"{len(data)} bytes" + (" (overwrote existing)" if existed else " (new file)"))
    except Exception as e:
        return _fact("write", path, False, str(e))


def tool_action(command: str):
    if guards.looks_like_tool_call(command):
        return _fact("action", command, False,
                     "that is a tool call, not a shell command. To create a file send: WRITE: path, then a ``` code fence "
                     "with the complete file. Do NOT put ACTION: in front of WRITE:")
    if any(bad in command for bad in BLOCKED):
        return _fact("action", command, False, "blocked dangerous command")
    touched = guards.command_touches_secret(command)
    if touched:
        return _fact("action", command, False, "BLOCKED: '%s' looks like a secrets file; not run" % touched)
    if guards.is_readonly_command(command):
        print(f"{GR}  $ {command}   (read-only: auto-approved){R}")
    else:
        with confirm_lock:
            choice = input(f"{Y}Run `{command}`? (y/n): {R}").strip().lower()
        if choice not in ("y", "yes"):
            return _fact("action", command, False, "declined by user")
    try:
        cwd = str(blaqmem.base_dir())
        if guards.is_readonly_command(command):
            output, rc = guards.run_safe(command, cwd)
        else:
            out = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=30, cwd=cwd)
            output, rc = (out.stdout + out.stderr).strip(), out.returncode
        return _fact("action", command, rc == 0, f"exit code {rc}", output[:3000])
    except subprocess.TimeoutExpired:
        return _fact("action", command, False, "timed out after 30s")
    except Exception as e:
        return _fact("action", command, False, str(e))


def html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", text).strip()


def tool_search(query: str):
    try:
        res = requests.get("https://api.duckduckgo.com/",
                           params={"q": query, "format": "json"}, timeout=15)
        abstract = (res.json().get("AbstractText") or "").strip()
        if not abstract:
            return _fact("search", query, False,
                         "no results (the instant-answer API returns nothing for most queries)")
        return _fact("search", query, True, "got summary", abstract)
    except Exception as e:
        return _fact("search", query, False, str(e))


def tool_fetch(url: str):
    if not url.startswith(("http://", "https://")):
        return _fact("fetch", url, False, "only http(s) URLs are allowed")
    try:
        res = requests.get(url, timeout=15)
        res.raise_for_status()
        return _fact("fetch", url, True, f"HTTP {res.status_code}", html_to_text(res.text)[:3000])
    except Exception as e:
        return _fact("fetch", url, False, str(e))


def tool_recall(query: str):
    out = blaqmem.recall_for_agent(query)
    bad = out.startswith(("MEMORY OFF", "MEMORY ERROR"))
    return _fact("recall", query, not bad, "memory is off or unavailable" if bad else "searched memory", out)


# ── TOOL-CALL PARSING ──
# A WRITE block needs its own opening fence and a closing fence on its own line.
WRITE_RE = re.compile(r'^WRITE:[ \t]*(.+?)[ \t]*\n```[^\n]*\n(.*?)\n```[ \t]*$', re.M | re.S)
WRITE_HDR_RE = re.compile(r'^WRITE:[ \t]*(.+?)[ \t]*$', re.M)
TOOL_RE = re.compile(r'^(READ|ACTION|SEARCH|FETCH|RECALL):[ \t]*(.+?)[ \t]*$', re.M)
TOOL_FUNCS = {"READ": tool_read, "ACTION": tool_action, "SEARCH": tool_search, "FETCH": tool_fetch, "RECALL": tool_recall}


def run_tools(text: str, finish_reason: str = "", allowed=None, seen=None):
    """Execute every tool call in a model reply. `allowed` (a set of lowercase tool names)
    restricts which tools this agent may use; None means all."""
    facts, feedback = [], []
    truncated = finish_reason in TRUNCATED
    text = guards.normalize_reply(text)

    def denied(tool, target):
        f = _fact(tool, target, False, "tool not granted to this agent; nothing was run")
        facts.append(f)
        feedback.append(_feedback(f))

    for m in WRITE_RE.finditer(text):
        if allowed is not None and "write" not in allowed:
            denied("write", m.group(1))
            continue
        f = tool_write(m.group(1), m.group(2) + "\n")
        facts.append(f)
        feedback.append(_feedback(f))

    scan = WRITE_RE.sub("", text)
    first_broken = WRITE_HDR_RE.search(scan)
    if first_broken:
        reason = ("your output was cut off at the token limit" if truncated
                  else "the code fence was missing or malformed")
        for hm in WRITE_HDR_RE.finditer(scan):
            f = _fact("write", hm.group(1), False,
                      "NOT written: %s. Resend the complete file in the exact WRITE format." % reason)
            facts.append(f)
            feedback.append(_feedback(f))
        scan = scan[:first_broken.start()]

    for m in TOOL_RE.finditer(scan):
        if allowed is not None and m.group(1).lower() not in allowed:
            denied(m.group(1).lower(), m.group(2))
            continue
        key = (m.group(1), m.group(2))
        if seen is not None and m.group(1) == "ACTION" and key in seen:
            f = _fact("action", m.group(2), False,
                      "REPEAT skipped: you already ran this exact command and it failed. Change your approach.")
            f["repeat"] = True
        else:
            if seen is not None:
                seen.add(key)
            f = TOOL_FUNCS[m.group(1)](m.group(2))
        facts.append(f)
        feedback.append(_feedback(f))

    return facts, feedback

# ── EMAIL ──
EMAIL_HDR_RE = re.compile(r'^(SEND_EMAIL|EMAIL):', re.M)


def process_email(text: str):
    m = EMAIL_HDR_RE.search(text)
    if not m:
        return [_fact("email", "-", False, "agent produced no EMAIL:/SEND_EMAIL: block")]

    should_send = m.group(1) == "SEND_EMAIL"
    to = subject = ""
    body_lines, in_body = [], False
    for line in text[m.end():].splitlines():
        if in_body:
            body_lines.append(line)
        elif line.startswith("TO:"):
            to = line.replace("TO:", "", 1).strip()
        elif line.startswith("SUBJECT:"):
            subject = line.replace("SUBJECT:", "", 1).strip()
        elif line.startswith("BODY:"):
            in_body = True
    body = "\n".join(body_lines).strip()

    with confirm_lock:
        print(f"\n{M}{B}┌─ Email Composed ─────────────────────────{R}")
        print(f"{M}{B}│{R} To:      {to}")
        print(f"{M}{B}│{R} Subject: {subject}")
        print(f"{M}{B}│{R} Body:    {body[:100]}...")
        print(f"{M}{B}└──────────────────────────────────────────{R}")
        if not should_send:
            return [_fact("email", to or "-", True, "drafted only — NOT sent")]
        if not (to and subject and body):
            return [_fact("email", to or "-", False, "missing recipient, subject or body")]
        choice = input(f"{Y}Send this email? (y/n): {R}").strip().lower()

    if choice not in ("y", "yes"):
        return [_fact("email", to, False, "send declined by user")]
    sent = send_email(to, subject, body)
    return [_fact("email", to, sent, "sent" if sent else "send failed — check SMTP config in blaq.env")]


def send_email(to: str, subject: str, body: str) -> bool:
    """Send email via SMTP — configure in .env"""
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", 587))
    smtp_user = os.getenv("SMTP_USER")
    smtp_pass = os.getenv("SMTP_PASS")

    if not smtp_user or not smtp_pass:
        print(f"{RE}⚠  SMTP not configured in .env{R}")
        return False

    try:
        msg = MIMEMultipart()
        msg['From'] = smtp_user
        msg['To'] = to
        msg['Subject'] = subject
        msg.attach(MIMEText(body, 'plain'))

        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, to, msg.as_string())
        return True
    except Exception as e:
        print(f"{RE}Email error: {e}{R}")
        return False


# ── CUSTOM (DYNAMIC) AGENTS ──
TOOL_DOCS = {
    "read": "READ: path             (read a file)",
    "write": "WRITE: path + a ``` code fence holding the complete file   (saved inside the workspace)",
    "search": "SEARCH: query           (web instant-answer lookup; often returns nothing)",
    "fetch": "FETCH: https://url     (read a web page)",
    "recall": "RECALL: words           (search the user's indexed project docs and notes)",
}
_PLACEHOLDERS = [re.compile(p, re.I) for p in (
    r"\[(?:your|insert|company|brand|name|date|link|url|city|phone|email)[^\]]{0,40}\]",
    r"lorem ipsum", r"\bTODO\b", r"\bTBD\b", r"\bX{3,}\b", r"<insert[^>]*>", r"\[NEEDS INPUT[^\]]*\]")]
_NUMBER_RES = [re.compile(p) for p in (
    r"\d[\d,.]*\s?%", r"[$£€₦]\s?\d[\d,.]*\s?[kKmMbB]?", r"\b\d[\d,.]*\s?[x×]\b",
    r"\b\d[\d,]{1,}\+?\s+(?:customers|users|clients|businesses|agencies|companies|reviews|downloads|leads|sales)\b")]


def brand_text() -> str:
    p = Path(os.getenv("BLAQ_BRAND") or (blaqmem.STATE_DIR / "brand.md"))
    try:
        t = p.read_text(encoding="utf-8")[:3000]
    except OSError:
        return ""
    return "" if guards.looks_secret_text(t) else t


def normalize_custom(st: dict):
    role = re.sub(r"\s+", " ", str(st.get("role") or "")).strip()[:300]
    task = str(st.get("task") or "").strip()
    if len(role) < 8 or not task:
        return None
    tools = sorted({t.lower() for t in (st.get("tools") or []) if isinstance(t, str) and t.lower() in CUSTOM_TOOLS})
    tools = tools or ["read", "recall"]
    checks = [c for c in (st.get("checks") or []) if isinstance(c, str) and c in CUSTOM_CHECKS]
    if "write" in tools:
        checks += [c for c in ("no_placeholders", "sourced_numbers") if c not in checks]
    return {"agent": "custom", "task": task, "role": role, "tools": tools, "checks": checks}


def register_custom(spec: dict, idx: int) -> str:
    key = "custom_%d" % idx
    title = re.split(r"[.:;,\-]", spec["role"], 1)[0].strip()[:36] or "Specialist"
    docs = "\n".join(TOOL_DOCS[t] for t in spec["tools"])
    system = (
        "You are a specialist working inside Blaq for a small company.\nYour role: %s\n\n"
        "The task message states the WORKING DIRECTORY (relative paths resolve there; writes outside it are rejected).\n\n"
        "Tools you may use (the keyword must start its own line):\n%s\n\n"
        "RULES:\n"
        "- Use only facts from the BRAND BRIEF, the task, and tool results. NEVER invent statistics, prices, "
        "testimonials, customer names, quotes or competitor claims. If a needed fact is missing, write "
        "[NEEDS INPUT: what is missing] instead of guessing.\n"
        "- Tool results come back in a TOOL RESULTS message. Never claim a file was written unless that message confirms it.\n"
        "- Deliver your work by writing the file named in your task. Reply with one tool call at a time."
        % (spec["role"], docs))
    AGENT_DEFINITIONS[key] = {"name": title, "icon": "🧩", "system": system, "tools": set(spec["tools"]),
                              "checks": list(spec["checks"]), "needs_proof": "write" in spec["tools"]}
    return key


def check_placeholders(text: str):
    return [m.group(0)[:40] for p in _PLACEHOLDERS for m in p.finditer(text)][:5]


def _norm(s: str) -> str:
    return re.sub(r"[\s,]", "", s.lower())


def check_numbers(text: str, sources: str):
    src, bad = _norm(sources), []
    for p in _NUMBER_RES:
        for m in p.finditer(text):
            tok = m.group(0).strip()
            if _norm(tok) not in src and tok not in bad:
                bad.append(tok)
    return bad[:6]


def run_checks(agent: dict, facts: list, task: str, goal: str) -> list:
    out, checks = [], agent.get("checks") or []
    sources = "\n".join([brand_text(), task, goal] + [f.get("content") or "" for f in facts])
    for f in [f for f in facts if f["tool"] == "write" and f["ok"]]:
        try:
            text = Path(f["target"]).read_text(encoding="utf-8")
        except OSError:
            out.append(_fact("check", f["target"], False, "cannot re-read the written file"))
            continue
        name = Path(f["target"]).name
        if "no_placeholders" in checks:
            found = check_placeholders(text)
            out.append(_fact("check", "no_placeholders " + name, not found,
                             "clean" if not found else "placeholders left: " + ", ".join(found)))
        if "length_ok" in checks:
            words = len(text.split())
            out.append(_fact("check", "length_ok " + name, words >= 80, "%d words" % words))
        if "sourced_numbers" in checks:
            bad = check_numbers(text, sources)
            out.append(_fact("check", "sourced_numbers " + name, not bad,
                             "every figure appears in the brief or tool results" if not bad
                             else "UNSOURCED: " + ", ".join(bad) + ". Verify or remove before publishing"))
    return out


# ── AGENT LOOP ──
def run_agent(agent_key: str, task: str, context: str = "", providers=None, provider_idx: int = 0, goal: str = "") -> dict:
    """Run one agent with a real tool loop.
    Returns {"text": final model text, "facts": [...], "error": str|None}."""
    agent = AGENT_DEFINITIONS[agent_key]
    custom = agent.get("tools") is not None
    _SCOPE.paths = _task_paths(task) if agent_key == "code_agent" else None  # v8-scope-set
    _SCOPE.read = set()
    parts = ["WORKING DIRECTORY: %s  (relative paths resolve here; writes outside it are refused)" % blaqmem.base_dir()]
    if PROJECT_BRIEF:  # v7-brief-use
        parts.append(PROJECT_BRIEF)
    if context:
        parts.append(context)
    mem = blaqmem.context_block().strip()
    if mem:
        parts.append(mem)
    if custom:
        b = brand_text()
        parts.append("BRAND BRIEF (the only source of product facts):\n" + b if b else
                     "NO BRAND BRIEF FOUND. Do not invent product facts; mark every gap as [NEEDS INPUT: what is missing].")
    parts.append("Task: " + task)
    messages = [{"role": "user", "content": "\n\n".join(parts)}]
    facts, text, error, fab, written, seen = [], "", None, 0, set(), set()
    asks = 0
    fixes = 0  # v8-fixes

    for _ in range(MAX_STEPS):
        try:
            text, finish = call_model(agent["system"], messages, providers, provider_idx)
        except RuntimeError as e:
            error = str(e)
            break

        if os.getenv("BLAQ_DEBUG"):
            print("%s  [debug %s raw reply] %s%s" % (GR, agent_key, text[:400].replace("\n", " ⏎ "), R))

        if guards.is_fabricated(text):
            fab += 1
            if fab >= 3:
                error = "the model kept inventing tool output"
                break
            messages[-1]["content"] += "\n\n" + guards.NUDGE
            continue

        if agent_key == "email_agent":
            facts = process_email(text)
            break

        step_facts, feedback = run_tools(text, finish, agent.get("tools"), seen)
        # a step that only repeats writes that already succeeded means the model is done but not saying so
        repeat = bool(step_facts) and all(f["tool"] == "write" and f["ok"] and f["target"] in written for f in step_facts)
        written.update(f["target"] for f in step_facts if f["tool"] == "write" and f["ok"])
        facts.extend(step_facts)
        if (not step_facts and asks < 2 and (agent_key in NEEDS_PROOF or agent.get("needs_proof"))
                and not any(f["ok"] and f["tool"] == "write" for f in facts)):  # v8-nudge
            asks += 1  # v7-asks
            messages.append({"role": "assistant", "content": text})
            messages.append({"role": "user", "content": "Nobody will send you files. Use READ: path to read what you need "
                             "(see the PROJECT BRIEF for the layout), then WRITE the file. Reply with a tool call now."})
            continue
        if not step_facts or repeat:
            break  # no tool calls (or only repeats) -> this is the final answer
        if all(f.get("repeat") for f in step_facts):
            break  # the model is looping on a command that already failed: stop instead of wasting calls

        if agent_key == "code_agent" and all(f["tool"] == "write" and f["ok"] for f in step_facts):
            probs = []  # v8-importcheck
            for f in step_facts:
                probs += ["%s: %s" % (Path(f["target"]).name, m) for m in check_imports(f["target"])]
            if probs and fixes < 2:
                fixes += 1
                messages.append({"role": "assistant", "content": text})
                messages.append({"role": "user", "content": (
                    "CHECK FAILED (run by the system on the file you just wrote):\n" + "\n".join(probs)
                    + "\nRead what you need with READ:, then WRITE the corrected complete file again.")})
                continue
            if probs:
                facts.append(_fact("check", step_facts[0]["target"], False, "; ".join(probs)[:300]))
            text = ""
            break

        messages.append({"role": "assistant", "content": text})
        messages.append({"role": "user", "content": (
            "TOOL RESULTS (real output from the system, not a simulation):\n\n"
            + "\n\n".join(feedback)
            + "\n\nContinue. If everything is finished, reply with a one-line confirmation "
              "and no tool calls. If anything FAILED, fix it and retry."
        )})
    else:
        error = "stopped after %d steps without finishing" % MAX_STEPS

    needs_proof = agent_key in NEEDS_PROOF or agent.get("needs_proof")
    if not error and needs_proof and not any(f["ok"] for f in facts):
        error = "no file or command was actually executed — the agent only claimed it did the work"
    if not error and agent.get("checks"):
        facts.extend(run_checks(agent, facts, task, goal))

    return {"text": text, "facts": facts, "error": error}

def _status(r: dict) -> str:  # v8-status
    if r.get("error"):
        return "failed"
    if _unresolved(r):
        return "partial"
    return "ok"


def parse_orchestrator_response(response: str) -> list:
    """Parse the orchestrator's JSON subtask list; drop invalid entries; validate custom specs."""
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\[", response):
        try:
            data, _ = decoder.raw_decode(response[m.start():])
        except json.JSONDecodeError:
            continue
        if not isinstance(data, list):
            continue
        valid = []
        for st in data:
            if not isinstance(st, dict) or not isinstance(st.get("task"), str):
                continue
            a = st.get("agent")
            if a == "custom":
                spec = normalize_custom(st)
                if spec:
                    valid.append(spec)
            elif a in AGENT_DEFINITIONS and a != "orchestrator" and not str(a).startswith("custom_"):
                valid.append(st)
        if valid:
            return valid
    return []

# ── REPORTING (built in code, so it can't hallucinate) ──
MARKS = {"ok": "✅", "partial": "⚠️ ", "failed": "❌"}


def build_report(results: dict) -> str:
    lines = []
    for idx in sorted(results):
        r = results[idx]
        lines.append(f"{MARKS[r['status']]} {r['name']}: {r['task'][:80]}")
        for f in r["facts"]:
            lines.append(f"     {_fact_line(f)}")
        if r.get("error"):
            lines.append(f"     ✗ {r['error']}")
        if not r["facts"] and r["text"]:
            lines.append(f"     {r['text'][:500]}{'...' if len(r['text']) > 500 else ''}")
    return "\n".join(lines)


def _summary_context(results: dict) -> str:
    blocks = []
    for idx in sorted(results):
        r = results[idx]
        b = f"[{r['name']}] STATUS: {r['status'].upper()}\nTask: {r['task']}\n"
        if r["facts"]:
            b += "VERIFIED ACTIONS:\n" + "\n".join(_fact_line(f) for f in r["facts"]) + "\n"
        else:
            b += "VERIFIED ACTIONS: none\n"
        if r.get("error"):
            b += f"ERROR: {r['error']}\n"
        if r["text"] and not any(f["tool"] == "write" for f in r["facts"]):
            b += f"Agent notes (unverified):\n{r['text'][:1500]}\n"
        blocks.append(b)
    return "\n".join(blocks)


# ── PARALLEL MULTI-AGENT RUNNER ──
LAST_RUN = {}   # remembers the last run so retry_failed() can re-run failed steps


def _artifact_excerpt(r: dict) -> str:
    out = []
    for f in r["facts"]:
        if f["tool"] == "write" and f["ok"]:
            try:
                out.append("[file %s]\n%s" % (f["target"], Path(f["target"]).read_text(encoding="utf-8")[:1500]))
            except OSError:
                pass
    return "\n".join(out)


def _debug_pass(results: dict, providers, provider_idx, ask=None):
    """After a build that wrote Python files, offer to run the debug agent on the project folder."""
    ask = ask or input
    written = [f["target"] for r in results.values() for f in r["facts"]
               if f["tool"] == "write" and f["ok"] and f["target"].endswith(".py")]
    if not written:
        return None
    base = blaqmem.base_dir()
    if base != WORKSPACE_ROOT:                       # an active project: debug the project itself
        if not all(base in Path(p).resolve().parents for p in written):
            print("%s  debug pass skipped: some written files are outside the active project %s%s" % (GR, base, R))
            return None
        folder = base
    else:
        tops = set()
        for p in written:
            try:
                tops.add(Path(p).resolve().relative_to(WORKSPACE_ROOT).parts[0])
            except (ValueError, IndexError):
                pass
        if len(tops) != 1:
            print("%s  debug pass skipped: the written files don't share one project folder%s" % (GR, R))
            return None
        folder = WORKSPACE_ROOT / tops.pop()
    if ask("%sRun the debug pass (compile + import checks, fixes with your approval) on %s? (y/n): %s" % (Y, folder, R)).strip().lower() != "y":
        return None
    import debugger  # imported lazily: debugger itself imports this module
    print(debugger.run(str(folder), providers, provider_idx, ask=ask))
    return dict(debugger.LAST)


# ── v8: import check, write scope, wiring, build check, next steps ──
import ast as _ast
import sys as _sys

_SCOPE = threading.local()   # v8-scope: limits that belong to the agent running in this thread
PKG_ALIASES = {"jose": "python-jose", "PIL": "pillow", "yaml": "pyyaml", "dotenv": "python-dotenv",
               "multipart": "python-multipart", "jwt": "pyjwt", "cv2": "opencv-python", "sklearn": "scikit-learn",
               "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "magic": "python-magic", "fitz": "pymupdf",
               "psycopg2": "psycopg2-binary", "googleapiclient": "google-api-python-client", "pg8000": "pg8000"}
TRANSITIVE_OK = {"starlette", "pydantic", "pydantic_core", "typing_extensions", "anyio", "sniffio", "click", "h11",
                 "annotated_types"}


def _task_paths(task):
    # the one file the task is about: the path right after a verb (write/create/modify...), else the first path named
    ext = r"[\w./-]+\.(?:py|jsx?|tsx?|css|sql|md|json|txt|html)\b"
    m = re.search(r"\b(?:write|create|modify|update|edit|implement|build|fix|rewrite|refactor|add)\s+(?:the\s+|a\s+|new\s+)?(?:file\s+)?`?(" + ext + ")", task, re.I)
    first = m.group(1) if m else (re.search(ext, task) or [None])[0]
    return {re.sub(r"^(\./)+", "", first)} if first else None


def _req_names(start, base):
    d = start
    while True:
        rq = d / "requirements.txt"
        if rq.is_file():
            names = set()
            for line in rq.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.split("#")[0].strip()
                if line and not line.startswith("-"):
                    names.add(re.split(r"[=<>~!;\[\s@]", line)[0].lower().replace("_", "-"))
            return names
        if d == base or d.parent == d:
            return None
        d = d.parent


def check_imports(p):
    # problems in a freshly written .py file: syntax errors, and imports the project does not have
    p = Path(str(p))
    if p.suffix != ".py" or not p.is_file():
        return []
    try:
        tree = _ast.parse(p.read_text(encoding="utf-8"))
    except SyntaxError as e:
        return ["syntax error on line %s: %s" % (e.lineno, e.msg)]
    std = getattr(_sys, "stdlib_module_names", None)
    base = blaqmem.base_dir()
    reqs = _req_names(p.parent, base)
    if std is None or reqs is None:
        return []
    local, d = set(), p.parent
    while True:
        try:
            for x in d.iterdir():
                local.add(x.stem if x.is_file() and x.suffix == ".py" else x.name)
        except OSError:
            pass
        if d == base or d.parent == d:
            break
        d = d.parent
    bad = []
    for node in _ast.walk(tree):
        mods = []
        if isinstance(node, _ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, _ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module]
        for m in mods:
            top = m.split(".")[0]
            dist = PKG_ALIASES.get(top, top).lower().replace("_", "-")
            if (top in std or top in local or top == "__future__" or dist in reqs
                    or top.lower().replace("_", "-") in reqs
                    or ("fastapi" in reqs and top in TRANSITIVE_OK)):
                continue
            if top not in bad:
                bad.append(top)
    if not bad:
        return []
    return ["imports %s, which is not in requirements.txt (this project's packages: %s). Use what the project already "
            "uses (look at how routes/files.py or routes/auth.py talk to the database)."
            % (", ".join(bad), ", ".join(sorted(reqs)[:15]))]


def add_wiring(subtasks, root):
    # new route modules / pages need to be registered, or they exist but nothing can reach them
    pages, routers, order = {}, {}, []
    for st in subtasks:
        if st.get("agent") != "code_agent":
            continue
        for pre, name in re.findall(r"([\w./-]*?)pages/(\w+)\.jsx", st["task"]):
            pages.setdefault(pre + "App.jsx", []).append(name)
        for pre, name in re.findall(r"([\w./-]*?)routes/(\w+)\.py", st["task"]):
            routers.setdefault(pre + "main.py", []).append(name)
    new = []
    for app, names in pages.items():
        fp = root / app
        miss = [n for n in dict.fromkeys(names) if fp.is_file() and ("pages/" + n) not in fp.read_text(encoding="utf-8", errors="replace")]
        if miss and not any(app in st["task"] for st in subtasks):
            new.append({"agent": "code_agent", "task": (
                "modify %s: add the import and a <Route> for the new pages %s (URL path = lowercase page name, e.g. /%s), "
                "inside the same protected layout route that the Dashboard uses. READ the file first and keep every "
                "existing route and import unchanged." % (app, ", ".join(miss), miss[0].lower()))})
    for mp, names in routers.items():
        fp = root / mp
        miss = [n for n in dict.fromkeys(names) if fp.is_file() and ("%s.router" % n) not in fp.read_text(encoding="utf-8", errors="replace")]
        if miss and not any(mp in st["task"] for st in subtasks):
            new.append({"agent": "code_agent", "task": (
                "modify %s: import the new route modules %s from routes and register each with app.include_router(<name>.router), "
                "following the existing include_router lines. READ the file first and change nothing else." % (mp, ", ".join(miss)))})
    if not new:
        return subtasks
    print("%s  + %d wiring step(s) added so the new files are actually reachable%s" % (GR, len(new), R))
    at = next((i for i, st in enumerate(subtasks) if st.get("agent") == "summary_agent"), len(subtasks))
    return subtasks[:at] + new + subtasks[at:]


def frontend_check(results):
    # build the frontend into a temp folder (dist/ untouched) when JS/JSX/CSS files were written
    import shutil as _sh, tempfile
    paths = [Path(f["target"]) for r in results.values() for f in r["facts"]
             if f["tool"] == "write" and f["ok"] and Path(f["target"]).suffix in (".js", ".jsx", ".css")]
    pkg = next((d for p in paths for d in [p.parent, *p.parents] if (d / "package.json").is_file()), None)
    if not pkg or not (pkg / "node_modules").is_dir():
        return None
    ans = input("%sBuild-check the frontend in %s? (vite build into a temp folder, dist/ is not touched) (y/n): %s" % (Y, pkg, R))
    if ans.strip().lower() != "y":
        return None
    out = tempfile.mkdtemp(prefix="blaq_build_")
    print("%s  building (can take a minute on a phone)...%s" % (GR, R))
    try:
        pr = subprocess.run(["npx", "--no-install", "vite", "build", "--outDir", out, "--emptyOutDir"],
                            cwd=str(pkg), capture_output=True, text=True, timeout=300)
        text = re.sub(r"\x1b\[[0-9;]*m", "", (pr.stdout or "") + "\n" + (pr.stderr or "")).strip()
        ok = pr.returncode == 0
        detail = "frontend builds" if ok else "build failed: " + text[-700:]
    except Exception as e:
        ok, detail = False, "could not run the build: %s" % e
    finally:
        _sh.rmtree(out, ignore_errors=True)
    r = {"text": "", "facts": [_fact("check", pkg / "(vite build)", ok, detail)], "error": None,
         "name": "Build Agent", "icon": "🏗", "task": "build-check " + pkg.name}
    return r


def _unresolved(r):
    # failed facts that were not later fixed (a refused write followed by a good write is not a failure)
    ok_w = {f["target"] for f in r["facts"] if f["tool"] == "write" and f["ok"]}
    any_w = bool(ok_w)
    bad = []
    for f in r["facts"]:
        if f["ok"]:
            continue
        if f["tool"] == "write" and f["target"] in ok_w:
            continue
        if f["tool"] == "read" and any_w:      # probing for files that do not exist is harmless once it wrote something
            continue
        bad.append(f)
    return bad


def next_steps(results):
    lines, wrote = [], 0
    for i in sorted(results):
        r = results[i]
        wrote += sum(1 for f in r["facts"] if f["tool"] == "write" and f["ok"])
        if r.get("error"):
            lines.append("- %s: %s -> %s" % (r["name"], r["task"][:70], str(r["error"])[:140].replace("\n", " ")))
        for f in _unresolved(r)[:3]:
            lines.append("- %s %s: %s" % (f["tool"], f["target"], f["detail"][:200].replace("\n", " ")))
    out = ["%s── Next steps (written by code from the verified results, not by a model) ──%s" % (M, R),
           "Files written and verified: %d" % wrote]
    out += lines or ["Nothing failed."]
    out.append("Review: `git diff` (and `git status` for new files) before you run it. Re-run failed steps with `retry`.")
    return "\n".join(out)


SURVEY_SKIP = {"node_modules", ".git", "__pycache__", "dist", "build", ".venv", "venv", "storage", ".cache"}


def survey_project(root: Path) -> str:
    """Facts read by code (not by a model): folder tree, language mix, dependency files."""
    lines, exts = [], {}
    for dp, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SURVEY_SKIP and not d.startswith("."))
        depth = len(Path(dp).relative_to(root).parts)
        if depth > 3:
            dirs[:] = []
            continue
        for f in sorted(files):
            p = Path(dp) / f
            if guards.is_secret_path(p) or f in ("package-lock.json", "output.css") or f.endswith((".pyc", ".swp", ".map")):
                continue
            exts[p.suffix.lower()] = exts.get(p.suffix.lower(), 0) + 1
            if len(lines) < 120:
                lines.append(str(p.relative_to(root)))
    out = ["PROJECT BRIEF (read from disk by code; this is the real project, not a guess):",
           "Existing files:\n" + ("\n".join("  " + l for l in lines) if lines else "  (none: empty folder)")]
    ts = exts.get(".ts", 0) + exts.get(".tsx", 0)
    js = exts.get(".js", 0) + exts.get(".jsx", 0)
    if js and not ts:
        out.append("Language rule: the frontend is JavaScript (.js/.jsx). NEVER write .ts/.tsx or TypeScript syntax.")
    for name in ("backend/requirements.txt", "requirements.txt", "frontend/package.json", "package.json", "backend/config.py"):
        fp = root / name
        if fp.is_file() and not guards.is_secret_path(fp):
            try:
                out.append("--- %s ---\n%s" % (name, fp.read_text(encoding="utf-8")[:1500]))
            except OSError:
                pass
    return "\n".join(out)[:6000]


def run_multi_agent(user_task: str, providers: list, provider_idx: int = 0):
    """
    1. Orchestrator breaks the task into subtasks (built-in agents and/or custom specialists)
    2. Research/email agents run in parallel; file, code and custom agents run in order
    3. If Python files were written, the debug pass can run (you approve each fix)
    4. A verified report is built from real tool outcomes; the summary agent only sees that
    Returns the report string, or None if the task couldn't be broken down.
    """
    blaqmem.configure(providers)
    global PROJECT_BRIEF  # v7-survey
    if blaqmem.base_dir() == WORKSPACE_ROOT and not os.getenv("BLAQ_ALLOW_WRITE_AT_ROOT"):
        print("%s⚠  No active project folder (working in %s). Run `mem projects`, then `mem use <name>`.%s\n" % (RE, blaqmem.base_dir(), R))
        return None
    READ_THIS_RUN.clear()
    PROJECT_BRIEF = survey_project(blaqmem.base_dir())
    print("%s  Working in: %s%s" % (GR, blaqmem.base_dir(), R))
    print("\n%s%s🧠 Orchestrator analyzing task...%s\n" % (C, B, R))
    request = "%s\n\nPROJECT ROOT (all relative paths resolve here): %s\n\n%s" % (user_task, blaqmem.base_dir(), PROJECT_BRIEF)  # v7-survey2
    subtasks = []
    for attempt in range(3):                         # a weak model may not return a plan: try other providers
        try:
            orch_text, _ = call_model(
                AGENT_DEFINITIONS["orchestrator"]["system"],
                [{"role": "user", "content": request}],
                providers, (provider_idx + attempt) % max(1, len(providers)),
            )
        except RuntimeError as e:
            print("%s⚠  Orchestrator failed: %s%s\n" % (RE, e, R))
            return None
        subtasks = parse_orchestrator_response(guards.strip_thoughts(orch_text))
        if subtasks:
            break
        print("%s  the orchestrator's model didn't return a usable plan; trying another provider...%s" % (GR, R))
    if not subtasks:
        print("%s⚠  No provider produced a plan. Running as single agent.%s\n" % (RE, R))
        return None

    subtasks = add_wiring(subtasks, blaqmem.base_dir())  # v8-wiring
    for i, st in enumerate(subtasks):               # turn custom specs into registered agents
        if st["agent"] == "custom":
            st["agent"] = register_custom(st, i)

    print("%s  Task broken into %d subtask(s):%s" % (GR, len(subtasks), R))
    for i, st in enumerate(subtasks):
        a = AGENT_DEFINITIONS[st['agent']]
        print("%s  %d. %s %s → %s...%s" % (GR, i + 1, a['icon'], a['name'], st['task'][:60], R))
    print()

    results = {}

    def run_one(idx, st, context):
        key, task = st['agent'], st['task']
        a = AGENT_DEFINITIONS[key]
        print("%s  %s %s starting...%s" % (BL, a['icon'], a['name'], R))
        try:
            r = run_agent(key, task, context, providers, provider_idx, goal=user_task)
        except Exception as e:  # a crashed thread must not vanish silently
            r = {"text": "", "facts": [], "error": "crashed: %s" % e}
        r.update(name=a['name'], icon=a['icon'], task=task)
        r["status"] = _status(r)
        results[idx] = r
        label = {"ok": "%sdone ✓" % G, "partial": "%sdone with failures ⚠" % Y, "failed": "%sFAILED ✗" % RE}[r["status"]]
        print("  %s %s %s%s" % (a['icon'], a['name'], label, R))

    def is_sequential(key):
        return key in ("file_agent", "code_agent") or key.startswith("custom_")

    indexed = list(enumerate(subtasks))
    parallel_tasks   = [(i, st) for i, st in indexed if not is_sequential(st['agent']) and st['agent'] != 'summary_agent']
    sequential_tasks = [(i, st) for i, st in indexed if is_sequential(st['agent'])]
    summary_tasks    = [(i, st) for i, st in indexed if st['agent'] == 'summary_agent']

    base_context = "Overall goal: %s" % user_task
    threads = [threading.Thread(target=run_one, args=(i, st, base_context)) for i, st in parallel_tasks]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    cumulative = base_context + "\n"
    for i in sorted(results):
        r = results[i]
        if r["text"]:
            cumulative += "\n[%s notes]: %s\n" % (r['name'], r['text'][:1500])

    for i, st in sequential_tasks:
        run_one(i, st, cumulative)
        r = results[i]
        cumulative += "\n[%s] status=%s\n" % (r['name'], r['status']) + "\n".join(_fact_line(f) for f in r["facts"]) + "\n"
        if st['agent'].startswith("custom_"):
            cumulative += _artifact_excerpt(r) + "\n"
        if r.get("error"):
            cumulative += "error: %s\n" % r['error']
        cumulative = _cap(base_context, cumulative)

    LAST_RUN.clear()
    LAST_RUN.update(
        user_task=user_task,
        subtasks=dict(indexed),
        results=results,
        run_one=run_one,
        providers=providers,
        provider_idx=provider_idx,
        summary_task=summary_tasks[0][1]["task"] if summary_tasks else None,
    )

    _auto_resume()   # steps paused by rate limits are re-run when a slot opens

    dbg = _debug_pass(results, providers, provider_idx)
    if dbg:
        facts = [_fact("fix", a, True, "applied and re-checked") for a in dbg["applied"]]
        facts += [_fact("check", "%s:%s" % (f["path"], f["line"]), False,
                        f["error"] + ((" → " + f["hint"]) if f["hint"] else "")) for f in dbg["findings"]]
        if not dbg["findings"]:
            facts.append(_fact("check", dbg["folder"], True, "all debug checks pass"))
        r = {"text": "", "facts": facts, "error": None, "name": "Debug Agent", "icon": "🛠",
             "task": "check and fix " + Path(dbg["folder"]).name}
        r["status"] = _status(r)
        results[len(subtasks) + 100] = r

    fb = frontend_check(results)  # v8-build
    if fb:
        fb["status"] = _status(fb)
        results[len(subtasks) + 101] = fb

    report = build_report(results)
    print("\n%s%s── Verified report ──%s" % (M, B, R))
    print(report + "\n")

    if summary_tasks and os.getenv("BLAQ_MODEL_SUMMARY"):  # v8-summary
        print("%s%s📋 Summary Agent compiling final report...%s\n" % (C, B, R))
        try:
            summary, _ = call_model(
                AGENT_DEFINITIONS["summary_agent"]["system"],
                [{"role": "user", "content": (
                    "Overall goal: %s\n\nAgent results:\n%s\n\nTask: %s" % (
                        user_task, _summary_context(results), summary_tasks[0][1]['task']))}],
                providers, provider_idx,
            )
        except RuntimeError as e:
            summary = "(summary agent failed: %s)" % e
        print("%s%s📋 Final Summary:%s" % (C, B, R))
        print("%s%s%s\n" % (G, summary, R))
        return "%s\n\n%s" % (report, summary)

    steps = next_steps(results)  # v8-nextsteps
    print(steps + "\n")
    return report + "\n\n" + steps


def _cap(base: str, text: str) -> str:
    """Keep the context handed to each step small so long builds don't burn tokens re-reading history."""
    if len(text) <= AGENT_CTX_CHARS:
        return text
    keep = max(500, AGENT_CTX_CHARS - len(base) - 40)
    return base + "\n...[earlier steps trimmed to save tokens]...\n" + text[-keep:]


def _fmt_secs(s: float) -> str:
    s = int(s)
    return "%dh%02dm" % (s // 3600, s % 3600 // 60) if s >= 3600 else "%dm%02ds" % (s // 60, s % 60)


def _context_for(i, results, subtasks, user_task):
    base = "Overall goal: %s\n" % user_task
    context = base
    for j in sorted(results):
        if j != i and results[j]["status"] != "failed":
            r = results[j]
            context += "\n[%s] status=%s\n" % (r['name'], r['status'])
            context += "\n".join(_fact_line(f) for f in r["facts"]) + "\n"
            if subtasks.get(j, {}).get("agent", "").startswith("custom_"):
                context += _artifact_excerpt(r) + "\n"
    return _cap(base, context)


def _rerun(indices):
    results, subtasks = LAST_RUN["results"], LAST_RUN["subtasks"]
    for i in indices:
        LAST_RUN["run_one"](i, subtasks[i], _context_for(i, results, subtasks, LAST_RUN["user_task"]))


def _paused(results, subtasks):
    return sorted(i for i, r in results.items() if i in subtasks and r["status"] == "failed"
                  and str(r.get("error") or "").startswith("paused:"))


def _auto_resume():
    """Steps that stopped only because every provider hit its rate limit are re-run automatically
    when a slot opens (up to BLAQ_AUTO_RETRIES times, never waiting longer than BLAQ_AUTO_WAIT_MAX)."""
    results, subtasks = LAST_RUN["results"], LAST_RUN["subtasks"]
    for _ in range(AUTO_RETRIES):
        todo = _paused(results, subtasks)
        if not todo:
            return
        wait = ratelimit.soonest(LAST_RUN["providers"])
        if wait is None or wait > AUTO_WAIT_MAX:
            print("%s  ⏸  paused by rate limits (next free slot in ~%s). Type `retry` later to continue.%s"
                  % (GR, _fmt_secs(wait or 0), R))
            return
        ratelimit.countdown(wait + 2, "resuming %d paused step(s)" % len(todo))
        print("%s%s🔁 Resuming %d paused step(s)...%s" % (C, B, len(todo), R))
        _rerun(todo)


def retry_failed():
    """Re-run ONLY the steps that FAILED in the last multi-agent run."""
    if not LAST_RUN:
        print("%s  Nothing to retry — no multi-agent run yet.%s\n" % (GR, R))
        return None

    results, subtasks = LAST_RUN["results"], LAST_RUN["subtasks"]
    failed = sorted(i for i, r in results.items() if r["status"] == "failed" and i in subtasks)
    if not failed:
        print("%s  No failed steps to retry.%s\n" % (GR, R))
        return None

    print("\n%s%s🔁 Retrying %d failed step(s)...%s\n" % (C, B, len(failed), R))
    _rerun(failed)
    user_task = LAST_RUN["user_task"]

    report = build_report(results)
    print("\n%s%s── Verified report (after retry) ──%s" % (M, B, R))
    print(report + "\n")

    if LAST_RUN["summary_task"]:
        print("%s%s📋 Summary Agent compiling final report...%s\n" % (C, B, R))
        try:
            summary, _ = call_model(
                AGENT_DEFINITIONS["summary_agent"]["system"],
                [{"role": "user", "content": (
                    "Overall goal: %s\n\nAgent results:\n%s\n\nTask: %s" % (
                        user_task, _summary_context(results), LAST_RUN['summary_task']))}],
                LAST_RUN["providers"], LAST_RUN["provider_idx"],
            )
        except RuntimeError as e:
            summary = "(summary agent failed: %s)" % e
        print("%s%s📋 Final Summary:%s" % (C, B, R))
        print("%s%s%s\n" % (G, summary, R))
        return "%s\n\n%s" % (report, summary)

    return report
