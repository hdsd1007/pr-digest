"""Offline checks of the rules (no network, no .env). Run: python selftest.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import digest  # noqa: E402

cfg = digest.repo_cfg("vllm")
areas = cfg["area_list"]


def pr(title, files, author="someone"):
    return {"number": 1, "title": title, "author": author, "merged_at": "2026-12-20T10:00:00Z", "url": "",
            "files": [{"path": p, "add": a, "del": d} for p, a, d in files]}


def check(name, got, want):
    print(("ok   " if got == want else "FAIL ") + f"{name}: {got!r}" + ("" if got == want else f" (want {want!r})"))
    return got == want


results = [
    check("tags", digest.title_tags("[Bugfix][V1] Fix the cache"), ["bugfix", "v1"]),
    check("no tags", digest.title_tags("Fix [x] later"), []),
    check("longest prefix", digest.area_of("vllm/v1/core/sched/scheduler.py", areas), "sched"),
    check("parent prefix", digest.area_of("vllm/v1/core/block_pool.py", areas), "kv"),
    check("config beats engine", digest.area_of("vllm/engine/arg_utils.py", areas), "config"),
    check("unknown path", digest.area_of("odd/place.py", areas), "other"),
]

r = digest.classify(pr("[Spec Decode] Faster EAGLE", [("vllm/v1/spec_decode/eagle.py", 50, 10), ("tests/v1/test_eagle.py", 300, 0)]), cfg)
results.append(check("code beats bigger tests", (r["area"], r["lane"], r["kind"]), ("spec", "spec", "card")))

r = digest.classify(pr("[Doc] New guide", [("docs/guide.md", 100, 0)]), cfg)
results.append(check("docs only", (r["area"], r["kind"]), ("docs", "line")))

r = digest.classify(pr("Bump torch", [("vllm/v1/core/sched/scheduler.py", 1, 1)], author="dependabot[bot]"), cfg)
results.append(check("bot is one line", r["kind"], "line"))

r = digest.classify(pr("[Spec Decode] Move file", [("odd/place.py", 5, 5)]), cfg)
results.append(check("tag fallback", (r["area"], r["kind"]), ("spec", "card")))

r = digest.classify(pr("[Perf][Spec Decode] Faster verify", [("vllm/v1/attention/backends/x.py", 300, 10)]), cfg)
results.append(check("lane tag beats folders", (r["area"], r["lane"]), ("spec", "spec")))

r = digest.classify(pr("[Model] Add a model", [("vllm/model_executor/models/new.py", 400, 0)]), cfg)
results.append(check("outside lanes", (r["area"], r["lane"], r["kind"]), ("models", None, "line")))

results.append(check("template is not own words", digest.own_words("<!-- fill this -->\n- [ ] tests added\n"), 0))

# Picks: 3 lane cards on day 2 (two in lane kv), 4 on day 1. Max 2 per lane, 5 per day, backfill from day 1.
def card(num, lane, score, day):
    return {"number": num, "lane": lane, "kind": "card", "score": score, "merged_at": f"2026-12-{day}T10:00:00Z"}
recs = [card(1, "kv", 5, 20), card(2, "kv", 4, 20), card(3, "spec", 1, 20), card(4, "dist", 2, 20),
        card(5, "kv", 9, 21), card(6, "kv", 8, 21), card(7, "kv", 7, 21)]
days = digest.pick_days(recs, cfg, until="2026-12-22")
results.append(check("day 1 picks", days["2026-12-20"], [1, 2, 4, 3]))
results.append(check("day 2: lane cap, then backfill", days["2026-12-21"], [5, 6]))
days = digest.pick_days(recs, cfg, until="2026-12-21")
results.append(check("unfinished day gets no picks", sorted(days), ["2026-12-20"]))
days = digest.pick_days(recs, cfg, existing={"2026-12-20": [9]}, until="2026-12-22")
results.append(check("finished day keeps its picks", (days["2026-12-20"], days["2026-12-21"]), ([9], [5, 6, 4, 3])))

# Card checks and reply parsing (writer.py, llm.py): no network, no key.
import llm
import writer

good = {"title": "Faster draft step", "what": "The draft step now runs in a CUDA graph.",
        "why": "Many small GPU jobs added time.", "effect": "Tokens come out faster.",
        "paper": "Not in the paper. Added later.", "read_next": ["vllm/v1/spec_decode/eagle.py"]}
paths = {"vllm/v1/spec_decode/eagle.py"}
results.append(check("good card has no problems", writer.check(good, paths), []))
long_s = " ".join(["word"] * 30) + "."
bad = dict(good, what=long_s, why="We leverage the cache.", read_next=["not/in/pr.py"], effect="")
problems = writer.check(bad, paths)
results.append(check("bad card: 4 problems found", len(problems), 4))
results.append(check("json inside fences", llm.parse_json('```json\n{"a": 1}\n```'), {"a": 1}))
merged = llm._no_system([{"role": "system", "content": "S"}, {"role": "user", "content": "U"}])
results.append(check("gemma gets no system role", merged, [{"role": "user", "content": "S\n\nU"}]))
results.append(check("prompt has no open placeholders", "{glossary}" in writer.system_prompt("pr_summary")
                     or "{banned}" in writer.system_prompt("weekly"), False))
results.append(check("lane of an issue title", writer.lane_of_text("Add a test for the EAGLE proposer", cfg["lane_keywords"]), "spec"))

# Lock: a made-up test password, a temp folder; never the real password or data.
import base64
import tempfile

import vault

with tempfile.TemporaryDirectory() as tmp:
    src, enc, out = Path(tmp, "data"), Path(tmp, "v.enc"), Path(tmp, "back")
    (src / "cards").mkdir(parents=True)
    (src / "cards" / "1.json").write_text('{"card": "secret summary"}', encoding="utf-8")
    vault.lock_dir(src, enc, "test-password-only")
    results.append(check("locked file hides the text", b"secret summary" in enc.read_bytes(), False))
    vault.unlock_dir(enc, out, "test-password-only")
    results.append(check("unlock gives the same file", (out / "cards" / "1.json").read_text(encoding="utf-8"), '{"card": "secret summary"}'))
    try:
        vault.unlock_dir(enc, out, "wrong-password")
        wrong = "opened"
    except SystemExit:
        wrong = "refused"
    results.append(check("wrong password is refused", wrong, "refused"))
sealed = vault.seal_page(b'{"a":1}', "test-password-only", base64.b64encode(b"0123456789abcdef").decode())
key = vault.derive("test-password-only", b"0123456789abcdef")
plain = vault.unseal(key, base64.b64decode(sealed["nonce"]), base64.b64decode(sealed["ct"]))
results.append(check("sealed page opens with the key", plain, b'{"a":1}'))

print(f"\n{sum(results)} of {len(results)} passed")
raise SystemExit(0 if all(results) else 1)
