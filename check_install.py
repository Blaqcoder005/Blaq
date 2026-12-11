# check_install.py — read-only health check for Blaq. It changes NOTHING.
# Run from your Blaq folder:   python check_install.py
# It shows which files are missing, broken or out of date, and what to do about each one.

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path.cwd()
sys.path.insert(0, str(HERE))
problems = []


def line(ok, msg, fix=None):
    print("  [ OK ] " + msg if ok else "  [FAIL] " + msg)
    if not ok:
        problems.append((msg, fix))


FILES = ["ai.py", "Agents.py", "guards.py", "blaqmem.py", "ratelimit.py", "debugger.py", "check_providers.py"]

# each marker proves a feature is present; if missing, the advice says which file/patch is old
MARKERS = {
    "guards.py": [("def normalize_reply", "newest guards.py"), ("def is_readonly_command", "newest guards.py"),
                  ("_INLINE_TOOL", "newest guards.py"), ("def looks_like_tool_call", "newest guards.py"),
                ("def run_safe", "newest guards.py"), ("def annotate_reply", "newest guards.py")],
    "Agents.py": [("import ratelimit", "newest Agents.py"), ("DEAD_PROVIDERS", "newest Agents.py"),
                  ("looks_like_tool_call", "newest Agents.py"), ("def _auto_resume", "newest Agents.py"),
                  ("is_readonly_command", "newest Agents.py")],
    "blaqmem.py": [("def base_dir", "newest blaqmem.py"), ("def is_enabled", "newest blaqmem.py"), ("def recall_for_agent", "newest blaqmem.py")],
    "ratelimit.py": [("def pick(", "newest ratelimit.py")],
    "debugger.py": [("def check_smoke", "newest debugger.py"), ("LAST = {}", "newest debugger.py")],
    "ai.py": [("guards.is_fabricated", "run: python apply_patch.py"), ("ratelimit.pick", "run: python apply_patch_rate.py"),
              ("debugger.run", "run: python apply_patch_debug.py"), ("def approve(", "run: python apply_patch_agent.py"), ("guards.run_safe", "run: python apply_patch_v6.py"),
              ("blaqmem.configure", "run: python apply_patch.py")],
}

print("\nBlaq install check  (folder: %s)\n" % HERE)

print("Files")
sources = {}
for f in FILES:
    p = HERE / f
    if not p.is_file():
        line(False, "%s is missing" % f, "copy %s into this folder" % f)
        continue
    src = p.read_text(encoding="utf-8", errors="replace")
    sources[f] = src
    try:
        compile(src, f, "exec")
        line(True, "%s compiles (%d lines)" % (f, src.count("\n")))
    except SyntaxError as e:
        line(False, "%s has a syntax error at line %s: %s" % (f, e.lineno, e.msg),
             "restore it: copy the newest %s again (or `cp %s.bak %s`)" % (f, f, f))

print("\nVersions (is each file new enough?)")
for f, marks in MARKERS.items():
    if f not in sources:
        continue
    missing = [(m, adv) for m, adv in marks if m not in sources[f]]
    if missing:
        line(False, "%s is out of date (missing: %s)" % (f, ", ".join(m for m, _ in missing)), missing[0][1])
    else:
        line(True, "%s has all expected features" % f)

print("\nImports (does each module load?)")
for mod in ["guards", "ratelimit", "blaqmem", "Agents", "debugger", "ai"]:
    if mod + ".py" not in sources:
        continue
    r = subprocess.run([sys.executable, "-c", "import %s" % mod], capture_output=True, text=True, cwd=str(HERE),
                       env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    last = (r.stderr.strip().splitlines() or ["?"])[-1]
    line(r.returncode == 0, "import %s" % mod if r.returncode == 0 else "import %s fails: %s" % (mod, last),
         "a file it depends on is missing or old; fix the FAIL lines above first")

print("\nBehaviour (offline self-test)")
try:
    import guards
    p = guards.parse_tool_call
    line(p("Let me look.ACTION: ls -la /x") == ("ACTION", "ls -la /x"), "tool call glued to a sentence is found")
    line(p("ACTION: read /a/b.py") == ("READ", "/a/b.py"), "'ACTION: read path' becomes READ")
    line(p("ACTION: WRITE: /a/b.py\n```python\nx = 1\n```") == ("WRITE", ("/a/b.py", "x = 1\n")), "'ACTION: WRITE:' is repaired")
    line(guards.is_readonly_command("ls -la /home") and not guards.is_readonly_command("rm -rf x")
         and not guards.is_readonly_command("cat Onespot.env"), "read-only commands: ls yes, rm no, .env no")
    line(guards.is_fabricated("Command `ls` was executed.\nExit code: 0"), "fake tool output is detected")
    line(guards.is_secret_path(".env") and not guards.is_secret_path("main.py"), "secrets rules")
except Exception as e:
    line(False, "guards self-test could not run: %s" % e, "fix the guards.py FAIL lines above")
try:
    import ratelimit
    line(ratelimit.limits_for({"name": "A - b", "rpm": 3}).get("rpm") == 3, "rate limiter loads limits")
except Exception as e:
    line(False, "ratelimit self-test could not run: %s" % e, "fix the ratelimit.py FAIL lines above")

print("\nSettings (values are never printed)")
try:
    from dotenv import load_dotenv
    for cand in (HERE / "blaq.env", Path.home() / "Blaq" / "blaq.env"):
        if cand.is_file():
            load_dotenv(cand)
            line(True, "blaq.env found (%s)" % cand)
            break
    else:
        line(False, "blaq.env not found", "create blaq.env with your API keys")
except ImportError:
    line(False, "python-dotenv is not installed", "pip install python-dotenv")
keys = [k for k, v in os.environ.items() if k.endswith(("API_KEY", "API_KEY_1", "API_KEY_2", "API_KEY_3")) and v]
line(len(keys) > 0, "%d API key variable(s) set" % len(keys), "add provider keys to blaq.env")
print("  [info] BLAQ_DB_URL %s | BLAQ_ROOT=%s | BLAQ_MEMORY=%s" % (
    "set" if os.getenv("BLAQ_DB_URL") else "not set (memory unused)", os.getenv("BLAQ_ROOT") or "(home)", os.getenv("BLAQ_MEMORY") or "(default)"))
lim = Path(os.getenv("BLAQ_HOME") or (Path.home() / ".blaq")) / "limits.json"
if lim.is_file():
    try:
        json.loads(lim.read_text(encoding="utf-8"))
        line(True, "limits.json is valid JSON")
    except ValueError as e:
        line(False, "limits.json is not valid JSON: %s" % e, "fix the commas/quotes in %s" % lim)
else:
    print("  [info] no limits.json (no pacing; 429s are still handled)")

print()
if problems:
    print("%d problem(s). Fix in this order:" % len(problems))
    seen = []
    for i, (msg, fix) in enumerate(problems, 1):
        if fix and fix not in seen:
            seen.append(fix)
            print("  %d. %s" % (len(seen), fix))
    print("\nThen run this check again. If something still fails, paste the whole output.")
else:
    print("Everything is installed and consistent. This check cannot test your live providers: run python check_providers.py for that.")
print()
