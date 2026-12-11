# blaqmem.py — Blaq memory v1: Postgres + pgvector (meaning) + full-text (keywords)
#
# Rules this module follows:
#   * only text copied from your files (tagged with path + hash) and notes YOU typed are stored
#     — never the model's own conclusions
#   * secrets (.env, keys, tokens) are skipped before anything is stored or sent for embedding
#   * if embeddings or Postgres are unavailable, Blaq keeps working (keyword search / no memory)
#
# Setup:  pip install pg8000        (pure Python; works on 32-bit ARM)
#         blaq.env:  BLAQ_DB_URL=postgresql://USER:PASS@127.0.0.1:5432/blaq_memory

import hashlib
import json
import os
import re
import shlex
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

import guards

DIM = 768
EMBED_MODEL = "gemini-embedding-001"
EMBED_ENDPOINT = ("https://generativelanguage.googleapis.com/v1beta/models/%s:batchEmbedContents"
                  % EMBED_MODEL)
BATCH = 50
BACKOFF = [5, 15, 30]
CHUNK_LINES, CHUNK_OVERLAP, CHUNK_CHARS = 50, 8, 1800
MAX_FILE_BYTES = 200_000

R, B, G, C, Y, RE, GR = "\033[0m", "\033[1m", "\033[92m", "\033[96m", "\033[93m", "\033[91m", "\033[90m"

STATE_DIR = Path(os.getenv("BLAQ_HOME") or (Path.home() / ".blaq"))
STATE_FILE = STATE_DIR / "state.json"

TOOL_RULES = """

TOOL RULES (follow exactly):
- Send exactly ONE tool call per reply, alone on its own line, then stop and wait.
- Tool results are written by the SYSTEM in the NEXT message, inside [TOOL RESULT ...] blocks.
  NEVER write a tool result, "Command ... was executed", "Exit code" or [TOOL RESULT] yourself;
  a reply that does is discarded.
- RECALL: <search words> searches the user's indexed project docs and code. Use it before guessing
  how a project works. Results are real file text. If it finds nothing, say so.
- Never claim to have read, run or written anything unless a TOOL RESULT confirms it.
- To explore a project use ACTION: ls / find and READ one file at a time.
  Skip node_modules, .git, __pycache__, dist and build.
"""


class MemoryOffline(Exception):
    pass


class EmbedError(Exception):
    pass


class RateLimited(Exception):
    pass


# ── state (active project) ──────────────────────────────────
def _read_state():
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(d):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(d), encoding="utf-8")
    _ctx.clear()


def get_active():
    return _read_state().get("active")


def set_active(name, root=None):
    d = _read_state()
    if name != d.get("active") or root is not None:
        d.pop("root", None)
    d["active"] = name
    if root is not None:
        d["root"] = str(root)
    _write_state(d)


def workspace_root():
    return Path(os.getenv("BLAQ_ROOT") or Path.home()).expanduser().resolve()


def get_active_root():
    r = _read_state().get("root")
    return Path(r) if r else None


def base_dir():
    """Where relative paths and shell commands resolve: the active project's folder (memory ON, folder
    exists, inside the workspace), otherwise the workspace root."""
    ws = workspace_root()
    r = get_active_root() if is_enabled() else None
    if r and r.is_dir():
        r = r.resolve()
        if r == ws or ws in r.parents:
            return r
    return ws


def is_enabled():
    """Memory is ON unless you ran `mem off` or set BLAQ_MEMORY=off."""
    if os.getenv("BLAQ_MEMORY", "").strip().lower() in ("off", "0", "false", "no"):
        return False
    return _read_state().get("enabled", True) is not False


def set_enabled(on):
    d = _read_state()
    d["enabled"] = bool(on)
    _write_state(d)


# ── database ────────────────────────────────────────────────
_conn = None
_driver = ""
_providers = []
_schema_done = False
_offline_until = 0.0
_ctx = {}


def configure(providers):
    global _providers
    _providers = providers or []


def _connect():
    global _driver
    url = os.getenv("BLAQ_DB_URL")
    if not url:
        raise MemoryOffline("BLAQ_DB_URL is not set. Add BLAQ_DB_URL=postgresql://USER:PASS@127.0.0.1:5432/blaq_memory to blaq.env")
    try:
        import psycopg
    except ImportError:
        psycopg = None
    if psycopg is not None:
        try:
            conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
            _driver = "psycopg"
            return conn
        except Exception as e:
            raise MemoryOffline("can't reach Postgres (%s: %s)" % (type(e).__name__, e))
    try:
        import pg8000.dbapi as pg
    except ImportError:
        raise MemoryOffline("no Postgres driver installed. Run: pip install pg8000")
    u = urlparse(url)
    try:
        conn = pg.connect(user=unquote(u.username or ""), password=unquote(u.password or ""),
                          host=u.hostname or "127.0.0.1", port=u.port or 5432,
                          database=(u.path or "/").lstrip("/"), timeout=30)
        conn.autocommit = True
        _driver = "pg8000"
        return conn
    except Exception as e:
        raise MemoryOffline("can't reach Postgres (%s: %s)" % (type(e).__name__, e))


def _run(sql, params=(), many=False, fetch=True):
    global _conn
    try:
        if _conn is None:
            _conn = _connect()
        cur = _conn.cursor()
        if many:
            cur.executemany(sql, params)
        else:
            cur.execute(sql, params)
        return cur.fetchall() if (fetch and cur.description) else None
    except MemoryOffline:
        raise
    except Exception:
        try:
            _conn.close()
        except Exception:
            pass
        _conn = None
        raise


_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS projects (name text PRIMARY KEY, root text NOT NULL, "
    "overview text NOT NULL DEFAULT '', updated_at timestamptz NOT NULL DEFAULT now())",
    "CREATE TABLE IF NOT EXISTS notes (id bigserial PRIMARY KEY, project text NOT NULL, "
    "text text NOT NULL, created_at timestamptz NOT NULL DEFAULT now())",
    "CREATE TABLE IF NOT EXISTS chunks (id bigserial PRIMARY KEY, project text NOT NULL, "
    "path text NOT NULL, start_line int NOT NULL, end_line int NOT NULL, file_hash text NOT NULL, "
    "content text NOT NULL, "
    "tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED, "
    "embedding vector(%d), embed_model text, UNIQUE (project, path, start_line))" % DIM,
    "CREATE INDEX IF NOT EXISTS chunks_tsv_idx ON chunks USING gin (tsv)",
    "CREATE INDEX IF NOT EXISTS chunks_proj_path_idx ON chunks (project, path)",
]


def ensure_schema():
    global _schema_done
    if _schema_done:
        return
    if not _run("SELECT 1 FROM pg_extension WHERE extname = 'vector'"):
        _run("CREATE EXTENSION IF NOT EXISTS vector", fetch=False)
    for stmt in _SCHEMA:
        _run(stmt, fetch=False)
    _schema_done = True


# ── embeddings (Google, called over HTTP) ───────────────────
def embed_keys():
    keys = []
    k = os.getenv("BLAQ_EMBED_KEY")
    if k:
        keys.append(k)
    for p in _providers:
        if p.get("key") and "generativelanguage.googleapis.com" in (p.get("url") or "") and p["key"] not in keys:
            keys.append(p["key"])
    return keys


def _normalize(vec):
    if len(vec) < DIM:
        raise EmbedError("API returned %d dimensions, expected at least %d" % (len(vec), DIM))
    v = [float(x) for x in vec[:DIM]]
    n = sum(x * x for x in v) ** 0.5
    return [x / n for x in v] if n else v


def _embed_batch(texts, task):
    keys = embed_keys()
    if not keys:
        raise EmbedError("no Google API key for embeddings (set BLAQ_EMBED_KEY or add a Google provider)")
    body = {"requests": [{"model": "models/" + EMBED_MODEL, "content": {"parts": [{"text": t}]},
                          "taskType": task, "outputDimensionality": DIM} for t in texts]}
    last = "rate limited"
    for rnd in range(len(BACKOFF) + 1):
        for key in keys:
            try:
                r = requests.post(EMBED_ENDPOINT, json=body, timeout=60,
                                  headers={"x-goog-api-key": key, "Content-Type": "application/json"})
            except (requests.Timeout, requests.ConnectionError) as e:
                last = type(e).__name__
                continue
            if r.status_code == 200:
                data = r.json().get("embeddings") or []
                if len(data) != len(texts):
                    raise EmbedError("expected %d vectors, got %d" % (len(texts), len(data)))
                return [_normalize(d.get("values") or []) for d in data]
            if r.status_code == 429 or r.status_code >= 500:
                last = "HTTP %d" % r.status_code
                continue
            raise EmbedError("HTTP %d: %s" % (r.status_code, r.text.strip()[:200]))
        if rnd < len(BACKOFF):
            print("%s  waiting %ds (embeddings busy: %s)...%s" % (GR, BACKOFF[rnd], last, R))
            time.sleep(BACKOFF[rnd])
    raise RateLimited(last)


def embed_texts(texts, task="RETRIEVAL_DOCUMENT", quiet=False):
    """Returns (vectors, error). vectors[i] is None where embedding failed."""
    out, err = [None] * len(texts), None
    for s in range(0, len(texts), BATCH):
        batch = texts[s:s + BATCH]
        try:
            vecs = _embed_batch(batch, task)
        except (EmbedError, RateLimited) as e:
            err = str(e)
            break
        out[s:s + len(batch)] = vecs
        if not quiet:
            print("%s  embedded %d/%d%s" % (GR, min(s + BATCH, len(texts)), len(texts), R))
    return out, err


def _vec_literal(v):
    return None if v is None else "[" + ",".join("%.6f" % x for x in v) + "]"


# ── scanning + chunking ─────────────────────────────────────
IGNORE_DIRS = {"node_modules", ".git", "__pycache__", "dist", "build", ".next", ".nuxt", "venv", ".venv",
               "env", "site-packages", ".cache", "coverage", ".idea", ".vscode", "target",
               ".pytest_cache", ".mypy_cache", ".tox", "bower_components", ".ssh", ".aws", ".gnupg", ".kube"}
TEXT_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".json", ".md", ".mdx", ".txt", ".rst",
             ".html", ".htm", ".css", ".scss", ".sass", ".less", ".sql", ".yml", ".yaml", ".toml", ".ini",
             ".cfg", ".conf", ".sh", ".bash", ".vue", ".svelte", ".go", ".rs", ".java", ".kt", ".c", ".h",
             ".cpp", ".hpp", ".rb", ".php", ".xml", ".graphql", ".prisma"}
NO_EXT_OK = {"readme", "dockerfile", "makefile", "procfile"}
LOCKFILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "pipfile.lock",
             "composer.lock", "cargo.lock"}


def skip_reason(path: Path):
    name = path.name.lower()
    if path.is_symlink():
        return "symlink"
    if guards.is_secret_file(path):
        return "secret"
    if name in LOCKFILES:
        return "lockfile"
    if name.endswith((".min.js", ".min.css", ".map")) or name == "output.css":  # v7-css
        return "minified"
    ext = path.suffix.lower()
    if ext:
        if ext not in TEXT_EXTS:
            return "not-text"
    elif name not in NO_EXT_OK:
        return "not-text"
    try:
        size = path.stat().st_size
    except OSError:
        return "unreadable"
    if size == 0:
        return "empty"
    if size > MAX_FILE_BYTES:
        return "too-big"
    return None


def iter_files(root: Path):
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE_DIRS and not (d.startswith(".") and d != ".github"))
        for fn in sorted(files):
            p = Path(dirpath) / fn
            yield p, p.relative_to(root).as_posix()


def scan_project(root: Path):
    files, skipped, secrets = [], {}, []
    for p, rel in iter_files(root):
        why = skip_reason(p)
        data = b""
        if not why:
            try:
                data = p.read_bytes()
            except OSError:
                why = "unreadable"
        if not why and b"\x00" in data[:2000]:
            why = "binary"
        text = ""
        if not why:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                why = "binary"
        if why:
            skipped[why] = skipped.get(why, 0) + 1
            if why == "secret":
                secrets.append(rel)
            continue
        files.append((rel, hashlib.sha256(data).hexdigest(), text))
    return files, skipped, secrets


def chunk_text(text, max_lines=CHUNK_LINES, overlap=CHUNK_OVERLAP, max_chars=CHUNK_CHARS):
    lines = [l[:max_chars] for l in text.splitlines()]
    out, i, n = [], 0, len(lines)
    while i < n:
        j, size = i, 0
        while j < n and (j - i) < max_lines and (j == i or size + len(lines[j]) + 1 <= max_chars):
            size += len(lines[j]) + 1
            j += 1
        body = "\n".join(lines[i:j]).strip("\n")
        if body.strip():
            out.append((i + 1, j, body))
        if j >= n:
            break
        i = max(j - overlap, i + 1)
    return out


# ── overview (built by code from files — no model involved) ─
def _tree_lines(root: Path, limit=45):
    lines = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        return lines
    for e in entries:
        if e.name in IGNORE_DIRS or (e.name.startswith(".") and e.name != ".github") or guards.is_secret_path(e):
            continue
        if e.is_dir():
            count = sum(len(fs) for _, ds, fs in os.walk(e) if not ds.__setitem__(slice(None), [d for d in ds if d not in IGNORE_DIRS]))
            lines.append("  %s/  (%d files)" % (e.name, count))
            try:
                kids = sorted(k.name + ("/" if k.is_dir() else "") for k in e.iterdir()
                              if k.name not in IGNORE_DIRS and not k.name.startswith(".") and not guards.is_secret_path(k))
            except OSError:
                kids = []
            if kids:
                lines.append("      " + ", ".join(kids[:8]) + (" ..." if len(kids) > 8 else ""))
        else:
            lines.append("  " + e.name)
        if len(lines) >= limit:
            lines.append("  ...")
            break
    return lines


def _dependencies(root: Path):
    out = []
    cands = []
    for base in [root] + [d for d in sorted(root.iterdir()) if d.is_dir() and d.name not in IGNORE_DIRS and not d.name.startswith(".")] if root.is_dir() else []:
        cands += [base / "requirements.txt", base / "package.json"]
    for f in cands:
        if not f.is_file() or guards.is_secret_path(f):
            continue
        rel = f.relative_to(root).as_posix()
        try:
            if f.name == "requirements.txt":
                names = [m.group(0) for l in f.read_text(encoding="utf-8").splitlines()
                         for m in [re.match(r"[A-Za-z0-9_.\-]+(\[[^\]]*\])?", l.strip())] if m and not l.strip().startswith("#")]
            else:
                j = json.loads(f.read_text(encoding="utf-8"))
                names = list(j.get("dependencies", {})) + list(j.get("devDependencies", {}))
        except (OSError, ValueError):
            continue
        if names:
            out.append("  %s: %s" % (rel, ", ".join(names[:30])))
    return out


def build_overview(root: Path, name: str) -> str:
    lines = ["Project: %s" % name, "Root: %s" % root, "", "Layout (from the filesystem):"] + _tree_lines(root)
    deps = _dependencies(root)
    if deps:
        lines += ["", "Dependencies (from manifest files):"] + deps
    for rn in ("README.md", "readme.md", "README"):
        rp = root / rn
        if rp.is_file():
            try:
                ex = rp.read_text(encoding="utf-8")[:1200]
            except OSError:
                break
            if ex.strip() and not guards.looks_secret_text(ex):
                lines += ["", "README excerpt:", ex.strip()]
            break
    return "\n".join(lines)[:6000]


# ── learn / embed / recall ──────────────────────────────────
_INSERT = ("INSERT INTO chunks (project, path, start_line, end_line, file_hash, content, embedding, embed_model) "
           "VALUES (%s, %s, %s, %s, %s, %s, %s::vector, %s) ON CONFLICT (project, path, start_line) DO NOTHING")
_UPDATE_VEC = "UPDATE chunks SET embedding = %s::vector, embed_model = %s WHERE id = %s"


def _embed_text_for(path, a, b, body):
    return "%s (lines %d-%d)\n%s" % (path, a, b, body)


def learn(folder, name=None):
    root = Path(os.path.expanduser(folder)).resolve()
    if not root.is_dir():
        raise ValueError("not a folder: %s" % root)
    name = (name or root.name).strip()
    ensure_schema()
    print("%s  scanning %s ...%s" % (GR, root, R))
    files, skipped, secrets = scan_project(root)

    existing = dict(_run("SELECT path, max(file_hash) FROM chunks WHERE project = %s GROUP BY path", (name,)) or [])
    current = {rel: h for rel, h, _ in files}
    removed = [p for p in existing if p not in current]
    changed = [(rel, h, t) for rel, h, t in files if existing.get(rel) != h]
    unchanged = len(files) - len(changed)
    to_delete = removed + [rel for rel, _, _ in changed if rel in existing]
    if to_delete:
        _run("DELETE FROM chunks WHERE project = %s AND path = %s", [(name, p) for p in to_delete], many=True, fetch=False)

    new, dropped = [], 0
    for rel, h, text in changed:
        for a, b, body in chunk_text(text):
            if guards.looks_secret_text(body):
                dropped += 1
                continue
            new.append({"path": rel, "start": a, "end": b, "hash": h, "content": body})
    vecs, err = (embed_texts([_embed_text_for(c["path"], c["start"], c["end"], c["content"]) for c in new])
                 if new else ([], None))
    rows = [(name, c["path"], c["start"], c["end"], c["hash"], c["content"], _vec_literal(v),
             EMBED_MODEL if v else None) for c, v in zip(new, vecs)]
    if rows:
        _run(_INSERT, rows, many=True, fetch=False)

    _run("INSERT INTO projects (name, root, overview, updated_at) VALUES (%s, %s, %s, now()) "
         "ON CONFLICT (name) DO UPDATE SET root = EXCLUDED.root, overview = EXCLUDED.overview, updated_at = now()",
         (name, str(root), build_overview(root, name)), fetch=False)
    if get_active() in (None, name):
        set_active(name, root)
    _ctx.clear()

    withv = sum(1 for v in vecs if v)
    out = ["Indexed '%s' (%s)" % (name, root),
           "  files: %d new/changed, %d unchanged, %d removed" % (len(changed), unchanged, len(removed)),
           "  chunks stored: %d (%d with vectors)" % (len(rows), withv)]
    if skipped:
        out.append("  skipped: " + ", ".join("%d %s" % (n, k) for k, n in sorted(skipped.items())))
    if secrets:
        out.append("  secret files NOT indexed: " + ", ".join(secrets[:8]))
    if dropped:
        out.append("  %d chunks skipped because they looked like secrets" % dropped)
    if err:
        out.append("  embeddings unavailable: %s" % err)
        out.append("  keyword search works now; run `mem embed` later to add vectors")
    out.append("  active project: %s" % get_active())
    return "\n".join(out)


def fill_missing(limit=2000):
    ensure_schema()
    rows = _run("SELECT id, path, start_line, end_line, content FROM chunks WHERE embedding IS NULL ORDER BY id LIMIT %s",
                (limit,)) or []
    if not rows:
        return "Nothing to embed: every chunk already has a vector."
    vecs, err = embed_texts([_embed_text_for(p, a, b, c) for _, p, a, b, c in rows])
    upd = [(_vec_literal(v), EMBED_MODEL, r[0]) for r, v in zip(rows, vecs) if v]
    if upd:
        _run(_UPDATE_VEC, upd, many=True, fetch=False)
    msg = "Embedded %d of %d chunks." % (len(upd), len(rows))
    return msg + (" Stopped: %s. Run `mem embed` again later." % err if err else "")


_COLS = "c.id, c.project, c.path, c.start_line, c.end_line, c.file_hash, c.content"


def rrf_merge(*lists, k=6, c=60):
    scores, rows = {}, {}
    for lst in lists:
        for rank, row in enumerate(lst):
            scores[row[0]] = scores.get(row[0], 0.0) + 1.0 / (c + rank + 1)
            rows[row[0]] = row
    return [rows[r] for r in sorted(scores, key=lambda r: -scores[r])[:k]]


def _staleness(root, rel, stored_hash, cache):
    if not root:
        return ""
    if rel not in cache:
        try:
            cache[rel] = hashlib.sha256((Path(root) / rel).read_bytes()).hexdigest()
        except OSError:
            cache[rel] = None
    if cache[rel] is None:
        return " [FILE GONE since indexing]"
    return "" if cache[rel] == stored_hash else " [STALE: file changed since indexing; run `mem learn`]"


def recall(query, k=6, project=None):
    ensure_schema()
    project = project or get_active()
    q = (query or "").strip()
    if not q:
        return "empty query"
    pa = (project,) if project else ()
    wp = " AND c.project = %s" if project else ""

    kw = _run("SELECT " + _COLS + " FROM chunks c, websearch_to_tsquery('simple', %s) q WHERE c.tsv @@ q" + wp +
              " ORDER BY ts_rank(c.tsv, q) DESC LIMIT %s", (q,) + pa + (k * 2,)) or []
    if not kw:
        toks = sorted(re.findall(r"[A-Za-z0-9_.]+", q), key=len, reverse=True)
        if toks and len(toks[0]) >= 3:
            pat = "%" + toks[0].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            kw = _run("SELECT " + _COLS + " FROM chunks c WHERE c.content ILIKE %s" + wp +
                      " ORDER BY c.id LIMIT %s", (pat,) + pa + (k * 2,)) or []

    vec_rows, mode = [], "keyword-only"
    vecs, err = embed_texts([q], task="RETRIEVAL_QUERY", quiet=True)
    if vecs and vecs[0]:
        vec_rows = _run("SELECT " + _COLS + " FROM chunks c WHERE c.embedding IS NOT NULL" + wp +
                        " ORDER BY c.embedding <=> %s::vector LIMIT %s", pa + (_vec_literal(vecs[0]), k * 2)) or []
        mode = "keyword+vector"
    else:
        mode = "keyword-only (embeddings unavailable: %s)" % (err or "unknown")

    top = rrf_merge(kw, vec_rows, k=k)
    if not top:
        return ("RECALL: nothing in memory matched '%s' (project: %s; %s). Do not guess; say it is not in memory."
                % (q, project or "all", mode))
    roots = dict(_run("SELECT name, root FROM projects") or [])
    cache, parts, total = {}, [], 0
    for i, (_id, proj, path, a, b, h, content) in enumerate(top, 1):
        block = "[%d] %s · %s:%d-%d (%s)%s\n%s" % (i, proj, path, a, b, h[:8],
                                                  _staleness(roots.get(proj), path, h, cache), content[:900])
        total += len(block)
        if total > 6000:
            break
        parts.append(block)
    head = "RECALL results for '%s' (project: %s; %s). Indexed text from files, not verified current:" % (q, project or "all", mode)
    return head + "\n\n" + "\n\n".join(parts)


def recall_for_agent(query):
    if not is_enabled():
        return "MEMORY OFF: project memory is turned off by the user. Do not use RECALL; continue without it."
    try:
        return recall(query)
    except MemoryOffline as e:
        return "MEMORY OFFLINE: %s" % e
    except Exception as e:
        return "MEMORY ERROR: %s" % e


# ── system-prompt block for the active project ──────────────
def context_block():
    global _offline_until
    if not is_enabled():
        return ""
    proj = get_active()
    if not proj:
        return ""
    now = time.time()
    if _ctx.get("project") == proj and now < _ctx.get("until", 0):
        return _ctx["text"]
    if now < _offline_until:
        return ""
    try:
        row = _run("SELECT overview FROM projects WHERE name = %s", (proj,))
        notes = _run("SELECT text FROM notes WHERE project = %s ORDER BY id DESC LIMIT 15", (proj,)) or []
    except Exception:
        _offline_until = now + 60
        return ""
    if not row:
        return ""
    text = ("\n\n=== ACTIVE PROJECT MEMORY: %s ===\nWORKING DIRECTORY: %s  (relative paths in READ/WRITE/ACTION resolve here; "
            "writes outside it are refused)\n(Built from the project's files by code, plus notes the user "
            "confirmed. May be out of date. Use RECALL: for details.)\n%s\n" % (proj, base_dir(), row[0][0][:2500]))
    if notes:
        text += "Notes from the user:\n" + "\n".join("- " + n[0] for n in reversed(notes)) + "\n"
    _ctx.update(project=proj, text=text, until=now + 300)
    return text


# ── `mem` command ───────────────────────────────────────────
def _help():
    print("""
%smem commands%s
  mem on / mem off         turn project memory on or off (off = no database, no embeddings, no RECALL)
  mem status               check Postgres, pgvector and embeddings
  mem learn <folder> [name]  index a project (skips node_modules, .git, secrets)
  mem use <project>        set the active project (its overview goes into every prompt)
  mem projects             list indexed projects
  mem recall <query>       search memory yourself
  mem note <text>          save a note you confirm as true (active project)
  mem overview             show the active project's overview
  mem embed                add vectors to chunks that don't have one yet
  mem forget <project>     delete a project from memory
""" % (B, R))


def _status():
    def line(ok, text):
        print("  %s %s" % ("%s✓%s" % (G, R) if ok else "%s✗%s" % (RE, R), text))
    print("\n%smem status%s" % (B, R))
    line(is_enabled(), "memory is %s%s" % ("ON" if is_enabled() else "OFF", "" if is_enabled() else " (turn on with `mem on`)"))
    line(bool(os.getenv("BLAQ_DB_URL")), "BLAQ_DB_URL %s" % ("set" if os.getenv("BLAQ_DB_URL") else "NOT set (blaq.env)"))
    try:
        v = _run("SELECT version()")[0][0]
        line(True, "connected via %s: %s" % (_driver, v.split(",")[0]))
        ext = _run("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        line(bool(ext), "pgvector %s" % (ext[0][0] if ext else "NOT installed in this database"))
        ensure_schema()
        line(True, "schema ready")
        rows = _run("SELECT count(*), count(embedding) FROM chunks")[0]
        line(True, "chunks: %d (%d with vectors)" % (rows[0], rows[1]))
    except MemoryOffline as e:
        line(False, str(e))
    except Exception as e:
        line(False, "database error: %s" % e)
    t0 = time.time()
    vecs, err = embed_texts(["ping"], task="RETRIEVAL_QUERY", quiet=True)
    if vecs and vecs[0]:
        line(True, "embeddings ok (%d dims, %.1fs)" % (len(vecs[0]), time.time() - t0))
    else:
        line(False, "embeddings: %s" % err)
    print("  active project: %s | working directory: %s\n" % (get_active() or "none", base_dir()))


def handle_command(arg, providers=None):
    if providers is not None:
        configure(providers)
    try:
        parts = shlex.split(arg)
    except ValueError:
        parts = arg.split()
    cmd, rest = (parts[0].lower() if parts else "help"), parts[1:]
    try:
        if cmd in ("help", "?"):
            _help()
        elif cmd == "off":
            set_enabled(False)
            print("  memory is OFF: no database, no embeddings, no project overview in prompts, RECALL disabled.")
            print("  Your indexed projects are kept. Turn it back on with `mem on`.")
        elif cmd == "on":
            set_enabled(True)
            if os.getenv("BLAQ_MEMORY", "").strip().lower() in ("off", "0", "false", "no"):
                print("  note: BLAQ_MEMORY=off is set in your environment and still keeps memory off.")
            else:
                print("  memory is ON. Active project: %s" % (get_active() or "none"))
        elif cmd == "status":
            _status()
        elif not is_enabled():
            print("  memory is OFF. Turn it on with `mem on` (or `mem status`, `mem help`).")
        elif cmd == "learn":
            print(learn(rest[0], rest[1] if len(rest) > 1 else None) if rest else "usage: mem learn <folder> [name]")
        elif cmd == "projects":
            ensure_schema()
            rows = _run("SELECT p.name, p.root, "
                        "(SELECT count(*) FROM chunks c WHERE c.project = p.name), "
                        "(SELECT count(*) FROM chunks c WHERE c.project = p.name AND c.embedding IS NOT NULL) "
                        "FROM projects p ORDER BY p.name") or []
            if not rows:
                print("  no projects yet. Try: mem learn ~/YourProject")
            for n, rt, tot, wv in rows:
                print("  %s%s%s  %s  (%d chunks, %d with vectors)" % ("* " if (n == get_active() and get_active_root()) else ("! " if n == get_active() else "  "), n, "", rt, tot, wv))
        elif cmd == "use":
            ensure_schema()
            row = _run("SELECT root FROM projects WHERE name = %s", (rest[0],)) if rest else None
            if row:
                set_active(rest[0], row[0][0])
                print("  active project: %s   working directory: %s" % (rest[0], base_dir()))
            else:
                print("  unknown project. See: mem projects")
        elif cmd == "recall":
            print(recall(" ".join(rest)) if rest else "usage: mem recall <query>")
        elif cmd == "note":
            ensure_schema()
            text = arg.split(None, 1)[1].strip()[:500] if len(parts) > 1 else ""
            if not get_active() or not text:
                print("  usage: mem note <text>   (needs an active project: mem use <project>)")
            else:
                _run("INSERT INTO notes (project, text) VALUES (%s, %s)", (get_active(), text), fetch=False)
                _ctx.clear()
                print("  note saved to %s" % get_active())
        elif cmd == "overview":
            ensure_schema()
            row = _run("SELECT overview FROM projects WHERE name = %s", (get_active(),)) if get_active() else None
            print(row[0][0] if row else "  no active project. Try: mem learn <folder>")
        elif cmd == "embed":
            print(fill_missing())
        elif cmd == "forget":
            if not rest:
                print("usage: mem forget <project>")
            elif input("%sDelete '%s' from memory? (y/n): %s" % (Y, rest[0], R)).strip().lower() == "y":
                for t, col in (("chunks", "project"), ("notes", "project"), ("projects", "name")):
                    _run("DELETE FROM %s WHERE %s = %%s" % (t, col), (rest[0],), fetch=False)
                if get_active() == rest[0]:
                    set_active(None)
                _ctx.clear()
                print("  forgotten: %s" % rest[0])
        else:
            print("  unknown mem command '%s'. Try: mem help" % cmd)
    except MemoryOffline as e:
        print("%s  memory offline: %s%s\n%s  (Blaq still works without memory)%s\n" % (RE, e, R, GR, R))
    except Exception as e:
        print("%s  memory error: %s%s\n" % (RE, e, R))
