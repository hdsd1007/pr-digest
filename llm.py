"""Chat calls to an OpenAI-style endpoint (the Gemini API), standard library only."""
import json
import re
import time
import urllib.error
import urllib.request

import envfile


class Unavailable(Exception):
    """Quota used up, call budget used up, or the model is down: try the next model or stop the run."""


calls = 0          # requests sent in this run (failed ones count too, like the provider counts them)
_last_call = {}    # model -> time of its last request


def key(env):
    """API key from the environment (Actions) or from .env (local runs). Never printed."""
    value = envfile.get(env)
    if not value:
        raise SystemExit(f"{env} is not set (environment or .env).")
    return value


def _no_system(messages):
    """Gemma on the Gemini API takes no system role: put it in front of the first user message."""
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    rest = [dict(m) for m in messages if m["role"] != "system"]
    if system and rest:
        rest[0]["content"] = system + "\n\n" + rest[0]["content"]
    return rest


def chat(cfg, model, messages, tools=None):
    """One request. Returns the reply message dict (may hold tool_calls)."""
    global calls
    if model.startswith("gemma"):
        messages, tools = _no_system(messages), None
    body = {"model": model, "messages": messages}
    if tools:
        body["tools"] = tools
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": "Bearer " + key(cfg["key_env"]), "Content-Type": "application/json"},
    )
    quota_waits = 0
    for attempt in range(4):
        if calls >= cfg["max_calls_per_run"]:
            raise Unavailable(f"call budget for this run ({cfg['max_calls_per_run']}) is used up")
        wait = _last_call.get(model, 0) + cfg["seconds_between_calls"].get(model, 5) - time.time()
        if wait > 0:
            time.sleep(wait)  # stay under the free requests-per-minute limit
        _last_call[model] = time.time()
        calls += 1
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.load(r)["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode("utf-8", "replace")
            if e.code == 429 and quota_waits == 0:
                quota_waits += 1  # a per-minute limit clears in a minute; a daily one does not
                time.sleep(60)
                continue
            if e.code == 429:
                raise Unavailable(f"{model}: free quota used up (429)")
            if e.code >= 500 and attempt < 2:
                time.sleep(15 * (attempt + 1))
                continue
            if e.code >= 500:
                raise Unavailable(f"{model}: server error {e.code}")
            raise SystemExit(f"{model}: HTTP {e.code}: {detail}")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt < 2:
                time.sleep(15)
                continue
            raise Unavailable(f"{model}: network error {type(e).__name__}")
    raise Unavailable(f"{model}: no answer after retries")


def parse_json(text):
    """The JSON object in a reply, also when the model wraps it in ``` fences."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("no JSON object in the reply")
    return json.loads(m.group(0))
