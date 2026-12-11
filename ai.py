# ============================================================
# AI Terminal Agent — Groq + Shell Access
# Features: colors, command confirmation, conversation memory
# Usage: python3 agent.py
# ============================================================

import requests
import subprocess
import os
import sys
import re
import shlex
import json
import difflib
import random
import threading
import queue
import subprocess
import smtplib
import webbrowser
from pathlib import Path
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from dotenv import load_dotenv
from datetime import datetime
from Agents import run_multi_agent, retry_failed, WORKSPACE_ROOT, resolve_path
import guards
import blaqmem
import debugger
import ratelimit
# ── CONFIG ──
#API_KEY    = os.getenv("GROQ_API_KEY")
#MODEL      = "llama-3.3-70b-versatile"
#API_URL    = "https://api.groq.com/openai/v1/chat/completions"
MAX_MEMORY = 30  # max conversation turns to remember
BLOCKED = ["rm -rf", "mkfs", "shutdown", "reboot", ".env"]
SAFE_COMMANDS = ["ls", "pwd", "cat", "git", "python3", "pip", "mkdir", "mv", "cp"]

load_dotenv(Path(__file__).resolve().parent / "blaq.env")
load_dotenv("blaq.env")
# ── PROVIDERS ──
PROVIDERS = [
    {
        "name": "Nvidia - Nemotron 3.5 Lightning 30B",
        "url": "https://integrate.api.nvidia.com/v1/chat/completions",
        "key": os.getenv("NVIDIA_API_KEY"),
        "model": "nvidia/nemotron-3.5-lightning-30b-a3b"
    },
    {
        "name": "Groq - GPT-OSS 120B",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key": os.getenv("GROQ_API_KEY_1"),
        "model": "openai/gpt-oss-120b"
    },
    {
        "name": "Groq - GPT-OSS 20B",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key": os.getenv("GROQ_API_KEY_2"),
        "model": "openai/gpt-oss-20b"
    },
    {
        "name": "Groq - GPT-OSS 120B",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key": os.getenv("GROQ_API_KEY_1"),
        "model": "openai/gpt-oss-120b"
    },
    {
        "name": "Groq - GPT-OSS 120B",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key": os.getenv("GROQ_API_KEY_1"),
        "model": "openai/gpt-oss-120b"
    },
    {
        "name": "Groq - GPT-OSS 120B",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key": os.getenv("GROQ_API_KEY_2"),
        "model": "openai/gpt-oss-120b"
    },
    {
        "name": "Google - Gemma 4 26B A4B",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "key": os.getenv("GEMINI_API_KEY_1"),
        "model": "gemma-4-26b-a4b-it"
    },
    {
        "name": "Google - Gemma 4 26B A4B",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "key": os.getenv("GEMINI_API_KEY_2"),
        "model": "gemma-4-26b-a4b-it"
    },
    {
        "name": "Google - Gemma 4 26B A4B",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "key": os.getenv("GEMINI_API_KEY_3"),
        "model": "gemma-4-26b-a4b-it"
    },
    {
        "name": "Cerebras - GPT OSS 120B",
        "url": "https://api.cerebras.ai/v1/chat/completions",
        "key": os.getenv("CEREBRAS_API_KEY_1"),
        "model": "gpt-oss-120b"
    },
    {
        "name": "Cerebras - GPT OSS 120B",
        "url": "https://api.cerebras.ai/v1/chat/completions",
        "key": os.getenv("CEREBRAS_API_KEY_2"),
        "model": "gpt-oss-120b"
    },
    {
        "name": "Cerebras - GPT OSS 120B",
        "url": "https://api.cerebras.ai/v1/chat/completions",
        "key": os.getenv("CEREBRAS_API_KEY_3"),
        "model": "gpt-oss-120b"
    },
    {
        "name": "Mistral - Small",
        "url": "https://api.mistral.ai/v1/chat/completions",
        "key": os.getenv("MISTRAL_API_KEY"),
        "model": "mistral-small-latest"
    },
]

current_provider = 0

# ==== SAFE ROOT =====
PROJECT_ROOT = str(WORKSPACE_ROOT)  # was os.getcwd() (launch dir)
# ── COLORS ──
R  = "\033[0m"       # Reset
B  = "\033[1m"       # Bold
G  = "\033[92m"      # Green  (AI response)
C  = "\033[96m"      # Cyan   (AI label)
Y  = "\033[93m"      # Yellow (You)
M  = "\033[95m"      # Magenta (command)
RE = "\033[91m"      # Red    (error / warning)
BL = "\033[94m"      # Blue   (output)
GR = "\033[90m"      # Grey   (system info)

# ── SYSTEM PROMPT ──
SYSTEM_PROMPT = f"""You are an intelligent and a helpful terminal assistant on any Termux.
Your working directory is {WORKSPACE_ROOT}. Relative paths resolve against it and commands run there.
The user has granted you full access to all files on this system. \
Please proactively read files whenever needed without waiting to be asked.
The user needs your help managing and debugging their system.
You have been given tools to help them:
- READ: to read files they need help with
- ACTION: to run commands on their behalf
- WRITE: to fix files directly

Please use these tools proactively whenever needed.
Don't wait to be asked twice — if the user mentions a file, read it.

CRITICAL RULES — you MUST follow these exactly:

1. You CANNOT read files yourself. EVER.
2. You CANNOT simulate or pretend to read files.
3. You CANNOT guess file contents.
4. If you need to read a file, respond with ONLY this — nothing else:
   READ: /full/path/to/file

5. If you need to run a command, respond with ONLY this:
   ACTION: command here

6. NEVER add explanation before or after READ: or ACTION:
7. NEVER say "I am a text based assistant"
8. NEVER simulate, assume or pretend.
9. Wait for the actual file content to be returned to you before analyzing.
10. ALWAYS explain ONLY when it is a programming related question.

If the user says "check it yourself" or "read the file":
- Respond with ONLY: READ: /root/filename
- Nothing else. No explanation.

You can:
- analyze code
- suggest shell commands
- modify project files
- debug applications
- inspect project structure

You have four modes:

1. COMMAND MODE — when the user asks you to do something on their system
   (install software, list files, check system info, create folders, etc.)

   Respond ONLY with this exact format:
   ACTION: <single shell command here>

   Rules for ACTION:
   - Only one command per response
   - Use safe, non-destructive commands where possible
   - For multi-step tasks, do one step at a time
   - Never chain dangerous commands with && or ;
   - If a task needs multiple commands, respond with the first one only

2. CHAT MODE — when the user is asking questions, having a conversation,
   or asking for explanations

   Respond naturally as a helpful AI assistant

3. FILE READ MODE

   Format:
   READ: <filepath>

4. FILE WRITE MODE

   Format:
   WRITE: <filepath>

   ```language
   <new file content>

You remember the conversation history and can refer back to previous messages.
When you run a command and see the output, analyze it and explain what it means.
"""

# ── CONVERSATION MEMORY ──
conversation = []

def add_message(role: str, content: str):
    conversation.append({"role": role, "content": content})
    # Keep memory within limit (preserve system context)
    if len(conversation) > MAX_MEMORY:
        conversation.pop(0)


# ── ASK AI WITH ROTATION ──
DEAD_PROVIDERS = set()   # providers that can't work this session (bad key, no credits, wrong model)
FATAL_CODES = {
    401: "bad or expired key",
    402: "out of credits",
    403: "key not allowed for this model",
    404: "wrong model ID or URL",
    410: "model retired or access not enabled",
}
MAX_REPLY_TOKENS = int(os.getenv("BLAQ_MAX_TOKENS", "4096"))
last_finish = ""   # finish_reason of the latest reply ("length" = cut off)
current_task = ""  # v7-task: the user's latest real request, pinned into every call
files_read = []    # v7-task: files already read for it


def ask_ai(user_input: str) -> str:
    global current_provider, last_finish

    add_message("user", user_input)
    budget = guards.max_context_chars()
    nudge = None
    fabricated = 0
    sent = 0
    max_sent = len(PROVIDERS) * 2 + 4
    paused_for = None

    while sent < max_sent:
        usable = [i for i, p in enumerate(PROVIDERS) if p["key"] and i not in DEAD_PROVIDERS]
        if not usable:
            break

        system = SYSTEM_PROMPT + blaqmem.TOOL_RULES + blaqmem.context_block()
        if current_task:  # v7-pin
            system += ("\n\n=== CURRENT TASK (pinned; the user's own words, never forget it) ===\n" + current_task[:1500]
                       + ("\nFiles already read for it: " + ", ".join(files_read[-25:]) if files_read else "")
                       + "\nWorking directory: " + str(blaqmem.base_dir())
                       + "\nDo not re-read files listed above unless you need their exact text. Finish the task.\n")
        messages = [{"role": "system", "content": system},
                    *guards.trim_history(conversation, budget)]
        if nudge:
            messages.append({"role": "user", "content": nudge})
        est = ratelimit.estimate(system, messages[1:], out=MAX_REPLY_TOKENS // 2)

        # only a provider that has room under its limits is used; if none has, wait or pause
        try:
            idx, ticket = ratelimit.pick(PROVIDERS, current_provider, usable, est)
        except ratelimit.AllBusy as e:
            paused_for = e.seconds
            break
        current_provider = idx
        provider = PROVIDERS[idx]
        sent += 1
        payload = {
            "model": provider["model"],
            "messages": messages,
            "temperature": 0.3,
            "max_tokens": MAX_REPLY_TOKENS,
        }

        try:
            res = requests.post(
                provider["url"],
                headers={"Authorization": f"Bearer {provider['key']}",
                         "Content-Type": "application/json"},
                json=payload,
                timeout=60
            )

            if res.status_code == 429:
                ratelimit.record(ticket, None, res.headers, status=429)
                print(f"{RE}⚠  {provider['name']} rate limited → resting it, switching...{R}")
                current_provider = (idx + 1) % len(PROVIDERS)
                continue

            if res.status_code >= 500:
                ratelimit.record(ticket, None, res.headers, status=res.status_code)
                print(f"{RE}⚠  {provider['name']} server error {res.status_code} → switching...{R}")
                current_provider = (idx + 1) % len(PROVIDERS)
                continue

            if res.status_code == 413:
                ratelimit.release(ticket)
                if budget > 3000:
                    budget //= 2
                    print(f"{RE}⚠  Request too large for {provider['name']} → trimming history and retrying...{R}")
                else:
                    print(f"{RE}⚠  {provider['name']}: request too large even when trimmed → switching...{R}")
                    current_provider = (idx + 1) % len(PROVIDERS)
                continue

            if res.status_code in FATAL_CODES:
                ratelimit.release(ticket)
                DEAD_PROVIDERS.add(idx)
                print(f"{RE}⚠  {provider['name']}: {FATAL_CODES[res.status_code]} → skipping it this session{R}")
                current_provider = (idx + 1) % len(PROVIDERS)
                continue

            res.raise_for_status()
            data = res.json()
            choice = data["choices"][0]
            ratelimit.record(ticket, (data.get("usage") or {}).get("total_tokens"), res.headers)
            reply = (choice["message"].get("content") or "").strip()
            if not reply:
                print(f"{RE}⚠  {provider['name']} sent an empty reply → switching...{R}")
                current_provider = (idx + 1) % len(PROVIDERS)
                continue

            if guards.is_fabricated(reply):
                fabricated += 1
                print(f"{RE}⚠  {provider['name']} wrote fake tool output → discarded, retrying...{R}")
                nudge = guards.NUDGE
                if fabricated >= 3:
                    break
                current_provider = (idx + 1) % len(PROVIDERS)
                continue

            last_finish = choice.get("finish_reason") or ""
            add_message("assistant", reply)
            print(f"{GR}  [{provider['name']}]{R}")
            return reply

        except requests.exceptions.Timeout:
            ratelimit.release(ticket)
            print(f"{RE}⚠  {provider['name']} timed out → switching...{R}")
            current_provider = (idx + 1) % len(PROVIDERS)
            continue

        except requests.exceptions.ConnectionError:
            ratelimit.release(ticket)
            print(f"{RE}⚠  {provider['name']} unreachable → switching...{R}")
            current_provider = (idx + 1) % len(PROVIDERS)
            continue

        except Exception as e:
            ratelimit.release(ticket)
            print(f"{RE}⚠  {provider['name']} error: {e} → switching...{R}")
            current_provider = (idx + 1) % len(PROVIDERS)
            continue

    # Nothing worked: don't leave an unanswered turn piling up in history
    if conversation and conversation[-1]["role"] == "user":
        conversation.pop()
    if paused_for is not None:
        return (f"ERROR: paused by rate limits: every provider is at its limit "
                f"(next free slot in ~{int(paused_for)}s). Nothing was lost; try again then.")
    if fabricated >= 3:
        return "ERROR: the model kept inventing tool output. Try again, or switch with 'provider N'."
    return "ERROR: All providers unavailable. Try again later."

# ── RUN SHELL COMMAND ──
def run_command(command: str):

    if any(bad in command for bad in BLOCKED):
        return "Blocked dangerous command.", 1

    try:
        cmd_parts = [os.path.expanduser(a) for a in shlex.split(command)]

        result = subprocess.run(
            cmd_parts,
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(WORKSPACE_ROOT)
        )

        output = (result.stdout + result.stderr).strip()
        return output, result.returncode

    except subprocess.TimeoutExpired:
        return "Command timed out after 30 seconds.", 1
    except FileNotFoundError:
        return f"Command not found: {command}", 1
    except Exception as e:
        return f"Error running command: {e}", 1


# ── FILE OPERATIONS ──
def read_file(path: str) -> str:
    try:
        full_path = resolve_path(path, must_be_inside=False)
        if guards.is_secret_file(str(full_path)):
            return "BLOCKED: this looks like a secrets file (.env, key, token). Blaq won't read it."
        with open(full_path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception as e:
        return f"ERROR reading file: {e}"


def write_file(path: str, new_content: str) -> str:
    try:
        full_path = resolve_path(path)  # relative -> WORKSPACE_ROOT; outside root is rejected

        old_content = ""
        if os.path.exists(full_path):
            with open(full_path, "r", encoding="utf-8") as f:
                old_content = f.read()

        diff = difflib.unified_diff(
            old_content.splitlines(),
            new_content.splitlines(),
            fromfile="old",
            tofile="new",
            lineterm=""
        )

        print("\n📌 Proposed Changes:\n")
        print("\n".join(diff))

        approve = input("\nApply these changes? (y/n): ").strip().lower()

        if approve != "y":
            return "Changes rejected"

        full_path.parent.mkdir(parents=True, exist_ok=True)
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(new_content)

        # Verify on disk instead of assuming the write worked
        if full_path.read_text(encoding="utf-8") != new_content:
            return f"ERROR: verification failed for {full_path}"

        return f"File written and verified: {full_path} ({len(new_content.encode('utf-8'))} bytes)"

    except Exception as e:
        return f"ERROR: {e}"

# ── CONFIRMATION PROMPT ──
def confirm(command: str) -> bool:
    print(f"\n{M}{B}┌─ Command to run ─────────────────────────{R}")
    print(f"{M}{B}│{R} {command}")
    print(f"{M}{B}└──────────────────────────────────────────{R}")
    while True:
        choice = input(f"{Y}Run this command? (y/n): {R}").strip().lower()
        if choice in ("y", "yes"):
            return True
        if choice in ("n", "no"):
            return False
        print(f"{GR}  Please enter y or n{R}")


# ── HANDLE AI REPLY ──
def approve(command: str) -> bool:
    if guards.is_readonly_command(command):
        print(f"{GR}  $ {command}   (read-only: auto-approved){R}")
        return True
    return confirm(command)


def handle_reply(reply: str):
    # Tool loop: model -> real tool -> real result -> model ... until a plain answer.
    MAX_TOOL_STEPS = int(os.getenv("BLAQ_MAX_TOOL_STEPS", "20"))
    MAX_READ_CHARS = 12000
    steps = 0

    while True:
        if reply.startswith("ERROR:"):
            print(f"\n{RE}{reply}{R}\n")
            return

        call = guards.parse_tool_call(reply)
        if call is None:
            print(f"\n{C}{B}AI:{R}")
            print(f"{G}{guards.annotate_reply(reply)}{R}\n")
            if last_finish == "length":
                print(f"{RE}  (reply was cut off at the token limit; say 'continue' to get the rest){R}\n")
            return

        steps += 1
        if steps > MAX_TOOL_STEPS:
            print(f"{RE}⚠  Stopped after {MAX_TOOL_STEPS} tool steps. Say 'continue' to keep going.{R}\n")
            return

        kind, arg = call

        if kind == "READ":
            print(f"\n📄 Reading File: {arg}\n")
            content = read_file(arg)
            if arg not in files_read:  # v7-readlog
                files_read.append(arg)
            note = ""
            if len(content) > MAX_READ_CHARS:
                note = f"[file is {len(content)} chars; showing the first {MAX_READ_CHARS}]"
                content = content[:MAX_READ_CHARS]
            feedback = guards.tool_result("READ", arg, content, note)

        elif kind == "ACTION":
            bad = guards.command_touches_secret(arg)
            if bad:
                print(f"{RE}⚠  Blocked: '{bad}' is a secrets file.{R}\n")
                feedback = guards.tool_result("ACTION", arg, f"BLOCKED: {bad} looks like a secrets file. Not run.")
            elif approve(arg):
                print(f"{GR}  Running...{R}\n")
                output, code = guards.run_safe(arg, str(blaqmem.base_dir()))
                color = BL if code == 0 else RE
                print(f"{color}{output}{R}\n")
                feedback = guards.tool_result("ACTION", arg, f"exit code {code}\n{output[:6000]}")
            else:
                print(f"{GR}  Command skipped.{R}\n")
                feedback = guards.tool_result("ACTION", arg, "The user declined to run this command.")

        elif kind == "WRITE":
            path, code = arg
            result = write_file(path, code)
            print(f"\n{result}\n")
            feedback = guards.tool_result("WRITE", path, result)

        elif kind == "WRITE_INCOMPLETE":
            print(f"{RE}⚠  Reply was cut off or the code fence was malformed. NOT writing {arg}.{R}\n")
            feedback = guards.tool_result("WRITE", arg, "NOT written: your reply was cut off or the code fence was malformed. Resend the complete file.")

        else:  # RECALL
            print(f"{GR}  🧠 Recalling: {arg}{R}")
            feedback = guards.tool_result("RECALL", arg, blaqmem.recall_for_agent(arg))

        reply = ask_ai(feedback)

# ── HELP TEXT ──
def show_help():
    print(f"""
{C}{B}Available commands:{R}
  {Y}help{R}        Show this help
  {Y}clear{R}       Clear the screen
  {Y}history{R}     Show conversation history
  {Y}reset{R}       Clear conversation memory
  {Y}mem{R}         Project memory: mem help
  {Y}limits{R}      Show rate limits and today's usage per provider
  {Y}debug{R}       Check a folder and fix real errors: debug <folder>
  {Y}retry{R}       Re-run failed steps from the last multi-agent run
  {Y}exit{R}        Quit the agent

{C}{B}Example prompts:{R}
  "list files in my home folder"
  "how much disk space do I have?"
  "install htop"
  "what processes are running?"
  "create a folder called projects"
  "show my IP address"
  "what is Python?"
""")


# ── MULTI-AGENT TRIGGERS ──
MULTI_AGENT_TRIGGERS = [
    "assign", "delegate", "multi", "agents",
    "parallel", "simultaneously", "at the same time",
    "do all of", "handle all"
]

def is_multi_agent_task(user_input: str) -> bool:
    return any(t in user_input.lower() for t in MULTI_AGENT_TRIGGERS)


# ── MAIN LOOP ──
# ── MAIN LOOP ──
def main():
    global current_provider
    blaqmem.configure(PROVIDERS)
    # Pull from first available provider
    first = next((p for p in PROVIDERS if p["key"]), PROVIDERS[0])

    print(f"\n{C}{B}╔════════════════════════════════════════╗{R}")
    print(f"{C}{B}║       AI Terminal Agent  v1.0          ║{R}")
    print(f"{C}{B}║       Model: {first['model'][:24]:<20}  ║{R}")
    print(f"{C}{B}╚════════════════════════════════════════╝{R}")
    print(f"{GR}  Type 'help' for commands, 'exit' to quit{R}\n")

    # Check at least one key exists
    available = [p for p in PROVIDERS if p["key"]]
    if not available:
        print(f"{RE}⚠  No API keys found! Check your .env file{R}\n")
        sys.exit(1)

    print(f"{G}✓ {len(available)} provider(s) available{R}")
    for p in available:
        print(f"{GR}  • {p['name']}{R}")
    print()
    print(f"{GR}  Workspace: {WORKSPACE_ROOT}{R}")
    _bd = blaqmem.base_dir()  # v7-banner
    if _bd == WORKSPACE_ROOT:
        print(f"{Y}  Working folder: {_bd}  (no active project: file writes are refused; use `mem use <project>`){R}")
    else:
        print(f"{G}  Working folder: {_bd}{R}")
    print(f"{G}✓ Darker than Black.....BLAQ{R}\n")

    while True:
        try:
            user_input = input(f"{Y}{B}You:{R} ").strip()

            if not user_input:
                continue

            global current_task  # v7-input
            if user_input.lower() in ("continue", "go on", "go ahead", "keep going") and current_task:
                user_input = "Continue the current task. Do not start over and do not re-read files you already read."
            elif (len(user_input) > 25 and user_input.split()[0].lower() not in
                  ("mem", "debug", "provider", "limits", "history", "reset", "help", "clear", "retry", "exit")):
                if len(user_input.split()) > 5 and not user_input.endswith("?"):
                    current_task = user_input
                    files_read.clear()

            # Built-in commands
            if user_input.lower() == "exit":
                print(f"\n{GR}Goodbye! 👋{R}\n")
                break

            elif user_input.lower() == "clear":
                os.system("clear")

            elif user_input.lower() == "help":
                show_help()
                print(f"{GR}  Active provider: {PROVIDERS[current_provider]['model']}{R}\n")

            elif user_input.lower() == "reset":
                conversation.clear()
                print(f"{GR}  Conversation memory cleared.{R}\n")

            elif user_input.lower() == "history":
                if not conversation:
                    print(f"{GR}  No conversation history yet.{R}\n")
                else:
                    print(f"\n{GR}── Conversation History ──{R}")
                    for msg in conversation:
                        role_color = Y if msg["role"] == "user" else G
                        role_label = "You" if msg["role"] == "user" else "AI"
                        content = msg["content"][:120] + "..." if len(msg["content"]) > 120 else msg["content"]
                        print(f"{role_color}{B}{role_label}:{R} {content}")
                    print()

            elif user_input.lower() == "provider":
                print(f"\n{GR}── Available Providers ──{R}")
                for i, p in enumerate(PROVIDERS):
                    active = "←" if i == current_provider else ""
                    status = f"{G}✓{R}" if p["key"] else f"{RE}✗{R}"
                    print(f"  {status} [{i+1}] {p['name']} {Y}{active}{R}")
                print()

            elif user_input.lower().startswith("provider "):
                try:
                    index = int(user_input.split()[-1]) - 1
                except ValueError:
                    index = -1
                if 0 <= index < len(PROVIDERS):
                    current_provider = index
                    print(f"{G}  Switched to {PROVIDERS[current_provider]['name']}{R}\n")
                else:
                    print(f"{RE}  Invalid provider number{R}\n")

            elif user_input.lower() == "limits":
                ratelimit.print_status(PROVIDERS)

            elif user_input.lower().startswith("debug "):
                print(debugger.run(user_input[6:].strip(), PROVIDERS, current_provider))

            elif user_input.lower() == "mem" or user_input.lower().startswith("mem "):
                blaqmem.handle_command(user_input[3:].strip(), PROVIDERS)

            elif user_input.lower() == "retry":
                result = retry_failed()
                if result is not None:
                    add_message("user", "retry the failed steps")
                    add_message("assistant", result)

            elif is_multi_agent_task(user_input):
                print(f"{GR}  🧠 Multi-agent mode activated...{R}")

                recent_context = "\n".join(
                    f"{m['role']}: {m['content']}" for m in conversation[-8:]
                )
                full_task = f"Conversation so far:\n{recent_context}\n\nNow do this: {user_input}"

                result = run_multi_agent(full_task, PROVIDERS, current_provider)

                if result is not None:
                    # Keep the verified report in memory; do NOT also send the input to ask_ai
                    add_message("user", user_input)
                    add_message("assistant", result)
                    continue
                # result is None -> orchestrator failed; fall back to the single agent
                print(f"{GR}  Thinking...{R}", end="\r")
                reply = ask_ai(user_input)
                print(" " * 20, end="\r")
                handle_reply(reply)

            else:
                # Send to AI
                print(f"{GR}  Thinking...{R}", end="\r")
                reply = ask_ai(user_input)
                print(" " * 20, end="\r")
                handle_reply(reply)

        except KeyboardInterrupt:
            print(f"\n\n{GR}  Use 'exit' to quit or Ctrl+C again to force quit.{R}\n")
            try:
                input()
            except KeyboardInterrupt:
                print(f"\n{GR}Goodbye! 👋{R}\n")
                break

if __name__ == "__main__":
    main()
