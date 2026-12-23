"""The LLM steps: one card per picked PR (with read-only tools) and the weekly page."""
import base64
import json
import re
import urllib.parse
from datetime import timedelta

import gh
import llm
from digest import ROOT, area_of, clean_body, data_dir, load_json, load_pr, repo_cfg, save_json, utc_now

MAX_TOOL_CALLS = 2
TEXT_FIELDS = ("title", "what", "why", "effect", "paper")

TOOLS = [
    {"type": "function", "function": {
        "name": "get_issue",
        "description": "Read a vLLM issue or pull request by number: its title and the start of its text.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"]}}},
    {"type": "function", "function": {
        "name": "get_file",
        "description": "Read the start of one file of the vLLM repository (main branch).",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "get_review_comments",
        "description": "Read the discussion comments of this pull request.",
        "parameters": {"type": "object", "properties": {}}}},
]


def system_prompt(name):
    rules = load_json("config/ste_rules.json")
    text = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    subs = {"max_words": str(rules["max_words"]), "banned": ", ".join(rules["banned"]),
            "glossary": ", ".join(sorted(load_json("config/glossary.json")))}
    for k, v in subs.items():
        text = text.replace("{" + k + "}", v)
    return text


def run_tool(name, args, full, number):
    """Read-only GitHub lookups for the model. A failed lookup returns an error text, never stops the card."""
    try:
        if name == "get_issue":
            n = int(args["number"])
            issue = gh.get(f"/repos/{full}/issues/{n}")
            return f"#{n} {issue['title']}\n{clean_body(issue.get('body'))[:4000]}"
        if name == "get_file":
            path = str(args["path"]).lstrip("/")
            if ".." in path:
                return "error: bad path"
            f = gh.get(f"/repos/{full}/contents/{urllib.parse.quote(path)}")
            if not isinstance(f, dict) or f.get("encoding") != "base64":
                return "error: not a file"
            return base64.b64decode(f["content"]).decode("utf-8", "replace")[:6000]
        if name == "get_review_comments":
            comments = gh.get(f"/repos/{full}/issues/{number}/comments", {"per_page": 30})
            text = "\n---\n".join(f"{c['user']['login']}: {(c['body'] or '')[:800]}"
                                  for c in comments if not c["user"]["login"].endswith("[bot]"))
            return text[:5000] or "(no comments)"
    except Exception as e:  # noqa: BLE001 - any lookup error becomes a text for the model
        return f"error: {type(e).__name__}"
    return "error: unknown tool"


def ask(cfg_llm, models, messages, tools, full=None, number=None):
    """Run the tool loop on the first model that answers. Returns (reply text, model, tool calls, conversation)."""
    for model in models:
        msgs, used = list(messages), 0
        try:
            while True:
                allow = tools if tools and used < MAX_TOOL_CALLS and not model.startswith("gemma") else None
                msg = llm.chat(cfg_llm, model, msgs, allow)
                tool_calls = msg.get("tool_calls") or []
                if not (allow and tool_calls):
                    return msg.get("content") or "", model, used, msgs + [msg]
                msgs.append(msg)  # sent back as it came: Gemini needs its own tool-call fields again
                for tc in tool_calls:
                    used += 1
                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    result = (run_tool(tc["function"]["name"], args, full, number) if used <= MAX_TOOL_CALLS
                              else "error: tool limit reached, answer now")
                    msgs.append({"role": "tool", "tool_call_id": tc.get("id", "call"), "content": result})
        except llm.Unavailable as e:
            print(f"    {e}")
    raise llm.Unavailable("no model answered")


def sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def check(card, paths):
    """Problems in a card: missing fields, long sentences, banned words, files that are not in the PR."""
    rules = load_json("config/ste_rules.json")
    problems = []
    for f in TEXT_FIELDS:
        if not isinstance(card.get(f), str) or not card[f].strip():
            problems.append(f"field '{f}' is missing or empty")
    if len(str(card.get("title", "")).split()) > rules["title_max_words"]:
        problems.append(f"title has more than {rules['title_max_words']} words")
    read_next = card.get("read_next")
    if not isinstance(read_next, list) or not read_next:
        problems.append("read_next must be a list with 1 or 2 file paths")
    else:
        bad = [p for p in read_next if p not in paths]
        if bad:
            problems.append(f"read_next has paths that are not in the changed files: {bad}")
    for f in ("what", "why", "effect"):
        text = card.get(f) if isinstance(card.get(f), str) else ""
        for s in sentences(text):
            if len(s.split()) > rules["max_words"]:
                problems.append(f"{f}: a sentence has {len(s.split())} words (max {rules['max_words']}): \"{s[:60]}...\"")
        for word, use in rules["banned"].items():
            if re.search(r"\b" + re.escape(word.rstrip("e")) + r"\w*", text, re.I):
                problems.append(f"{f}: do not use '{word}', use '{use}'")
    return problems


def pr_input(pr, rec, cfg, full):
    """The text the model reads: PR facts, area context, description, file list and the biggest code changes."""
    areas = {a["id"]: a for a in cfg["area_list"]}
    area = areas.get(rec["area"], {"name": rec["area"], "text": "", "paper": ""})
    support = {a["id"] for a in cfg["area_list"] if a.get("support")}
    patches = gh.get(f"/repos/{full}/pulls/{pr['number']}/files", {"per_page": 100})
    code = sorted((f for f in patches if f.get("patch") and area_of(f["filename"], cfg["area_list"]) not in support),
                  key=lambda f: -(f["additions"] + f["deletions"]))[:3]
    lines = [
        f"Pull request #{pr['number']}: {pr['title']}",
        f"Lane: {cfg['lanes'].get(rec['lane'], '-')}. Area: {area['name']}. {area['text']}",
        f"Paper hint for this area: {area['paper']}",
        f"Merged {pr['merged_at'][:10]}. Size: {rec['files']} files, +{rec['add']} -{rec['del']} lines.",
        "",
        "Author's description (trimmed):",
        clean_body(pr["body"])[:6000] or "(empty)",
        "",
        "Changed files:",
        *[f"  {f['path']}  +{f['add']} -{f['del']}" for f in pr["files"][:40]],
        "",
        "Code changes of the biggest files (trimmed):",
        *[f"--- {f['filename']}\n{f['patch'][:3500]}" for f in code],
    ]
    return "\n".join(lines)


def write_card(rec, cfg, cfg_llm, models):
    full = cfg["repo"]
    pr = load_pr(cfg["name"], full, rec["number"])
    paths = {f["path"] for f in pr["files"]}
    messages = [{"role": "system", "content": system_prompt("pr_summary")},
                {"role": "user", "content": pr_input(pr, rec, cfg, full)}]
    text, model, used, convo = ask(cfg_llm, models, messages, TOOLS, full, rec["number"])
    try:
        card = llm.parse_json(text)
        problems = check(card, paths)
    except ValueError as e:
        card, problems = None, [f"the reply was not one JSON object ({e})"]
    if problems:  # one retry on the same model, with the exact problems
        fix = convo + [{"role": "user", "content": "Your reply has these problems:\n- " + "\n- ".join(problems)
                        + "\nReply again with the full corrected JSON object only."}]
        text2, _, _, _ = ask(cfg_llm, [model], fix, None)
        try:
            card2 = llm.parse_json(text2)
            problems2 = check(card2, paths)
            if card is None or len(problems2) <= len(problems):
                card, problems = card2, problems2
        except ValueError:
            pass
    if card is None:
        return None
    card = {k: card.get(k) for k in (*TEXT_FIELDS, "read_next", "good_first_read", "new_terms")}
    card["read_next"] = [p for p in (card["read_next"] or []) if p in paths]
    card["new_terms"] = [t for t in (card["new_terms"] or []) if isinstance(t, dict) and t.get("term")]
    return {**rec, "card": card, "checked": not problems, "problems": problems,
            "model": model, "tool_calls": used, "made": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")}


def cmd_summarize(args):
    cfg = repo_cfg(args.repo)
    cfg_llm = load_json("config/repos.json")["llm"]
    models = [args.model] + ([args.backup] if args.backup else [])
    base = data_dir(args.repo)
    recs = {r["number"]: r for r in json.loads((base / "triage.json").read_text(encoding="utf-8"))}
    picks = json.loads((base / "picks.json").read_text(encoding="utf-8"))
    cards_dir = base / "cards"
    todo = [n for day in sorted(picks, reverse=True) for n in picks[day]
            if n in recs and not (cards_dir / f"{n}.json").exists()][:args.limit]  # newest days first
    print(f"summarize: {len(todo)} cards to write, models {models}")
    terms_path = base / "new_terms.json"
    new_terms = json.loads(terms_path.read_text(encoding="utf-8")) if terms_path.exists() else {}
    written = 0
    for i, n in enumerate(todo, 1):
        print(f"  [{i}/{len(todo)}] #{n} {recs[n]['title'][:60]}")
        try:
            out = write_card(recs[n], cfg, cfg_llm, models)
        except llm.Unavailable as e:
            print(f"  stopped: {e}. The rest waits for the next run.")
            break
        if out is None:
            print("    no usable reply; it is tried again next run")
            continue
        save_json(cards_dir / f"{n}.json", out)
        written += 1
        for t in out["card"]["new_terms"]:
            new_terms.setdefault(t["term"].lower(), {"meaning": t.get("meaning", ""), "first_pr": n})
        flag = "ok" if out["checked"] else f"{len(out['problems'])} problems left"
        print(f"    {out['model']}, {out['tool_calls']} tool calls, check: {flag}")
    save_json(terms_path, new_terms)
    print(f"summarize done: {written} written, {llm.calls} LLM requests this run")


# ---------- week ----------
def lane_of_text(text, keywords):
    t = text.lower()
    return next((lane for lane, words in keywords.items() if any(re.search(r"\b" + re.escape(w), t) for w in words)), None)


def cmd_week(args):
    cfg = repo_cfg(args.repo)
    cfg_llm = load_json("config/repos.json")["llm"]
    today = utc_now().date()
    monday = today - timedelta(days=today.weekday() + 7)  # the last full week, Monday to Sunday
    sunday = monday + timedelta(days=6)
    year, week, _ = monday.isocalendar()
    out = data_dir(args.repo) / "weeks" / f"{year}-W{week:02d}.json"
    if out.exists() and not args.force:
        print(f"week: {out.name} already exists")
        return
    recs = [r for r in json.loads((data_dir(args.repo) / "triage.json").read_text(encoding="utf-8"))
            if monday.isoformat() <= r["merged_at"][:10] <= sunday.isoformat()]
    if not recs:
        print(f"week: no changes saved for {monday} to {sunday}")
        return
    cards_dir = data_dir(args.repo) / "cards"
    lane_recs = {lane: [r for r in recs if r["kind"] == "card" and r["lane"] == lane] for lane in cfg["lanes"]}

    full = cfg["repo"]
    found = gh.get("/search/issues", {"q": f"repo:{full} is:issue RFC in:title created:{monday}..{sunday}", "per_page": 10})
    rfcs = [i for i in found["items"] if "rfc" in i["title"].lower()][:3]
    gfi = gh.get("/search/issues", {"q": f'repo:{full} is:issue is:open label:"good first issue"',
                                    "sort": "updated", "order": "desc", "per_page": 10})["items"]

    parts = [f"Week {monday} to {sunday}. {len(recs)} pull requests merged."]
    for lane, label in cfg["lanes"].items():
        parts.append(f"\nLane id '{lane}' ({label}): {len(lane_recs[lane])} pull requests")
        for r in lane_recs[lane][:60]:
            parts.append(f"- {r['title']}")
            card_path = cards_dir / f"{r['number']}.json"
            if card_path.exists():
                parts.append(f"  summary: {json.loads(card_path.read_text(encoding='utf-8'))['card']['what']}")
    for i in rfcs:
        parts.append(f"\nRFC issue {i['number']}: {i['title']}\n{clean_body(i.get('body'))[:3000]}")
    messages = [{"role": "system", "content": system_prompt("weekly")}, {"role": "user", "content": "\n".join(parts)}]
    models = [args.model] + ([args.backup] if args.backup else [])
    text, model, _, _ = ask(cfg_llm, models, messages, None)
    reply = llm.parse_json(text)

    lanes_text = reply.get("lanes") or {}
    rfc_text = reply.get("rfcs") or {}
    save_json(out, {
        "id": f"{year}-W{week:02d}", "from": monday.isoformat(), "to": sunday.isoformat(),
        "total": len(recs), "lanes": {lane: len(v) for lane, v in lane_recs.items()},
        "themes": {lane: [str(b) for b in lanes_text.get(lane, [])][:3] for lane in cfg["lanes"]},
        "rfcs": [{"number": i["number"], "title": i["title"], "url": i["html_url"], "state": i["state"],
                  "text": str(rfc_text.get(str(i["number"]), ""))} for i in rfcs],
        "gfi": [{"number": i["number"], "title": i["title"], "url": i["html_url"],
                 "lane": lane_of_text(i["title"], cfg["lane_keywords"])} for i in gfi],
        "model": model,
    })
    print(f"week: {out.name} written with {model}, {llm.calls} LLM requests")
