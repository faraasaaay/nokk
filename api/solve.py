#!/usr/bin/env python3
"""Solve API for nokk: turn a Turnstile challenge into its response token.

  POST /solve   {"url": "...", "sitekey": "..."?, "proxy": "..."?}  ->  {"token": "..."}
  GET  /health  ->  {"ok": true, "busy": 0, "queue": 0, ...}

Standard library only: one file runs on Koyeb, Railway, Fly and a laptop with
plain `python api/solve.py`. Every solve is a fresh, short-lived `nokk` child
process, so the peak is one solve (not one per concurrent request) and memory
returns to baseline as soon as the token is printed. Solves are capped by
NOKK_SOLVE_CONCURRENCY (default 1, because the child is CPU-bound) and
NOKK_SOLVE_TIMEOUT (default 60 s, which bounds queueing plus the solve).

Environment:
  PORT, HOST                  listen address (defaults 8000, 0.0.0.0)
  NOKK_BIN                    nokk binary (default: next to this file, then $PATH)
  NOKK_SOLVE_TIMEOUT          seconds per solve, queue included (default 60)
  NOKK_SOLVE_CONCURRENCY      simultaneous solves (default 1)
  NOKK_SOLVE_WORKDIR          cwd for the child
  NOKK_GC_HINT_MS / NOKK_MAX_HEAP_MB / NOKK_NO_SPARE_REALMS  passed to the child.
                              gc hint defaults to 0: measured ~575 -> ~430 MB peak
  API_TOKEN                   optional Bearer token for /solve (health stays open)
  API_HEALTH_CACHE_DIR        nokk's V8 snapshot cache (default <tmp>/nokk-cache);
                              with the container's root filesystem read-only, the
                              first solve then builds the snapshot once per warm
                              instance instead of every request
  API_ALLOW_PRIVATE_TARGETS=1 to let /solve reach private/loopback hosts

Deploy: root `Dockerfile` target `solve-api`, `api/Dockerfile`, or `koyeb.yaml`.
URLs, sitekeys and proxy docs: api/README.md.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

VERSION = "1.0.0"
MAX_BODY = 64 * 1024
MAX_ACTIVE = 32
PUBLIC_MIN_TTL = 30.0
MAX_TTL = 900.0

# Report the widget's answer without touching the page's APIs (its report
# records queried selectors): the token sits in the hidden cf-turnstile-response
# input, which the engine's own tree walk can read; the escape hatch covers an
# integration whose token never reaches that input.
FIND_TOKEN = r"""
(() => {
  try {
    if (typeof __pt_widgetToken === 'function') {
      const t = __pt_widgetToken();
      if (typeof t === 'string' && t.length > 0) return JSON.stringify({ token: t });
    }
  } catch (e) {}
  try {
    for (const c of document.querySelectorAll('input, textarea')) {
      const n = c.name || c.getAttribute('name') || '';
      if (/^(cf-turnstile-response|g-recaptcha-response|h-captcha-response)$/.test(n)) {
        const v = c.value;
        if (typeof v === 'string' && v.length > 0) return JSON.stringify({ token: v });
      }
    }
  } catch (e) {}
  return JSON.stringify({});
})()
"""


# --- small helpers -----------------------------------------------------------


def env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def safe_json(obj):
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def host_is_public(host):
    """False for names that resolve to nothing public (loopback, link-local,
    RFC1918, IPv6 local, single-label names). The child repeats the check after
    DNS, and the browser then enforces it per request."""
    h = (host or "").strip().strip("[]").lower().rstrip(".")
    if not h or h in ("localhost", "ip6-localhost", "ip6-loopback"):
        return False
    if h.endswith(".localhost") or h.endswith(".local") or h.endswith(".internal") or h.endswith(".home.arpa"):
        return False
    if h.startswith("0."):
        return False
    if ":" in h:
        if h == "::1" or h.startswith("fe80:") or h.startswith("ff") or h.startswith("fc") or h.startswith("fd"):
            return False
        if h.startswith("::ffff:"):
            return host_is_public(h[len("::ffff:"):])
        return True
    try:
        o = [int(x) for x in h.split(".")]
    except ValueError:
        return "." in h  # a bare name is not a public target
    if len(o) != 4 or any(x < 0 or x > 255 for x in o):
        return False
    return not (
        o[0] in (0, 10, 127)
        or (o[0] == 100 and 64 <= o[1] <= 127)
        or o[0] == 169 and o[1] == 254
        or (o[0] == 172 and 16 <= o[1] <= 31)
        or (o[0] == 192 and o[1] == 168)
        or (o[0] == 192 and o[1] == 0 and o[2] == 0 and o[3] == 0)
        or (o[0] == 198 and 18 <= o[1] <= 19)
        or (o[0] == 198 and o[1] == 51 and o[2] == 100)
        or (o[0] == 203 and o[1] == 0 and o[2] == 113)
        or o[0] >= 224
    )


def validate_request(obj, allow_private, max_ttl):
    """Turn the POST body into (url, sitekey, proxy, timeout) or raise ValueError.

    `url` may be omitted when `sitekey` is given: the solver then loads a tiny
    host page on challenges.cloudflare.com that renders the widget for that key.
    """
    if not isinstance(obj, dict):
        raise ValueError("body must be a JSON object")
    url = obj.get("url")
    if url is not None and not isinstance(url, str):
        raise ValueError("url must be a string")
    sitekey = obj.get("sitekey")
    if sitekey is not None and not isinstance(sitekey, str):
        raise ValueError("sitekey must be a string")
    url = (url or "").strip()
    sitekey = (sitekey or "").strip()
    if not url and not sitekey:
        raise ValueError("url or sitekey is required")
    if url:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https"):
            raise ValueError("url must be http(s)")
        if not parts.hostname:
            raise ValueError("url has no host")
        if not allow_private and not host_is_public(parts.hostname):
            raise ValueError("refusing to reach a private or loopback host")
    proxy = obj.get("proxy")
    if proxy not in (None, ""):
        if not isinstance(proxy, str):
            raise ValueError("proxy must be a string")
        p = urlsplit(proxy)
        if p.scheme.lower() not in ("http", "https", "socks5", "socks5h") or not p.hostname or not p.port:
            raise ValueError("proxy must be scheme://[user:pass@]host:port")
    timeout = obj.get("timeout")
    if timeout is None:
        timeout = max_ttl
    elif not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        raise ValueError("timeout must be a number")
    timeout = max(PUBLIC_MIN_TTL, min(float(timeout), max_ttl))
    return url, (sitekey or None), (proxy or None), timeout


def host_page(sitekey):
    # Escape `<` so a key can never close the inline <script> element.
    key = json.dumps(sitekey.replace("<", "\\u003c"))
    return (
        "<!doctype html><html><head><meta charset=utf-8><title>turnstile</title></head><body>"
        '<div id="w"></div>'
        "<script>"
        "function __onload(){ try { window.turnstile.render('#w', { sitekey: " + key +
        ", callback: function(t){ var i = document.querySelector('input[name=\"cf-turnstile-response\"]');"
        " if (!i) { i = document.createElement('input'); i.type = 'hidden';"
        " i.name = 'cf-turnstile-response'; document.body.appendChild(i); } i.value = t; } });"
        " } catch (e) {} }"
        "</script>"
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=__onload&render=explicit" async></script>'
        "</body></html>"
    )


def solve_budget(wall_timeout):
    """The CLI's `--solve-challenge` budget for a wrapper wall timeout.

    `--solve-challenge N` spends N seconds *after* the page load (~1-3 s) and
    startup, then the CLI still has to print its JSON and exit: the wrapper's
    wall timeout has to be strictly larger than N plus that tail. Leaving the
    same N for both (earlier: 60 and 60) killed the child at 60 s exactly when
    the challenge was about to time out, so the API answered 504 instead of
    the 424 the CLI's own JSON would have produced."""
    return int(max(5, wall_timeout - max(5.0, min(15.0, wall_timeout * 0.2))))


def build_command(bin_path, load_url, timeout, proxy=None):
    """argv for nokk. nokk's client ignores HTTP_PROXY by design (a fingerprint
    must not depend on the host's env), so the proxy goes on the command line.
    The child's argv is host-local (same container); credentials in our own
    process list are the cost of the engine's explicit-proxy-only design.

    `timeout` is the wrapper wall timeout; the CLI gets the smaller budget."""
    js_timeout = solve_budget(timeout)
    cmd = [
        bin_path,
        "--log", "error",
        "--load", load_url,
        "--solve-challenge", str(js_timeout),
        "--json",
        "--max-contexts", "3",
    ]
    if proxy:
        cmd += ["--proxy", proxy]
    # Last: clap treats the value of `--eval` greedily, so no option may follow it.
    cmd += ["--eval", FIND_TOKEN]
    return cmd


def host_page_data_url(sitekey):
    """A `data:` document carrying the host page — no server, no network for the
    host itself. The CLI loads it as a document; the widget script inside still
    comes from challenges.cloudflare.com over the fingerprinted client."""
    import base64

    return "data:text/html;base64," + base64.b64encode(host_page(sitekey).encode("utf-8")).decode("ascii")


def child_env(base_env, health_cache):
    """Environment for the child: memory levers on by default and a
    world-writeable snapshot cache. Proxy credentials are not here: the engine
    reads the proxy from `--proxy`, not from the environment."""
    env = {k: v for k, v in base_env.items() if k.lower() != "http_proxy" and k.lower() != "https_proxy"}
    env.setdefault("NOKK_GC_HINT_MS", "0")
    if health_cache:
        env.setdefault("NOKK_CACHE_DIR", health_cache)
    return env


def parse_output(raw):
    """Last line of stdout that is a JSON object wins: a page's own debug output
    can precede the result line."""
    out = None
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out = obj
    return out


def extract_token(result):
    ev = result.get("eval")
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except ValueError:
            ev = None
    if isinstance(ev, dict):
        t = ev.get("token")
        if isinstance(t, str) and t:
            return t
    return None


def solve_verdict(result):
    """(ok, error) from nokk's --json object."""
    if not isinstance(result, dict):
        return False, "solver produced no result"
    if result.get("ok") is False:
        err = result.get("error")
        if isinstance(err, dict):
            return False, str(err.get("message") or err.get("kind") or "solver error")
        return False, "solver failed"
    challenge = result.get("challenge") or {}
    status = challenge.get("result") if isinstance(challenge, dict) else None
    still_up = challenge.get("still_up") if isinstance(challenge, dict) else None
    if status == "token-issued":
        return True, None
    if challenge.get("still_up") is True or status == "timeout":
        return False, "challenge did not clear (timeout)"
    if status == "no-challenge" and still_up is not True:
        return False, "no challenge on the page"
    if status is None and not still_up:
        # A run that did not report a challenge outcome is judged by its token.
        return True, None
    return False, f"challenge ended: {status or 'unknown'}"


def run_solve(bin_path, payload, base_env, health_cache, workdir):
    """Run one solve; returns (http_status, body_dict). Runs in a worker thread."""
    started = time.monotonic()
    timeout = payload["timeout"]
    proxy = payload["proxy"]
    load_url = host_page_data_url(payload["sitekey"]) if payload["bare"] else payload["url"]
    cmd = build_command(bin_path, load_url, timeout, proxy)
    env = child_env(base_env, health_cache)
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            cwd=workdir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 504, {"error": "solve timed out"}
    except OSError as e:
        return 500, {"error": f"could not run solver: {e}"}
    result = parse_output(proc.stdout)
    token = extract_token(result)
    ok, why = solve_verdict(result)
    # The token is the answer: a cached stale widget value can surface in `eval`
    # on a run that ended in a challenge failure, so only trust it when the run
    # itself did not fail or report a still-up gate.
    failed = result is None or result.get("ok") is False or bool((result.get("challenge") or {}).get("still_up"))
    if token and not failed and proc.returncode in (0, 3):
        return 200, {"token": token, "elapsed_ms": int((time.monotonic() - started) * 1000)}
    if proc.returncode == 3:
        return 424, {"error": why or "challenge did not clear"}
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        if stderr:
            tail = stderr.splitlines()[-1][:300]
            return 502, {"error": f"solver failed: {tail}"}
        return 502, {"error": "solver failed"}
    return 424, {"error": why or "no token in the page"}


# --- server state ------------------------------------------------------------


class State:
    def __init__(self, bin_path, env):
        self.bin_path = bin_path
        self.env = env
        self.concurrency = max(1, int(env_int("NOKK_SOLVE_CONCURRENCY", 1)))
        self.timeout = float(env_int("NOKK_SOLVE_TIMEOUT", 60))
        self.allow_private = env.get("API_ALLOW_PRIVATE_TARGETS") == "1"
        self.token = env.get("API_TOKEN") or None
        self.health_cache = env.get("API_HEALTH_CACHE_DIR") or os.path.join(tempfile.gettempdir(), "nokk-cache")
        self.workdir = env.get("NOKK_SOLVE_WORKDIR") or None
        self._sem = threading.BoundedSemaphore(self.concurrency)
        self._lock = threading.Lock()
        self.active = 0
        self.queued = 0
        self.started = time.time()
        self.outcomes = {"ok": 0, "err": 0}

    def try_enqueue(self):
        """Reserve a queue slot. `MAX_ACTIVE` (plus this worker's queue) bounds
        the whole server: the semaphore already bounds active solves."""
        with self._lock:
            if self.queued >= max(1, self.concurrency) * MAX_ACTIVE:
                return False
            self.queued += 1
            return True

    def peek_slot(self):
        """Whether a new request would wait: without peeking we cannot tell
        before the semaphore is acquired."""
        with self._lock:
            return self.queued > self.concurrency

    def start_job(self):
        with self._lock:
            self.queued -= 1
            self.active += 1

    def end_job(self, ok):
        with self._lock:
            self.active -= 1
            self.outcomes["ok" if ok else "err"] += 1

    def snapshot(self):
        with self._lock:
            busy = self.active
            queued = self.queued
            outcomes = dict(self.outcomes)
        return {
            "ok": True,
            "service": "nokk-solve",
            "version": VERSION,
            "busy": busy,
            "queue": queued,
            "concurrency": self.concurrency,
            "uptime_s": int(time.time() - self.started),
            "solver": self.bin_path is not None,
            "solves": outcomes,
        }


def find_nokk(env):
    explicit = env.get("NOKK_BIN")
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [explicit] if explicit else []
    candidates += [os.path.join(here, "nokk"), os.path.join(here, "nokk.exe")]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return os.path.abspath(c)
    return shutil.which("nokk")


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "nokk-solve/" + VERSION
        timeout = 120

        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _send(self, status, body):
            data = safe_json(body)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _auth(self):
            if not state.token:
                return True
            got = self.headers.get("Authorization", "")
            if got.startswith("Bearer "):
                got = got[len("Bearer "):]
            if got == state.token:
                return True
            # The token also rides the query for a plain fetch() from a browser.
            q = parse_qs(urlsplit(self.path).query)
            return (q.get("token") or [None])[0] == state.token

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ("/health", "/healthz"):
                self._send(200, state.snapshot())
                return
            if path == "/":
                self._send(200, {
                    "service": "nokk-solve",
                    "version": VERSION,
                    "endpoints": {"health": "GET /health", "solve": "POST /solve"},
                    "docs": "POST /solve {\"url\": ..., \"sitekey\": ..., \"proxy\": ...} -> {\"token\": ...}",
                })
                return
            self._send(404, {"error": "not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            if path != "/solve":
                self._send(404, {"error": "not found"})
                return
            if not self._auth():
                self._send(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_BODY:
                self._send(413 if length > MAX_BODY else 400, {"error": "body must be 1-64 KB of JSON"})
                return
            try:
                raw = self.rfile.read(length)
                obj = json.loads(raw.decode("utf-8"))
                url, sitekey, proxy, timeout = validate_request(obj, state.allow_private, state.timeout)
            except ValueError as e:
                self._send(400, {"error": str(e)})
                return
            except Exception:
                self._send(400, {"error": "invalid JSON body"})
                return
            if state.bin_path is None:
                self._send(503, {"error": "nokk binary not found (set NOKK_BIN)"})
                return
            if not sitekey:
                self._send(400, {"error": "sitekey is required"})
                return
            if not state.try_enqueue():
                self._send(429, {"error": "too many queued solves; retry shortly"})
                return
            was_busy = state.peek_slot()
            state._sem.acquire()
            state.start_job()
            status, body, ok = 500, {"error": "internal error"}, False
            try:
                payload = {
                    "url": url,
                    "sitekey": sitekey,
                    "proxy": proxy,
                    "timeout": timeout,
                    # No page given: the sitekey alone gets a host page with the widget.
                    "bare": not url,
                }
                status, body = run_solve(state.bin_path, payload, state.env, state.health_cache, state.workdir)
                ok = status == 200
                if was_busy and status == 200:
                    body["queued"] = True
            finally:
                state._sem.release()
                state.end_job(ok)
            self._send(status, body)

    return Handler


def main():
    env = dict(os.environ)
    state = State(find_nokk(env), env)
    addr = env.get("HOST", "0.0.0.0")
    port = env_int("PORT", 8000)
    server = ThreadingHTTPServer((addr, port), make_handler(state))
    server.daemon_threads = True
    print(f"nokk-solve listening on http://{addr}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
