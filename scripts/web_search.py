"""Open-world search for the scout: one CLI, several key-free providers, JSON out.

Measured 2026-11-13 from this machine, all without an API key:

    https://api.marginalia.nu/public/search/<query>   HTTP 200, JSON, 9 KB
    https://hn.algolia.com/api/v1/search?query=<q>    HTTP 200, JSON
    https://r.jina.ai/<url>                           HTTP 200, markdown
    https://api.github.com/search/...                 HTTP 200, JSON

Tavily is the deep index ahead of those three. Measured live on the same day, in the same
script, one query apart:

    no key, X-Tavily-Access-Mode: keyless   -> answered 5 results once, then HTTP 429
                                              Too Many Requests minutes later
    TAVILY_API_KEY in the environment      -> 6 results, no error

So keyless is a bonus, not a dependency: it is rate-limited into a 429 within minutes, and a
scheduled hunter that leans on it would spend runs watching a 429. The key is what makes the
tool dependable, and it is read only from the environment, never from a file or a literal, so
rotating it is a secret update and not a code change.

Keys rotate as a pool, like every other rotating secret in this house. ``TAVILY_KEYS_JSON``
holds a JSON list (``TAVILY_API_KEY`` is the one-key form), and a 429, 432, 433, 401, 402 or
403 is read as "this key is spent", never as "the search found nothing": the next key answers
instead. Measured 2026-11-13: forcing one dead key ahead of a live one still returned results,
because the spent key is traded for the next rather than retried.

and the ones that do NOT work unattended:

    duckduckgo.com/html        -> bot challenge (captcha)
    searx.be?format=json       -> returns HTML, JSON disabled on that instance
    web search integration     -> HTTP 402, out of credit

So the scout gets the sources that actually answer. Keyed providers (Brave, Tavily,
Exa) are used automatically the moment their key appears in the environment - they are
better, but nothing here waits for them.

    python web_search.py "solana bounty platform" --limit 8
    python web_search.py "who is hiring rust" --provider hn
    python web_search.py "bounty" --provider all
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; bounty-scout/1.0)"
TIMEOUT = 20

# The key pool mirrors the house pattern for every other rotating secret.
TAVILY_KEYS_ENV = "TAVILY_KEYS_JSON"
# Statuses that mean "this key is spent", never "this query found nothing".
TAVILY_ROTATE_STATUS = {401, 402, 403, 429, 432, 433}


def _get(url, headers=None, timeout=TIMEOUT, attempts=3):
    """GET with bounded retries.

    Measured 2026-11-13: Marginalia's public API intermittently times out, and one lost read
    left the scout with only Hacker News. Retrying a read is a byte move, not a judgement.
    """
    last = None
    for attempt in range(max(1, attempts)):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, OSError) as error:
            last = error
            if attempt + 1 < attempts:
                time.sleep(0.8 * (attempt + 1))
    raise last


def marginalia(query, limit):
    """Independent web index, public JSON API, no key. Measured 200 on 2026-11-13.

    Measured again the same day: the first connection sometimes stalls, then answers in about
    a second. A short per-attempt timeout with retries costs seconds; the default 20 s cost a
    whole search slot for nothing.
    """
    url = "https://api.marginalia.nu/public/search/" + urllib.parse.quote(query)
    data = json.loads(_get(url, timeout=8, attempts=3))
    rows = []
    for item in (data.get("results") or [])[:limit]:
        rows.append({
            "title": item.get("title") or "",
            "url": item.get("url") or "",
            "snippet": (item.get("description") or item.get("snippet") or "")[:300],
            "source": "marginalia",
        })
    return rows


def hn(query, limit):
    """Hacker News via Algolia - finds 'who is hiring' threads and bounty posts."""
    url = ("https://hn.algolia.com/api/v1/search?query=" + urllib.parse.quote(query)
           + "&hitsPerPage=" + str(limit))
    data = json.loads(_get(url))
    rows = []
    for item in data.get("hits") or []:
        title = item.get("title") or item.get("story_title") or ""
        link = item.get("url") or ("https://news.ycombinator.com/item?id=" + str(item.get("objectID")))
        rows.append({
            "title": title,
            "url": link,
            "snippet": (item.get("comment_text") or item.get("story_text") or "")[:300],
            "source": "hn",
        })
    return rows


def wikipedia(query, limit):
    url = ("https://en.wikipedia.org/w/api.php?action=opensearch&search="
           + urllib.parse.quote(query) + "&limit=" + str(limit) + "&format=json")
    titles, urls = json.loads(_get(url))[1], json.loads(_get(url))[3]
    return [{"title": t, "url": u, "snippet": "", "source": "wikipedia"}
            for t, u in list(zip(titles, urls))[:limit]]


def brave(query, limit):
    key = os.environ.get("BRAVE_API_KEY")
    if not key:
        return []
    url = ("https://api.search.brave.com/res/v1/web/search?q="
           + urllib.parse.quote(query) + "&count=" + str(limit))
    data = json.loads(_get(url, {"X-Subscription-Token": key, "Accept": "application/json"}))
    return [{"title": r.get("title", ""), "url": r.get("url", ""),
             "snippet": r.get("description", "")[:300], "source": "brave"}
            for r in ((data.get("web") or {}).get("results") or [])[:limit]]


def tavily_keys():
    """Every Tavily key in the environment, in order, without duplicates.

    The house already runs key pools this way (``TOKENHARBOR_KEYS_JSON``, ``NVIDIA_KEYS_JSON``):
    one JSON list in one secret, so trading a spent key for a fresh one is a secret update and
    never a code change. ``TAVILY_API_KEY`` is accepted as the one-key form, because that is
    what a single-key deployment looks like and it must not require a JSON wrapper. No key at
    all is a working mode (keyless), not a configuration error.
    """
    keys = []
    raw = (os.environ.get(TAVILY_KEYS_ENV) or "").strip().lstrip("\ufeff")
    if raw:
        try:
            document = json.loads(raw)
        except json.JSONDecodeError:
            # A hand-pasted list is a fact about the operator, not a reason to refuse to search.
            document = [part for part in re.split(r"[\s,]+", raw) if part]
        if isinstance(document, dict):
            document = document.get("keys") or document.get("value") or []
        if isinstance(document, str):
            document = [document]
        if isinstance(document, list):
            keys.extend(str(key).strip() for key in document if str(key).strip())
    single = (os.environ.get("TAVILY_API_KEY") or "").strip()
    if single:
        keys.append(single)
    ordered, seen = [], set()
    for key in keys:
        if key not in seen:
            seen.add(key)
            ordered.append(key)
    return ordered


def _tavily_query(query, limit, key, include_domains=None, days=None):
    body = {"query": query, "max_results": limit}
    if include_domains:
        body["include_domains"] = [d.strip() for d in include_domains if d and d.strip()]
    if days is not None:
        body["days"] = int(days)
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if key:
        body["api_key"] = key
    else:
        headers["X-Tavily-Access-Mode"] = "keyless"
    payload = json.dumps(body).encode()
    request = urllib.request.Request("https://api.tavily.com/search", data=payload,
                                     headers=headers)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        data = json.loads(response.read().decode("utf-8", errors="replace"))
    return [{"title": r.get("title", ""), "url": r.get("url", ""),
             "snippet": (r.get("content") or "")[:300], "source": "tavily"}
            for r in (data.get("results") or [])[:limit]]


def tavily(query, limit, include_domains=None, days=None):
    """The deep index, rotating the key pool when a key is spent rather than wrong.

    A 429 means this key is out of rate, a 432/433 means its plan is spent, and a 401/403 means
    the key was revoked: none of those is a fact about the world the scout asked about, so each
    one is a reason to try the next key and not a reason to report an empty search. Only when
    the whole pool refuses does the error surface, and the chain then falls through to the
    key-free indexes.
    """
    keys = tavily_keys()
    if not keys:
        return _tavily_query(query, limit, None, include_domains=include_domains, days=days)
    last = None
    for index, key in enumerate(keys):
        try:
            return _tavily_query(query, limit, key, include_domains=include_domains, days=days)
        except urllib.error.HTTPError as error:
            last = error
            if error.code in TAVILY_ROTATE_STATUS:
                continue
            raise
        except (urllib.error.URLError, OSError) as error:
            # A transport failure is not proof the key is spent, but a pool exists to be used.
            last = error
    raise last


PROVIDERS = {"marginalia": marginalia, "hn": hn, "wikipedia": wikipedia,
             "brave": brave, "tavily": tavily}


def search(query, limit=8, provider="auto", include_domains=None, days=None):
    if provider == "auto":
        # Keyed first if present, then the key-free index. Never silently empty.
        order = []
        if os.environ.get("BRAVE_API_KEY"):
            order.append("brave")
        order.append("tavily")
        order += ["marginalia", "hn"]
    elif provider == "all":
        order = ["brave", "tavily", "marginalia", "hn", "wikipedia"]
    else:
        order = [provider]

    rows, errors, tried = [], [], []
    seen = set()
    for name in order:
        tried.append(name)
        try:
            if name == "tavily" and (include_domains or days is not None):
                found = PROVIDERS[name](query, limit, include_domains=include_domains, days=days)
            else:
                found = PROVIDERS[name](query, limit)
        except Exception as error:
            errors.append({"provider": name, "error": f"{type(error).__name__}: {error}"})
            continue
        for row in found:
            key = (row.get("url") or "").rstrip("/").lower()
            if not key or key in seen:
                continue
            seen.add(key)
            rows.append(row)
        # A fallback chain stops when one link holds. Measured 2026-11-13: `auto` walked every
        # provider even after a keyed Tavily answer, so a 3-second search became 31.7 seconds and
        # Cline's 30-second run_commands cap killed it - the scout then reported that search
        # "times out", which is the failure the brief's keyless warning was written about.
        if provider == "auto" and len(rows) >= limit:
            break
    return {"query": query, "provider": provider, "results": rows[:limit],
            "providers_tried": tried, "errors": errors}


def main():
    # Measured 2026-11-13: a snippet carrying non-cp1252 characters crashed the CLI on this
    # Windows console with UnicodeEncodeError, so the scout received a traceback instead of
    # results. A read must never break the tool that performs it.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--provider", default="auto", choices=sorted(PROVIDERS) + ["auto", "all"])
    parser.add_argument("--include-domains", default="",
                        help="Comma-separated domains for Tavily direct-link filtering")
    parser.add_argument("--days", type=int, default=None,
                        help="Optional recency window in days for Tavily searches")
    args = parser.parse_args()
    domains = [d.strip() for d in args.include_domains.split(",") if d.strip()] if args.include_domains else None
    result = search(args.query, args.limit, args.provider, include_domains=domains, days=args.days)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["results"] else 1


if __name__ == "__main__":
    sys.exit(main())
