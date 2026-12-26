# Sandbox image for agent runs (ARCHITECTURE.md §9.3).
# Runs as the host user's uid (docker run --user), with no capabilities, a tmpfs
# HOME and only the workspace mounted. It never receives a GitHub token.
FROM node:22-bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates ripgrep python3 curl jq \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

ARG CLAUDE_CODE_VERSION=latest
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force \
 && claude --version

ARG CODEX_VERSION=latest
RUN npm install -g "@openai/codex@${CODEX_VERSION}" \
 && npm cache clean --force \
 && codex --version

# JS repos (§7): npm comes with Node; pnpm and yarn through corepack, ready offline. A
# repo's `packageManager` may ask for another version, which corepack fetches when run
# (its home is writable for that: the container's files are thrown away after each run).
ENV COREPACK_HOME=/opt/corepack \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0
RUN rm -f /usr/local/bin/yarn /usr/local/bin/yarnpkg \
 && corepack enable pnpm yarn \
 && corepack prepare pnpm@latest --activate \
 && corepack prepare yarn@1.22.22 --activate \
 && chmod -R a+rwX /opt/corepack \
 && pnpm --version && yarn --version

# Pipeline tasks (§10): actionlint checks the workflow files the coder writes.
ARG ACTIONLINT_VERSION=1.7.7
RUN arch="$(dpkg --print-architecture)" \
 && curl -fsSL "https://github.com/rhysd/actionlint/releases/download/v${ACTIONLINT_VERSION}/actionlint_${ACTIONLINT_VERSION}_linux_${arch}.tar.gz" \
    | tar -xz -C /usr/local/bin actionlint \
 && actionlint --version

# git refuses repos owned by another uid; the workspace is mounted from the host.
RUN git config --system safe.directory '*'

ENV HOME=/home/agent \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
WORKDIR /work
