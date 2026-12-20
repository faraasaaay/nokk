# syntax=docker/dockerfile:1

# ---- build stage --------------------------------------------------------------
FROM rust:1-bookworm AS build

# BoringSSL (via wreq) is compiled from source, so the build needs cmake + a
# C/C++ toolchain; bindgen needs libclang. With root in the builder these come
# straight from apt (no user-space bootstrap needed).
RUN apt-get update && apt-get install -y --no-install-recommends \
        cmake clang libclang-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY . .

# Build just the binary. The first build compiles BoringSSL (~45s) and downloads
# the prebuilt V8 static library, then links a release binary (stripped).
# Release version for `nokk --version`, from the tag (empty in a local build).
ARG NOKK_VERSION=
ENV NOKK_VERSION=$NOKK_VERSION
RUN cargo build --release --bin nokk

# ---- build stage: render variant ----------------------------------------------
# The same binary with the opt-in rasterizers compiled in (docs/rendering.md):
# `render` = tiny-skia/ab_glyph canvas 2D, `webgl` = a real headless GL context.
# Kept a separate stage so the default image stays light and the two builds cache
# independently (they don't share a target dir, but they do share the BoringSSL
# and V8 layers above).
FROM build AS build-render
RUN cargo build --release -p nokk-cli --features render,webgl --bin nokk

# ---- runtime: debian variant (has a shell; easy to exec/debug) ----------------
FROM debian:bookworm-slim AS debian
# ca-certificates: TLS root store for outbound HTTPS. libstdc++6/libgcc: V8 is C++.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/target/release/nokk /usr/local/bin/nokk
RUN useradd --system --uid 10001 --user-group nokk
USER nokk
EXPOSE 9222
ENTRYPOINT ["nokk"]
CMD ["--host", "0.0.0.0", "--port", "9222"]

# ---- runtime: render variant (real canvas/WebGL rasterization) ----------------
# Carries the Mesa stack the `webgl` feature dlopen's at runtime (libEGL.so.1 +
# the swrast DRI driver); without it the engine silently falls back to the JS
# synthesis, so the packages are the whole point of this image.
FROM debian:bookworm-slim AS render
# No libglx-mesa0: the backend talks surfaceless EGL, never GLX. The bulk of what
# is left is libLLVM (~112 MB) — llvmpipe JITs shaders through it, so it is the
# renderer, not overhead that can be trimmed.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates libstdc++6 \
        libegl1 libgl1-mesa-dri \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build-render /src/target/release/nokk /usr/local/bin/nokk
RUN useradd --system --uid 10001 --user-group nokk
USER nokk
EXPOSE 9222
ENTRYPOINT ["nokk"]
CMD ["--host", "0.0.0.0", "--port", "9222"]

# ---- runtime: distroless variant (default; smallest, no shell) ----------------
# glibc + libgcc + libstdc++ + CA certs only — no shell, no package manager.
# This is the LAST stage, so a plain `docker build` produces the small image.
FROM gcr.io/distroless/cc-debian12 AS distroless
COPY --from=build /src/target/release/nokk /usr/local/bin/nokk
# distroless ships a `nonroot` user (uid 65532).
USER nonroot
EXPOSE 9222
ENTRYPOINT ["/usr/local/bin/nokk"]
CMD ["--host", "0.0.0.0", "--port", "9222"]

# ---- runtime: /solve API (Koyeb / Railway default Dockerfile) -----------------
# `docker build --target solve-api .`  or  `docker build -f api/Dockerfile api/`
# with nokk beside it. Python stdlib only: no pip install. The health check is
# GET /health on $PORT (8000); the nokk binary is the same release build.
FROM python:3.12-slim AS solve-api
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /src/target/release/nokk /app/nokk
COPY api/solve.py /app/solve.py
RUN chmod +x /app/nokk \
    && useradd --system --uid 10001 --user-group nokk
# One solve peaks ~430 MB with the GC hint on (measured ~575 -> ~430 MB);
# one at a time, so a 512 MB instance fits.
ENV NOKK_GC_HINT_MS=0 \
    NOKK_CACHE_DIR=/tmp/nokk-cache \
    NOKK_BIN=/app/nokk \
    HOST=0.0.0.0 \
    PORT=8000 \
    NOKK_SOLVE_CONCURRENCY=1
USER nokk
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8000'), timeout=4)"
CMD ["sh", "-c", "exec python /app/solve.py"]
