#!/usr/bin/env python3
"""Stage 4 smoke test for web-based AI tools, following the webapp-testing skill.

Opens a locally running tool in headless Chrome, waits for the page to settle,
and saves evidence for an honest review:
  <out>/screenshot.png   full viewport screenshot
  <out>/console.log      browser console messages, page errors, failed requests
  <out>/smoke.json       result summary (status, title, timings, counts)

Uses Playwright when the Python package is installed; otherwise falls back to
the Chrome DevTools Protocol with Google Chrome/Chromium and the standard
library only (no downloads).

By default only local URLs are allowed (localhost / 127.0.0.1 / file://), so a
smoke test never touches someone else's site by accident. Pass --allow-remote
for a public demo page.

Usage:
  python3 scripts/smoke_webapp.py --url http://localhost:4173 --out /workspace/tool-tests/<slug>/smoke
  python3 scripts/smoke_webapp.py --server "npm run dev" --port 5173 --out <dir>
  (the --server form uses skills/webapp-testing/scripts/with_server.py)
"""
import argparse
import importlib.util
import base64
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WITH_SERVER = ROOT / "skills" / "webapp-testing" / "scripts" / "with_server.py"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def is_local(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme == "file":
        return True
    return p.scheme in ("http", "https") and (p.hostname or "").lower() in LOCAL_HOSTS


def find_chrome():
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        path = shutil.which(name)
        if path:
            return path
    return None


# ------------------------------------------------------------- Playwright path
def run_playwright(url, out, wait_ms, timeout_ms):
    from playwright.sync_api import sync_playwright
    logs = []
    result = {"engine": "playwright"}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.on("console", lambda m: logs.append(f"[{m.type}] {m.text}"))
        page.on("pageerror", lambda e: logs.append(f"[pageerror] {e}"))
        page.on("requestfailed", lambda r: logs.append(f"[requestfailed] {r.url} {r.failure}"))
        t0 = time.monotonic()
        resp = page.goto(url, timeout=timeout_ms)
        try:
            page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except Exception:
            logs.append("[warn] networkidle not reached before timeout")
        page.wait_for_timeout(wait_ms)
        result["load_seconds"] = round(time.monotonic() - t0, 3)
        result["http_status"] = resp.status if resp else None
        result["title"] = page.title()
        page.screenshot(path=str(out / "screenshot.png"), full_page=True)
        browser.close()
    return result, logs


# --------------------------------------------------------- stdlib CDP fallback
class WS:
    """Tiny WebSocket client (RFC 6455) sufficient for Chrome DevTools."""

    def __init__(self, url, timeout=30):
        p = urllib.parse.urlsplit(url)
        self.sock = socket.create_connection((p.hostname, p.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = p.path + (("?" + p.query) if p.query else "")
        req = (f"GET {path} HTTP/1.1\r\nHost: {p.hostname}:{p.port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("websocket handshake failed")
            buf += chunk
        if b" 101 " not in buf.split(b"\r\n", 1)[0]:
            raise RuntimeError("websocket upgrade rejected")
        self.rest = buf.split(b"\r\n\r\n", 1)[1]

    def _read(self, n):
        while len(self.rest) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("websocket closed")
            self.rest += chunk
        data, self.rest = self.rest[:n], self.rest[n:]
        return data

    def send(self, text):
        payload = text.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self):
        message = b""
        while True:
            b1, b2 = self._read(2)
            fin, opcode, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:  # ping
                continue
            if opcode == 0x8:
                raise RuntimeError("websocket closed by chrome")
            message += data
            if fin:
                return message.decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def run_cdp(url, out, wait_ms, timeout_ms):
    chrome = find_chrome()
    if not chrome:
        raise RuntimeError("neither Playwright nor Chrome/Chromium is installed")
    logs = []
    result = {"engine": "chrome-cdp"}
    profile = tempfile.mkdtemp(prefix="smoke-chrome-")
    port_sock = socket.socket()
    port_sock.bind(("127.0.0.1", 0))
    port = port_sock.getsockname()[1]
    port_sock.close()
    proc = subprocess.Popen([
        chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
        f"--user-data-dir={profile}", f"--remote-debugging-port={port}", "--window-size=1440,960", "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=(os.name == "posix"))
    ws = None
    try:
        target = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and target is None:
            try:
                tabs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=2).read())
                target = next((t for t in tabs if t.get("type") == "page"), None)
            except (OSError, ValueError):
                time.sleep(0.3)
        if not target:
            raise RuntimeError("Chrome DevTools endpoint did not start")
        ws = WS(target["webSocketDebuggerUrl"], timeout=max(30, timeout_ms / 1000 + 5))
        msg_id = 0
        events = []

        def call(method, params=None):
            nonlocal msg_id
            msg_id += 1
            my = msg_id
            ws.send(json.dumps({"id": my, "method": method, "params": params or {}}))
            while True:
                m = json.loads(ws.recv())
                if m.get("id") == my:
                    if "error" in m:
                        raise RuntimeError(f"{method}: {m['error'].get('message')}")
                    return m.get("result", {})
                events.append(m)

        def drain(seconds, until_loaded=False):
            end = time.monotonic() + seconds
            ws.sock.settimeout(0.5)
            while time.monotonic() < end:
                if until_loaded and any(e.get("method") == "Page.loadEventFired" for e in events):
                    break
                try:
                    events.append(json.loads(ws.recv()))
                except (socket.timeout, TimeoutError):
                    pass
            ws.sock.settimeout(30)

        call("Page.enable")
        call("Runtime.enable")
        call("Log.enable")
        call("Network.enable")
        t0 = time.monotonic()
        nav = call("Page.navigate", {"url": url})
        if nav.get("errorText"):
            raise RuntimeError(f"navigation failed: {nav['errorText']}")
        drain(timeout_ms / 1000, until_loaded=True)
        loaded = any(e.get("method") == "Page.loadEventFired" for e in events)
        drain(wait_ms / 1000)
        result["load_seconds"] = round(time.monotonic() - t0, 3)
        result["loaded"] = loaded
        status = None
        for e in events:
            if e.get("method") == "Network.responseReceived" and e["params"].get("type") == "Document" and status is None:
                status = e["params"]["response"].get("status")
        result["http_status"] = status
        result["title"] = call("Runtime.evaluate", {"expression": "document.title", "returnByValue": True}).get("result", {}).get("value")
        shot = call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
        (out / "screenshot.png").write_bytes(base64.b64decode(shot["data"]))
        for e in events:
            meth, prm = e.get("method"), e.get("params", {})
            if meth == "Runtime.consoleAPICalled":
                args = " ".join(str(a.get("value", a.get("description", ""))) for a in prm.get("args", []))
                logs.append(f"[{prm.get('type')}] {args}")
            elif meth == "Runtime.exceptionThrown":
                d = prm.get("exceptionDetails", {})
                logs.append(f"[pageerror] {d.get('text')} {(d.get('exception') or {}).get('description', '')}".strip())
            elif meth == "Log.entryAdded":
                en = prm.get("entry", {})
                logs.append(f"[{en.get('level')}] {en.get('text')}")
            elif meth == "Network.loadingFailed":
                logs.append(f"[requestfailed] {prm.get('errorText')}")
        return result, logs
    finally:
        try:
            if ws:
                ws.close()
        finally:
            try:
                helper = load_server_helper()
                helper.stop_server(proc)
            finally:
                shutil.rmtree(profile, ignore_errors=True)


def load_server_helper():
    spec = importlib.util.spec_from_file_location("with_server", WITH_SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def smoke(url, out, wait_ms, timeout_ms):
    out.mkdir(parents=True, exist_ok=True)
    try:
        import playwright  # noqa: F401
        runner = run_playwright
    except ImportError:
        runner = run_cdp
    result = {"url": url, "ok": False}
    logs = []
    try:
        r, logs = runner(url, out, wait_ms, timeout_ms)
        result.update(r)
        status = result.get("http_status")
        result["ok"] = (status is None and urllib.parse.urlsplit(url).scheme == "file") or (isinstance(status, int) and status < 400)
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
    result["console_messages"] = len(logs)
    result["console_errors"] = sum(1 for l in logs if l.startswith(("[error", "[pageerror", "[requestfailed")))
    result["screenshot"] = str(out / "screenshot.png") if (out / "screenshot.png").exists() else None
    (out / "console.log").write_text("\n".join(logs) + ("\n" if logs else ""), encoding="utf-8")
    (out / "smoke.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def run_with_server(cmd):
    """Run the server helper and forward termination so it stops its servers."""
    child = subprocess.Popen(cmd)

    def forward(signum, frame):
        if child.poll() is None:
            child.send_signal(signum)

    previous = None
    try:
        if os.name == "posix":
            previous = signal.signal(signal.SIGTERM, forward)
        try:
            return child.wait()
        except KeyboardInterrupt:
            # Preserve subprocess.call behavior on Ctrl+C.
            child.kill()
            child.wait()
            raise
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--wait-ms", type=int, default=1500, help="extra settle time after load")
    ap.add_argument("--timeout-ms", type=int, default=30000)
    ap.add_argument("--allow-remote", action="store_true")
    ap.add_argument("--server", help="command that starts the tool's local server first")
    ap.add_argument("--port", type=int, help="port the --server command listens on")
    ap.add_argument("--inside-server", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if not args.allow_remote and not is_local(args.url):
        print(f"ERROR: {args.url} is not local; pass --allow-remote to test a public page", file=sys.stderr)
        return 1
    if args.server and not args.inside_server:
        if not args.port:
            ap.error("--server needs --port")
        cmd = [sys.executable, str(WITH_SERVER), "--server", args.server, "--port", str(args.port), "--",
               sys.executable, str(Path(__file__).resolve()), "--url", args.url, "--out", args.out,
               "--wait-ms", str(args.wait_ms), "--timeout-ms", str(args.timeout_ms), "--inside-server"]
        if args.allow_remote:
            cmd.append("--allow-remote")
        return run_with_server(cmd)
    result = smoke(args.url, Path(args.out), args.wait_ms, args.timeout_ms)
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    if os.name == "posix":

        def terminate(signum, frame):
            raise SystemExit(128 + signum)

        # The outer wrapper forwards SIGTERM to its helper instead of exiting.
        signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
