# /solve API image for Koyeb / Railway.
# Build from this directory (api/). The nokk binary is expected next to this
# file — either fetched from the fork-build artifact or built from the repo
# with:  cargo build --release --bin nokk && cp ../target/release/nokk .
#
#   docker build -t nokk-solve api/
#   docker run --rm -p 8000:8000 -e API_TOKEN=secret nokk-solve
#
# The image is just python:3.12-slim (no pip install needed: stdlib only),
# plus the nokk binary. The V8 snapshot cache goes to /tmp/nokk-cache so a
# read-only container filesystem is fine.
FROM python:3.12-slim

# ca-certificates: TLS roots the fingerprinted client needs. libstdc++6: V8.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY nokk /app/nokk
COPY solve.py /app/solve.py
RUN chmod +x /app/nokk \
    && useradd --system --uid 10001 --user-group nokk

# Memory knobs: GC hint on (measured ~575 -> ~430 MB peak per solve).
ENV NOKK_GC_HINT_MS=0 \
    NOKK_CACHE_DIR=/tmp/nokk-cache \
    NOKK_BIN=/app/nokk \
    HOST=0.0.0.0 \
    PORT=8000 \
    NOKK_SOLVE_CONCURRENCY=1

USER nokk
EXPOSE 8000

# Koyeb/Railway health check: GET /health -> 200 {"ok": true, ...}
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8000'), timeout=4)"

CMD ["sh", "-c", "exec python /app/solve.py"]
