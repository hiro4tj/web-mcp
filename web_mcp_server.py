#!/usr/bin/env python3
"""web-mcp: tiny MCP server that fetches web pages from the home network.

Zero dependencies (Python 3.10+ standard library only).
Binds to the host's Tailscale IP by default, so it is reachable only
from inside the owner's tailnet. It never listens on LAN/public addresses.

Tools:
  - fetch_url(url, max_chars): fetch a page and return its text.
  - amazon_search(keywords, max_chars): fetch an Amazon.co.jp search page.
  - recorder_list(): list recording reservations on the Sony BDZ recorder.
  - recorder_reserve(...): create one reservation on the recorder.
  - recorder_delete(id): delete one reservation by RecordScheduleID.
  - recorder_epg_search(keyword, broadcasting_type): search the recorder EPG.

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
  RECORDER_HOST (Sony BDZ recorder LAN address; recorder tools disabled if unset)
"""

import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import zlib
import struct
import sqlite3
from datetime import datetime, timedelta, timezone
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
RECORDER_HOST = os.environ.get("RECORDER_HOST", "")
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
    {
        "name": "recorder_list",
        "description": "List recording reservations on the Sony BDZ recorder (LAN).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "recorder_reserve",
        "description": (
            "Create one recording reservation on the Sony BDZ recorder. "
            "start is ISO8601 with +09:00, duration in seconds, service_id "
            "and event_id are ARIB ids as integers (event_id optional; "
            "without it the reservation is time-based)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "start": {"type": "string"},
                "duration": {"type": "integer"},
                "service_id": {"type": "integer"},
                "broadcasting_type": {"type": "integer", "description": "2=terrestrial, 3=BS, 4=CS"},
                "event_id": {"type": "integer"},
                "quality": {"type": "integer", "description": "desiredQualityMode, default 240 (LSR)"},
                "condition": {"type": "string", "description": "scheduledConditionID, default 1 (single); S001=series"},
            },
            "required": ["title", "start", "duration", "service_id", "broadcasting_type"],
        },
    },
    {
        "name": "recorder_epg_search",
        "description": "Search the Sony BDZ recorder programme guide (EPG) by title keyword. Returns service_id/event_id/start/duration usable with recorder_reserve.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string"},
                "broadcasting_type": {"type": "integer", "description": "2=terrestrial, 3=BS, 4=CS"},
            },
            "required": ["keyword", "broadcasting_type"],
        },
    },
    {
        "name": "recorder_epg_archive",
        "description": "Fetch EPG (terrestrial/BS/CS) from the recorder and store it in a local SQLite archive (kept ~1 year). Returns counts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "recorder_epg_list",
        "description": "List programmes from the EPG archive. Filter by date (YYYY-MM-DD, JST), broadcasting_type, station substring, or keyword. Returns up to limit programmes ordered by start.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string"},
                "broadcasting_type": {"type": "integer"},
                "station": {"type": "string"},
                "keyword": {"type": "string"},
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "recorder_media_info",
        "description": "Get HDD/media capacity info from the Sony BDZ recorder (X_GetMediaInfo). destination defaults to HDD.",
        "inputSchema": {
            "type": "object",
            "properties": {"destination": {"type": "string"}},
        },
    },
    {
        "name": "recorder_remote_key",
        "description": "Send one remote-control key to the Sony BDZ recorder (X_InputRemoteKey). key is the recorder's RemoteKey string.",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "recorder_power",
        "description": "Power control for the Sony BDZ recorder (X_PowerControl). operation is the recorder's Operation string.",
        "inputSchema": {
            "type": "object",
            "properties": {"operation": {"type": "string"}},
            "required": ["operation"],
        },
    },
    {
        "name": "recorder_delete",
        "description": "Delete one recording reservation by RecordScheduleID.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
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


XSRS_TYPE = "urn:schemas-xsrs-org:service:X_ScheduledRecording:2"


PVR_TYPE = "urn:schemas-s-bras-org:service:X_PvrControl:1"


def recorder_soap(action, inner, service_type=None, control_path="/XSRS"):
    service_type = service_type or XSRS_TYPE
    if not RECORDER_HOST:
        raise RuntimeError("RECORDER_HOST is not set in .env")
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="{service_type}">{inner}</u:{action}></s:Body>'
        "</s:Envelope>"
    ).encode("utf-8")
    req = urllib.request.Request(
        f"http://{RECORDER_HOST}:64220{control_path}",
        data=body,
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{service_type}#{action}"',
            "X-AV-Client-Info": 'av=5.0; mn="web-mcp (JS55)";',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
            return {"status": r.status, "text": r.read(MAX_BYTES).decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "text": e.read(MAX_BYTES).decode("utf-8", "replace")}


def xml_escape(t):
    return (
        str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def recorder_list():
    inner = (
        "<SearchCriteria></SearchCriteria><Filter>*</Filter>"
        "<StartingIndex>0</StartingIndex><RequestedCount>200</RequestedCount>"
        "<SortCriteria>+scheduledStartDateTime</SortCriteria>"
    )
    return recorder_soap("X_GetRecordScheduleList", inner)


def recorder_reserve(args):
    sid = int(args["service_id"])
    matching = ""
    if args.get("event_id") is not None:
        matching = (
            '<desiredMatchingID type="SI_PROGRAMID">'
            f",,0x{sid:x},0x{int(args['event_id']):x}</desiredMatchingID>"
        )
    elements = (
        '<xsrs xmlns="urn:schemas-xsrs-org:metadata-1-0/x_srs/"><item id="">'
        f"<title>{xml_escape(args['title'])}</title>"
        f"<scheduledStartDateTime>{xml_escape(args['start'])}</scheduledStartDateTime>"
        f"<scheduledDuration>{int(args['duration'])}</scheduledDuration>"
        f"<scheduledConditionID>{xml_escape(args.get('condition') or 'S001')}</scheduledConditionID>"
        f'<scheduledChannelID broadcastingType="{int(args["broadcasting_type"])}" '
        f'channelType="2">0x{sid:04x}</scheduledChannelID>'
        f"{matching}"
        f"<desiredQualityMode>{int(args.get('quality') or 240)}</desiredQualityMode>"
        "<priorityFlag>0</priorityFlag>"
        "<recordDestinationID>HDD</recordDestinationID>"
        '<portableRecordFile target="preselect" transferPath="none"></portableRecordFile>'
        "</item></xsrs>"
    )
    return recorder_soap(
        "X_CreateRecordSchedule", f"<Elements>{xml_escape(elements)}</Elements>"
    )


EPG_FILES = {2: "EPG_TRDEPG_FILE.dat", 3: "EPG_BSEPG_FILE.dat", 4: "EPG_CSEPG_FILE.dat"}


def epg_programs(bt):
    """Yield all programmes from one EPG file on the recorder."""
    if not RECORDER_HOST:
        raise RuntimeError("RECORDER_HOST is not set in .env")
    if bt not in EPG_FILES:
        raise RuntimeError("broadcasting_type must be 2, 3 or 4")
    req = urllib.request.Request(
        f"http://{RECORDER_HOST}:60151//{EPG_FILES[bt]}",
        headers={"X-AV-Client-Info": 'av=5.0; mn="web-mcp (JS55)";'},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = bytes(b ^ 0x9D for b in r.read(32 * 1024 * 1024))
    jst = timezone(timedelta(hours=9))
    while raw:
        d = zlib.decompressobj()
        try:
            buf = d.decompress(raw)
        except zlib.error:
            break
        raw = d.unused_data
        if len(buf) < 156 or buf[:4] != b"@SRV":
            continue
        service_id = struct.unpack(">H", buf[8:10])[0]
        name_len = struct.unpack(">H", buf[26:28])[0]
        station = buf[28:28 + name_len].split(b"\x00")[0].decode("utf-8", "replace")
        pos = 156
        while pos + 16 <= len(buf) and buf[pos:pos + 4] == b"@DAY":
            block_len = struct.unpack(">I", buf[pos + 8:pos + 12])[0]
            epos = pos + 16
            while epos + 56 <= pos + block_len and buf[epos:epos + 4] == b"@EVT":
                event_id = struct.unpack(">H", buf[epos + 6:epos + 8])[0]
                event_len = struct.unpack(">H", buf[epos + 8:epos + 10])[0]
                if event_len <= 0:
                    break
                start, end = struct.unpack(">II", buf[epos + 16:epos + 24])
                title_len, desc_len, title_field, desc_end, ext_len = struct.unpack(
                    ">HHHHH", buf[epos + 44:epos + 54])
                def _txt(off, ln):
                    t = buf[epos + 56 + off:epos + 56 + off + ln].decode("utf-8", "replace")
                    return "".join(c for c in t if not (0xE000 <= ord(c) <= 0xF8FF))
                yield {
                    "title": _txt(0, title_len),
                    "description": _txt(title_field, desc_len),
                    "extended": _txt(desc_end, ext_len),
                    "station": station,
                    "service_id": service_id, "event_id": event_id,
                    "broadcasting_type": bt,
                    "start": datetime.fromtimestamp(start - 32400, jst).isoformat(),
                    "duration": end - start,
                }
                epos += event_len
            pos += block_len if block_len > 0 else len(buf)


def recorder_epg_search(args):
    keyword = str(args["keyword"])
    results = [p for p in epg_programs(int(args["broadcasting_type"]))
               if keyword in p["title"]]
    return {"count": len(results), "programs": results[:50]}


EPG_DB = os.environ.get(
    "EPG_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "epg.db"),
)


def epg_db():
    con = sqlite3.connect(EPG_DB)
    con.execute(
        "CREATE TABLE IF NOT EXISTS programs ("
        "broadcasting_type INTEGER, service_id INTEGER, event_id INTEGER,"
        "station TEXT, title TEXT, start TEXT, duration INTEGER,"
        "description TEXT, extended TEXT,"
        "PRIMARY KEY (broadcasting_type, service_id, start, event_id))"
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_start ON programs(start)")
    cols = [r[1] for r in con.execute("PRAGMA table_info(programs)")]
    for c in ("description", "extended"):
        if c not in cols:
            con.execute(f"ALTER TABLE programs ADD COLUMN {c} TEXT")
    return con


def recorder_epg_archive():
    con = epg_db()
    counts = {}
    for bt in (2, 3, 4):
        rows = [(p["broadcasting_type"], p["service_id"], p["event_id"],
                 p["station"], p["title"], p["start"], p["duration"],
                 p.get("description", ""), p.get("extended", ""))
                for p in epg_programs(bt)]
        con.executemany(
            "INSERT OR REPLACE INTO programs VALUES (?,?,?,?,?,?,?,?,?)", rows)
        counts[str(bt)] = len(rows)
    cutoff = (datetime.now(timezone(timedelta(hours=9)))
              - timedelta(days=400)).isoformat()
    con.execute("DELETE FROM programs WHERE start < ?", (cutoff,))
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM programs").fetchone()[0]
    span = con.execute(
        "SELECT MIN(start), MAX(start) FROM programs").fetchone()
    con.close()
    return {"fetched": counts, "archived_total": total,
            "from": span[0], "to": span[1]}


def recorder_epg_list(args):
    con = epg_db()
    where, params = [], []
    if args.get("date"):
        where.append("start LIKE ?")
        params.append(str(args["date"]) + "%")
    if args.get("broadcasting_type"):
        where.append("broadcasting_type = ?")
        params.append(int(args["broadcasting_type"]))
    if args.get("station"):
        where.append("station LIKE ?")
        params.append("%" + str(args["station"]) + "%")
    if args.get("keyword"):
        where.append("title LIKE ?")
        params.append("%" + str(args["keyword"]) + "%")
    limit = min(int(args.get("limit") or 200), 1000)
    sql = ("SELECT broadcasting_type, service_id, event_id, station, title,"
           " start, duration, description, extended FROM programs")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY start, station LIMIT ?"
    rows = con.execute(sql, params + [limit]).fetchall()
    con.close()
    keys = ("broadcasting_type", "service_id", "event_id", "station",
            "title", "start", "duration", "description", "extended")
    return {"count": len(rows), "programs": [dict(zip(keys, r)) for r in rows]}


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
                "serverInfo": {"name": "web-mcp", "version": "1.8.0"},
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
            elif name == "recorder_list":
                out = recorder_list()
            elif name == "recorder_reserve":
                out = recorder_reserve(args)
            elif name == "recorder_epg_search":
                out = recorder_epg_search(args)
            elif name == "recorder_epg_archive":
                out = recorder_epg_archive()
            elif name == "recorder_epg_list":
                out = recorder_epg_list(args)
            elif name == "recorder_media_info":
                out = recorder_soap(
                    "X_GetMediaInfo",
                    f"<recordDestinationID>{xml_escape(args.get('destination') or 'HDD')}</recordDestinationID>",
                    PVR_TYPE, "/X_PvrControl",
                )
            elif name == "recorder_remote_key":
                out = recorder_soap(
                    "X_InputRemoteKey",
                    f"<RemoteKey>{xml_escape(args['key'])}</RemoteKey>",
                    PVR_TYPE, "/X_PvrControl",
                )
            elif name == "recorder_power":
                out = recorder_soap(
                    "X_PowerControl",
                    f"<Operation>{xml_escape(args['operation'])}</Operation>",
                    PVR_TYPE, "/X_PvrControl",
                )
            elif name == "recorder_delete":
                out = recorder_soap(
                    "X_DeleteRecordSchedule",
                    f"<RecordScheduleID>{xml_escape(args['id'])}</RecordScheduleID>",
                )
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
