# nokk /solve API

Turns a Turnstile challenge into its response token, one fresh `nokk` process
per request. Standard library only: `python api/solve.py` runs anywhere Python
3.9+ runs.

## Endpoints

| Method | Path | Body | Answer |
|---|---|---|---|
| `POST` | `/solve` | `{"url": "...", "sitekey": "...", "proxy": "..."?}` | `{"token": "..."}` |
| `GET` | `/health` | — | `{"ok": true, "busy": 0, "queue": 0, "concurrency": 1, ...}` |
| `GET` | `/` | — | service info |

`url` is the site page that carries the widget; `sitekey` is the Turnstile key.
Send both — the widget is rendered on the site's own page, which is where a real
user would meet it. `sitekey` alone also works: the API then serves a tiny host
page on `challenges.cloudflare.com` with the widget for that key (some sites
accept a token minted that way; most check the action and hostname, so give the
real `url` when you have it). `proxy` is optional and takes
`http(s)://user:pass@host:port` or `socks5(h)://host:port`.

Errors are plain `{"error": "..."}` with a status: `400` bad request, `401`
missing/wrong `API_TOKEN`, `424` no token (no challenge on the page, or the
challenge did not clear), `429` queue full, `502` solver failure, `504` timeout.

The token is `cf-turnstile-response` — the value a site's form posts to its own
backend for validation, together with the sitekey and the action you configured.

## Deploy (Koyeb / Railway)

The easiest path is the **repo-root `Dockerfile`**, which builds the engine and
the API together from a Git push — no binary to upload:

- **Koyeb:** create a Web Service from the fork; set the build to *Dockerfile*
  at the repo root (it is the default), health check `GET /health` on port
  `8000` (or `PORT`).
- **Railway:** new project → *Deploy from GitHub repo* → add a
  `Dockerfile` at the repo root (already present) → it detects and builds it;
  set `PORT`/`API_TOKEN` in Variables if you want them pinned.

The alternative is the **GitHub Actions build**: push the fork, open
**Actions → fork-build → Run workflow**, download the `fork-binary` artifact
(`nokk` + `api/`), and build `api/Dockerfile` from that folder — `nokk` and
`solve.py` sit side by side in the artifact root.

Health check path: `/health`. Port: `PORT` (default `8000`; both platforms set
it). Recommended instance size: **at least 512 MB** — a single solve peaks
around 430 MB with the GC hint on (`NOKK_GC_HINT_MS=0`, the default).

| Env | Default | Meaning |
|---|---|---|
| `PORT` / `HOST` | `8000` / `0.0.0.0` | listen address |
| `NOKK_BIN` | next to `solve.py`, then `PATH` | the nokk binary |
| `API_TOKEN` | unset (open) | require `Authorization: Bearer <token>` (or `?token=`) on `/solve`; `/health` stays open |
| `NOKK_SOLVE_CONCURRENCY` | `1` | simultaneous solves; the child is CPU-bound, keep 1 on small instances |
| `NOKK_SOLVE_TIMEOUT` | `60` | seconds per solve, queue time included; the CLI's own time budget is this minus margin |
| `NOKK_GC_HINT_MS` | `0` | 0 = collect at context disposal: ~575 → ~430 MB peak, ~+2 s CPU |
| `NOKK_MAX_HEAP_MB` | unset | hard per-isolate cap, e.g. `384`, as a crash guard |
| `NOKK_NO_SPARE_REALMS` | unset | `1` = no pre-built spare contexts: less RAM, slower frame creation |
| `NOKK_CACHE_DIR` | `<tmp>/nokk-cache` | V8 snapshot cache (built once per warm instance) |
| `API_ALLOW_PRIVATE_TARGETS` | unset | `1` lets `/solve` reach private/loopback hosts (off: the API is not an SSRF relay) |

## How a solve runs

```
POST /solve
  -> nokk --log error --load URL --solve-challenge N --json --eval <read token> --max-contexts 3
  -> parse the last JSON line of stdout -> {"token": ...}
```

The proxy is passed with `--proxy`: nokk's HTTP client ignores `HTTP_PROXY` on
purpose (the fingerprint must not depend on the host's environment), so the
flag is the only way it works, and site traffic plus the widget's own requests
leave through that proxy — the token is minted from the proxy's IP. The child's
`HTTP_PROXY`/`HTTPS_PROXY` are stripped so nothing else in its environment
contradicts it. The proxy URL (credentials included) is in the child's argv,
visible in the container's process list while a solve runs; the Python server
does not log it.

Every solve is a new child process that exits with the token, so memory goes
back to the Python server's ~20 MB between requests and the peak is never more
than `NOKK_SOLVE_CONCURRENCY` solves.

## Limits to know

- The token is site-specific: it only validates for the sitekey and page it was
  minted on. Give the real `url` whenever the widget lives on a site page.
- A bare `sitekey` solve may also get a token from a cached widget; only the
  site's backend can tell you if it accepts it.
- `/health` is always public; `/solve` should have `API_TOKEN` set on any host
  reachable from the internet.
- Free tiers: Koyeb/Railway give ~512 MB–1 GB; one solve fits, two concurrent
  solves usually do not. Keep `NOKK_SOLVE_CONCURRENCY=1`.
- The binary targets Linux x86_64; on macOS/Windows replace it with a local
  build.

## Test

```
python api/test_solve.py
```

Offline: a fake `nokk` binary stands in, so no network, no build.
