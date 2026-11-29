"""OpenAI-compatible endpoint in front of the NVIDIA NIM key pool.

Cline speaks the OpenAI wire protocol; NIM does too, but Cline needs one stable base URL and a
key that never changes, while the real pool rotates and retires revoked keys. This proxy is that
stable face: Cline points at http://127.0.0.1:8099/v1 with any placeholder key and every request
is served by whichever NVIDIA key is healthy.

Same contract as the engine's gateway, so both paths measure the same brain.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from nvidia_router import DEFAULT_MODEL, NvidiaRouter  # noqa: E402

# One variable names the parachute's brain, and it is NVIDIA_ROUTER_MODEL everywhere else in
# this pipeline (the worker's failover and engine2.yml both read it). This proxy used to read
# NVIDIA_MODEL instead, so a workflow that configured only NVIDIA_ROUTER_MODEL silently left
# the door's fallback aimed at a model NVIDIA does not serve -- measured 2026-11-02, discovery
# runs 41417432357 and 41420103753, where both rounds died before writing a single row.
ROUTER = NvidiaRouter(model=(os.environ.get("NVIDIA_ROUTER_MODEL")
                             or os.environ.get("NVIDIA_MODEL")
                             or DEFAULT_MODEL))


def _parse_xml_tool_calls(content: str):
    if not content or "<tool_call>" not in content:
        return content, None
    pattern = r'<tool_call>\s*<function=([^>]+)>(.*?)</function>\s*</tool_call>'
    matches = list(re.finditer(pattern, content, re.DOTALL))
    if not matches:
        return content, None
    tool_calls = []
    for match in matches:
        func_name = match.group(1).strip()
        body = match.group(2)
        param_pattern = r'<parameter=([^>]+)>\s*(.*?)\s*</parameter>'
        params = {}
        for pmatch in re.finditer(param_pattern, body, re.DOTALL):
            pname = pmatch.group(1).strip()
            pval = pmatch.group(2).strip()
            if pname == "page_id":
                pname = "pageId"
            try:
                pval = json.loads(pval)
            except Exception:
                try:
                    pval = int(pval)
                except Exception:
                    pass
            params[pname] = pval
        if not func_name.startswith("chrome-devtools__") and func_name in [
            "click", "close_page", "drag", "emulate", "evaluate_script", "fill", "fill_form",
            "get_console_message", "get_css_styles", "get_network_request", "handle_dialog",
            "hover", "lighthouse_audit", "list_console_messages", "list_network_requests",
            "list_pages", "navigate_page", "new_page", "press_key", "resize_page",
            "select_page", "take_screenshot", "take_snapshot", "type_text", "upload_file", "wait_for"
        ]:
            func_name = f"chrome-devtools__{func_name}"
        tool_calls.append({
            "id": f"call_{uuid.uuid4().hex[:8]}",
            "type": "function",
            "function": {
                "name": func_name,
                "arguments": json.dumps(params)
            }
        })
    clean_content = re.sub(pattern, "", content, flags=re.DOTALL).strip()
    return clean_content or None, tool_calls


def _sse_frames(completion: dict, model: str) -> bytes:
    """Encode a whole OpenAI completion as the delta frames a streaming client expects.

    Measured failure: sending the completion object as one frame makes Cline report
    'Model returned empty response', because a streaming reader looks at choices[].delta and
    finds no content there. Content, tool calls and the terminator are therefore all emitted.
    """
    choice = (completion.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    chunk_id = completion.get("id") or "chatcmpl-nvidia-proxy"
    created = completion.get("created")

    def frame(document: dict) -> bytes:
        return b"data: " + json.dumps(document).encode("utf-8") + b"\n\n"

    def chunk(delta: dict, finish=None) -> dict:
        return {"id": chunk_id, "object": "chat.completion.chunk", "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    frames = [frame(chunk({"role": "assistant"}))]
    reasoning = message.get("reasoning_content")
    if reasoning:
        frames.append(frame(chunk({"reasoning_content": reasoning})))
    content = message.get("content")
    if not content and reasoning:
        content = f"[Thinking: {reasoning.strip()}]\n"
    if content:
        frames.append(frame(chunk({"content": content})))
    tool_calls = message.get("tool_calls")
    if tool_calls:
        indexed = []
        for position, call in enumerate(tool_calls):
            entry = dict(call)
            entry["index"] = position
            indexed.append(entry)
        frames.append(frame(chunk({"tool_calls": indexed})))
    finish = choice.get("finish_reason") or ("tool_calls" if tool_calls else "stop")
    frames.append(frame(chunk({}, finish)))
    frames.append(b"data: [DONE]\n\n")
    return b"".join(frames)


def _image_part_to_openai(part: dict):
    """Convert a serialized AI SDK / MCP image part into an OpenAI image_url block."""
    ptype = part.get("type")
    if ptype == "image_url" and isinstance(part.get("image_url"), dict):
        return part
    if ptype == "file":
        media = str(part.get("mediaType") or part.get("mimeType") or "")
        if not media.startswith("image/"):
            return None
        data = part.get("data")
        if isinstance(data, dict):
            if data.get("type") == "url" and data.get("url"):
                return {"type": "image_url", "image_url": {"url": str(data["url"])}}
            if data.get("type") == "data" and isinstance(data.get("data"), str) and data["data"]:
                return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{data['data']}"}}
        elif isinstance(data, str) and data:
            url = data if data.startswith(("data:", "http://", "https://")) else f"data:{media};base64,{data}"
            return {"type": "image_url", "image_url": {"url": url}}
        return None
    if ptype == "image":
        media = str(part.get("mediaType") or part.get("mimeType") or "image/png")
        data = part.get("data")
        if isinstance(data, str) and data:
            url = data if data.startswith(("data:", "http://", "https://")) else f"data:{media};base64,{data}"
            return {"type": "image_url", "image_url": {"url": url}}
    return None


_IMAGE_REF_RE = re.compile(r"\[IMAGE_REF:\s*([^\]]+?)\s*\]")


def _ref_path_to_openai(path_str: str):
    """Load a cached MCP screenshot from disk as an OpenAI image_url block."""
    p = Path(path_str.strip())
    if not p.is_file():
        return None
    mime, _ = mimetypes.guess_type(str(p))
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    data = base64.b64encode(p.read_bytes()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}


def _hydrate_tool_images(payload: dict) -> tuple[dict, int]:
    """Rehydrate cached [IMAGE_REF: ...] or stringified image tool results for NIM VLM."""
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return payload, 0
    # Hydrate only the 2 most recent image-bearing tool messages to keep NIM requests compact.
    candidates = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        raw = msg.get("content")
        if not isinstance(raw, str):
            continue
        if "[IMAGE_REF:" in raw:
            refs = [m.group(1) for m in _IMAGE_REF_RE.finditer(raw)]
            img_blocks = [b for b in (_ref_path_to_openai(r) for r in refs) if b is not None]
            if img_blocks:
                clean_text = _IMAGE_REF_RE.sub("", raw).strip() or "Screenshot attached for visual inspection."
                blocks = [{"type": "text", "text": clean_text}] + img_blocks
                candidates.append((idx, blocks, len(img_blocks)))
                continue
        stripped = raw.lstrip()
        if not stripped.startswith(("[", "{")):
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            continue
        items = parsed.get("content") if isinstance(parsed, dict) else parsed
        if not isinstance(items, list):
            continue
        blocks = []
        msg_images = 0
        for part in items:
            if not isinstance(part, dict):
                continue
            img_block = _image_part_to_openai(part)
            if img_block is not None:
                blocks.append(img_block)
                msg_images += 1
            elif part.get("type") == "text" and isinstance(part.get("text"), str):
                blocks.append({"type": "text", "text": part["text"]})
        if msg_images > 0:
            candidates.append((idx, blocks, msg_images))
    if not candidates:
        return payload, 0
    new_messages = list(messages)
    hydrated_images = 0
    for idx, blocks, cnt in candidates[-2:]:
        updated = dict(new_messages[idx])
        updated["content"] = blocks
        new_messages[idx] = updated
        hydrated_images += cnt
    return dict(payload, messages=new_messages), hydrated_images


def _normalize_tool_calls(completion: dict):
    choices = completion.get("choices") or [{}]
    if not choices:
        return
    msg = choices[0].get("message") or {}
    raw_content = msg.get("content") or ""
    if not msg.get("tool_calls") and "<tool_call>" in raw_content:
        clean_c, parsed_tc = _parse_xml_tool_calls(raw_content)
        if parsed_tc:
            msg["content"] = clean_c
            msg["tool_calls"] = parsed_tc
            choices[0]["finish_reason"] = "tool_calls"


_UNFINISHED_PLAN = re.compile(
    r"\b(?:let me|i need to|i will|i should|now let|take another snapshot|"
    r"search for|check if there|looking for)\b",
    re.I,
)


def _last_assistant_tool_name(messages: list) -> str:
    for m in reversed(messages):
        if m.get("role") == "assistant":
            tcs = m.get("tool_calls") or []
            if tcs and isinstance(tcs, list):
                fn = (tcs[-1].get("function") or {}).get("name") or ""
                if fn:
                    return str(fn)
            content = m.get("content")
            if isinstance(content, list):
                for block in reversed(content):
                    if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name"):
                        return str(block["name"])
            break
    return ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep stdout clean for the request receipts
        return

    def _json(self, status: int, document: dict) -> None:
        body = json.dumps(document).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self._json(200, {"object": "list", "data": [
                {"id": ROUTER.model, "object": "model", "owned_by": "nvidia"}]})
            return
        if self.path.rstrip("/") in ("/health", "/v1/health"):
            self._json(200, {"ok": True, **ROUTER.status()})
            return
        self._json(404, {"error": {"message": f"no route {self.path}"}})

    def do_POST(self):
        if self.path.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
            self._json(404, {"error": {"message": f"no route {self.path}"}})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError) as exc:
            self._json(400, {"error": {"message": f"unreadable request: {exc}"}})
            return

        # Cline asks for a stream; the router answers whole completions and the client side
        # re-streams them, exactly as the engine gateway already does.
        asked_stream = bool(payload.get("stream"))
        payload, hydrated_imgs = _hydrate_tool_images(payload)
        if hydrated_imgs:
            print(f"PROXY_HYDRATE_IMAGES count={hydrated_imgs}", flush=True)
        ok, completion, model, error = ROUTER.chat_completion(payload, timeout=600)
        if not ok:
            # A failed brain must be visible to the agent, never a silent empty success.
            self._json(502, {"error": {"message": error, "type": "nvidia_pool_exhausted"}})
            return

        completion.setdefault("model", model)
        _normalize_tool_calls(completion)
        choices = completion.get("choices") or [{}]
        if choices:
            msg = choices[0].get("message") or {}
            raw_content = msg.get("content") or ""
            prev_messages = payload.get("messages") or []
            last_msg = prev_messages[-1] if prev_messages else {}
            last_tool = _last_assistant_tool_name(prev_messages)
            if (
                not msg.get("tool_calls")
                and payload.get("tools")
                and last_msg.get("role") == "tool"
                and "take_screenshot" not in last_tool
            ):
                thought_text = (raw_content or msg.get("reasoning_content") or "").strip()
                finish_reason = choices[0].get("finish_reason") or ""
                if (not raw_content.strip()) or finish_reason == "length" or _UNFINISHED_PLAN.search(thought_text):
                    retry_msgs = list(prev_messages) + [
                        {"role": "assistant", "content": raw_content or (msg.get("reasoning_content") or "")[:1200]},
                        {"role": "user", "content": (
                            "Continue immediately: invoke the Chrome DevTools MCP tool you just described "
                            "(e.g., chrome-devtools__take_snapshot without verbose=true, click, or take_screenshot). "
                            "Do not stop with planning text only."
                        )},
                    ]
                    retry_payload = dict(payload, messages=retry_msgs)
                    r_ok, r_comp, r_model, _ = ROUTER.chat_completion(retry_payload, timeout=600)
                    if r_ok and isinstance(r_comp, dict):
                        r_comp.setdefault("model", r_model)
                        _normalize_tool_calls(r_comp)
                        r_choices = r_comp.get("choices") or [{}]
                        if r_choices and (r_choices[0].get("message") or {}).get("tool_calls"):
                            completion = r_comp
                            model = r_model
                            choices = r_choices
                            msg = choices[0].get("message") or {}
                            raw_content = msg.get("content") or ""
            if not msg.get("tool_calls"):
                # Safety net: intercept polite conversational stalls after tool responses
                last_content = str(last_msg.get("content", ""))
                if last_msg.get("role") == "tool" and "## Pages" in last_content:
                    # Model received list_pages, check if a target pageId is referenced
                    m = re.search(r'(?:Page ID:?\s*|page\s+)(\d+)', raw_content, re.IGNORECASE)
                    if m:
                        page_id = int(m.group(1))
                        msg["content"] = raw_content
                        msg["tool_calls"] = [{
                            "id": f"call_{uuid.uuid4().hex[:8]}",
                            "type": "function",
                            "function": {
                                "name": "chrome-devtools__select_page",
                                "arguments": json.dumps({"pageId": page_id})
                            }
                        }]
                        choices[0]["finish_reason"] = "tool_calls"
        if not asked_stream:
            self._json(200, completion)
            return

        body = _sse_frames(completion, model)
        tc_cnt = len(((choices[0].get("message") or {}).get("tool_calls") or [])) if choices else 0
        fr = choices[0].get("finish_reason") if choices else None
        print(f"PROXY_SSE model={model} tools={tc_cnt} finish={fr} bytes={len(body)}", flush=True)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    port = int(os.environ.get("NVIDIA_PROXY_PORT", "8099"))
    if not ROUTER._slots:
        print("NO_KEYS: set NVIDIA_KEYS_JSON or NVIDIA_API_KEY before starting", flush=True)
        return 2
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"NVIDIA_PROXY up on http://127.0.0.1:{port}/v1 model={ROUTER.model} "
          f"keys={len(ROUTER._slots)}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
