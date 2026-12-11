# check_providers.py — run from your Blaq folder:  python check_providers.py
# Tests every provider in ai.py's PROVIDERS list and tells you WHY it fails.
import re
import time

import requests

from ai import PROVIDERS

TEST_SYSTEM = (
    "You are a file-writing agent. To create a file reply with exactly:\n"
    "WRITE: hello.txt\n```\nhello\n```\nand nothing else."
)
TEST_USER = "Create hello.txt containing the word hello."
HINTS = {
    401: "bad or expired key",
    403: "key not allowed for this model/region",
    404: "wrong model ID or URL",
    429: "rate limited or quota used up",
}


def base_of(url):
    return url.rsplit("/chat/completions", 1)[0]


def short(r):
    return r.text.strip().replace("\n", " ")[:160]


good = 0
for i, p in enumerate(PROVIDERS, 1):
    print(f"\n[{i}] {p['name']}   model={p['model']}")
    if not p.get("key"):
        print("    ✗ no API key loaded (check the variable name in blaq.env)")
        continue
    headers = {"Authorization": f"Bearer {p['key']}", "Content-Type": "application/json"}

    # 1. does this account actually have that model ID?
    try:
        r = requests.get(base_of(p["url"]) + "/models", headers=headers, timeout=20)
        if r.ok:
            ids = {m.get("id", "") for m in r.json().get("data", [])}
            if p["model"] not in ids and f"models/{p['model']}" not in ids:
                token = p["model"].split("/")[-1].split("-")[0].lower()
                similar = sorted(x for x in ids if token in x.lower())[:5]
                print(f"    ⚠ model ID not in this account's list. Similar: {similar or 'none'}")
        else:
            print(f"    · model-list check skipped (HTTP {r.status_code})")
    except Exception as e:
        print(f"    · model-list check failed ({type(e).__name__})")

    # 2. real call + does it follow Blaq's WRITE format?
    t0 = time.time()
    try:
        r = requests.post(p["url"], headers=headers, timeout=40, json={
            "model": p["model"],
            "messages": [{"role": "system", "content": TEST_SYSTEM},
                         {"role": "user", "content": TEST_USER}],
            "temperature": 0.2,
            "max_tokens": 400,
        })
    except Exception as e:
        print(f"    ✗ request failed: {type(e).__name__}: {e}")
        continue
    dt = time.time() - t0

    if r.status_code != 200:
        retry = r.headers.get("retry-after")
        extra = f" (retry-after {retry}s)" if retry else ""
        print(f"    ✗ HTTP {r.status_code} — {HINTS.get(r.status_code, 'see message')}{extra}")
        print(f"      {short(r)}")
        continue
    try:
        text = (r.json()["choices"][0]["message"].get("content") or "").strip()
    except Exception:
        print(f"    ✗ unexpected response: {short(r)}")
        continue
    if not text:
        print(f"    ⚠ HTTP 200 but empty reply ({dt:.1f}s) — reasoning model eating max_tokens?")
        continue

    follows = bool(re.search(r"^WRITE:", text, re.M)) and text.count("```") >= 2
    if follows:
        good += 1
        print(f"    ✓ {dt:.1f}s — works and follows the WRITE format")
    else:
        print(f"    ⚠ {dt:.1f}s — answers, but ignored the format: {text[:80]!r}")
    time.sleep(1)

print(f"\n{good}/{len(PROVIDERS)} providers are fully usable.")
