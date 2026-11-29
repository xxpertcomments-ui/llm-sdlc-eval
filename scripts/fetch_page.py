"""Read any page as text the scout can reason over. No key, no browser.

Measured 2026-11-13 from this machine: ``https://r.jina.ai/<url>`` returns clean markdown
with HTTP 200 and no API key. When it is unavailable the raw page is fetched and stripped,
so a platform that blocks the reader is still readable, just noisier.

    python fetch_page.py https://example.com
    python fetch_page.py https://platform.example/bounties --max-chars 40000
"""
import argparse
import json
import re
import sys
import urllib.request

UA = "Mozilla/5.0 (compatible; bounty-scout/1.0)"
TIMEOUT = 30


def _read(url, timeout=TIMEOUT):
    request = urllib.request.Request(url, headers={"User-Agent": UA,
                                                   "Accept": "text/plain,text/html,*/*"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read().decode("utf-8", errors="replace")


def strip_html(html):
    html = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?is)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    text = (html.replace("&nbsp;", " ").replace("&amp;", "&")
                .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"'))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()


def fetch(url, max_chars=20000):
    attempts = []
    try:
        status, body = _read("https://r.jina.ai/" + url)
        if status == 200 and body.strip():
            text, via = body, "jina-reader"
        else:
            attempts.append({"via": "jina-reader", "status": status, "chars": len(body)})
            text, via = None, None
    except Exception as error:
        attempts.append({"via": "jina-reader", "error": f"{type(error).__name__}: {error}"})
        text, via = None, None

    if text is None:
        status, body = _read(url)
        text, via = strip_html(body), f"raw-html (HTTP {status})"

    truncated = len(text) > max_chars
    return {"url": url, "via": via, "chars": len(text), "truncated": truncated,
            "attempts": attempts, "text": text[:max_chars]}


def main():
    # Same measured failure as web_search.py: a page carrying non-cp1252 characters crashed
    # the CLI on this Windows console, so the scout received a traceback instead of the page.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--max-chars", type=int, default=20000)
    args = parser.parse_args()
    try:
        result = fetch(args.url, args.max_chars)
    except Exception as error:
        print(json.dumps({"url": args.url, "error": f"{type(error).__name__}: {error}"}))
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
