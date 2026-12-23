"""Build the site: site/index.html + all data, locked with DIGEST_PASSWORD, in one file _site/index.html. No network."""
import json
from collections import Counter, defaultdict
from datetime import timedelta

import vault
from digest import ROOT, data_dir, load_json, repo_cfg, utc_now

IST = timedelta(hours=5, minutes=30)  # India has no summer time


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def card_view(rec, cards_dir):
    """What the site shows for one pick: the triage facts plus the model card when it exists."""
    saved = read_json(cards_dir / f"{rec['number']}.json", None)
    view = {k: rec[k] for k in ("number", "title", "url", "lane", "area", "files", "add", "del", "merged_at")}
    view["pending"] = saved is None
    if saved:
        view.update(saved["card"])
        view["orig_title"] = rec["title"]
        view["checked"] = saved["checked"]
        view["model"] = saved["model"]
    return view


def cmd_build(args):
    cfg = repo_cfg(args.repo)
    base = data_dir(args.repo)
    recs = read_json(base / "triage.json", [])
    picks = read_json(base / "picks.json", {})
    by_num = {r["number"]: r for r in recs}
    names = {a["id"]: a["name"] for a in cfg["area_list"]}

    by_day = defaultdict(list)
    for r in recs:
        by_day[r["merged_at"][:10]].append(r)
    days = []
    site = load_json("config/repos.json")["site"]
    for day in sorted(by_day, reverse=True)[:site["show_days"]]:
        day_recs = by_day[day]
        picked = [n for n in picks.get(day, []) if n in by_num]
        more = [{k: r[k] for k in ("number", "title", "url", "lane", "area")}
                for r in day_recs if r["kind"] == "card" and r["number"] not in picked]
        other = defaultdict(list)
        for r in day_recs:
            if r["kind"] == "line":
                other[names.get(r["area"], "Other")].append({"title": r["title"], "url": r["url"]})
        days.append({
            "day": day, "total": len(day_recs),
            "picks": [card_view(by_num[n], base / "cards") for n in picked],
            "more": more,
            "other": [{"area": a, "n": len(v), "lines": v[:3]} for a, v in sorted(other.items(), key=lambda x: -len(x[1]))],
        })

    last7 = sorted(by_day)[-7:]
    count = Counter((r["area"], r["merged_at"][:10]) for r in recs)
    areas = {a["id"]: {"name": a["name"], "lane": a["lane"], "text": a.get("text", ""), "paper": a.get("paper", ""),
                       "files": a["prefixes"][:3], "spark": [count[(a["id"], d)] for d in last7]}
             for a in cfg["area_list"]}

    weeks = sorted((base / "weeks").glob("*.json"), reverse=True) if (base / "weeks").exists() else []
    now = utc_now()
    data = {
        "generated": now.strftime("%Y-%m-%d %H:%M UTC") + " \u00b7 " + (now + IST).strftime("%H:%M IST"),
        "repo": cfg["repo"], "lanes": cfg["lanes"], "areas": areas, "tree": cfg["tree"],
        "glossary": load_json("config/glossary.json"),
        "days": days,
        "weeks": [read_json(w, None) for w in weeks],  # newest first
    }
    plain = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sealed = vault.seal_page(plain, vault.password(), site["salt"])
    blob = json.dumps(sealed)  # base64 only: nothing in it can close the <script> block
    page = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    if page.count("__DATA__") != 1:
        raise SystemExit("build: site/index.html must hold __DATA__ exactly once")
    out = ROOT / "_site"
    out.mkdir(exist_ok=True)
    (out / "index.html").write_text(page.replace("__DATA__", blob), encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    cards = sum(not p["pending"] for d in days for p in d["picks"])
    print(f"build: {len(days)} days, {cards} written cards, {len(weeks)} week pages"
          f" -> {out / 'index.html'} (locked, {len(blob) // 1024} KB of data)")
