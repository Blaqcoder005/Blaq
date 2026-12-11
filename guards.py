# guards.py — Blaq safety helpers
#   * detect fake tool output the model wrote itself
#   * parse exactly ONE tool call out of a reply
#   * keep conversation history small enough for free-tier request limits
#   * keep secrets (.env files, keys) from being read, sent or indexed

import os
import re
import shlex
from pathlib import Path

# ── 1. FAKE TOOL OUTPUT ─────────────────────────────────────
_FAKE = [
    re.compile(r"Command\s+`[^`\n]*`\s+was executed", re.I),
    re.compile(r"was executed\.?\s*\n\s*Exit\s+code\s*:", re.I),
    re.compile(r"\[TOOL RESULT", re.I),
    re.compile(r"Please analy[sz]e this output", re.I),
]

NUDGE = (
    "SYSTEM NOTICE: your last reply contained invented tool output and was discarded. "
    "Reply with exactly ONE tool call (READ:, ACTION:, WRITE:, RECALL:) or a plain answer. "
    "Never write tool results yourself; the system supplies them in the next message."
)


def is_fabricated(reply: str) -> bool:
    return any(p.search(reply) for p in _FAKE)


# ── 2. PARSE ONE TOOL CALL ──────────────────────────────────
_TOOL_LINE = re.compile(r"^(READ|ACTION|WRITE|RECALL):[ \t]*(.*)$", re.M)
_NEXT_TOOL = re.compile(r"\s(?:READ|ACTION|WRITE|RECALL):")
_WRITE_RE = re.compile(
    r"^WRITE:[ \t]*(.+?)[ \t]*\n(?:[ \t]*\n)*[ \t]*```[^\n]*\n(.*?)\n[ \t]*```[ \t]*$",
    re.M | re.S,
)


def _clean_path(p: str) -> str:
    return p.strip().strip("`'\"").strip()


_TOOL_WORDS = "READ|ACTION|WRITE|RECALL|SEARCH|FETCH"
_FIX_ACTION_PREFIX = re.compile(r"^[ \t]*(?:ACTION|TOOL|CALL|RUN)[ \t]*:[ \t]*\**[ \t]*((?:%s))[ \t]*\**[ \t]*:" % _TOOL_WORDS, re.M | re.I)
_FIX_BOLD = re.compile(r"^[ \t]*\*\*[ \t]*((?:%s))[ \t]*:?[ \t]*\*\*[ \t]*:?" % _TOOL_WORDS, re.M)
_FIX_NO_COLON = re.compile(r"^WRITE[ \t]+([^\s:`]+)[ \t]*\n((?:[ \t]*\n)*[ \t]*```)", re.M)


_INLINE_TOOL = re.compile(r"(?<=[.!?:;)>\]\"'`])[ \t]*(?=(?:ACTION|READ|RECALL):[ \t]*\S)")
_THOUGHT = re.compile(r"<(thought|think|thinking)>.*?</\1>", re.S | re.I)


def strip_thoughts(text: str) -> str:
    """Remove <thought>/<think> blocks some models leak into their replies."""
    return _THOUGHT.sub("", text).strip()


def annotate_reply(reply: str) -> str:
    """Text to show for a plain answer: thoughts removed, and a warning when the model wrote its own checkmarks."""
    out = strip_thoughts(reply)
    if re.search("[\u2705\u2714\u2611]", out):
        out += "\n\n(Note: this is the model's own text. Checkmarks in it are NOT verified by Blaq; only the '── Verified report ──' is.)"
    return out
_ACTION_READ = re.compile(r"^(?:ACTION:[ \t]*)?read[ \t]+(\S.*)$", re.M | re.I)  # v7-read
_READ_TAIL = re.compile(r"[ \t]*(?:2>|\|\||&&|\||;|>).*$")


def _action_read(m):
    arg = m.group(1).strip()
    arg = _READ_TAIL.sub("", arg).strip()  # v7-readtail
    return "READ: " + arg if ("/" in arg or arg.startswith(("~", "."))) else m.group(0)


def normalize_reply(text: str) -> str:
    """Repair the usual format slips: 'ACTION: WRITE: path', '**WRITE:** path', 'WRITE path' + fence,
    a tool call glued onto the end of a sentence ('Let me look.ACTION: ls'), and 'ACTION: read path'."""
    text = _INLINE_TOOL.sub("\n", strip_thoughts(text))
    text = _ACTION_READ.sub(_action_read, text)
    text = re.sub(r"^READ:[ \t]*(.*)$", lambda m: "READ: " + _READ_TAIL.sub("", m.group(1)).strip(), text, flags=re.M)  # v7-readclean
    text = re.sub(r"^[ \t]*\*\*[ \t]*(READ|ACTION|RECALL):[ \t]*([^*\n]*?)[ \t]*\*\*.*$",  # v8-bold
                  lambda m: m.group(1) + ": " + m.group(2), text, flags=re.M)
    text = _FIX_ACTION_PREFIX.sub(lambda m: m.group(1).upper() + ":", text)
    text = _FIX_BOLD.sub(lambda m: m.group(1).upper() + ":", text)
    return _FIX_NO_COLON.sub(r"WRITE: \1\n\2", text)


_READONLY = {"ls", "pwd", "tree", "stat", "file", "du", "wc", "head", "tail", "cat", "find", "grep", "sort", "uniq", "cut"}
_FIND_DANGER = ("-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint", "-fprintf", "-fls")


def _stages(command: str):
    """Split a command into pipeline stages (no shell involved)."""
    parts = shlex.split(command)
    stages, cur = [], []
    for tok in parts:
        if tok == "|":
            stages.append(cur)
            cur = []
        else:
            cur.append(tok)
    stages.append(cur)
    return stages


def is_readonly_command(command: str) -> bool:
    """True for plain look-but-don't-touch commands, and pipelines made only of them, that Blaq may run
    without asking. Turn off with BLAQ_AUTO_READONLY=0. Never true if a secrets file is named."""
    if os.getenv("BLAQ_AUTO_READONLY", "1").strip().lower() in ("0", "off", "false", "no"):
        return False
    if re.search(r"[;&<>`$\n]", command) or "||" in command:
        return False
    try:
        stages = _stages(command)
    except ValueError:
        return False
    for st in stages:
        if not st or st[0] not in _READONLY:
            return False
        if st[0] == "find" and any(p in _FIND_DANGER for p in st):
            return False
    return command_touches_secret(command) is None


SAFE_BLOCKED = ("rm -rf", "mkfs", "shutdown", "reboot")
GREP_EXCLUDES = ["--exclude=.env", "--exclude=*.env", "--exclude=.env.*", "--exclude=*.pem", "--exclude=*.key",
                 "--exclude=id_rsa*", "--exclude=id_ed25519*", "--exclude-dir=node_modules", "--exclude-dir=.git",
                 "--exclude-dir=.ssh", "--exclude-dir=.aws", "--exclude-dir=.gnupg"]


def run_safe(command: str, cwd=None, timeout: int = 30):
    """Run a command WITHOUT a shell. Supports pipes between ordinary programs. grep always skips secrets
    files and heavy folders. Returns (output, exit_code)."""
    import subprocess
    if any(b in command for b in SAFE_BLOCKED):
        return "Blocked dangerous command.", 1
    try:
        stages = _stages(command)
    except ValueError as e:
        return "Could not parse command: %s" % e, 1
    if not stages or any(not s for s in stages):
        return "Empty command or pipeline stage.", 1
    procs, prev = [], None
    try:
        for st in stages:
            args = [os.path.expanduser(a) for a in st]
            if args[0] == "grep":
                args = [args[0]] + GREP_EXCLUDES + args[1:]
            p = subprocess.Popen(args, stdin=prev.stdout if prev else None, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, errors="replace", cwd=cwd)
            if prev:
                prev.stdout.close()
            procs.append(p)
            prev = p
        out, err = procs[-1].communicate(timeout=timeout)
        errs = [err or ""]
        for p in procs[:-1]:
            p.wait(timeout=timeout)
            errs.append(p.stderr.read() if p.stderr else "")
        return ((out or "") + "".join(errs)).strip(), procs[-1].returncode
    except subprocess.TimeoutExpired:
        for p in procs:
            p.kill()
        return "Command timed out after %d seconds." % timeout, 1
    except FileNotFoundError:
        return "Command not found: %s" % command, 1
    except Exception as e:
        return "Error running command: %s" % e, 1


def looks_like_tool_call(command: str) -> bool:
    """True if a 'shell command' is really a tool call such as 'WRITE: path'."""
    return bool(re.match(r"\s*(?:%s)\s*:" % _TOOL_WORDS, command, re.I))


def parse_tool_call(reply: str):
    """Returns (kind, arg) for the FIRST tool call in the reply, else None.
    kinds: READ / ACTION / RECALL -> arg is a string
           WRITE -> arg is (path, content)
           WRITE_INCOMPLETE -> arg is path (reply cut off / bad fence)"""
    reply = normalize_reply(reply)
    m = _TOOL_LINE.search(reply)
    if not m:
        return None
    kind, rest = m.group(1), m.group(2).strip()

    if kind == "WRITE":
        w = _WRITE_RE.search(reply, m.start())
        if w and w.start() == m.start():
            return ("WRITE", (_clean_path(w.group(1)), w.group(2) + "\n"))
        return ("WRITE_INCOMPLETE", _clean_path(rest))

    arg = _NEXT_TOOL.split(rest, 1)[0].strip().strip("`").strip()
    if not arg:
        return None
    return (kind, arg)


def tool_result(kind: str, target: str, body: str, note: str = "") -> str:
    head = f"[TOOL RESULT - {kind} {target}]  (real output from the system)"
    parts = [head]
    if note:
        parts.append(note)
    parts.append(body)
    parts.append("[END TOOL RESULT]")
    parts.append(
        "Continue the user's task. If you need another file or command, reply with exactly "
        "one tool call. Otherwise answer the user. Never write tool results yourself."
    )
    return "\n".join(parts)


# ── 3. HISTORY SIZE ─────────────────────────────────────────
def max_context_chars() -> int:
    try:
        return max(4000, int(os.getenv("BLAQ_MAX_CONTEXT_CHARS", "24000")))
    except ValueError:
        return 24000


def _shrink(text: str, limit: int = 1500) -> str:
    if len(text) <= limit:
        return text
    head, tail = int(limit * 0.6), int(limit * 0.25)
    cut = len(text) - head - tail
    return f"{text[:head]}\n...[{cut} chars trimmed]...\n{text[-tail:]}"


def trim_history(conversation: list, max_chars: int) -> list:
    """Return a trimmed COPY: old bulky messages are shortened, then the oldest
    messages are dropped until the total fits. The newest messages are kept."""
    msgs = [dict(m) for m in conversation]
    for m in msgs[:-2]:
        m["content"] = _shrink(m["content"])
    while len(msgs) > 2 and sum(len(m["content"]) for m in msgs) > max_chars:
        msgs.pop(0)
    while len(msgs) > 1 and msgs[0]["role"] != "user":
        msgs.pop(0)
    total = sum(len(m["content"]) for m in msgs)
    if msgs and total > max_chars:
        others = total - len(msgs[-1]["content"])
        msgs[-1]["content"] = _shrink(msgs[-1]["content"], max(1500, max_chars - others))
    return msgs


# ── 4. SECRETS ──────────────────────────────────────────────
_SECRET_SUFFIX = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk"}
_SECRET_NAMES = {
    ".netrc", ".pgpass", ".npmrc", ".pypirc", ".git-credentials",
    "credentials", "credentials.json", "secrets.json", "secret.json",
    "token.json", "service-account.json", "serviceaccount.json",
}
_SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".kube"}
_KEY_PREFIX = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_ENV_OK = (".example", ".sample", ".template", ".dist")
_PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def is_secret_path(path) -> bool:
    p = Path(str(path))
    name = p.name.lower()
    if any(part.lower() in _SECRET_DIRS for part in p.parts):
        return True
    if name == ".env" or name.endswith(".env"):
        return True
    if name.startswith(".env."):
        return not name.endswith(_ENV_OK)
    if name in _SECRET_NAMES:
        return True
    if name.startswith(_KEY_PREFIX):
        return True
    return p.suffix.lower() in _SECRET_SUFFIX


def is_secret_file(path) -> bool:
    """Name rules plus a header sniff for extension-less files (e.g. an SSH key named 'blaq')."""
    if is_secret_path(path):
        return True
    try:
        p = Path(os.path.expanduser(str(path)))
        if p.suffix == "" and p.is_file() and p.stat().st_size < 1_000_000:
            with open(p, "rb") as f:
                return bool(_PRIVATE_KEY.search(f.read(400)))
    except OSError:
        pass
    return False


_SECRET_TEXT = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),
    re.compile(r"csk-[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    re.compile(r"[a-z][a-z0-9+.\-]*://[^\s:/@]+:[^\s@/]{3,}@"),
    re.compile(r"(?i)(secret|passw(or)?d|token|api[_\-]?key)\w*\s*[:=]\s*['\"][^'\"\s]{8,}['\"]"),
]


def looks_secret_text(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_TEXT)


def command_touches_secret(command: str):
    """Best-effort: returns the offending token if a shell command names a secrets file."""
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    for tok in parts:
        t = tok.strip("'\"")
        if not t or t.startswith("-"):
            continue
        if is_secret_file(t):
            return t
    return None
