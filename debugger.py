# debugger.py — Blaq debug agent
# Checks run in CODE (nothing is "assumed to work"). The model only proposes fixes for
# real error messages, you approve each diff, and success is decided by re-running the checks.

import difflib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import Agents
import blaqmem
import guards

MAX_ROUNDS = 3
MAX_FIXES_PER_ROUND = 5
MAX_FILE_CHARS = 12000
IMPORT_TIMEOUT = 25
STARTUP_WAIT = 30
SMOKE_SKIP = ("logout", "delete", "remove", "callback", "webhook", "unsubscribe", "reset")
SMOKE_NEVER = ("/docs", "/redoc", "/openapi.json")
LAST = {}   # result of the latest run(), read by Agents.run_multi_agent
DISCOVER = ("import json, main\n"
            "out = sorted({r.path for r in main.app.routes if getattr(r, 'methods', None) "
            "and 'GET' in r.methods and '{' not in r.path})\n"
            "print('ROUTES:' + json.dumps(out))\n")
FIXABLE_ERRORS = ("SyntaxError", "IndentationError", "TabError", "NameError", "UnboundLocalError",
                  "ImportError", "AttributeError", "TypeError")

R, B, G, C, Y, RE, GR = "\033[0m", "\033[1m", "\033[92m", "\033[96m", "\033[93m", "\033[91m", "\033[90m"

FIX_SYSTEM = (
    "You fix exactly ONE Python error. Reply with ONE tool call and nothing else:\n"
    "WRITE: <the same file path you were given>\n```python\n<the complete corrected file>\n```\n"
    "Change only what the error requires. Keep all other lines exactly as they are. No commentary."
)


def _py_files(root: Path):
    return [(p, rel) for p, rel in blaqmem.iter_files(root)
            if p.suffix == ".py" and not guards.is_secret_file(p)]


def _finding(kind, path, line, error, fixable, hint=""):
    return {"kind": kind, "path": path, "line": line, "error": error, "fixable": fixable, "hint": hint}


def check_syntax(root: Path):
    out = []
    for p, rel in _py_files(root):
        try:
            compile(p.read_text(encoding="utf-8"), rel, "exec")
        except SyntaxError as e:
            out.append(_finding("syntax", rel, e.lineno or 0, "%s: %s" % (type(e).__name__, e.msg), True))
        except Exception as e:
            out.append(_finding("syntax", rel, 0, "%s: %s" % (type(e).__name__, e), False))
    return out


def _local_module(root_files, name):
    top = name.split(".")[0]
    for _, rel in root_files:
        parts = rel[:-3].split("/")
        if top in parts:
            return True
    return False


def parse_traceback(stderr: str, root: Path, files):
    frames = [(m.group(1), int(m.group(2))) for m in re.finditer(r'File "([^"]+)", line (\d+)', stderr)]
    last = next((ln for ln in reversed(stderr.strip().splitlines()) if ln.strip()), "")
    exc = last.split(":")[0].strip()
    where = None
    for fp, ln in reversed(frames):
        try:
            rel = Path(fp).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            continue
        if any(rel == r for _, r in files):
            where = (rel, ln)
            break
    return exc, last, where


def check_imports(root: Path):
    files = _py_files(root)
    out = []
    dirs = sorted({p.parent for p, rel in files if p.name == "main.py" and rel.count("/") <= 1})
    for d in dirs:
        rel_dir = d.relative_to(root).as_posix() or "."
        try:
            r = subprocess.run([sys.executable, "-c", "import main"], cwd=str(d), capture_output=True,
                               text=True, timeout=IMPORT_TIMEOUT,
                               env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        except subprocess.TimeoutExpired:
            out.append(_finding("import", rel_dir + "/main.py", 0, "import main timed out after %ds" % IMPORT_TIMEOUT, False,
                                "something at import time blocks (network or database call?)"))
            continue
        if r.returncode == 0:
            continue
        exc, last, where = parse_traceback(r.stderr, root, files)
        m = re.search(r"No module named '([^']+)'", last)
        if exc == "ModuleNotFoundError" and m and not _local_module(files, m.group(1)):
            pkg = m.group(1).split(".")[0]
            out.append(_finding("import", rel_dir + "/main.py", 0, last, False,
                                "missing package, not a code bug. Try: pip install %s" % pkg))
        elif where and exc in FIXABLE_ERRORS:
            out.append(_finding("import", where[0], where[1], last, True))
        else:
            out.append(_finding("import", where[0] if where else rel_dir + "/main.py", where[1] if where else 0, last, False,
                                "runtime or environment problem (config, database, env vars). Not auto-fixed"))
    return out


# ── smoke test: start the app, GET parameterless routes (GET only, never writes) ──
def _env():
    return dict(os.environ, PYTHONDONTWRITEBYTECODE="1")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _discover(d: Path):
    """Returns the list of GET routes of main.app, or None if there is no FastAPI app."""
    try:
        r = subprocess.run([sys.executable, "-c", DISCOVER], cwd=str(d), capture_output=True, text=True,
                           timeout=IMPORT_TIMEOUT, env=_env())
    except subprocess.TimeoutExpired:
        return None
    m = re.search(r"^ROUTES:(.*)$", r.stdout, re.M)
    if r.returncode != 0 or not m:
        return None
    return json.loads(m.group(1))


def _launch(d: Path, port: int, logf):
    return subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
                            cwd=str(d), stdout=logf, stderr=subprocess.STDOUT, env=_env())


def _wait_up(proc, port, wait):
    end = time.time() + wait
    while time.time() < end:
        if proc.poll() is not None:
            return False
        s = socket.socket()
        s.settimeout(0.5)
        try:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        finally:
            s.close()
        time.sleep(0.4)
    return False


def _get(port, path):
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        c.request("GET", path)
        code = c.getresponse().status
        c.close()
        return code
    except (OSError, http.client.HTTPException):
        return 0


def check_smoke(root: Path):
    """Returns (findings, notes)."""
    files = _py_files(root)
    findings, notes = [], []
    dirs = sorted({p.parent for p, rel in files if p.name == "main.py" and rel.count("/") <= 1})
    for d in dirs:
        label = d.relative_to(root).as_posix() or "."
        routes = _discover(d)
        if routes is None:
            notes.append("%s: no FastAPI `app` found in main.py, smoke test skipped" % label)
            continue
        routes = [p for p in routes if p not in SMOKE_NEVER and not any(w in p.lower() for w in SMOKE_SKIP)]
        if not routes:
            notes.append("%s: no parameterless GET routes to test" % label)
            continue
        port = _free_port()
        logf = tempfile.NamedTemporaryFile(mode="w+", suffix=".log", delete=False)
        proc = _launch(d, port, logf)
        codes = {}
        try:
            up = _wait_up(proc, port, STARTUP_WAIT)
            log = lambda: Path(logf.name).read_text(encoding="utf-8", errors="replace")
            if not up:
                exc, last, where = parse_traceback(log(), root, files)
                msg = last or "the app did not start within %ds" % STARTUP_WAIT
                if where and exc in FIXABLE_ERRORS:
                    findings.append(_finding("smoke", where[0], where[1], msg, True))
                else:
                    findings.append(_finding("smoke", label + "/main.py", 0, "app failed to start: " + msg, False,
                                             "startup problem (config, database, env vars, port). Not auto-fixed"))
                continue
            for route in routes:
                codes[route] = _get(port, route)
            for route, code in codes.items():
                if code == 0 or code >= 500:
                    time.sleep(0.3)
                    exc, last, where = parse_traceback(log(), root, files)
                    msg = "GET %s -> %s" % (route, code or "no response")
                    if code and last:
                        msg += ": " + last
                    if code and where and exc in FIXABLE_ERRORS:
                        findings.append(_finding("smoke", where[0], where[1], msg, True))
                    else:
                        findings.append(_finding("smoke", label + "/main.py", 0, msg, False,
                                                 "runtime error in the route; see the server traceback"))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            logf.close()
            try:
                os.unlink(logf.name)
            except OSError:
                pass
        if codes and not findings:
            tally = {}
            for c in codes.values():
                tally[c] = tally.get(c, 0) + 1
            notes.append("%s: GET %d route(s) answered without server errors (%s)" % (
                label, len(codes), ", ".join("%dx %d" % (n, c) for c, n in sorted(tally.items()))))
    return findings, notes


def propose_fix(f, root: Path, providers, idx):
    """Returns (new_content, error)."""
    path = root / f["path"]
    try:
        src = path.read_text(encoding="utf-8")
    except OSError as e:
        return None, str(e)
    if len(src) > MAX_FILE_CHARS:
        return None, "file too large to send (%d chars)" % len(src)
    user = "File: %s\nError (%s) at line %s:\n%s\n\nCurrent file:\n```python\n%s\n```" % (
        f["path"], f["kind"], f["line"], f["error"], src)
    try:
        reply, finish = Agents.call_model(FIX_SYSTEM, [{"role": "user", "content": user}], providers, idx)
    except RuntimeError as e:
        return None, str(e)
    call = guards.parse_tool_call(reply)
    if finish in Agents.TRUNCATED or not call or call[0] != "WRITE":
        return None, "the model did not return a complete WRITE block"
    wpath, content = call[1]
    if wpath.lstrip("./") != f["path"]:
        return None, "the model tried to write a different file (%s)" % wpath
    if content.strip() == src.strip():
        return None, "the model returned the file unchanged"
    return content, None


def _diff(old: str, new: str, name: str, limit=40):
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "old/" + name, "new/" + name, lineterm="", n=2))
    shown = lines[:limit] + (["... (%d more diff lines)" % (len(lines) - limit)] if len(lines) > limit else [])
    return "\n".join(shown)


def run(folder: str, providers, provider_idx: int = 0, ask=None):
    ask = ask or input
    root = Path(os.path.expanduser(folder))
    if not root.is_absolute():
        root = Agents.WORKSPACE_ROOT / root
    root = root.resolve()
    if not root.is_dir():
        return "Not a folder: %s" % root

    allow_imports = ask("%sAlso run `import main` for each main.py? That executes your module-level code. (y/n): %s" % (Y, R)).strip().lower() == "y"
    allow_smoke = allow_imports and ask("%sAlso start the app and GET its parameterless routes (GET only, side-effect routes skipped)? (y/n): %s" % (Y, R)).strip().lower() == "y"
    declined, applied_log, remaining, notes = set(), [], [], []

    def all_checks():
        found = check_syntax(root)
        if not found and allow_imports:
            found = check_imports(root)
        n = []
        if not found and allow_smoke:
            found, n = check_smoke(root)
        return found, n

    for rnd in range(1, MAX_ROUNDS + 1):
        findings, notes = all_checks()
        print("\n%sRound %d: %s%s" % (C, rnd, "%d problem(s) found" % len(findings) if findings else "all checks pass", R))
        remaining = findings
        if not findings:
            break
        todo = [f for f in findings if f["fixable"] and (f["path"], f["error"]) not in declined][:MAX_FIXES_PER_ROUND]
        if not todo:
            break
        applied = 0
        for f in todo:
            print("\n%s✗ %s:%s  %s%s" % (RE, f["path"], f["line"], f["error"], R))
            new, err = propose_fix(f, root, providers, provider_idx)
            if err:
                print("%s  no fix: %s%s" % (GR, err, R))
                declined.add((f["path"], f["error"]))
                continue
            old = (root / f["path"]).read_text(encoding="utf-8")
            print(_diff(old, new, f["path"]))
            if ask("%sApply this fix? (y/n): %s" % (Y, R)).strip().lower() != "y":
                declined.add((f["path"], f["error"]))
                continue
            fact = Agents.tool_write(str(root / f["path"]), new)
            print("  %s%s%s" % (G if fact["ok"] else RE, fact["detail"], R))
            if fact["ok"]:
                applied += 1
                applied_log.append("%s (line %s: %s)" % (f["path"], f["line"], f["error"][:70]))
        if not applied:
            break
    else:
        remaining, notes = all_checks()

    lines = ["", "Debug report for %s" % root]
    n_py = len(_py_files(root))
    if remaining:
        lines.append("❌ %d problem(s) remain:" % len(remaining))
        for f in remaining:
            lines.append("   %s:%s  %s%s" % (f["path"], f["line"], f["error"], ("  → " + f["hint"]) if f["hint"] else ""))
    else:
        lines.append("✅ %d Python file(s) compile%s" % (n_py, "; `import main` works" if allow_imports else ""))
        lines += ["✅ smoke test: " + n for n in notes if "answered without server errors" in n]
    lines += ["ℹ️  " + n for n in notes if "answered without server errors" not in n]
    if applied_log:
        lines.append("🔧 fixes applied (re-checked by running the checks again):")
        lines += ["   " + a for a in applied_log]
    lines.append("Not checked: POST/PUT/DELETE routes, login-protected pages, tests, JavaScript/TypeScript.")
    report = "\n".join(lines)
    LAST.clear()
    LAST.update(folder=str(root), findings=remaining, applied=applied_log, text=report)
    return report
