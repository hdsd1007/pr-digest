"""pr-digest: read new pull requests of a repo, pick 5 a day, explain them in simple words, build the site.

  python digest.py fetch     --repo vllm --days 14       GitHub -> cache/ (read only, no LLM)
  python digest.py triage    --repo vllm --days 14       cache/ -> data/<repo>/triage.json, picks.json (no network)
  python digest.py summarize --repo vllm --model=<id> [--backup=<id>] [--limit 10]   picks -> data/<repo>/cards/ (LLM)
  python digest.py week      --repo vllm --model=<id> [--backup=<id>]   last full week -> data/<repo>/weeks/ (LLM)
  python digest.py build     --repo vllm                 data/ -> _site/index.html, locked (needs DIGEST_PASSWORD)
  python digest.py lock      --repo vllm                 data/<repo>/ -> vault/<repo>.enc (needs DIGEST_PASSWORD)
  python digest.py unlock    --repo vllm                 vault/<repo>.enc -> data/<repo>/ (needs DIGEST_PASSWORD)
"""
import argparse
import json
import random
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))  # our gh.py, llm.py, writer.py win over any installed package with that name
PASS_NAMED = 0.90  # step 3 pass mark: share of changes with a named area


def load_json(rel):
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def repo_cfg(name):
    cfg = load_json("config/repos.json")["repos"][name]
    cfg["name"] = name
    areas = load_json(cfg["areas"])
    cfg["area_list"], cfg["tree"] = areas["areas"], areas.get("tree", [])
    return cfg


def utc_now():
    return datetime.now(timezone.utc)


def since_iso(days):
    return (utc_now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def cache_dir(name):
    return ROOT / "cache" / name / "prs"


def data_dir(name):
    return ROOT / "data" / name


def clean_body(body):
    """The description without template comments and empty checklist lines."""
    body = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    return "\n".join(line for line in body.splitlines() if line.strip() and not re.match(r"\s*[-*] \[[ xX]\]", line))


# ---------- fetch ----------
def fetch_files(full, number):
    import gh
    files = []
    for page in (1, 2, 3):  # 300 files is enough to place a change
        batch = gh.get(f"/repos/{full}/pulls/{number}/files", {"per_page": 100, "page": page})
        files += [{"path": f["filename"], "add": f["additions"], "del": f["deletions"]} for f in batch]
        if len(batch) < 100:
            break
    return files


def pr_record(p, full):
    return {
        "number": p["number"], "title": p["title"], "author": p["user"]["login"],
        "merged_at": p["merged_at"], "url": p["html_url"],
        "labels": [lab["name"] for lab in p["labels"]],
        "body": (p["body"] or "")[:20000],
        "files": fetch_files(full, p["number"]),
    }


def load_pr(name, full, number):
    """One PR from the cache; fetched from GitHub when the cache does not have it (for example in Actions)."""
    path = cache_dir(name) / f"{number}.json"
    if not path.exists():
        import gh
        save_json(path, pr_record(gh.get(f"/repos/{full}/pulls/{number}"), full))
    return json.loads(path.read_text(encoding="utf-8"))


def cmd_fetch(args):
    import gh
    full = repo_cfg(args.repo)["repo"]
    since = since_iso(args.days)
    out = cache_dir(args.repo)
    out.mkdir(parents=True, exist_ok=True)
    print(f"fetch: {full}, merged since {since}" + ("" if gh.token() else "  (no GITHUB_TOKEN: 60 requests/hour)"))
    new = cached = 0
    page = 1
    while True:
        prs = gh.get(f"/repos/{full}/pulls",
                     {"state": "closed", "sort": "updated", "direction": "desc", "per_page": 100, "page": page})
        # Sorted by last update: a change merged after `since` was also updated after it, so stop at the first older one.
        older = [p for p in prs if p["updated_at"] < since]
        for p in prs:
            if p["updated_at"] < since or not p["merged_at"] or p["merged_at"] < since:
                continue
            path = out / f"{p['number']}.json"
            if path.exists():
                cached += 1
                continue
            save_json(path, pr_record(p, full))
            new += 1
            print(f"\r  {new} new, {cached} already cached (list page {page})", end="", flush=True)
        if older or len(prs) < 100:
            break
        page += 1
    print(f"\nfetch done: {new} new, {cached} already cached -> {out}")


# ---------- triage ----------
def title_tags(title):
    """Leading [Tag] blocks of a vLLM title, lower case: '[Bugfix][V1] Fix x' -> ['bugfix', 'v1']."""
    tags, rest = [], title.strip()
    while (m := re.match(r"\[([^\]]*)\]\s*", rest)):
        tags.append(m.group(1).strip().lower())
        rest = rest[m.end():]
    return tags


def area_of(path, areas):
    """Longest matching path prefix wins, so 'vllm/v1/core/sched/' beats 'vllm/v1/core/'."""
    best, best_len = "other", 0
    for a in areas:
        for pre in a["prefixes"]:
            if path.startswith(pre) and len(pre) > best_len:
                best, best_len = a["id"], len(pre)
    return best


def classify(pr, cfg):
    areas = cfg["area_list"]
    by_id = {a["id"]: a for a in areas}
    support = {a["id"] for a in areas if a.get("support")}
    tags = title_tags(pr["title"])
    weight = Counter()
    for f in pr["files"]:
        weight[area_of(f["path"], areas)] += f["add"] + f["del"] + 1
    # Tests and docs ride along with code changes; the code decides the area.
    code = Counter({k: v for k, v in weight.items() if k not in support and k != "other"})
    lane_tag = next((cfg["lane_tags"][t] for t in tags if t in cfg["lane_tags"]), None)
    if lane_tag:  # the author named the topic; files of a spec decode change often sit in other folders
        area = lane_tag
    elif code:
        area = code.most_common(1)[0][0]
    else:
        area = next((cfg["tag_areas"][t] for t in tags if t in cfg["tag_areas"]), None)
        area = area or (weight.most_common(1)[0][0] if weight else "other")
    lane = by_id.get(area, {}).get("lane")
    skip = pr["author"] in cfg["skip_authors"] or any(t in cfg["skip_tags"] for t in tags) or area in support
    rec = {
        "number": pr["number"], "title": pr["title"], "author": pr["author"], "merged_at": pr["merged_at"],
        "url": pr["url"], "tags": tags, "area": area, "lane": lane,
        "kind": "card" if lane and not skip else "line",
        "files": len(pr["files"]), "add": sum(f["add"] for f in pr["files"]), "del": sum(f["del"] for f in pr["files"]),
    }
    rec["score"] = score(rec, pr.get("body", ""), cfg["picks"]["tag_points"])
    return rec


def own_words(body):
    """Length of the description the author wrote (template text removed)."""
    return sum(len(line) for line in clean_body(body).splitlines())


def score(rec, body, tag_points):
    """How much a change teaches a learner. Rules only, no LLM."""
    s = sum(tag_points.get(t, 0) for t in rec["tags"])
    lines = rec["add"] + rec["del"]
    s += -1 if lines < 20 else 2 if lines <= 600 else 1 if lines <= 2000 else 0  # medium changes teach most
    s += 1 if own_words(body) > 200 else 0  # the author explained it
    return s


def pick_days(recs, cfg, existing=None, until=None):
    """Per finished day: best lane cards of that day, max N per lane; fill from the past days if the day is thin.
    Days already in `existing` keep their picks, so a card on the site never changes after its day is over."""
    p = cfg["picks"]
    until = until or utc_now().strftime("%Y-%m-%d")  # today is not over yet: no picks for it
    days = {d: list(v) for d, v in (existing or {}).items() if d < until}
    picked = {n for v in days.values() for n in v}
    cards = [r for r in recs if r["kind"] == "card"]
    ranked = lambda rs: sorted(rs, key=lambda r: (r["score"], r["merged_at"]), reverse=True)  # best, then newest
    for day in sorted({r["merged_at"][:10] for r in recs}):
        if day >= until or day in days:
            continue
        start = (datetime.fromisoformat(day) - timedelta(days=p["backfill_days"])).strftime("%Y-%m-%d")
        today = ranked([r for r in cards if r["merged_at"][:10] == day])
        past = ranked([r for r in cards if start <= r["merged_at"][:10] < day])
        chosen, per_lane = [], Counter()
        for r in today + past:
            if len(chosen) == p["per_day"]:
                break
            if r["number"] in picked or per_lane[r["lane"]] == p["max_per_lane"]:
                continue
            chosen.append(r)
            per_lane[r["lane"]] += 1
            picked.add(r["number"])
        days[day] = [r["number"] for r in chosen]
    return days


def report(recs, cfg, days):
    n = len(recs)
    names = {a["id"]: a["name"] for a in cfg["area_list"]}
    named = sum(r["area"] != "other" for r in recs)
    cards = [r for r in recs if r["kind"] == "card"]
    share = named / n if n else 0
    print(f"\ntriage: {cfg['repo']}, last {days} days")
    print(f"  changes merged:  {n}  ({n / days:.1f} a day)")
    print(f"  named area:      {share:.1%}  (pass mark {PASS_NAMED:.0%}: {'PASS' if share >= PASS_NAMED else 'FAIL'})")
    print(f"  cards (lanes):   {len(cards)}  ({len(cards) / days:.1f} a day)   one-line: {n - len(cards)}")

    print("\nper day (UTC)        all  cards")
    per_day = Counter(r["merged_at"][:10] for r in recs)
    card_day = Counter(r["merged_at"][:10] for r in cards)
    for day in sorted(per_day):
        print(f"  {day}        {per_day[day]:4}  {card_day[day]:5}")

    print("\nby lane              cards")
    for lane, label in cfg["lanes"].items():
        print(f"  {label:22} {sum(r['lane'] == lane for r in cards):5}")

    print("\nby area              lane   all  cards")
    for area, count in Counter(r["area"] for r in recs).most_common():
        lane = next((a.get("lane") for a in cfg["area_list"] if a["id"] == area), None) or "-"
        print(f"  {names.get(area, area):26} {lane:5} {count:4}  {sum(r['area'] == area for r in cards):5}")

    other_dirs = Counter()
    for r in recs:
        path = cache_dir(cfg["name"]) / f"{r['number']}.json"
        if r["area"] == "other" and path.exists():
            for f in json.loads(path.read_text(encoding="utf-8"))["files"]:
                other_dirs["/".join(f["path"].split("/")[:2])] += 1
    if other_dirs:
        print("\nfolders in changes with no area (top 15)")
        for d, c in other_dirs.most_common(15):
            print(f"  {c:4}  {d}")

    print("\nsample for a hand check (20, fixed seed)")
    for r in random.Random(0).sample(recs, min(20, n)):
        print(f"  #{r['number']:<6} {r['area']:9} {r['lane'] or '-':5} {r['kind']:5} {r['title'][:70]}")


def report_picks(days, recs):
    by_num = {r["number"]: r for r in recs}
    print("\ndaily picks, last 3 days (score, lane, merged day, title)")
    for day in sorted(days)[-3:]:
        print(f"  {day}")
        for num in days[day]:
            r = by_num.get(num)
            if not r:
                continue
            note = "" if r["merged_at"][:10] == day else "  (from an earlier day)"
            print(f"    {r['score']:3}  {r['lane']:4}  #{num:<6} {r['title'][:66]}{note}")


def cmd_triage(args):
    cfg = repo_cfg(args.repo)
    since = since_iso(args.days)
    prs = [json.loads(p.read_text(encoding="utf-8")) for p in cache_dir(args.repo).glob("*.json")]
    window = sorted((classify(pr, cfg) for pr in prs if pr["merged_at"] >= since), key=lambda r: r["merged_at"])
    if not window:
        raise SystemExit("triage: no cached changes in this window. Run fetch first.")
    # triage.json is a rolling record: Actions starts with an empty cache and fetches only the last days.
    out = data_dir(args.repo) / "triage.json"
    keep_from = since_iso(cfg["keep_days"])
    merged = {r["number"]: r for r in (json.loads(out.read_text(encoding="utf-8")) if out.exists() else [])}
    merged.update({r["number"]: r for r in window})
    recs = sorted((r for r in merged.values() if r["merged_at"] >= keep_from), key=lambda r: r["merged_at"])
    save_json(out, recs)
    picks_path = data_dir(args.repo) / "picks.json"
    existing = json.loads(picks_path.read_text(encoding="utf-8")) if picks_path.exists() else {}
    days = pick_days(recs, cfg, existing)
    save_json(picks_path, {d: v for d, v in days.items() if d >= keep_from[:10]})
    report(window, cfg, args.days)
    report_picks(days, recs)
    print(f"\nwritten: {out} ({len(recs)} changes kept) and picks.json")


# ---------- lock ----------
def vault_file(name):
    return ROOT / "vault" / f"{name}.enc"


def cmd_lock(args):
    import vault
    src = data_dir(args.repo)
    if not src.exists():
        raise SystemExit(f"lock: {src} does not exist.")
    vault.lock_dir(src, vault_file(args.repo), vault.password())
    print(f"lock: {src} -> {vault_file(args.repo)}")


def cmd_unlock(args):
    import vault
    if not vault_file(args.repo).exists():
        print(f"unlock: no {vault_file(args.repo)} yet, starting with empty data")
        return
    n = vault.unlock_dir(vault_file(args.repo), data_dir(args.repo), vault.password())
    print(f"unlock: {n} files -> {data_dir(args.repo)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, days=None, model=False):
        p = sub.add_parser(name)
        p.add_argument("--repo", default="vllm")
        if days:
            p.add_argument("--days", type=int, default=days)
        if model:  # no default on purpose: every LLM command names its model
            p.add_argument("--model", required=True)
            p.add_argument("--backup", default=None)
        p.set_defaults(fn=fn)
        return p

    def lazy(module, fn):
        return lambda args: getattr(__import__(module), fn)(args)

    add("fetch", cmd_fetch, days=14)
    add("triage", cmd_triage, days=14)
    add("summarize", lazy("writer", "cmd_summarize"), model=True).add_argument("--limit", type=int, default=10)
    add("week", lazy("writer", "cmd_week"), model=True).add_argument("--force", action="store_true")
    add("build", lazy("site_build", "cmd_build"))
    add("lock", cmd_lock)
    add("unlock", cmd_unlock)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
