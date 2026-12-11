# apply_patch_agent.py — run once from ~/Blaq:  python apply_patch_agent.py
#   1. read-only commands (ls, cat, head, tail, wc, tree, stat, file, du, pwd, find without -exec/-delete)
#      run without a y/n prompt; everything else still asks. Turn off with BLAQ_AUTO_READONLY=0
#   2. the single-agent tool loop allows BLAQ_MAX_TOOL_STEPS steps (default 20, was 8)
# Saves ai.py.bak4 first and restores it if the result doesn't compile.
import py_compile, shutil, sys
from pathlib import Path

T = Path(sys.argv[1] if len(sys.argv) > 1 else "ai.py")
s = T.read_text(encoding="utf-8")
orig, rep = s, []
if "def approve(" in s:
    print("Already patched."); sys.exit()

helper = '''def approve(command: str) -> bool:
    if guards.is_readonly_command(command):
        print(f"{GR}  $ {command}   (read-only: auto-approved){R}")
        return True
    return confirm(command)


'''
if s.count("def handle_reply(reply: str):") == 1:
    s = s.replace("def handle_reply(reply: str):", helper + "def handle_reply(reply: str):"); rep.append("OK       approve() helper")
else:
    rep.append("SKIPPED  approve() helper: couldn't find handle_reply")
if s.count("            elif confirm(arg):\n") == 1:
    s = s.replace("            elif confirm(arg):\n", "            elif approve(arg):\n"); rep.append("OK       read-only auto-approve")
else:
    rep.append("SKIPPED  read-only auto-approve: change 'elif confirm(arg):' to 'elif approve(arg):' in handle_reply")
if s.count("    MAX_TOOL_STEPS = 8\n") == 1:
    s = s.replace("    MAX_TOOL_STEPS = 8\n", '    MAX_TOOL_STEPS = int(os.getenv("BLAQ_MAX_TOOL_STEPS", "20"))\n'); rep.append("OK       tool step limit")
else:
    rep.append("SKIPPED  tool step limit: set MAX_TOOL_STEPS in handle_reply by hand")
if s != orig:
    shutil.copy(T, T.with_name(T.name + ".bak4")); T.write_text(s, encoding="utf-8")
    try:
        py_compile.compile(str(T), doraise=True); rep.append("Compiled OK. Backup: %s.bak4" % T.name)
    except py_compile.PyCompileError as e:
        shutil.copy(T.with_name(T.name + ".bak4"), T); rep.append("COMPILE FAILED, original restored:\n%s" % e)
print("\n".join(rep))
