#!/usr/bin/env python3
"""Offline tests for the solve API. No network, no nokk build needed: a fake
`nokk` executable prints the same JSON the real one does.

  python api/test_solve.py
"""

import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import solve as api  # noqa: E402

# A fake solver body: records its argv and environment, then prints a nokk
# `--json` line with the token in `eval`. FAKE_MODE selects the answer. On
# Windows a .py is not directly executable, so the test writes a .cmd shim.
FAKE_BODY = r'''
import json, os, sys, time
mode = os.environ.get("FAKE_MODE", "token")
for key, path in (("FAKE_ARGV", "argv"), ("FAKE_ENV", "env")):
    try:
        open(os.environ[key], "w").write(json.dumps(sys.argv if path == "argv" else dict(os.environ)))
    except Exception:
        pass
if mode == "slow":
    time.sleep(3)
if mode == "fail":
    print(json.dumps({"ok": False, "error": {"kind": "timeout", "message": "challenge did not clear"}}))
    sys.exit(1)
if mode == "nochallenge":
    print(json.dumps({"ok": True, "eval": "{}", "challenge": {"found": "none", "result": "no-challenge", "still_up": False}}))
    sys.exit(0)
token = os.environ.get("FAKE_TOKEN", "0.TOKEN123")
print(json.dumps({
    "ok": True,
    "url": "https://example.com/",
    "eval": json.dumps({"token": token}),
    "challenge": {"found": "turnstile-widget", "result": "token-issued", "still_up": False},
}))
'''

def write_fake(tmp):
    """Write the fake solver and return a path that runs it on this platform."""
    body = os.path.join(tmp, "fake_body.py")
    with open(body, "w") as f:
        f.write(FAKE_BODY)
    if os.name != "nt":
        path = os.path.join(tmp, "nokk")
        with open(path, "w") as f:
            f.write("#!/bin/sh\nexec \"$FAKE_PY\" \"$FAKE_BODY\" \"$@\"\n")
        os.chmod(path, 0o755)
        return path, {"FAKE_PY": sys.executable, "FAKE_BODY": body}
    # Windows: a .cmd that hands argv to the real interpreter.
    path = os.path.join(tmp, "nokk.cmd")
    with open(path, "w") as f:
        f.write("@echo off\r\n\"%FAKE_PY%\" \"%FAKE_BODY%\" %*\r\n")
    return path, {"FAKE_PY": sys.executable, "FAKE_BODY": body}


class Unit(unittest.TestCase):
    def test_validation(self):
        with self.assertRaises(ValueError):
            api.validate_request({"url": "ftp://x"}, False, 60)
        with self.assertRaises(ValueError):
            api.validate_request({"url": "http://127.0.0.1/"}, False, 60)
        with self.assertRaises(ValueError):
            api.validate_request({"url": "https://example.com", "sitekey": "k", "proxy": "not a proxy"}, False, 60)
        with self.assertRaises(ValueError):
            api.validate_request({}, False, 60)
        # a URL without a sitekey is valid too: the page may carry the widget
        self.assertEqual(api.validate_request({"url": "https://example.com"}, False, 60)[1], None)
        url, key, proxy, t = api.validate_request(
            {"url": "https://example.com/p", "sitekey": "k", "proxy": "http://u:p@h:1"}, True, 60)
        self.assertEqual((url, key, proxy), ("https://example.com/p", "k", "http://u:p@h:1"))
        self.assertEqual(t, 60)
        # a short timeout is lifted to the minimum ttl
        self.assertEqual(api.validate_request({"url": "https://example.com", "sitekey": "k", "timeout": 5}, False, 60)[3], 30)
        # sitekey alone: no page given, the API builds the host page
        self.assertEqual(api.validate_request({"sitekey": "k"}, False, 60)[:2], ("", "k"))

    def test_public_hosts(self):
        for h in ("example.com", "a.b.example.org", "8.8.8.8", "1.2.3.4", "2606:4700::1111"):
            self.assertTrue(api.host_is_public(h), h)
        for h in ("localhost", "127.0.0.1", "10.0.0.1", "192.168.1.2", "172.16.0.1",
                  "169.254.1.1", "0.0.0.0", "::1", "fe80::1", "fd00::1", "intranet"):
            self.assertFalse(api.host_is_public(h), h)

    def test_parse_and_extract(self):
        raw = b"debug noise\n{}\n" + json.dumps({"ok": True, "eval": json.dumps({"token": "T"})}).encode()
        out = api.parse_output(raw)
        self.assertEqual(api.extract_token(out), "T")
        self.assertEqual(api.solve_verdict(out), (True, None))
        self.assertEqual(api.solve_verdict({"ok": True, "eval": "{}", "challenge": {"result": "no-challenge"}}),
                         (False, "no challenge on the page"))

    def test_host_page(self):
        html = api.host_page("0x4A")
        self.assertIn("challenges.cloudflare.com", html)
        self.assertIn("0x4A", html)
        self.assertIn("cf-turnstile-response", html)
        # a key cannot break out of the inline script
        self.assertNotIn("</script><script>", api.host_page("</script><script>x"))
        url = api.host_page_data_url("0x4A")
        self.assertTrue(url.startswith("data:text/html;base64,"))
        self.assertNotIn("__SITEKEY__", url)

    def test_child_env(self):
        env = api.child_env({"HTTP_PROXY": "bad", "API_STUFF": "1"}, "/cache")
        # the engine ignores HTTP_PROXY by design; we drop it rather than imply it works
        self.assertNotIn("HTTP_PROXY", env)
        self.assertEqual(env["NOKK_GC_HINT_MS"], "0")
        self.assertEqual(env["NOKK_CACHE_DIR"], "/cache")
        self.assertEqual(env["API_STUFF"], "1")

    def test_command(self):
        cmd = api.build_command("/bin/nokk", "https://example.com", 40)
        self.assertEqual(cmd[0], "/bin/nokk")
        self.assertIn("--json", cmd)
        # the CLI budget is strictly smaller than the wrapper wall timeout
        cli_budget = int(cmd[cmd.index("--solve-challenge") + 1])
        self.assertLess(cli_budget, 40)
        self.assertGreaterEqual(cli_budget, 5)
        self.assertIn("--eval", cmd)
        self.assertNotIn("--proxy", cmd)
        # a proxy is passed explicitly (engine's client does not read HTTP_PROXY)
        with_proxy = api.build_command("/bin/nokk", "https://example.com", 40, "http://u:p@h:1")
        self.assertEqual(with_proxy[with_proxy.index("--proxy") + 1], "http://u:p@h:1")
        # --eval takes a greedy value in clap: nothing may follow it
        self.assertEqual(with_proxy[-2], "--eval")

    def test_solve_budget_margin(self):
        # 60 s wall -> 48 s CLI budget: the child can finish and print its JSON
        self.assertEqual(api.solve_budget(60), 48)
        self.assertEqual(api.solve_budget(30), 24)
        self.assertEqual(api.solve_budget(10), 5)
        self.assertLess(api.solve_budget(90), 90)


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.fake, fake_env = write_fake(cls.tmp)
        cls.argv_file = os.path.join(cls.tmp, "argv.json")
        cls.env_file = os.path.join(cls.tmp, "env.json")
        cls.env = {
            "PATH": os.environ.get("PATH", ""),
            "SystemRoot": os.environ.get("SystemRoot", ""),
            "NOKK_BIN": cls.fake,
            "NOKK_SOLVE_CONCURRENCY": "1",
            "NOKK_SOLVE_TIMEOUT": "30",
            "FAKE_ARGV": cls.argv_file,
            "FAKE_ENV": cls.env_file,
            **fake_env,
        }
        cls.state = api.State(cls.fake, cls.env)
        cls.server = api.ThreadingHTTPServer(("127.0.0.1", 0), api.make_handler(cls.state))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        c.request(method, path, json.dumps(body).encode() if body is not None else None, h)
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    def test_health(self):
        status, body = self.req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["concurrency"], 1)
        self.assertTrue(body["solver"])

    def test_solve_token(self):
        self.state.env.update({"FAKE_MODE": "token", "FAKE_TOKEN": "0.ABC"})
        status, body = self.req("POST", "/solve", {"url": "https://example.com/x", "sitekey": "0x1"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["token"], "0.ABC")
        with open(self.argv_file) as f:
            argv = json.load(f)
        self.assertIn("https://example.com/x", " ".join(argv))
        self.assertNotIn("--proxy", argv)
        with open(self.env_file) as f:
            env = json.load(f)
        self.assertEqual(env.get("NOKK_GC_HINT_MS"), "0")
        self.assertNotIn("HTTP_PROXY", env)

    def test_solve_sitekey_only(self):
        self.state.env.update({"FAKE_MODE": "token", "FAKE_TOKEN": "0.KEY"})
        status, body = self.req("POST", "/solve", {"sitekey": "0x1"})
        self.assertEqual(status, 200, body)
        with open(self.argv_file) as f:
            argv = f.read()
        self.assertIn("data:text/html;base64,", argv)
        with open(self.argv_file) as f:
            argv = json.load(f)
        self.assertTrue(any(a.startswith("data:text/html;base64,") for a in argv))

    def test_proxy_via_argv(self):
        self.state.env.update({"FAKE_MODE": "token", "FAKE_TOKEN": "0.P"})
        status, body = self.req("POST", "/solve", {
            "url": "https://example.com/", "sitekey": "k", "proxy": "http://u:p@h:1"})
        self.assertEqual(status, 200, body)
        with open(self.argv_file) as f:
            argv = json.load(f)
        self.assertEqual(argv[argv.index("--proxy") + 1], "http://u:p@h:1")

    def test_solve_no_token(self):
        self.state.env.update({"FAKE_MODE": "nochallenge"})
        status, body = self.req("POST", "/solve", {"url": "https://example.com/", "sitekey": "0x1"})
        self.assertEqual(status, 424, body)
        self.assertIn("error", body)

    def test_solve_failure(self):
        self.state.env.update({"FAKE_MODE": "fail"})
        status, body = self.req("POST", "/solve", {"url": "https://example.com/", "sitekey": "0x1"})
        self.assertEqual(status, 502, body)

    def test_bad_requests(self):
        self.assertEqual(self.req("POST", "/solve", {"url": "ftp://x", "sitekey": "k"})[0], 400)
        self.assertEqual(self.req("POST", "/solve", {"url": "http://127.0.0.1/", "sitekey": "k"})[0], 400)
        self.assertEqual(self.req("POST", "/solve", {"url": "https://example.com/"})[0], 400)
        self.assertEqual(self.req("GET", "/nope")[0], 404)

    def test_auth(self):
        self.state.token = "s3cret"
        try:
            self.assertEqual(self.req("POST", "/solve", {"url": "https://example.com/", "sitekey": "k"})[0], 401)
            self.assertEqual(self.req("GET", "/health")[0], 200)
            self.assertEqual(self.req("GET", "/health", headers={"Authorization": "Bearer wrong"})[0], 200)
            self.state.env.update({"FAKE_MODE": "token", "FAKE_TOKEN": "0.A"})
            self.assertEqual(self.req("POST", "/solve?token=s3cret",
                                      {"url": "https://example.com/", "sitekey": "k"})[0], 200)
        finally:
            self.state.token = None

    def test_queue_limit(self):
        self.state.env.update({"FAKE_MODE": "slow"})
        results = []
        def fire():
            results.append(self.req("POST", "/solve", {"url": "https://example.com/", "sitekey": "k"}))
        t = threading.Thread(target=fire, daemon=True)
        t.start()
        time.sleep(0.3)
        old_max = api.MAX_ACTIVE
        api.MAX_ACTIVE = 0  # max(1, concurrency) * 0 == 0, so any queued slot is refused
        try:
            status, body = self.req("POST", "/solve", {"url": "https://example.com/", "sitekey": "k"})
            self.assertEqual(status, 429, body)
        finally:
            api.MAX_ACTIVE = old_max
            t.join(timeout=10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
