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


# ---- Web UI / JSON API (v1.9.0〜, v1.10.0でSpace同等) ----
import csv
import io
import unicodedata

QUALITY_MODES = {100:"DR",210:"XR",220:"XSR",230:"SR",240:"LSR",250:"LR",260:"ER",270:"EER"}
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ANIME_CSV_URL = os.environ.get("ANIME_SHEET_CSV_URL", "")
ANIME_JSON = os.environ.get("ANIME_SHEET_JSON", os.path.join(BASE_DIR, "anime_sheet.json"))
ANIME_DECISIONS = os.path.join(BASE_DIR, "anime_decisions.json")
ANIME_PENDING = os.path.join(BASE_DIR, "anime_pending_marks.json")

def _soap_result_text(resp):
    m = re.search(r"<Result>(.*?)</Result>", resp.get("text",""), re.S)
    return unescape(m.group(1)) if m else ""

def _station_map():
    try:
        con = epg_db()
        rows = con.execute("SELECT DISTINCT broadcasting_type, service_id, station FROM programs").fetchall()
        con.close()
        return {(r[0], r[1]): r[2] for r in rows}
    except Exception:
        return {}

def parse_reservations(resp):
    xml = _soap_result_text(resp)
    stations = _station_map()
    out = []
    for id_, body in re.findall(r'<item id="([^"]+)">(.*?)</item>', xml, re.S):
        f = dict(re.findall(r'<(\w+)(?:\s[^>]*)?>([^<]*)</\1>', body))
        ch = re.search(r'scheduledChannelID[^>]*broadcastingType="(\d+)"', body)
        bt = int(ch.group(1)) if ch else None
        try:
            sid = int(f.get("scheduledChannelID", "0"), 16)
        except ValueError:
            sid = 0
        ev = re.search(r',0x([0-9a-fA-F]+)\s*$', f.get("desiredMatchingID", ""))
        q = int(f.get("desiredQualityMode") or 0)
        cond = f.get("scheduledConditionID", "")
        out.append({
            "id": id_, "title": f.get("title", ""),
            "start": f.get("scheduledStartDateTime", ""),
            "duration": int(f.get("scheduledDuration") or 0),
            "condition": cond,
            "kind": "series" if cond == "S001" else ("omakase" if f.get("reservationCreatorID") == "1100" else "single"),
            "channel_id": f.get("scheduledChannelID", ""),
            "service_id": sid,
            "event_id": int(ev.group(1), 16) if ev else None,
            "broadcasting_type": bt,
            "station": stations.get((bt, sid), ""),
            "quality": q, "quality_name": QUALITY_MODES.get(q, str(q)),
            "creator": f.get("reservationCreatorID", ""),
            "conflict": f.get("conflictID", "0"),
        })
    return out

def parse_media(resp):
    xml = _soap_result_text(resp)
    f = dict(re.findall(r'<(\w+)>([^<]*)</\1>', xml))
    def num(k):
        try:
            return int(f.get(k) or 0)
        except ValueError:
            return 0
    return {"remain": num("remain"), "total": num("total"),
            "recordable_remain": num("recordableRemain"), "mount": f.get("mount", "")}

def api_reservations():
    return {"reservations": parse_reservations(recorder_list())}

def api_media():
    resp = recorder_soap("X_GetMediaInfo", "<recordDestinationID>HDD</recordDestinationID>", PVR_TYPE, "/X_PvrControl")
    return parse_media(resp)

def _norm(t):
    t = unicodedata.normalize("NFKC", str(t or "")).lower()
    return re.sub(r'[\s　・:：!！?？「」『』【】\[\]()（）\-ー~〜,、。.\'"]', '', t)

def _season(t):
    t = unicodedata.normalize("NFKC", str(t or ""))
    m = (re.search(r'第\s*(\d+)\s*期', t) or re.search(r'シーズン\s*(\d+)', t)
         or re.search(r'season\s*(\d+)', t, re.I))
    return m.group(1) if m else ""

def _base(t):
    t = unicodedata.normalize("NFKC", str(t or ""))
    t = re.sub(r'第\s*\d+\s*期|シーズン\s*\d+|season\s*\d+', '', t, flags=re.I)
    return _norm(t)

def match_level(sheet_title, res_title):
    """2=strict, 1=candidate, 0=none. Season notation differences never auto-match."""
    s, r = _norm(sheet_title), _norm(res_title)
    if not s or not r:
        return 0
    contained = s in r or r in s
    bs, br = _base(sheet_title), _base(res_title)
    base_contained = bool(bs) and bool(br) and (bs in br or br in bs)
    if contained and _season(sheet_title) == _season(res_title):
        return 2
    if base_contained:
        return 1
    if len(bs) >= 6 and bs[:6] in br:
        return 1
    return 0

def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default

def _save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)

def anime_rows():
    if ANIME_CSV_URL:
        req = urllib.request.Request(ANIME_CSV_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            text = decode_body(resp.read(MAX_BYTES), resp.headers.get_content_charset())
        rows = []
        for i, row in enumerate(csv.reader(io.StringIO(text)), 1):
            row = (row + [""] * 5)[:5]
            if i == 1 and ("タイトル" in row[2] or "flag" in row[0].lower()):
                continue
            if not row[2].strip():
                continue
            rows.append({"row": i, "flag": row[0].strip(), "start_date": row[1].strip(),
                         "title": row[2].strip(), "station": row[3].strip(),
                         "reserved": row[4].strip()})
        return rows, "csv"
    data = _load_json(ANIME_JSON, None)
    if isinstance(data, dict):
        data = data.get("rows")
    if isinstance(data, list) and data:
        rows = []
        for i, row in enumerate(data, 2):
            if isinstance(row, list):
                row = (row + [""] * 5)[:5]
                rows.append({"row": i, "flag": str(row[0]).strip(),
                             "start_date": str(row[1]).strip(), "title": str(row[2]).strip(),
                             "station": str(row[3]).strip(), "reserved": str(row[4]).strip()})
            elif isinstance(row, dict) and row.get("title"):
                rows.append({"row": int(row.get("row") or i),
                             "flag": str(row.get("flag", "")).strip(),
                             "start_date": str(row.get("start_date", "")).strip(),
                             "title": str(row["title"]).strip(),
                             "station": str(row.get("station", "")).strip(),
                             "reserved": str(row.get("reserved", "")).strip()})
        if rows:
            return rows, "json"
    return [], ""

def api_anime():
    rows, source = anime_rows()
    if not rows:
        return {"linked": False, "source": "", "works": [], "attention": 0,
                "message": "シート未連携です。ANIME_SHEET_CSV_URL を .env に設定するか、Museからシート内容を同期してください。"}
    try:
        reservations = parse_reservations(recorder_list())
    except Exception:
        reservations = []
    decisions = _load_json(ANIME_DECISIONS, {})
    works = []
    for row in rows:
        matched, candidates = [], []
        for r in reservations:
            lvl = match_level(row["title"], r["title"])
            dec = decisions.get(row["title"] + "|" + r["id"])
            if lvl == 2 or dec == "same":
                matched.append(r)
            elif lvl == 1 and dec != "different":
                candidates.append(r)
        normal = [r for r in matched if r["kind"] != "omakase"]
        omakase = [r for r in matched if r["kind"] == "omakase"]
        if normal:
            status = "reserved"
        elif omakase:
            status = "omakase_only"
        elif candidates:
            status = "candidate"
        elif row["reserved"] == "○":
            status = "sheet_reserved"
        else:
            status = "unreserved"
        works.append({**row, "status": status, "matched": matched,
                      "candidates": candidates,
                      "needs_attention": status in ("omakase_only", "candidate")
                      or (status == "unreserved" and row["flag"] == "○")})
    return {"linked": True, "source": source, "works": works,
            "attention": sum(1 for w in works if w["needs_attention"])}

def api_anime_decision(args):
    decisions = _load_json(ANIME_DECISIONS, {})
    key = str(args["title"]) + "|" + str(args["reservation_id"])
    if args.get("decision") in ("same", "different"):
        decisions[key] = args["decision"]
    else:
        decisions.pop(key, None)
    _save_json(ANIME_DECISIONS, decisions)
    return {"ok": True}

def api_anime_sync(args):
    rows = args.get("rows") or []
    _save_json(ANIME_JSON, {"rows": rows,
                            "synced_at": datetime.now().astimezone().isoformat()})
    return {"ok": True, "count": len(rows)}

def _queue_sheet_mark(title):
    pending = _load_json(ANIME_PENDING, [])
    if title not in [p.get("title") for p in pending]:
        pending.append({"title": title, "mark": "○",
                        "at": datetime.now().astimezone().isoformat()})
        _save_json(ANIME_PENDING, pending)

def api_anime_pending(args=None):
    if args and args.get("clear"):
        _save_json(ANIME_PENDING, [])
        return {"ok": True, "pending": []}
    return {"pending": _load_json(ANIME_PENDING, [])}

def _find_epg_for_title(title):
    now = datetime.now(timezone(timedelta(hours=9))).isoformat()
    con = epg_db()
    rows = con.execute(
        "SELECT broadcasting_type,service_id,event_id,station,title,start,duration,description,extended "
        "FROM programs WHERE start>=? ORDER BY start LIMIT 30000", (now,)).fetchall()
    con.close()
    keys = ("broadcasting_type", "service_id", "event_id", "station", "title",
            "start", "duration", "description", "extended")
    hits = [dict(zip(keys, r)) for r in rows
            if "AT-X" not in r[3] and match_level(title, r[4]) == 2]
    hits.sort(key=lambda p: (0 if p["broadcasting_type"] == 2 else 1, p["start"]))
    return hits[0] if hits else None

def api_anime_reserve(args):
    title = str(args["title"])
    reservations = parse_reservations(recorder_list())
    decisions = _load_json(ANIME_DECISIONS, {})
    matched = [r for r in reservations
               if match_level(title, r["title"]) == 2
               or decisions.get(title + "|" + r["id"]) == "same"]
    normal = [r for r in matched if r["kind"] != "omakase"]
    if normal and not args.get("confirm_duplicate"):
        return {"ok": False, "duplicate": normal, "message": "すでに通常予約があります"}
    omakase = [r for r in matched if r["kind"] == "omakase"
               and "AT-X" not in (r.get("station") or "")]
    if omakase:
        r = sorted(omakase, key=lambda x: x["start"])[0]
        prog = {"title": r["title"], "start": r["start"], "duration": r["duration"],
                "service_id": r["service_id"],
                "broadcasting_type": r["broadcasting_type"] or 2,
                "event_id": r["event_id"]}
        how = "convert"
    else:
        prog = _find_epg_for_title(title)
        if not prog:
            return {"ok": False, "message": "番組表にまだ見つかりません（放送が近づくと予約できます）"}
        how = "new"
    resp = recorder_reserve({**prog, "quality": 240, "condition": "S001"})
    if resp.get("status") != 200:
        return {"ok": False, "message": "レコーダーが予約を受け付けませんでした",
                "status": resp.get("status")}
    _queue_sheet_mark(title)
    return {"ok": True, "how": how, "program": prog,
            "sheet": "シートの○は反映待ちに記録しました（Museの次回同期で反映）"}

def api_epg(params):
    args = {}
    for k in ("date", "station", "keyword"):
        if params.get(k):
            args[k] = params[k][0]
    if params.get("broadcasting_type"):
        args["broadcasting_type"] = int(params["broadcasting_type"][0])
    args["limit"] = int(params.get("limit", ["1000"])[0])
    out = recorder_epg_list(args)
    con = epg_db()
    where, pr = [], []
    if args.get("date"):
        where.append("start LIKE ?")
        pr.append(args["date"] + "%")
    if args.get("broadcasting_type"):
        where.append("broadcasting_type=?")
        pr.append(args["broadcasting_type"])
    sql = "SELECT DISTINCT station FROM programs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    out["stations"] = [r[0] for r in con.execute(sql + " ORDER BY station", pr).fetchall()]
    con.close()
    try:
        reservations = parse_reservations(recorder_list())
    except Exception:
        reservations = []
    for p in out["programs"]:
        hit = None
        for r in reservations:
            if r["service_id"] == p["service_id"] and (
                    (r["event_id"] is not None and r["event_id"] == p["event_id"])
                    or r["start"][:16] == p["start"][:16]):
                hit = r
                break
        p["reservation"] = {"kind": hit["kind"], "id": hit["id"]} if hit else None
    return out

def api_reserve(args):
    args.setdefault("quality", 240)
    args.setdefault("condition", "S001")
    if not args.get("confirm_duplicate"):
        try:
            dups = [r for r in parse_reservations(recorder_list())
                    if r["service_id"] == int(args["service_id"])
                    and r["start"][:16] == str(args["start"])[:16]]
        except Exception:
            dups = []
        if dups:
            return {"ok": False, "duplicate": dups,
                    "message": "同じ番組の予約がすでにあります"}
    resp = recorder_reserve(args)
    if resp.get("status") == 200:
        return {"ok": True, "status": 200}
    now = datetime.now(timezone(timedelta(hours=9))).isoformat()
    if str(args.get("start", "")) < now:
        con = epg_db()
        row = con.execute(
            "SELECT broadcasting_type,service_id,event_id,station,title,start,duration "
            "FROM programs WHERE service_id=? AND title=? AND start>? ORDER BY start LIMIT 1",
            (int(args["service_id"]), args["title"], now)).fetchone()
        con.close()
        if row:
            nxt = {"broadcasting_type": row[0], "service_id": row[1],
                   "event_id": row[2], "title": row[4], "start": row[5],
                   "duration": row[6], "quality": args["quality"],
                   "condition": args["condition"]}
            if recorder_reserve(nxt).get("status") == 200:
                return {"ok": True, "status": 200, "next_episode": nxt}
    return {"ok": False, "status": resp.get("status"),
            "message": "レコーダーが予約を受け付けませんでした"}

def api_delete(args):
    resp = recorder_soap(
        "X_DeleteRecordSchedule",
        f"<RecordScheduleID>{xml_escape(args['id'])}</RecordScheduleID>")
    return {"ok": resp.get("status") == 200, "status": resp.get("status")}

def api_change(args):
    """Change condition/quality: delete then re-reserve, restoring on failure."""
    reservations = parse_reservations(recorder_list())
    orig = next((r for r in reservations if r["id"] == args["id"]), None)
    if not orig:
        return {"ok": False, "message": "予約が見つかりません"}
    base = {"title": orig["title"], "start": orig["start"],
            "duration": orig["duration"], "service_id": orig["service_id"],
            "broadcasting_type": orig["broadcasting_type"] or 2,
            "event_id": orig["event_id"]}
    new = {**base, "condition": args.get("condition") or orig["condition"],
           "quality": int(args.get("quality") or orig["quality"] or 240)}
    old = {**base, "condition": orig["condition"],
           "quality": orig["quality"] or 240}
    if not api_delete({"id": orig["id"]})["ok"]:
        return {"ok": False, "message": "削除に失敗しました"}
    if recorder_reserve(new).get("status") == 200:
        return {"ok": True}
    restored = recorder_reserve(old).get("status") == 200
    return {"ok": False, "restored": restored,
            "message": "変更に失敗しました" + (
                "（元の予約に戻しました）" if restored
                else "（復旧も失敗。予約一覧を確認してください）")}


WEB_UI_HTML = r"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>録画予約</title>
<style>
html{scrollbar-width:none}
::-webkit-scrollbar{display:none;width:0;height:0}
body{font-family:-apple-system,sans-serif;margin:0;background:#f2f2f7;color:#111}
body.noselect{user-select:none;-webkit-user-select:none}
header{position:sticky;top:0;background:#fff;padding:10px 14px 8px;border-bottom:1px solid #ddd;z-index:10}
h1{font-size:18px;margin:0 0 2px}
.tabs{margin-top:6px;display:flex;gap:6px;flex-wrap:wrap}
.tabs button{padding:6px 14px;border-radius:16px;border:1px solid #ccc;background:#fff;font-size:15px}
.tabs button.on{background:#0a84ff;color:#fff;border-color:#0a84ff}
.controls{margin-top:8px;display:flex;flex-wrap:wrap;gap:4px;align-items:center}
main{padding:10px;max-width:800px;margin:auto}
.card{background:#fff;border-radius:10px;padding:10px 12px;margin:8px 0;max-height:600px;overflow:hidden;
  transition:opacity .3s ease,max-height .35s ease,padding .35s ease,margin .35s ease}
.card.leaving{opacity:0;max-height:0;padding-top:0;padding-bottom:0;margin-top:0;margin-bottom:0}
@media (prefers-reduced-motion:reduce){.card{transition:none}}
.meta{color:#666;font-size:13px;white-space:pre-wrap}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;color:#fff;background:#8e8e93;margin-right:4px}
.badge.series{background:#34c759}.badge.omakase{background:#ff9500}
button.act{color:#ff3b30;border:none;background:none;font-size:15px}
button.chg{color:#0a84ff;border:none;background:none;font-size:15px}
button.reserve{color:#0a84ff;border:none;background:none;font-size:15px;font-weight:600}
button.reserve:disabled{color:#34c759}
.rowbtns{float:right}
input,select{padding:6px;margin:2px;font-size:15px;max-width:46vw}
.detail{white-space:pre-wrap;font-size:14px;color:#333;margin-top:8px}
.err{color:#ff3b30}.media{font-size:13px;color:#666}
.notice{background:#fff3cd;border-radius:10px;padding:10px 12px;margin:8px 0}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:60;display:flex;align-items:center;justify-content:center}
.modal .box{background:#fff;border-radius:14px;padding:16px;width:min(92vw,420px)}
.modal button{font-size:16px;padding:8px 14px;margin:4px}
.scrollbar{position:fixed;right:2px;top:0;width:14px;height:100%;z-index:50;touch-action:none}
.scrollbar .thumb{position:absolute;right:2px;width:4px;border-radius:2px;background:rgba(0,0,0,.35);
  opacity:0;transition:opacity .3s,width .15s,background .15s}
.scrollbar.show .thumb{opacity:1}
.scrollbar.active .thumb{width:9px;background:rgba(0,0,0,.55);opacity:1}
</style></head><body><div id="root">読み込み中…</div>
<script crossorigin src="https://unpkg.com/react@18/umd/react.production.min.js"></script>
<script crossorigin src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js"></script>
<script src="https://unpkg.com/htm@3/dist/htm.umd.js"></script>
<script>
if(!window.React){document.getElementById('root').textContent='Reactの読み込みに失敗しました（CDNに接続できません）。';}
else{
const {useState,useEffect,useCallback,useRef,useMemo}=React;
const html=htm.bind(React.createElement);
const QUALITY=[[100,'DR（高画質）'],[210,'XR'],[220,'XSR'],[230,'SR（標準）'],[240,'LSR'],[250,'LR'],[260,'ER'],[270,'EER（長時間）']];
const fmt=s=>s?s.replace('T',' ').slice(0,16):'';
const toTop=smooth=>window.scrollTo({top:0,behavior:smooth?'smooth':'auto'});
async function api(path,opts){const r=await fetch(path,opts);const d=await r.json();if(!r.ok)throw new Error(d.error||r.status);return d;}
const post=(path,body)=>api(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
const kindLabel=k=>k==='series'?'シリーズ予約済み':k==='omakase'?'おまかせ':'単発予約';
function Scrollbar(){
  const [thumb,setThumb]=useState({top:0,height:0,show:false,active:false});
  const hideTimer=useRef(null);const drag=useRef(null);
  const update=useCallback(show=>{
    const doc=document.documentElement;const vh=window.innerHeight,sh=doc.scrollHeight;
    if(sh<=vh){setThumb(t=>({...t,height:0,show:false}));return;}
    const h=Math.max(36,vh*vh/sh);const top=(window.scrollY/(sh-vh))*(vh-h);
    setThumb(t=>({...t,top,height:h,show:show||t.active}));
    if(show){clearTimeout(hideTimer.current);
      hideTimer.current=setTimeout(()=>setThumb(t=>t.active?t:{...t,show:false}),900);}
  },[]);
  useEffect(()=>{const onScroll=()=>update(true);const onResize=()=>update(false);
    window.addEventListener('scroll',onScroll,{passive:true});
    window.addEventListener('resize',onResize);update(false);
    return ()=>{window.removeEventListener('scroll',onScroll);window.removeEventListener('resize',onResize);};
  },[update]);
  const onDown=e=>{const doc=document.documentElement,vh=window.innerHeight,sh=doc.scrollHeight;
    if(sh<=vh)return;e.preventDefault();
    const h=Math.max(36,vh*vh/sh);
    drag.current={startY:e.clientY,startScroll:window.scrollY,ratio:(sh-vh)/(vh-h)};
    document.body.classList.add('noselect');setThumb(t=>({...t,active:true,show:true}));
    e.currentTarget.setPointerCapture(e.pointerId);};
  const onMove=e=>{if(!drag.current)return;
    window.scrollTo(0,drag.current.startScroll+(e.clientY-drag.current.startY)*drag.current.ratio);};
  const onUp=()=>{drag.current=null;document.body.classList.remove('noselect');
    setThumb(t=>({...t,active:false}));update(true);};
  if(!thumb.height)return null;
  return html`<div class=${'scrollbar'+(thumb.show?' show':'')+(thumb.active?' active':'')}
    onPointerDown=${onDown} onPointerMove=${onMove} onPointerUp=${onUp} onPointerCancel=${onUp}>
    <div class="thumb" style=${{top:thumb.top+'px',height:thumb.height+'px'}}></div></div>`;
}
function App(){
  const [tab,setTab]=useState('anime');
  const [res,setRes]=useState([]);const [media,setMedia]=useState(null);
  const [anime,setAnime]=useState(null);const [epg,setEpg]=useState([]);
  const [stations,setStations]=useState([]);const [err,setErr]=useState('');
  const today=()=>new Date().toLocaleDateString('sv-SE');
  const [date,setDate]=useState(today());const [bt,setBt]=useState(2);
  const [station,setStation]=useState('');const [kw,setKw]=useState('');
  const [hideEnded,setHideEnded]=useState(false);
  const [open,setOpen]=useState(null);
  const [leaving,setLeaving]=useState(()=>new Set());
  const [done,setDone]=useState(()=>new Set());
  const [dialog,setDialog]=useState(null); // {type:'reserve'|'change', program?, reservation?}
  const [dCond,setDCond]=useState('S001');const [dQuality,setDQuality]=useState(240);
  const [aFilter,setAFilter]=useState('all');const [aKw,setAKw]=useState('');
  const [rFilter,setRFilter]=useState('all');const [rKw,setRKw]=useState('');
  const loadRes=useCallback(async()=>{try{const d=await api('/api/reservations');setRes(d.reservations);}catch(e){setErr(String(e.message||e));}},[]);
  const loadMedia=useCallback(async()=>{try{setMedia(await api('/api/media'));}catch(e){}},[]);
  const loadAnime=useCallback(async()=>{try{setAnime(await api('/api/anime'));}catch(e){setErr(String(e.message||e));}},[]);
  const loadEpg=useCallback(async()=>{
    try{setErr('');const q=new URLSearchParams({broadcasting_type:bt,limit:1000});
      if(kw)q.set('keyword',kw);else q.set('date',date);
      if(station)q.set('station',station);
      const d=await api('/api/epg?'+q);setEpg(d.programs);setStations(d.stations||[]);
    }catch(e){setErr(String(e.message||e));}
  },[date,bt,kw,station]);
  useEffect(()=>{loadRes();loadMedia();loadAnime();},[loadRes,loadMedia,loadAnime]);
  useEffect(()=>{if(tab==='epg')loadEpg();},[tab,loadEpg]);
  const switchTab=next=>{if(next===tab){toTop(true);return;}setTab(next);requestAnimationFrame(()=>toTop(false));};
  const headerTap=e=>{if(e.target.closest('button,input,select,label'))return;toTop(true);};
  const shiftDate=n=>{const d=new Date(date+'T00:00:00');d.setDate(d.getDate()+n);
    setDate(d.toLocaleDateString('sv-SE'));};
  const del=async(r,after)=>{if(!confirm('削除しますか？\n'+r.title))return;
    try{const d=await post('/api/delete',{id:r.id});if(!d.ok)throw new Error('削除できませんでした');
      setLeaving(prev=>new Set(prev).add(r.id));
      setTimeout(()=>{setRes(prev=>prev.filter(x=>x.id!==r.id));
        setLeaving(prev=>{const n=new Set(prev);n.delete(r.id);return n;});
        loadAnime();if(tab==='epg')loadEpg();},380);}
    catch(e){setErr(String(e.message||e));}};
  const openReserve=p=>{setDCond('S001');setDQuality(240);setDialog({type:'reserve',program:p});};
  const openChange=r=>{setDCond(r.condition==='S001'?'S001':'1');setDQuality(r.quality||240);
    setDialog({type:'change',reservation:r});};
  const submitDialog=async()=>{
    try{
      if(dialog.type==='reserve'){
        const p=dialog.program;
        let d=await post('/api/reserve',{title:p.title,start:p.start,duration:p.duration,
          service_id:p.service_id,broadcasting_type:p.broadcasting_type,event_id:p.event_id,
          quality:Number(dQuality),condition:dCond});
        if(!d.ok&&d.duplicate){
          if(!confirm('同じ番組の予約がすでにあります。それでも予約しますか？'))return;
          d=await post('/api/reserve',{title:p.title,start:p.start,duration:p.duration,
            service_id:p.service_id,broadcasting_type:p.broadcasting_type,event_id:p.event_id,
            quality:Number(dQuality),condition:dCond,confirm_duplicate:true});
        }
        if(!d.ok)throw new Error(d.message||'予約できませんでした');
        setDone(prev=>new Set(prev).add(p.service_id+'|'+p.event_id+'|'+p.start));
      }else{
        const d=await post('/api/change',{id:dialog.reservation.id,condition:dCond,quality:Number(dQuality)});
        if(!d.ok)throw new Error(d.message||'変更できませんでした');
      }
      setDialog(null);loadRes();loadAnime();if(tab==='epg')loadEpg();
    }catch(e){setErr(String(e.message||e));setDialog(null);}
  };
  const reserveAnime=async(w)=>{
    try{let d=await post('/api/anime/reserve',{title:w.title});
      if(!d.ok&&d.duplicate){
        if(!confirm('すでに通常予約があります。それでも予約しますか？'))return;
        d=await post('/api/anime/reserve',{title:w.title,confirm_duplicate:true});}
      if(!d.ok)throw new Error(d.message||'予約できませんでした');
      loadAnime();loadRes();
    }catch(e){setErr(String(e.message||e));}};
  const decide=async(w,r,decision)=>{
    try{await post('/api/anime/decision',{title:w.title,reservation_id:r.id,decision});loadAnime();}
    catch(e){setErr(String(e.message||e));}};
  const now=Date.now();
  const epgShown=epg.filter(p=>!hideEnded||new Date(p.start).getTime()+p.duration*1000>now);
  const works=(anime&&anime.works)||[];
  const worksShown=works.filter(w=>{
    if(aKw&&!w.title.includes(aKw))return false;
    if(aFilter==='attention')return w.needs_attention;
    if(aFilter==='reserved')return w.status==='reserved'||w.status==='sheet_reserved';
    if(aFilter==='unreserved')return w.status!=='reserved'&&w.status!=='sheet_reserved';
    return true;});
  const resShown=res.filter(r=>{
    if(rFilter!=='all'&&r.kind!==rFilter)return false;
    if(rKw&&!(r.title.includes(rKw)||(r.station||'').includes(rKw)))return false;
    return true;});
  const resCard=r=>html`<div class=${'card'+(leaving.has(r.id)?' leaving':'')} key=${r.id}>
    <span class="rowbtns"><button class="chg" onClick=${()=>openChange(r)}>変更</button>
    <button class="act" onClick=${()=>del(r)}>削除</button></span>
    <span class=${'badge '+r.kind}>${kindLabel(r.kind)}</span>
    <div>${r.title}</div>
    <div class="meta">${fmt(r.start)}${r.station?' ・ '+r.station:''} ・ ${r.quality_name}${r.kind==='omakase'?' ・ 通常予約に未変換':''}</div></div>`;
  return html`<div>
    <header onClick=${headerTap}><h1>録画予約</h1>
      ${media?html`<div class="media">HDD残り 約${Math.round(media.remain/1000)}GB / ${Math.round(media.total/1000)}GB</div>`:null}
      <div class="tabs">
        <button class=${tab==='anime'?'on':''} onClick=${()=>switchTab('anime')}>アニメ一覧</button>
        <button class=${tab==='epg'?'on':''} onClick=${()=>switchTab('epg')}>番組表</button>
        <button class=${tab==='res'?'on':''} onClick=${()=>switchTab('res')}>予約一覧</button>
      </div>
      ${tab==='anime'?html`<div class="controls">
          ${[['all','すべて'],['attention','要対応・要確認'+(anime&&anime.attention?' '+anime.attention:'')],
             ['reserved','予約済み'],['unreserved','未予約']].map(([v,n])=>html`
            <button key=${v} class=${aFilter===v?'on':''} style=${aFilter===v?{background:'#0a84ff',color:'#fff',borderRadius:'14px',border:'1px solid #0a84ff',padding:'4px 10px'}:{borderRadius:'14px',border:'1px solid #ccc',background:'#fff',padding:'4px 10px'}}
              onClick=${()=>setAFilter(v)}>${n}</button>`)}
          <input placeholder="検索" value=${aKw} onChange=${e=>setAKw(e.target.value)}/>
          <button onClick=${loadAnime}>更新</button>
        </div>`:null}
      ${tab==='epg'?html`<div class="controls">
          <button onClick=${()=>shiftDate(-1)}>前日</button>
          <input type="date" value=${date} onChange=${e=>setDate(e.target.value)}/>
          <button onClick=${()=>shiftDate(1)}>翌日</button>
          <button onClick=${()=>setDate(today())}>今日</button>
          <select value=${bt} onChange=${e=>{setBt(Number(e.target.value));setStation('');}}>
            <option value="2">地上波</option><option value="3">BS</option><option value="4">CS</option></select>
          <select value=${station} onChange=${e=>setStation(e.target.value)}>
            <option value="">すべての放送局</option>
            ${stations.map(s=>html`<option key=${s} value=${s}>${s}</option>`)}
          </select>
          <input placeholder="キーワード検索" value=${kw} onChange=${e=>setKw(e.target.value)}/>
          <button onClick=${loadEpg}>検索</button>
          <label><input type="checkbox" checked=${hideEnded} onChange=${e=>setHideEnded(e.target.checked)}/>放送終了した番組を隠す</label>
        </div>`:null}
      ${tab==='res'?html`<div class="controls">
          <input placeholder="タイトル・放送局で検索" value=${rKw} onChange=${e=>setRKw(e.target.value)}/>
          ${[['all','すべて'],['series','シリーズ'],['single','単発'],['omakase','おまかせ']].map(([v,n])=>html`
            <button key=${v} style=${rFilter===v?{background:'#0a84ff',color:'#fff',borderRadius:'14px',border:'1px solid #0a84ff',padding:'4px 10px'}:{borderRadius:'14px',border:'1px solid #ccc',background:'#fff',padding:'4px 10px'}}
              onClick=${()=>setRFilter(v)}>${n}</button>`)}
          <button onClick=${loadRes}>レコーダーから更新</button>
        </div>`:null}
    </header>
    <main>
      ${err?html`<p class="err">${err}</p>`:null}
      ${tab==='anime'?html`<div>
        ${anime&&!anime.linked?html`<div class="notice">アニメ一覧はシート未連携です。<br/>${anime.message}</div>`:null}
        ${worksShown.map(w=>html`<div class="card" key=${w.title}>
          ${w.status==='reserved'?html`<span class="badge series">シリーズ予約済み</span>`:null}
          ${w.status==='omakase_only'?html`<span class="badge omakase">おまかせのみ（未変換）</span>`:null}
          ${w.status==='sheet_reserved'?html`<span class="badge series">予約済み（シート○）</span>`:null}
          ${w.flag?html`<span class="badge">${w.flag}</span>`:null}
          <div>${w.title}</div>
          <div class="meta">${w.start_date}${w.station?'\n'+w.station:''}</div>
          ${w.matched.map(r=>html`<div key=${r.id} class="meta">
            <span class=${'badge '+r.kind}>${kindLabel(r.kind)}</span>${fmt(r.start)}${r.station?' ・ '+r.station:''} ・ ${r.quality_name}
            <button class="chg" onClick=${()=>openChange(r)}>変更</button>
            <button class="act" onClick=${()=>del(r)}>削除</button></div>`)}
          ${w.candidates.map(r=>html`<div key=${r.id} class="meta">
            似た予約: <span class=${'badge '+r.kind}>${kindLabel(r.kind)}</span>${r.title}（${fmt(r.start)}）
            <button class="chg" onClick=${()=>decide(w,r,'same')}>同じ作品です</button>
            <button class="act" onClick=${()=>decide(w,r,'different')}>違う作品です</button></div>`)}
          ${w.status!=='reserved'?html`<button class="reserve" onClick=${()=>reserveAnime(w)}>
            ${w.status==='omakase_only'?'● おまかせからシリーズ予約する':'● シリーズ予約する'}</button>`:null}
        </div>`)}
        ${anime&&anime.linked&&worksShown.length===0?html`<p>該当する作品はありません</p>`:null}
      </div>`:null}
      ${tab==='epg'?html`<div>
        ${epgShown.map((p,i)=>{
          const startMs=new Date(p.start).getTime();const onAir=startMs<=now&&now<startMs+p.duration*1000;
          const key=p.service_id+'|'+p.event_id+'|'+p.start;
          return html`<div class="card" key=${key}>
          ${p.reservation?html`<span class=${'badge '+p.reservation.kind}>${kindLabel(p.reservation.kind)}</span>`:null}
          ${onAir?html`<span class="badge omakase">放送中</span>`:null}
          <span class="rowbtns"><button class="reserve" disabled=${done.has(key)} onClick=${()=>openReserve(p)}>
            ${done.has(key)?'予約済み':onAir?'● 放送中から予約する':'● 予約する'}</button></span>
          <div onClick=${()=>setOpen(open===key?null:key)} style=${{cursor:'pointer'}}>${p.title}</div>
          <div class="meta">${fmt(p.start)} ・ ${p.station}</div>
          ${open===key?html`<div class="detail">${fmt(p.start)} ・ ${p.station}${p.description?'\n\n'+p.description:''}${p.extended?'\n\n'+p.extended:''}${!p.description&&!p.extended?'\n\n詳細はまだ取得していません':''}</div>`:null}
        </div>`;})}
        ${epgShown.length===0?html`<p>番組がありません</p>`:null}
      </div>`:null}
      ${tab==='res'?html`<div>${resShown.map(resCard)}
        ${resShown.length===0?html`<p>予約はありません</p>`:null}</div>`:null}
    </main>
    ${dialog?html`<div class="modal" onClick=${()=>setDialog(null)}>
      <div class="box" onClick=${e=>e.stopPropagation()}>
        <div>${dialog.type==='reserve'?dialog.program.title:dialog.reservation.title}</div>
        <div class="meta">${dialog.type==='reserve'?fmt(dialog.program.start)+' ・ '+dialog.program.station:fmt(dialog.reservation.start)}</div>
        <div><select value=${dCond} onChange=${e=>setDCond(e.target.value)}>
          <option value="S001">シリーズ予約</option><option value="1">単発予約</option></select>
        <select value=${dQuality} onChange=${e=>setDQuality(e.target.value)}>
          ${QUALITY.map(([v,n])=>html`<option value=${v} key=${v}>${n}</option>`)}
        </select></div>
        <button onClick=${submitDialog}>${dialog.type==='reserve'?'予約する':'変更する'}</button>
        <button onClick=${()=>setDialog(null)}>キャンセル</button>
      </div></div>`:null}
    <${Scrollbar}/></div>`;
}
ReactDOM.createRoot(document.getElementById('root')).render(html`<${App}/>`);
}
</script></body></html>
"""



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
                "serverInfo": {"name": "web-mcp", "version": "1.10.0"},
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

    def _send_html(self, code, text):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, params = parsed.path, urllib.parse.parse_qs(parsed.query)
        status = 200
        try:
            if path == "/health":
                self._send_json(200, {"ok": True, "server": "web-mcp"})
            elif path in ("/", "/index.html"):
                self._send_html(200, WEB_UI_HTML)
            elif path == "/api/reservations":
                self._send_json(200, api_reservations())
            elif path == "/api/media":
                self._send_json(200, api_media())
            elif path == "/api/epg":
                self._send_json(200, api_epg(params))
            elif path == "/api/anime":
                self._send_json(200, api_anime())
            elif path == "/api/anime/pending-marks":
                self._send_json(200, api_anime_pending())
            else:
                status = 404
                self._send_json(404, {"error": "not found"})
        except Exception as e:
            status = 500
            self._send_json(500, {"error": str(e)})
        audit({"client": self.client_address[0], "http": "GET",
               "path": path, "status": status})

    def do_POST(self):
        client = self.client_address[0]
        if self.path in ("/api/reserve", "/api/delete", "/api/change",
                         "/api/anime/reserve", "/api/anime/decision",
                         "/api/anime/sync", "/api/anime/pending-marks"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                args = json.loads(self.rfile.read(length).decode("utf-8"))
                handler = {"/api/reserve": api_reserve, "/api/delete": api_delete,
                           "/api/change": api_change,
                           "/api/anime/reserve": api_anime_reserve,
                           "/api/anime/decision": api_anime_decision,
                           "/api/anime/sync": api_anime_sync,
                           "/api/anime/pending-marks": api_anime_pending}[self.path]
                out = handler(args)
                audit({"client": client, "http": "POST", "path": self.path, "status": 200})
                self._send_json(200, out)
            except Exception as e:
                audit({"client": client, "http": "POST", "path": self.path,
                       "status": 500, "error": str(e)})
                self._send_json(500, {"error": str(e)})
            return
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
