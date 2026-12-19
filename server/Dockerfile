# One image, two services (docs/design.md §3): `app` (FastAPI + PWA) and `sync`
# (python -m anki.syncserver), always on the same `anki` version.
# Build context: the repository root.   docker compose build   (see docs/deployment.md)

# Base pinned by digest. Debian fixes are applied below: rebuild with --no-cache to pick them up.
ARG BASE_IMAGE=docker.io/library/python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

FROM ${BASE_IMAGE} AS runtime
ARG CARDFACTORY_VERSION=0.10.1
ARG GIT_REVISION=unknown
# Versions exposed as image environment variables (read by inventory tools from the image).
ARG ANKI_VERSION=26.09.4
ARG PYMUPDF_VERSION=2.2
LABEL org.opencontainers.image.title="CardFactory" \
      org.opencontainers.image.version="${CARDFACTORY_VERSION}" \
      org.opencontainers.image.revision="${GIT_REVISION}" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
ENV ANKI_VERSION=${ANKI_VERSION} \
    PYMUPDF_VERSION=${PYMUPDF_VERSION} \
    CARDFACTORY_VERSION=${CARDFACTORY_VERSION} \
    PYTHONPATH=/app/server \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp \
    PROFILES_DIR=/app/profiles

RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/*

# Exact versions, resolved in this same base image by deploy/lock.sh.
COPY deploy/requirements.lock /app/requirements.lock
RUN pip install --root-user-action=ignore -r /app/requirements.lock \
 && python -c "import importlib.metadata as m, os; \
v = {'anki': m.version('anki'), 'pymupdf': m.version('pymupdf')}; \
assert v['anki'] == os.environ['ANKI_VERSION'] and v['pymupdf'] == os.environ['PYMUPDF_VERSION'], v"

COPY server/app /app/server/app
COPY server/web /app/server/web
COPY profiles /app/profiles
COPY prompts /app/prompts
# The root filesystem is read-only at run time: compile now.
RUN python -m compileall -q /app/server/app /usr/local/lib/python3.13
# Last, so that a new commit does not rebuild the layers above.
ENV CARDFACTORY_REVISION=${GIT_REVISION}

WORKDIR /app/server
USER 10001:10001
EXPOSE 8000 8080
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]

# Test stage, for the rehearsal: the whole test suite against this exact image.
FROM runtime AS test
USER root
RUN pip install --root-user-action=ignore "pytest>=8" "httpx>=0.27"
COPY server/tests /app/server/tests
COPY server/examples /app/server/examples
COPY server/pyproject.toml /app/server/pyproject.toml
USER 10001:10001
ENV TMPDIR=/tmp
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", "not e2e and not ollama and not ui and not eval"]
