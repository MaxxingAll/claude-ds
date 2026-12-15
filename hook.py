"""claude-ds hook: opens the tunnel (ANTHROPIC_BASE_URL -> local proxy) only while a session is on DeepSeek.

Registered in ~/.claude/settings.json for SessionStart, SessionEnd, PreModelSwitch, PostModelSwitch and
UserPromptSubmit. Reads the hook input on stdin. Fails safe: on any error it logs to hook.log and lets
Claude Code go on (only a DeepSeek switch whose proxy can't start is refused, with the reason).

  tunnel open   : ANTHROPIC_BASE_URL = http://127.0.0.1:18790 (proxy)
  tunnel closed : ANTHROPIC_BASE_URL = https://api.anthropic.com
State: tunnel.json (sessions on DeepSeek, last Claude default, warnings already shown).
`python hook.py --revert-default` (spawned detached) restores the Claude default after a DeepSeek pick.
"""
import ctypes
import datetime
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
TUNNEL = os.path.join(HERE, "tunnel.json")
STATS = os.path.join(HERE, "ds_stats.json")
LOG = os.path.join(HERE, "hook.log")
PORT = int(os.environ.get("CLAUDE_DS_PORT", "18790"))
PROXY_URL = f"http://127.0.0.1:{PORT}"
DIRECT_URL = "https://api.anthropic.com"
RELOAD_WAIT = 3.0  # running sessions pick up a settings change within ~1-2.5 s (tested 2026-12-15)


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {msg}\n")
    except OSError:
        pass


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = path + ".claude-ds.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


class FileLock:
    def __init__(self, path, timeout=5.0):
        self.path, self.timeout, self.fd = path + ".claude-ds.lock", timeout, None

    def __enter__(self):
        end = time.time() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > 15:  # stale lock
                        os.remove(self.path)
                        continue
                except OSError:
                    pass
                if time.time() > end:
                    raise TimeoutError("lock busy: " + self.path)
                time.sleep(0.05)

    def __exit__(self, *a):
        os.close(self.fd)
        try:
            os.remove(self.path)
        except OSError:
            pass


def is_ds(model):
    return isinstance(model, str) and model.lower().startswith("deepseek")


# ---------------------------------------------------------------- processes (Windows, no psutil)

class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong), ("th32ProcessID", ctypes.c_ulong),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", ctypes.c_ulong),
                ("cntThreads", ctypes.c_ulong), ("th32ParentProcessID", ctypes.c_ulong),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", ctypes.c_ulong), ("szExeFile", ctypes.c_wchar * 260)]


def process_table():
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    table = {}
    e = PROCESSENTRY32W()
    e.dwSize = ctypes.sizeof(e)
    ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(e))
    while ok:
        table[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile.lower())
        ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(e))
    k32.CloseHandle(ctypes.c_void_p(snap))
    return table


def claude_pid():
    """The claude.exe process this hook runs under (walks up the parent chain)."""
    try:
        table = process_table()
        pid = os.getpid()
        for _ in range(12):
            ppid, _name = table.get(pid, (0, ""))
            if not ppid or ppid not in table:
                break
            if table[ppid][1] in ("claude.exe", "claude"):
                return ppid
            pid = ppid
    except Exception as ex:  # noqa: BLE001
        log(f"claude_pid error {ex}")
    return os.getppid()


def pid_alive(pid):
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle(h)
    return code.value == 259  # STILL_ACTIVE


def pythonw():
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def spawn_detached(args):
    flags = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    subprocess.Popen([pythonw()] + args, cwd=HERE, creationflags=flags, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------- proxy and tunnel

def port_open():
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=0.3):
            return True
    except OSError:
        return False


def start_proxy():
    if port_open():
        return True
    spawn_detached([os.path.join(HERE, "proxy.py")])
    end = time.time() + 6
    while time.time() < end:
        time.sleep(0.2)
        if port_open():
            log("proxy started")
            return True
    log("proxy did not start within 6 s")
    return False


def base_url():
    return (read_json(SETTINGS, {}).get("env") or {}).get("ANTHROPIC_BASE_URL")


def set_base_url(url):
    """Returns True when the value changed."""
    with FileLock(SETTINGS):
        s = read_json(SETTINGS, None)
        if not isinstance(s, dict):
            raise RuntimeError("settings.json unreadable; not touching it")
        env = s.setdefault("env", {})
        if env.get("ANTHROPIC_BASE_URL") == url:
            return False
        env["ANTHROPIC_BASE_URL"] = url
        write_json(SETTINGS, s)
    log(f"ANTHROPIC_BASE_URL -> {url}")
    return True


def tunnel_state():
    t = read_json(TUNNEL, {})
    t.setdefault("sessions", {})
    return t


def prune(t):
    for sid, info in list(t["sessions"].items()):
        if not pid_alive(info.get("pid", 0)):
            del t["sessions"][sid]
            log(f"pruned dead session {sid[:8]}")


def save_tunnel(t):
    write_json(TUNNEL, t)


def remember_claude_default(t):
    m = read_json(SETTINGS, {}).get("model")
    if m and not is_ds(m):
        t["last_claude_model"] = m


def open_tunnel(t, sid):
    t["sessions"][sid] = {"pid": claude_pid(), "since": datetime.datetime.now().isoformat(timespec="seconds")}
    save_tunnel(t)
    if not start_proxy():
        return False
    if set_base_url(PROXY_URL):
        time.sleep(RELOAD_WAIT)
    return True


def close_if_empty(t):
    prune(t)
    save_tunnel(t)
    if not t["sessions"] and base_url() == PROXY_URL:
        set_base_url(DIRECT_URL)


def revert_default():
    """Detached: wait for Claude Code to finish saving a /model pick, then put the Claude default back."""
    time.sleep(2.0)
    with FileLock(TUNNEL):
        last = tunnel_state().get("last_claude_model") or "opus"
    with FileLock(SETTINGS):
        s = read_json(SETTINGS, None)
        if isinstance(s, dict) and is_ds(s.get("model")):
            s["model"] = last
            write_json(SETTINGS, s)
            log(f"default model restored to {last}")


# ---------------------------------------------------------------- events

def out(obj):
    sys.stdout.write(json.dumps(obj))


def new_warnings(t):
    stats = read_json(STATS, {})
    total = stats.get("warning_count", 0)
    seen = t.get("warnings_seen", 0)
    if total <= seen:
        return None
    t["warnings_seen"] = total
    latest = (stats.get("warnings") or [{}])[-1].get("text", "")
    return f"claude-ds: {total - seen} new warning(s), latest: {latest} (see {os.path.join(HERE, 'proxy.log')})"


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--revert-default":
        revert_default()
        return
    e = json.load(sys.stdin)
    ev = e.get("hook_event_name")
    sid = e.get("session_id", "")
    if e.get("agent_id"):  # subagents follow their parent session; nothing to do
        return

    if ev == "UserPromptSubmit":  # fast path: only act while a DeepSeek session exists
        t = tunnel_state()
        if t["sessions"] and not port_open():
            log("proxy down while tunnel open; restarting")
            start_proxy()
        return

    with FileLock(TUNNEL, timeout=10):
        t = tunnel_state()
        if ev == "SessionStart":
            prune(t)
            remember_claude_default(t)
            msg = new_warnings(t)
            if is_ds(e.get("model")):
                if not open_tunnel(t, sid):
                    msg = (msg + " | " if msg else "") + "claude-ds: proxy did not start; DeepSeek requests will fail"
            else:
                close_if_empty(t)
            save_tunnel(t)
            if is_ds(read_json(SETTINGS, {}).get("model")):
                spawn_detached([os.path.abspath(__file__), "--revert-default"])
            if msg:
                out({"systemMessage": msg})
        elif ev == "SessionEnd":
            t["sessions"].pop(sid, None)
            close_if_empty(t)
        elif ev == "PreModelSwitch":
            remember_claude_default(t)
            save_tunnel(t)
            if is_ds(e.get("to_model")):
                if not open_tunnel(t, sid):
                    t["sessions"].pop(sid, None)
                    save_tunnel(t)
                    out({"hookSpecificOutput": {
                        "hookEventName": "PreModelSwitch", "permissionDecision": "deny",
                        "permissionDecisionReason": "claude-ds: the DeepSeek proxy did not start (see "
                                                    + LOG + ")"}})
        elif ev == "PostModelSwitch":
            if is_ds(e.get("to_model")):
                if sid not in t["sessions"] or base_url() != PROXY_URL:
                    open_tunnel(t, sid)
                spawn_detached([os.path.abspath(__file__), "--revert-default"])
            else:
                t["sessions"].pop(sid, None)
                close_if_empty(t)
    log(f"{ev} session={sid[:8]} model={e.get('to_model') or e.get('model') or '-'} "
        f"open_sessions={len(t['sessions'])}")


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # noqa: BLE001 - never break Claude Code
        log(f"ERROR {type(ex).__name__}: {ex}")
