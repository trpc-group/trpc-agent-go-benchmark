# Runtime image for trpc-agent-go-benchmark CI.
#
# Build it with the Blue Shield image pipeline and push it to
# docker.bkrepo.woa.com/pcgtrpcproject/image/bench-runtime:<tag>.
# Do not put credentials or datasets in this image.
FROM mirrors.tencent.com/ci/tlinux3_ci:2.2.0

SHELL ["/bin/bash", "-lc"]

ARG GO_VERSION=1.24.9
ARG PG_SERVER_VERSION=0.1.4
ARG PGVECTOR_VERSION=v0.8.0

ENV PATH=/usr/local/go/bin:/usr/local/bin:${PATH} \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    UV_CACHE_DIR=/opt/uv-cache \
    PIP_CACHE_DIR=/opt/pip-cache \
    GOMODCACHE=/opt/go-mod \
    GOCACHE=/opt/go-cache

# Base packages needed by the benchmark build steps. Keep this best-effort:
# tlinux3_ci already ships most of them, and a failed optional package must
# not hide a missing compiler.
RUN if command -v dnf >/dev/null 2>&1; then \
      dnf install -y git gcc gcc-c++ make curl tar xz findutils which || true; \
    elif command -v yum >/dev/null 2>&1; then \
      yum install -y git gcc gcc-c++ make curl tar xz findutils which || true; \
    fi \
    && rm -rf /var/cache/dnf /var/cache/yum \
    && command -v git \
    && command -v gcc \
    && command -v make

# Go 1.24.9, matching the benchmark pipeline's GO_VERSION.
RUN if ! /usr/local/go/bin/go version 2>/dev/null | grep -q "go${GO_VERSION}"; then \
      curl -fsSL -o /tmp/go.tgz \
        "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
      && rm -rf /usr/local/go \
      && tar -C /usr/local -xzf /tmp/go.tgz \
      && rm -f /tmp/go.tgz; \
    fi \
    && go version

# uv, used by tau/skillcraft and by the Python 3.11 bootstrap.
RUN if ! command -v uv >/dev/null 2>&1; then \
      curl -LsSf https://astral.sh/uv/install.sh | sh \
      && ln -sf /root/.local/bin/uv /usr/local/bin/uv; \
    fi \
    && uv --version

# Python 3.11, independent of the tlinux system python. The benchmark
# pipeline previously installed this with uv at every run; bake it once.
RUN uv python install 3.11 \
    && PY311="$(uv python find --python-preference only-managed 3.11)" \
    && ln -sf "${PY311}" /usr/local/bin/python3.11 \
    && ln -sf "${PY311}" /usr/local/bin/python3 \
    && python3 --version

# Shared cache directories. Make them writable for jobs that run as a
# non-root user (the anthropic jobs use the bench user).
RUN mkdir -p /opt/uv-cache /opt/pip-cache /opt/go-mod /opt/go-cache \
    && chmod -R 777 /opt/uv-cache /opt/pip-cache /opt/go-mod /opt/go-cache

# pgserver bundles PostgreSQL; compile pgvector against that PostgreSQL so
# summary-lme shards no longer need pip install + make at every run.
RUN python3 -m venv /opt/lme-pgenv \
    && /opt/lme-pgenv/bin/pip install --no-cache-dir -U pip \
    && /opt/lme-pgenv/bin/pip install --no-cache-dir \
         "pgserver==${PG_SERVER_VERSION}" \
    && PGBIN="$(/opt/lme-pgenv/bin/python -c 'import pgserver,os;print(os.path.join(os.path.dirname(pgserver.__file__),"pginstall","bin"))')" \
    && git clone --depth 1 --branch "${PGVECTOR_VERSION}" \
         https://github.com/pgvector/pgvector.git /tmp/pgvector \
    && make -C /tmp/pgvector PG_CONFIG="${PGBIN}/pg_config" -j4 \
    && make -C /tmp/pgvector install PG_CONFIG="${PGBIN}/pg_config" \
    && rm -rf /tmp/pgvector \
    && "${PGBIN}/pg_config" --version \
    && chmod -R a+rX /opt/lme-pgenv

RUN rm -rf /tmp/* /var/tmp/*

WORKDIR /workspace
CMD ["/bin/bash"]
