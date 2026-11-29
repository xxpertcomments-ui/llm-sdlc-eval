"""TokenRouter client and local OpenAI-compatible gateway for DeepSeek V4.1 Flash.

Uses a single sticky primary API key for long-horizon sessions (only switching to
backup keys on auth/throttle/network failure) and enforces maximum thinking effort
(``reasoning_effort="max"``, ``chat_template_kwargs={"enable_thinking": True}``).
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
from typing import Callable, List, Optional, Tuple
import urllib.error
import urllib.request
import uuid

TOKENROUTER_URL = os.environ.get("TOKENROUTER_URL", "https://api.tokenrouter.com/v1/chat/completions")
DEFAULT_MODEL = os.environ.get("TOKENROUTER_MODEL", "deepseek/deepseek-v4.1-flash-1017-free")
DEFAULT_REASONING_EFFORT = os.environ.get("TOKENROUTER_REASONING_EFFORT", "max")
DEFAULT_KEY_FILE = r"D:\anonym\vault\tokenrouter_deepseek_v41_flash_keys.json"


def _parse_keys(raw: str) -> List[str]:
    text = raw.strip().lstrip("\ufeff")
    if not text:
        return []
    if text[:1] in "[{":
        try:
            doc = json.loads(text)
            vals = doc.get("keys", []) if isinstance(doc, dict) else doc
            if isinstance(vals, list):
                return [v.strip() for v in vals if isinstance(v, str) and v.strip()]
        except ValueError:
            pass
    return [part.strip() for part in text.replace(",", "\n").split("\n") if part.strip()]


def load_keys() -> List[str]:
    """Load TokenRouter keys from env vars or an explicit key file."""
    for env_name in ("TOKENROUTER_API_KEY", "TOKENROUTER_KEYS_JSON"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            keys = _parse_keys(raw)
            if keys:
                return keys
    key_file = os.environ.get("TOKENROUTER_KEY_FILE", "").strip()
    if key_file and os.path.isfile(key_file):
        with open(key_file, encoding="utf-8-sig") as handle:
            return _parse_keys(handle.read())
    return []


class TokenRouterBrain:
    """Sticky single-key client for long-horizon DeepSeek V4.1 Flash sessions."""

    def __init__(
        self,
        keys: Optional[List[str]] = None,
        model: str = DEFAULT_MODEL,
        url: str = TOKENROUTER_URL,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        transport: Optional[Callable[[str, dict, int], Tuple[int, object]]] = None,
        clock: Callable[[], float] = time.time,
        cooldown_seconds: float = 20.0,
    ) -> None:
        self.model = model
        self.url = url
        self.reasoning_effort = reasoning_effort
        self._transport = transport or self._http_transport
        self._clock = clock
        self._cooldown = max(0.0, float(cooldown_seconds))
        self._lock = threading.RLock()
        loaded = keys if keys is not None else load_keys()
        self._slots = [
            {"secret": k, "disabled": False, "cooldown_until": 0.0, "uses": 0, "reason": None}
            for k in loaded if isinstance(k, str) and k.strip()
        ]
        self._active_index = 0

    def _http_transport(self, api_key: str, payload: dict, timeout: int) -> Tuple[int, object]:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:
                detail = ""
            return exc.code, detail
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 0, f"{type(exc).__name__}: {exc}"

    def _pick_slot(self, tried_indices: set[int]) -> Optional[Tuple[int, dict]]:
        with self._lock:
            now = self._clock()
            total = len(self._slots)
            if total == 0:
                return None
            # Keep the sticky primary slot first so long-horizon context stays on one account.
            order = [self._active_index] + [i for i in range(total) if i != self._active_index]
            for idx in order:
                if idx in tried_indices:
                    continue
                slot = self._slots[idx]
                if slot["disabled"]:
                    continue
                if slot["cooldown_until"] > now:
                    continue
                self._active_index = idx
                return idx, slot
            return None

    def chat_completion(self, payload: dict, timeout: int = 600) -> Tuple[bool, dict, str, str]:
        """Execute a completion using the sticky key and max thinking settings."""
        if not isinstance(payload, dict) or not payload.get("messages"):
            return False, {}, self.model, "TokenRouter request requires a non-empty message history."
        if not self._slots:
            return False, {}, self.model, "No TokenRouter API key configured."

        forwarded = dict(payload)
        forwarded["model"] = self.model
        forwarded["stream"] = False
        forwarded.pop("stream_options", None)
        req_effort = forwarded.get("reasoning_effort")
        if not req_effort and isinstance(forwarded.get("reasoning"), dict):
            req_effort = forwarded["reasoning"].get("effort")
        if isinstance(req_effort, str) and req_effort.strip().lower() in ("low", "medium", "high"):
            forwarded["reasoning_effort"] = req_effort.strip().lower()
        else:
            forwarded["reasoning_effort"] = self.reasoning_effort
        tpl = dict(forwarded.get("chat_template_kwargs") or {})
        tpl.setdefault("enable_thinking", True)
        forwarded["chat_template_kwargs"] = tpl

        tried: set[int] = set()
        last_error = "No ready TokenRouter key."
        while True:
            picked = self._pick_slot(tried)
            if picked is None:
                break
            idx, slot = picked
            tried.add(idx)
            req_id = uuid.uuid4().hex[:10]
            status, body = self._transport(slot["secret"], forwarded, timeout)
            if status == 200 and isinstance(body, dict) and body.get("choices"):
                with self._lock:
                    slot["uses"] += 1
                return True, body, self.model, ""
            if status in (401, 403):
                with self._lock:
                    slot["disabled"] = True
                    slot["reason"] = f"HTTP {status}"
                last_error = f"TokenRouter key[{idx}] rejected (HTTP {status})"
                continue
            if status == 429 or (isinstance(status, int) and 500 <= status < 600) or status == 0:
                with self._lock:
                    slot["cooldown_until"] = self._clock() + self._cooldown
                last_error = f"TokenRouter key[{idx}] transient ({status or 'network'}) id={req_id}"
                continue
            detail = body if isinstance(body, str) else json.dumps(body)[:200]
            return False, {}, self.model, f"TokenRouter HTTP {status}: {detail}"
        return False, {}, self.model, last_error

    def probe_live(self, timeout: int = 15) -> dict:
        """Actively test every configured TokenRouter slot against upstream /chat/completions."""
        probes = []
        test_payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 16,
            "reasoning_effort": "low",
        }
        live_count = 0
        for idx, slot in enumerate(self._slots):
            t0 = self._clock()
            status, body = self._transport(slot["secret"], test_payload, timeout)
            latency_ms = round((self._clock() - t0) * 1000.0, 1)
            ok = status == 200 and isinstance(body, dict) and bool(body.get("choices"))
            if ok:
                live_count += 1
            elif status in (401, 403):
                with self._lock:
                    slot["disabled"] = True
                    slot["reason"] = f"HTTP {status}"
            probes.append({"slot": idx, "http_status": status, "ok": ok, "latency_ms": latency_ms})
        return {"live_keys": live_count, "total_keys": len(self._slots), "probes": probes}

    def status(self) -> dict:
        with self._lock:
            now = self._clock()
            ready = sum(1 for s in self._slots if not s["disabled"] and s["cooldown_until"] <= now)
            disabled = sum(1 for s in self._slots if s["disabled"])
            cooldown = len(self._slots) - ready - disabled
            return {
                "provider": "tokenrouter",
                "model": self.model,
                "reasoning_effort": self.reasoning_effort,
                "active_slot": self._active_index if self._slots else None,
                "total_keys": len(self._slots),
                "states": {"ready": ready, "cooldown": cooldown, "disabled": disabled},
            }


def serve(port: int = 8088, key_file: str = DEFAULT_KEY_FILE) -> None:
    if not os.environ.get("TOKENROUTER_KEY_FILE") and os.path.isfile(key_file):
        os.environ["TOKENROUTER_KEY_FILE"] = key_file
    brain = TokenRouterBrain()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path_only, _, qs = self.path.partition("?")
            if path_only in ("/health", "/v1/health"):
                st = brain.status()
                extra = brain.probe_live() if "live=1" in qs.lower() else {}
                ok_flag = (extra.get("live_keys", 0) > 0) if extra else (st["total_keys"] > 0)
                self._json(200, {"ok": ok_flag, **st, **extra})
                return
            if path_only in ("/v1/models", "/models"):
                self._json(200, {"object": "list", "data": [{"id": brain.model, "object": "model"}]})
                return
            self._json(404, {"error": "not found"})

        def do_POST(self):
            if self.path not in ("/v1/chat/completions", "/chat/completions"):
                self._json(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            ok, completion, model_used, err = brain.chat_completion(payload)
            if not ok:
                self._json(502, {"error": {"message": err}})
                return
            if payload.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                choices = []
                for idx, ch in enumerate(completion.get("choices") or []):
                    msg = dict(ch.get("message") or {})
                    if isinstance(msg.get("tool_calls"), list):
                        msg["tool_calls"] = [dict(t, index=i) for i, t in enumerate(msg["tool_calls"])]
                    choices.append({"index": ch.get("index", idx), "delta": msg,
                                    "finish_reason": ch.get("finish_reason")})
                event = {"id": completion.get("id"), "object": "chat.completion.chunk",
                         "created": completion.get("created"), "model": model_used, "choices": choices}
                self.wfile.write(f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                self.wfile.flush()
                return
            self._json(200, completion)

    ThreadingHTTPServer(("127.0.0.1", int(port)), Handler).serve_forever()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--port", type=int, default=int(os.environ.get("TOKENROUTER_PROXY_PORT", "8088")))
    p.add_argument("--key-file", default=DEFAULT_KEY_FILE)
    args = p.parse_args()
    serve(port=args.port, key_file=args.key_file)
