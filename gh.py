"""Read-only GitHub REST calls, standard library only."""
import functools
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import envfile

API = "https://api.github.com"


@functools.cache
def token():
    """GITHUB_TOKEN from the environment (Actions) or from .env (local runs). Never printed."""
    return envfile.get("GITHUB_TOKEN")


def get(path, params=None):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "pr-digest"}
    if token():
        headers["Authorization"] = "Bearer " + token()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429) and e.headers.get("x-ratelimit-remaining") == "0":
                wait = max(0, int(e.headers.get("x-ratelimit-reset", "0")) - int(time.time()))
                hint = "" if token() else " Add GITHUB_TOKEN to .env (no token: 60 requests per hour)."
                raise SystemExit(f"\nGitHub rate limit reached. It resets in {wait // 60 + 1} min.{hint}")
            if e.code >= 500 and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            # A slow GitHub reply raises TimeoutError, not URLError: retry it too.
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise
