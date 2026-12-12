#!/usr/bin/env python3
"""web-mcp: tiny MCP server that fetches web pages from the home network.

Zero dependencies (Python 3.10+ standard library only).
Binds to the host's Tailscale IP by default, so it is reachable only
from inside the owner's tailnet. It never listens on LAN/public addresses.

Tools:
  - fetch_url(url, max_chars): fetch a page and return its text.
  - amazon_search(keywords, max_chars): fetch an Amazon.co.jp search page.

Every request (including rejected ones) is written as one JSON line
to an append-only access log for audit purposes: timestamp, client
Tailscale IP, path/RPC method, tool name and its target, and the
outcome. Fetched page content is never logged.

Configuration comes from the environment, or from a `.env` file next
to this script (see .env.example). No address is hardcoded here.

Environment:
  WEB_MCP_HOST (default 127.0.0.1; set to the host's Tailscale IP)
  WEB_MCP_PORT (default 8765)
  WEB_MCP_ACCESS_LOG (default ./access.log, relative to the working dir)
"""

import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def load_dotenv():
    """Load KEY=VALUE pairs from a .env file beside this script.

    Existing environment variables take precedence.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv()

HOST = os.environ.get("WEB_MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("WEB_MCP_PORT", "8765"))
ACCESS_LOG = os.environ.get("WEB_MCP_ACCESS_LOG", "access.log")
DEFAULT_MAX_CHARS = 20000
FETCH_TIMEOUT = 30
MAX_BYTES = 2_000_000

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

TOOLS = [
    {
        "name": "fetch_url",
        "description": (
            "Fetch a web page from the home network and return its text "
            "content (HTML converted to plain text). Use for product pages "
            "and other pages that must be read from a residential IP."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Page URL to fetch"},
                "max_chars": {
                    "type": "integer",
                    "description": "Max characters of text to return (default 20000)",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "amazon_search",
        "description": (
            "Fetch an Amazon.co.jp search results page for the given "
            "keywords and return its text content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keywords": {"type": "string", "description": "Search keywords"},
                "max_chars": {
                    "type": "integer",
                    "description": "Max characters of text to return (default 20000)",
                },
            },
            "required": ["keywords"],
        },
    },
]


_log_lock = threading.Lock()


def audit(record):
    entry = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        **record,
    }
    line = json.dumps(entry, ensure_ascii=False)
    try:
        with _log_lock:
            with open(ACCESS_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        print("audit: " + line, flush=True)


def decode_body(raw, header_charset):
    charset = header_charset
    if not charset:
        m = re.search(rb'charset=["\']?\s*([A-Za-z0-9_\-]+)', raw[:4096])
        if m:
            charset = m.group(1).decode("ascii", "replace")
    for enc in (charset, "utf-8", "shift_jis", "euc_jp"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def html_to_text(html):
    html = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>", "\n", html)
    html = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|section|article)>", "\n", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = unescape(text)
    lines = [ln.strip() for ln in text.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    return re.sub(r"[ \t]{2,}", " ", text)


def fetch_page(url, max_chars):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.8",
        },
    )
    status = None
    final_url = url
    content_type = ""
    header_charset = None
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
            status = r.status
            final_url = r.geturl()
            content_type = r.headers.get_content_type() or ""
            header_charset = r.headers.get_content_charset()
            raw = r.read(MAX_BYTES)
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read(MAX_BYTES) if e.fp else b""
    text = decode_body(raw, header_charset)
    if "html" in content_type or "<html" in text[:2000].lower():
        text = html_to_text(text)
    return {"status": status, "url": final_url, "text": text[:max_chars]}


def rpc_result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def rpc_error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle_rpc(msg):
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return rpc_result(
            mid,
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "web-mcp", "version": "1.2.0"},
            },
        )
    if method == "ping":
        return rpc_result(mid, {})
    if method == "tools/list":
        return rpc_result(mid, {"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            max_chars = int(args.get("max_chars") or DEFAULT_MAX_CHARS)
            if name == "fetch_url":
                out = fetch_page(args["url"], max_chars)
            elif name == "amazon_search":
                url = "https://www.amazon.co.jp/s?k=" + urllib.parse.quote_plus(
                    args["keywords"]
                )
                out = fetch_page(url, max_chars)
            else:
                return rpc_error(mid, -32602, f"unknown tool: {name}")
        except Exception as e:  # report fetch failures as tool errors
            return rpc_result(
                mid,
                {
                    "content": [{"type": "text", "text": f"fetch failed: {e}"}],
                    "isError": True,
                },
            )
        return rpc_result(
            mid,
            {
                "content": [
                    {"type": "text", "text": json.dumps(out, ensure_ascii=False)}
                ]
            },
        )
    if mid is None:
        return None  # notification, no response
    return rpc_error(mid, -32601, f"method not found: {method}")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        status = 200 if self.path == "/health" else 404
        audit(
            {
                "client": self.client_address[0],
                "http": "GET",
                "path": self.path,
                "status": status,
            }
        )
        if self.path == "/health":
            self._send_json(200, {"ok": True, "server": "web-mcp"})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        client = self.client_address[0]
        if self.path != "/mcp":
            audit({"client": client, "http": "POST", "path": self.path, "status": 404})
            self._send_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            audit({"client": client, "http": "POST", "path": self.path, "status": 400})
            self._send_json(400, {"error": "bad request"})
            return
        record = {"client": client, "http": "POST", "path": self.path}
        if isinstance(msg, dict):
            record["rpc"] = msg.get("method")
            if msg.get("method") == "tools/call":
                params = msg.get("params") or {}
                args = params.get("arguments") or {}
                record["tool"] = params.get("name")
                target = args.get("url") or args.get("keywords")
                if target:
                    record["target"] = target
        resp = handle_rpc(msg)
        if isinstance(resp, dict):
            if "error" in resp:
                record["error"] = resp["error"].get("message")
            result = resp.get("result")
            if isinstance(result, dict) and result.get("isError"):
                record["error"] = "tool error"
        audit(record)
        if resp is None:
            body = b""
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json(200, resp)


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"web-mcp listening on http://{HOST}:{PORT}/mcp", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
