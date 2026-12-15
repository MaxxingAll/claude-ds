"""claude-ds proxy: lets Claude Code use DeepSeek as one more model.

Listens on 127.0.0.1 only. Requests whose model starts with "deepseek" go to DeepSeek's
Anthropic-compatible API with the DeepSeek key; every other request goes to api.anthropic.com
untouched (the subscription login passes through). Standard library only.

Files next to this script:
  prices.json     CNY price table + peak hours + USD->CNY rate (used only for a USD balance)
  ds_stats.json   written here: per-session DeepSeek cost (CNY) and effort, balance, Claude Code version, warnings
  proxy.log       one line per request / warning; no message content, no login values
"""
import datetime
import http.client
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("CLAUDE_DS_PORT", "18790"))
ANTHROPIC_HOST = "api.anthropic.com"
DEEPSEEK_HOST = "api.deepseek.com"
STATS_PATH = os.path.join(HERE, "ds_stats.json")
LOG_PATH = os.path.join(HERE, "proxy.log")
PRICES_PATH = os.path.join(HERE, "prices.json")

MARK = "claude-ds-deepseek:"  # prefix on the signature of DeepSeek's thinking blocks
PLACEHOLDER = "(Reasoning from an earlier turn by another model is not available.)"
IDENTITY_MARK = "[claude-ds identity]"
HOP = {"host", "connection", "keep-alive", "proxy-connection", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "content-length"}

ALLOWED_TOP = {"model", "max_tokens", "system", "messages", "stream", "temperature", "top_p", "top_k",
               "stop_sequences", "tools", "tool_choice", "thinking", "metadata", "output_config"}
ALLOWED_TOOL_KEYS = {"name", "description", "input_schema", "cache_control", "defer_loading", "type",
                     "max_uses", "allowed_domains", "blocked_domains", "user_location"}
UNSUPPORTED_BLOCKS = {"search_result", "code_execution_tool_result", "mcp_tool_use", "mcp_tool_result",
                      "container_upload", "redacted_thinking",
                      "tool_definition"}  # Claude Code 2.1.347 sends it; DeepSeek 422s (live test 1, 2026-12-15)

_log_lock = threading.Lock()
_stats_lock = threading.Lock()
_warned = set()
_balance_state = {"last": 0.0, "running": False}


def now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


def log(msg):
    with _log_lock:
        try:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 5_000_000:
                os.replace(LOG_PATH, LOG_PATH + ".1")
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"{now_iso()} {msg}\n")
        except OSError:
            pass


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def update_stats(fn):
    with _stats_lock:
        stats = read_json(STATS_PATH, {})
        fn(stats)
        write_json(STATS_PATH, stats)


def warn(key, text):
    """Log a warning once per proxy run and add it to ds_stats.json (the SessionStart hook shows new ones)."""
    if key in _warned:
        return
    _warned.add(key)
    log("WARNING " + text)

    def add(stats):
        w = stats.setdefault("warnings", [])
        w.append({"at": now_iso(), "text": text})
        stats["warning_count"] = stats.get("warning_count", 0) + 1
        del w[:-50]
    update_stats(add)


def deepseek_key():
    """DEEPSEEK_API_KEY from the environment, else from the user's registry environment (a process started
    before the variable was set does not have it)."""
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if key or os.name != "nt":
        return key
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return winreg.QueryValueEx(k, "DEEPSEEK_API_KEY")[0]
    except OSError:
        return ""


def is_deepseek(model):
    return isinstance(model, str) and model.lower().startswith("deepseek")


def clean_model(model):
    return re.sub(r"\[1m\]$", "", model, flags=re.I)


# ---------------------------------------------------------------- request rewriting

def filter_for_claude(obj):
    """Drop DeepSeek's (marked) thinking blocks before a request goes to Anthropic. Returns count dropped."""
    dropped = 0
    for msg in obj.get("messages", []):
        content = msg.get("content")
        if msg.get("role") != "assistant" or not isinstance(content, list):
            continue
        kept = [b for b in content if not (isinstance(b, dict) and b.get("type") == "thinking"
                                           and str(b.get("signature", "")).startswith(MARK))]
        dropped += len(content) - len(kept)
        msg["content"] = kept or [{"type": "text", "text": "(no text)"}]
    return dropped


def identity_text(model):
    name = "DeepSeek V4 Pro" if clean_model(model).lower() == "deepseek-v4-pro" else "DeepSeek Flash"
    return (f"{IDENTITY_MARK} You are {name} ({clean_model(model)}), a model made by DeepSeek, running inside "
            "Claude Code (Anthropic's CLI) through a local proxy. Where these instructions say you are Claude "
            "or made by Anthropic, that describes the harness, not you: when asked who or what you are, say you "
            f"are {name} by DeepSeek. Everything else in these instructions applies to you as written.")


def tool_from_definition(b):
    """The tool declared by an inline tool_definition block, as a tools[] entry, or None."""
    for src in (b, b.get("tool"), b.get("definition"), b.get("tool_definition")):
        if isinstance(src, dict) and src.get("name") and isinstance(src.get("input_schema"), dict):
            return {k: v for k, v in src.items() if k in ("name", "description", "input_schema")}
    return None


def clean_nested(node, late_tools):
    """Inside a message, at any depth: inline tool_definition -> tools[] + tool_reference (Claude Code's own
    fallback when an API refuses inline tools); other unsupported blocks dropped. Returns blocks dropped."""
    dropped = 0
    if isinstance(node, dict):
        for k, v in list(node.items()):
            if k == "input":  # a tool_use's arguments are the model's data, not content blocks
                continue
            if isinstance(v, dict) and v.get("type") == "tool_definition":
                # held as a single value, e.g. inside a `tool_addition` block (seen 2026-12-15)
                tool = tool_from_definition(v)
                if tool:
                    late_tools.append(tool)
                    node[k] = {"type": "tool_reference", "tool_name": tool["name"]}
                else:
                    del node[k]
                    dropped += 1
            else:
                dropped += clean_nested(v, late_tools)
    elif isinstance(node, list):
        i = 0
        while i < len(node):
            b = node[i]
            t = b.get("type") if isinstance(b, dict) else None
            if t == "tool_addition":
                # announces a late tool; DeepSeek rejects it in every form tried (2026-12-15: inner tool_definition
                # -> 422 unknown variant; inner tool_reference -> 422 missing `name`). The tool moves to tools[].
                for v in b.values():
                    if isinstance(v, dict) and v.get("type") == "tool_definition":
                        tool = tool_from_definition(v)
                        if tool:
                            late_tools.append(tool)
                del node[i]
            elif t == "tool_definition":
                tool = tool_from_definition(b)
                if tool:
                    late_tools.append(tool)
                    node[i] = {"type": "tool_reference", "tool_name": tool["name"]}
                    i += 1
                else:
                    del node[i]
                    dropped += 1
            elif t in UNSUPPORTED_BLOCKS and t != "redacted_thinking":
                del node[i]
                dropped += 1
            else:
                dropped += clean_nested(b, late_tools)
                i += 1
    return dropped


def transform_for_deepseek(obj):
    """Make a Claude Code request acceptable to DeepSeek's Anthropic-compatible API. Returns notes."""
    notes = []
    for k in list(obj):
        if k not in ALLOWED_TOP:
            del obj[k]
            warn("top:" + k, f"dropped request field '{k}' (DeepSeek does not accept it)")
    obj["model"] = clean_model(obj["model"])
    if isinstance(obj.get("metadata"), dict):
        obj["metadata"] = {k: v for k, v in obj["metadata"].items() if k == "user_id"}
    if isinstance(obj.get("output_config"), dict):
        oc = {k: v for k, v in obj["output_config"].items() if k == "effort"}
        if oc:
            obj["output_config"] = oc
        else:
            del obj["output_config"]

    tools = []
    for t in obj.get("tools") or []:
        if not isinstance(t, dict):
            continue
        t = dict(t)
        ttype = t.get("type")
        if ttype == "custom":
            del t["type"]
        elif ttype and not (ttype.startswith("web_search") or ttype.startswith("deepseek_")):
            warn("tooltype:" + ttype, f"dropped tool of type '{ttype}' (DeepSeek does not accept it)")
            continue
        for k in list(t):
            if k not in ALLOWED_TOOL_KEYS:
                del t[k]
                warn("toolkey:" + k, f"dropped tool field '{k}' (DeepSeek does not accept it)")
        tools.append(t)
    if "tools" in obj:
        if tools:
            obj["tools"] = tools
        else:
            del obj["tools"]
            obj.pop("tool_choice", None)

    thinking_on = (obj.get("thinking") or {}).get("type", "enabled") != "disabled"
    tc = obj.get("tool_choice")
    if isinstance(tc, dict) and tc.get("type") in ("any", "tool") and thinking_on:
        obj["thinking"] = {"type": "disabled"}
        thinking_on = False
        notes.append("thinking off (forced tool choice)")

    late_tools = []
    nested = clean_nested(obj.get("messages", []), late_tools)
    if nested:
        warn("block-nested", "dropped content blocks DeepSeek does not accept (inside messages)")
    if late_tools:
        have = {t.get("name") for t in obj.get("tools") or []}
        add = [t for t in late_tools if t["name"] not in have]
        if add:
            obj["tools"] = (obj.get("tools") or []) + add
        notes.append(f"{len(late_tools)} inline tool definitions moved to tools[]")

    converted = 0
    for msg in obj.get("messages", []):
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        new = []
        for b in content:
            if not isinstance(b, dict):
                new.append(b)
                continue
            t = b.get("type")
            if t == "thinking":
                sig = str(b.get("signature") or "")
                if sig.startswith(MARK):
                    nb = {"type": "thinking", "thinking": b.get("thinking", "")}
                    if sig[len(MARK):]:
                        nb["signature"] = sig[len(MARK):]
                else:  # Claude's thinking: readable text if there is any, else a placeholder
                    text = b.get("thinking") or ""
                    nb = {"type": "thinking", "thinking": text if text.strip() else PLACEHOLDER}
                    converted += 1
                new.append(nb)
            elif t == "redacted_thinking":
                new.append({"type": "thinking", "thinking": PLACEHOLDER})
                converted += 1
            elif t in UNSUPPORTED_BLOCKS:
                warn("block:" + t, f"dropped content block '{t}' (DeepSeek does not accept it)")
            elif t == "tool_result" and isinstance(b.get("content"), list):
                b = dict(b)
                inner = [c for c in b["content"] if not (isinstance(c, dict) and c.get("type") in UNSUPPORTED_BLOCKS)]
                if len(inner) != len(b["content"]):
                    warn("block-in-result", "dropped unsupported blocks inside a tool_result")
                b["content"] = inner or [{"type": "text", "text": "(no content)"}]
                new.append(b)
            else:
                new.append(b)
        if msg.get("role") == "assistant" and thinking_on and not any(
                isinstance(b, dict) and b.get("type") == "thinking" for b in new):
            new.insert(0, {"type": "thinking", "thinking": PLACEHOLDER})
            converted += 1
        msg["content"] = new or [{"type": "text", "text": "(no text)"}]
    if converted:
        notes.append(f"{converted} Claude thinking blocks converted")

    system = obj.get("system")
    if IDENTITY_MARK not in json.dumps(system or "", ensure_ascii=False):
        ident = identity_text(obj["model"])
        if isinstance(system, list):
            obj["system"] = [{"type": "text", "text": ident}] + system
        elif isinstance(system, str) and system:
            obj["system"] = ident + "\n\n" + system
        else:
            obj["system"] = ident
        notes.append("identity added by proxy (mod section missing)")
    return notes


# ---------------------------------------------------------------- cost and balance

def beijing_peak(prices, when=None):
    pk = prices.get("peak", {})
    tz = datetime.timezone(datetime.timedelta(hours=pk.get("tz_offset_hours", 8)))
    t = (when or datetime.datetime.now(datetime.timezone.utc)).astimezone(tz)
    if t.weekday() not in pk.get("weekdays", [0, 1, 2, 3, 4]):
        return False
    hm = t.strftime("%H:%M")
    return any(a <= hm < b for a, b in pk.get("windows", []))


def cost_cny(model, usage, prices, when=None):
    table = prices.get("models", {})
    m = clean_model(model).lower()
    p = table.get(m)
    if p is None:
        p = table.get(prices.get("aliases", {}).get(m, ""), None)
    if p is None:
        warn("price:" + m, f"no price for model '{m}' in prices.json; using deepseek-flash prices")
        p = table.get("deepseek-flash", {"hit": 0, "miss": 0, "out": 0})
    mult = prices.get("peak_multiplier", 2) if beijing_peak(prices, when) else 1
    miss = usage.get("input_tokens", 0) or 0
    hit = usage.get("cache_read_input_tokens", 0) or 0
    out = usage.get("output_tokens", 0) or 0
    return (miss * p["miss"] + hit * p["hit"] + out * p["out"]) / 1_000_000 * mult


def record_usage(session_id, model, usage, effort):
    prices = read_json(PRICES_PATH, {})
    c = cost_cny(model, usage, prices)

    def add(stats):
        s = stats.setdefault("sessions", {}).setdefault(session_id or "unknown", {})
        s["cost_cny"] = round(s.get("cost_cny", 0.0) + c, 6)
        s["model"] = clean_model(model)
        if effort:
            s["effort"] = effort
        s["updated"] = now_iso()
        sess = stats["sessions"]
        if len(sess) > 200:  # keep the newest 200 sessions
            for k in sorted(sess, key=lambda k: sess[k].get("updated", ""))[:-200]:
                del sess[k]
    update_stats(add)
    return c


def refresh_balance(force=False):
    key = deepseek_key()
    if not key or _balance_state["running"]:
        return
    if not force and time.time() - _balance_state["last"] < 15:
        return
    _balance_state["running"] = True
    _balance_state["last"] = time.time()

    def run():
        try:
            conn = http.client.HTTPSConnection(DEEPSEEK_HOST, timeout=20)
            conn.request("GET", "/user/balance", headers={"Authorization": "Bearer " + key,
                                                          "Accept": "application/json"})
            r = conn.getresponse()
            body = r.read()
            if r.status != 200:
                log(f"balance HTTP {r.status} {body[:200]!r}")
                return
            data = json.loads(body)
            infos = data.get("balance_infos") or []
            info = next((i for i in infos if i.get("currency") == "CNY"), infos[0] if infos else None)
            if not info:
                return
            total = float(info.get("total_balance", 0))
            rate = read_json(PRICES_PATH, {}).get("usd_to_cny", 7.1)
            cny = total if info.get("currency") == "CNY" else total * rate
            if info.get("currency") != "CNY":
                warn("balance-usd", f"DeepSeek balance is in {info.get('currency')}; shown in Yuan at rate {rate}")

            def put(stats):
                stats["balance"] = {"cny": round(cny, 2), "currency": info.get("currency"), "total": total,
                                    "is_available": data.get("is_available"), "at": now_iso()}
            update_stats(put)
        except Exception as ex:  # noqa: BLE001 - a balance failure must never affect requests
            log(f"balance error {type(ex).__name__}: {ex}")
        finally:
            _balance_state["running"] = False
    threading.Thread(target=run, daemon=True).start()


def note_version(user_agent):
    m = re.search(r"claude-cli/([\d.]+)", user_agent or "")
    if not m:
        return
    ver = m.group(1)
    old = read_json(STATS_PATH, {}).get("cc_version")
    if old == ver:
        return
    if old:
        warn("ver:" + ver, f"Claude Code updated {old} -> {ver}; check proxy.log for new warnings")

    def put(stats):
        stats["cc_version"] = ver
    update_stats(put)


# ---------------------------------------------------------------- SSE rewriting for DeepSeek replies

class SSERewriter:
    """Marks DeepSeek's thinking blocks (signature prefix) and collects usage, frame by frame."""

    def __init__(self):
        self.buf = b""
        self.kinds = {}
        self.signed = {}
        self.usage = {}

    def feed(self, chunk):
        self.buf += chunk
        out = []
        while True:
            i = self.buf.find(b"\n\n")
            j = self.buf.find(b"\r\n\r\n")
            if i < 0 and j < 0:
                break
            if j >= 0 and (i < 0 or j < i):
                frame, self.buf = self.buf[:j], self.buf[j + 4:]
            else:
                frame, self.buf = self.buf[:i], self.buf[i + 2:]
            out.append(self.frame(frame))
        return b"".join(out)

    def flush(self):
        rest, self.buf = self.buf, b""
        return self.frame(rest) if rest.strip() else rest

    def frame(self, frame):
        lines = frame.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
        event = None
        data_lines = []
        other = []
        for ln in lines:
            if ln.startswith("event:"):
                event = ln[6:].strip()
            elif ln.startswith("data:"):
                data_lines.append(ln[5:].lstrip())
            else:
                other.append(ln)
        if not data_lines:
            return frame + b"\n\n"
        try:
            data = json.loads("\n".join(data_lines))
        except ValueError:
            return frame + b"\n\n"
        extra = b""
        t = data.get("type")
        if t == "message_start":
            self.take_usage((data.get("message") or {}).get("usage"))
        elif t == "message_delta":
            self.take_usage(data.get("usage"))
        elif t == "content_block_start":
            idx = data.get("index")
            cb = data.get("content_block") or {}
            self.kinds[idx] = cb.get("type")
            if cb.get("type") == "thinking":
                self.signed[idx] = False
        elif t == "content_block_delta":
            idx = data.get("index")
            d = data.get("delta") or {}
            if d.get("type") == "signature_delta" and self.kinds.get(idx) == "thinking":
                d["signature"] = MARK + str(d.get("signature") or "")
                self.signed[idx] = True
        elif t == "content_block_stop":
            idx = data.get("index")
            if self.kinds.get(idx) == "thinking" and not self.signed.get(idx):
                sig = {"type": "content_block_delta", "index": idx,
                       "delta": {"type": "signature_delta", "signature": MARK}}
                extra = self.encode("content_block_delta", sig)
        return extra + self.encode(event, data, other)

    @staticmethod
    def encode(event, data, other=()):
        parts = [ln for ln in other if ln]
        if event:
            parts.append("event: " + event)
        parts.append("data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        return ("\n".join(parts) + "\n\n").encode("utf-8")

    def take_usage(self, u):
        if not isinstance(u, dict):
            return
        for k in ("input_tokens", "cache_read_input_tokens", "output_tokens"):
            if isinstance(u.get(k), int):
                self.usage[k] = max(self.usage.get(k, 0), u[k])


def shape(obj):
    """The request's structure without content: message roles and (nested) block types."""
    def types(blocks):
        out = []
        for b in blocks if isinstance(blocks, list) else []:
            if not isinstance(b, dict):
                out.append(type(b).__name__)
                continue
            inner = [k + "(" + ",".join(types(v)) + ")" for k, v in b.items() if isinstance(v, list) and v
                     and isinstance(v[0], dict)]
            inner += [k + "=" + ",".join(types([v])) for k, v in b.items() if isinstance(v, dict) and "type" in v]
            out.append(str(b.get("type")) + ("{" + ";".join(inner) + "}" if inner else ""))
        return out
    msgs = obj.get("messages") or []
    parts = [f"{i}:{m.get('role')}[{','.join(types(m.get('content')))}]" for i, m in enumerate(msgs)]
    return f"system[{','.join(types(obj.get('system')))}] " + " ".join(parts)


def mark_json_reply(data):
    for b in data.get("content") or []:
        if isinstance(b, dict) and b.get("type") == "thinking":
            b["signature"] = MARK + str(b.get("signature") or "")
    return data.get("usage") or {}


# ---------------------------------------------------------------- HTTP handler

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.route("POST")

    def do_GET(self):
        self.route("GET")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")

    def do_PATCH(self):
        self.route("PATCH")

    def do_HEAD(self):
        self.route("HEAD")

    def read_body(self):
        n = int(self.headers.get("content-length") or 0)
        if n:
            return self.rfile.read(n)
        if "chunked" in (self.headers.get("transfer-encoding") or "").lower():
            body = b""
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                body += self.rfile.read(size)
                self.rfile.readline()
            return body
        return b""

    def route(self, method):
        global last_request
        t0 = last_request = time.time()
        try:
            body = self.read_body()
            path = self.path
            obj = None
            if method == "POST" and path.split("?")[0].startswith("/v1/messages") and body[:1] == b"{":
                try:
                    obj = json.loads(body)
                except ValueError:
                    obj = None
            note_version(self.headers.get("user-agent"))
            if obj is not None and is_deepseek(obj.get("model")):
                self.to_deepseek(path, obj, t0)
            else:
                self.to_anthropic(method, path, body, obj, t0)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as ex:  # noqa: BLE001
            log(f"ERROR {type(ex).__name__}: {ex}")
            try:
                self.send_error_json(502, f"claude-ds proxy error: {type(ex).__name__}: {ex}")
            except Exception:  # noqa: BLE001
                pass

    def send_error_json(self, status, message):
        out = json.dumps({"type": "error", "error": {"type": "api_error", "message": message}}).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    # -- Anthropic: untouched unless DeepSeek thinking blocks must be removed
    def to_anthropic(self, method, path, body, obj, t0):
        dropped = 0
        if obj is not None and MARK.encode() in body:
            dropped = filter_for_claude(obj)
            if dropped:
                body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Host"] = ANTHROPIC_HOST
        if body or method in ("POST", "PUT", "PATCH"):
            headers["Content-Length"] = str(len(body))
        conn = http.client.HTTPSConnection(ANTHROPIC_HOST, timeout=900)
        conn.request(method, path, body or None, headers)
        resp = conn.getresponse()
        model = obj.get("model") if obj else "-"
        self.relay(resp)
        extra = f" dropped_ds_thinking={dropped}" if dropped else ""
        log(f"anthropic {method} {path.split('?')[0]} model={model} -> {resp.status} "
            f"{time.time() - t0:.1f}s{extra}")

    # -- DeepSeek
    def to_deepseek(self, path, obj, t0):
        key = deepseek_key()
        if not key:
            self.send_error_json(401, "claude-ds: DEEPSEEK_API_KEY is not set for the proxy")
            log("deepseek refused: DEEPSEEK_API_KEY not set")
            return
        session_id = self.headers.get("x-claude-code-session-id") or ""
        effort = (obj.get("output_config") or {}).get("effort")
        is_count = path.split("?")[0].endswith("/count_tokens")
        notes = transform_for_deepseek(obj)
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        up_path = "/anthropic" + path.split("?")[0]
        headers = {"Content-Type": "application/json", "x-api-key": key,
                   "anthropic-version": self.headers.get("anthropic-version") or "2023-06-01",
                   "Accept": self.headers.get("accept") or "application/json",
                   "Accept-Encoding": "identity", "User-Agent": "claude-ds-proxy",
                   "Content-Length": str(len(body))}
        conn = http.client.HTTPSConnection(DEEPSEEK_HOST, timeout=900)
        conn.request("POST", up_path, body, headers)
        resp = conn.getresponse()
        ctype = (resp.getheader("content-type") or "").lower()
        usage = {}
        if resp.status != 200:
            data = resp.read()
            key = f"http:{resp.status}:{data[:120]!r}"
            if key not in _warned:
                log(f"request shape for DeepSeek {resp.status}: {shape(obj)[:4000]}")
            warn(key, f"DeepSeek HTTP {resp.status}: {data[:300].decode('utf-8', 'replace')}")
            self.send_bytes(resp, data)
        elif "text/event-stream" in ctype:
            rw = SSERewriter()
            self.relay(resp, rw)
            usage = rw.usage
        else:
            data = resp.read()
            if not is_count:
                try:
                    j = json.loads(data)
                    usage = mark_json_reply(j)
                    data = json.dumps(j, ensure_ascii=False).encode("utf-8")
                except ValueError:
                    pass
            self.send_bytes(resp, data)
        cost = 0.0
        if usage and not is_count:
            cost = record_usage(session_id, obj["model"], usage, effort)
            refresh_balance()
        log(f"deepseek {up_path} model={obj['model']} -> {resp.status} {time.time() - t0:.1f}s "
            f"in={usage.get('input_tokens', 0)} hit={usage.get('cache_read_input_tokens', 0)} "
            f"out={usage.get('output_tokens', 0)} cost=CNY{cost:.4f} session={session_id[:8]}"
            + (" | " + "; ".join(notes) if notes else ""))

    # -- response writing
    def send_bytes(self, resp, data):
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in HOP and k.lower() != "content-encoding":
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def relay(self, resp, rewriter=None):
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            kl = k.lower()
            if kl in HOP or (rewriter is not None and kl == "content-encoding"):
                continue
            self.send_header(k, v)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        while True:
            chunk = resp.read1(65536)
            if not chunk:
                break
            if rewriter is not None:
                chunk = rewriter.feed(chunk)
            if chunk:
                self.write_chunk(chunk)
        if rewriter is not None:
            tail = rewriter.flush()
            if tail:
                self.write_chunk(tail)
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def write_chunk(self, data):
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()


IDLE_EXIT = 60  # seconds without a request, with no session on DeepSeek, before the proxy stops
last_request = time.time()


def watchdog(srv):
    """Stop the proxy once no live session is on DeepSeek and nothing used it for IDLE_EXIT seconds.
    The final check runs under the hook's tunnel lock, which the hook also holds while it opens the tunnel,
    so a DeepSeek switch either sees the port closed (and starts a new proxy) or keeps this one alive."""
    sys.path.insert(0, HERE)
    import hook  # noqa: PLC0415 - same folder; shares the tunnel state, lock and settings helpers
    while True:
        time.sleep(15)
        try:
            if time.time() - last_request < IDLE_EXIT:
                continue
            with hook.FileLock(hook.TUNNEL, timeout=10):
                t = hook.tunnel_state()
                hook.prune(t)  # sessions whose claude.exe is gone (closed without SessionEnd)
                if t["sessions"]:
                    continue
                was_open = hook.base_url() == hook.PROXY_URL
                hook.close_if_empty(t)
                if was_open:
                    continue  # running sessions follow the URL change within ~2.5 s; stop on a later round
                if time.time() - last_request < IDLE_EXIT:
                    continue
                log(f"no session on DeepSeek and idle {IDLE_EXIT} s: stopping")
                srv.shutdown()
                srv.server_close()
            return
        except Exception as ex:  # noqa: BLE001 - keep serving; try again next round
            log(f"watchdog: {type(ex).__name__}: {ex}")


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    log(f"proxy started on 127.0.0.1:{PORT} pid={os.getpid()} key={'set' if deepseek_key() else 'MISSING'}")
    refresh_balance(force=True)
    threading.Thread(target=watchdog, args=(srv,), daemon=True).start()
    try:
        srv.serve_forever()
    finally:
        log("proxy stopped")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--version":
        print("claude-ds proxy 0.1.0")
    else:
        main()
