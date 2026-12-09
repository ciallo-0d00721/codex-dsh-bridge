"""Loopback-only DSH monitor. No task dispatch, credential access or remote assets."""
from __future__ import annotations

import hmac
import ctypes
from ctypes import wintypes
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import threading
import time
import webbrowser

import bridge
from local_settings import (CONTEXT_HEADROOM, DEFAULTS, EFFORTS, RUNTIME_CONTEXT_WINDOW,
                            SettingsConflict, SettingsError, load_tuning, read_private_json, save_tuning)
from run_metrics import FINISH_REASONS, FIELDS

ASSETS = Path(__file__).resolve().parent / "panel-assets"
FAILURES = {"authentication", "quota", "rate_limit", "network", "provider", "max_tokens",
            "model_step_guard", "timeout", "interrupted", "runtime", "credential_missing", "verification_failed"}
EVENTS = {"step/start", "step/end", "turn/start", "turn/end", "assistant/message", "assistant/attempt",
          "request/context", "compaction/summary", "compaction/prune"}


def number(value, *, positive=False):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= (1 if positive else 0) else None


def choice(value, options):
    return value if isinstance(value, str) and value in options else None


def process_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) can terminate processes on Windows. Query only.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def public_settings() -> dict:
    base = bridge.config(local=False)
    tuning, revision = load_tuning(bridge.STATE, base)
    budget = RUNTIME_CONTEXT_WINDOW - base["max_output_tokens_per_request"]
    return {"values": tuning, "revision": revision, "efforts": list(EFFORTS),
            "model": "deepseek-flash", "max_model_steps": base["max_model_steps"],
            "timeout_seconds": base["timeout_seconds"], "output_limit": base["max_output_tokens_per_request"],
            "runtime_context_window": RUNTIME_CONTEXT_WINDOW, "context_headroom": CONTEXT_HEADROOM,
            "effective_trigger_tokens": math.floor(min(RUNTIME_CONTEXT_WINDOW * tuning["context_compaction_ratio"], budget - CONTEXT_HEADROOM)),
            "effective_retained_tokens": math.floor(budget * tuning["context_retention_ratio"])}


def run_snapshot(folder: Path) -> dict:
    metrics = read_private_json(folder / "metrics.json") or {}
    status = read_private_json(folder / "status.json") or {}
    # Legacy results have no status.json. Only whitelist facts; never send reports,
    # task text, workspace paths, tool arguments, network details or session logs.
    result = (read_private_json(folder / "result.json", 2 * 1024 * 1024) or {}) if not status else {}
    source = {**metrics, **result}
    phase = status.get("phase")
    if choice(phase, {"running", "completed", "failed"}) is None:
        phase = ("completed" if result.get("model_completed") is True else "failed") if result else "unfinished"
    started = number(status.get("started_at"))
    finished = number(status.get("finished_at"))
    if phase == "running":
        alive = process_alive(status.get("coordinator_pid"))
        deadline = number(status.get("timeout_seconds")) or 600
        if not alive or (started is not None and time.time() > started + deadline + 30):
            phase = "unfinished"
    usage = source.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    category = status.get("failure_category", result.get("failure_category"))
    tuning = status.get("tuning")
    tuning = tuning if isinstance(tuning, dict) else {}
    return {"run_id": folder.name, "phase": phase, "started_at": started, "finished_at": finished,
            "updated_at": number(source.get("updated_at")),
            "model_steps": number(source.get("model_steps")), "max_model_steps": number(status.get("max_model_steps")),
            "model_attempts": number(source.get("model_attempts")),
            "reported_model_requests": number(source.get("reported_model_requests")),
            "usage": {key: number(usage.get(key)) for key in (*FIELDS.values(), "cache_tokens", "prompt_tokens")},
            "usage_status": choice(source.get("usage_status"), {"reported", "partial", "not_reported"}) or "not_reported",
            "last_finish_reason": choice(source.get("last_finish_reason"), FINISH_REASONS),
            "failure_category": choice(category, FAILURES),
            "context_window_tokens": number(source.get("context_window_tokens"), positive=True),
            "context_pressure_tokens": number(source.get("context_pressure_tokens")),
            "compactions": number(source.get("compactions")),
            "last_event_type": choice(source.get("last_event_type"), EVENTS),
            "reasoning_effort": tuning.get("reasoning_effort") if tuning.get("reasoning_effort") in EFFORTS else None,
            **{key: number(tuning.get(key)) for key in DEFAULTS}}


def status_snapshot() -> dict:
    runs = bridge.STATE / "runs"
    folders = []
    if runs.is_dir() and not runs.is_symlink():
        for folder in runs.iterdir():
            if re.fullmatch(r"[a-f0-9]{32}", folder.name) and folder.is_dir() and not folder.is_symlink():
                try:
                    folders.append((folder.stat().st_mtime, folder))
                except OSError:
                    continue
    recent = [run_snapshot(folder) for _, folder in sorted(folders, reverse=True)[:30]]
    return {"updated_at": time.time(), "runs": recent, "active_count": sum(r["phase"] == "running" for r in recent),
            "usage_note": "只显示运行时已返回的用量；流式生成尚未结算的 Token 不包含在内。"}


class PanelServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, port=0):
        self.session = secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self.write_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), PanelHandler)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class PanelHandler(BaseHTTPRequestHandler):
    server_version = "DSHPanel"
    sys_version = ""
    timeout = 10

    def log_message(self, *args):
        pass

    def reply(self, code, data, content_type="application/json; charset=utf-8", *, cookie=False):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode() if content_type.startswith("application/json") else data
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if cookie:
            self.send_header("Set-Cookie", f"dsh_panel_{self.server.server_port}={self.server.session}; HttpOnly; SameSite=Strict; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def trusted_request(self, *, write=False) -> bool:
        if self.headers.get("Host") != self.server.origin.removeprefix("http://"):
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            return False
        if self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
            return False
        if write and origin != self.server.origin:
            return False
        return True

    def authenticated(self):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            cookie = cookies.get(f"dsh_panel_{self.server.server_port}")
            return cookie is not None and hmac.compare_digest(cookie.value, self.server.session)
        except Exception:
            return False

    def do_GET(self):
        if not self.trusted_request():
            return self.reply(403, {"error": "Only same-origin loopback requests are accepted."})
        if self.path == "/":
            html = (ASSETS / "index.html").read_bytes().replace(b"__DSH_CSRF__", self.server.csrf.encode())
            return self.reply(200, html, "text/html; charset=utf-8", cookie=True)
        if not self.authenticated():
            return self.reply(403, {"error": "Open the panel home page first."})
        if self.path in {"/panel.js", "/panel.css"}:
            return self.reply(200, (ASSETS / self.path[1:]).read_bytes(),
                              "text/javascript; charset=utf-8" if self.path.endswith(".js") else "text/css; charset=utf-8")
        try:
            if self.path == "/api/status":
                return self.reply(200, status_snapshot())
            if self.path == "/api/settings":
                return self.reply(200, public_settings())
        except Exception:
            return self.reply(503, {"error": "Local state is unavailable; inspect the bridge locally."})
        self.reply(404, {"error": "Unknown panel resource."})

    def do_POST(self):
        if (not self.trusted_request(write=True) or not self.authenticated()
                or not hmac.compare_digest(self.headers.get("X-DSH-CSRF", "").encode(), self.server.csrf.encode())):
            return self.reply(403, {"error": "Settings update refused: invalid origin or session."})
        if self.path != "/api/settings":
            return self.reply(404, {"error": "Unknown panel resource."})
        if self.headers.get("Content-Type") != "application/json" or self.headers.get("Transfer-Encoding"):
            return self.reply(415, {"error": "A bounded JSON request is required."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                return self.reply(413, {"error": "Settings request is too large or empty."})
            value = json.loads(self.rfile.read(length))
            if not isinstance(value, dict) or set(value) != {"values", "revision"} or not isinstance(value["revision"], str):
                raise SettingsError("Invalid settings request.")
            with self.server.write_lock:
                save_tuning(bridge.STATE, bridge.config(local=False), value["values"], value["revision"])
            self.reply(200, public_settings())
        except SettingsConflict as exc:
            self.reply(409, {"error": str(exc)})
        except (ValueError, TypeError, UnicodeError):
            self.reply(400, {"error": "Invalid settings. Keep retention below the effective trigger and use an offered reasoning level."})
        except Exception:
            self.reply(503, {"error": "Could not save local settings; no provider request was made."})


def serve(port=18763, *, open_browser=True):
    bridge.protect_state()
    with PanelServer(port) as server:
        bridge.save_json(bridge.STATE / "panel-server.json", {"pid": os.getpid(), "port": server.server_port})
        print(f"DSH panel: {server.origin} (local only; Ctrl+C to stop)", flush=True)
        if open_browser:
            webbrowser.open(server.origin)
        try:
            server.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass
        finally:
            metadata = read_private_json(bridge.STATE / "panel-server.json") or {}
            if metadata.get("pid") == os.getpid():
                (bridge.STATE / "panel-server.json").unlink(missing_ok=True)
