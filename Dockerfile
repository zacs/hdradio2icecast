# ── Stage 1: build nrsc5 from source ──────────────────────────────────────────
FROM debian:bookworm-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake autoconf automake libtool git ca-certificates \
        libao-dev libfftw3-dev librtlsdr-dev \
    && rm -rf /var/lib/apt/lists/*

ARG NRSC5_VERSION=v3.1.0

RUN git clone https://github.com/theori-io/nrsc5.git /tmp/nrsc5 \
    && cd /tmp/nrsc5 \
    && git checkout ${NRSC5_VERSION} \
    && mkdir build && cd build \
    && cmake .. \
    && make -j"$(nproc)" \
    && make install


# ── Stage 2: runtime image ────────────────────────────────────────────────────
FROM debian:bookworm-slim

LABEL org.opencontainers.image.title="hdradio2icecast"
LABEL org.opencontainers.image.source="https://github.com/zacs/hdradio2icecast"
LABEL org.opencontainers.image.description="HD Radio (NRSC-5) → Icecast streaming via RTL-SDR"

# Runtime libraries for nrsc5 + tools
RUN apt-get update && apt-get install -y --no-install-recommends \
        rtl-sdr librtlsdr0 \
        libao4 libfftw3-single3 \
        ffmpeg \
        python3 \
        curl \
        procps \
    && rm -rf /var/lib/apt/lists/*

# Copy nrsc5 binaries and libraries from builder
COPY --from=builder /usr/local/ /usr/local/
RUN ldconfig

# Copy application
COPY scripts/ /app/
RUN chmod +x /app/supervisor.py /app/healthcheck.sh

HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD /app/healthcheck.sh

# -u: unbuffered stdout so logs appear immediately
ENTRYPOINT ["python3", "-u", "/app/supervisor.py"]
