FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

RUN apt-get update \
 && apt-get install --yes --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir uv==0.8.23

WORKDIR /opt/openfix
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY openfix openfix
RUN UV_PYTHON_DOWNLOADS=never uv sync --locked --no-dev --no-editable --no-cache \
 && .venv/bin/openfix --runtime /opt/openfix/python.zip doctor --install-runtime

ENV PATH=/opt/openfix/.venv/bin:$PATH
USER 65534:65534
ENTRYPOINT ["openfix"]
