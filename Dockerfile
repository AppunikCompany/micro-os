# Debian-slim + headless Chromium. ~1.4 GB on disk (Chromium is ~340 MB of it,
# the Python runtime and system libs the rest). That is DISK, not RAM: measured
# at runtime this container uses ~200 MB idle and ~260 MB per busy visitor.
# Docker is here for reproducibility and clean teardown -- it does not make
# anything smaller than a bare install.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw

WORKDIR /srv

COPY requirements.txt .
# --only-shell installs just chromium-headless-shell (~340 MB) instead of it plus
# the full headed Chromium (~640 MB) that a headless server never launches.
# libatomic1 FIRST: python:3.12-slim lacks libatomic.so.1, and Playwright's
# bundled node driver needs it to even start (it drives `--with-deps` itself,
# so it must be installed before that can run) — without it this step exits 127.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
 && rm -rf /var/lib/apt/lists/*
RUN pip install -r requirements.txt \
 && playwright install --with-deps --only-shell chromium \
 && rm -rf /var/lib/apt/lists/* /root/.cache

COPY app/ ./app/
COPY bench.py ./

RUN useradd -m -u 1000 microos && mkdir -p /srv/data && chown -R microos /srv
USER microos

EXPOSE 8099
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8099'))"
# Railway injects $PORT and its private network is IPv6-only. `uvicorn --host ::`
# would listen on IPv6 ONLY and refuse IPv4 (local port mapping, health checks),
# so serve.py opens one genuinely dual-stack socket instead.
CMD ["python", "app/serve.py"]
