# honest-agent in a container, for scheduled runs outside GitHub Actions.
# Build from cli/: `docker build -t honest-agent cli`. Published as ghcr.io/jlcoto/honest-agent.
# See "Run it in a container" in the docs.
#
# Both base images are pinned to a digest; Dependabot (.github/dependabot.yml) proposes
# the updates.
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# uv stays in the image so MCP servers started with `uvx` work.
COPY --from=uv /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /opt/honest-agent

# Dependencies first, from the lockfile, so changing the code doesn't reinstall them.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project

COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable

ENV PATH="/opt/honest-agent/.venv/bin:$PATH"

# Run as a normal user, not root: a bug in a dependency or an MCP server gets no more
# rights than it needs, files written to the mounted project belong to id 1000, and
# `uvx` has a home it can write its cache to.
RUN useradd --create-home --uid 1000 honest && mkdir -p /project && chown honest:honest /project
USER honest
ENV HOME=/home/honest

# Mount the project (honest_agent_config.yml, evals/, .env) here: honest-agent looks for
# its config and .env from the folder it runs in.
WORKDIR /project

ENTRYPOINT ["honest-agent"]
CMD ["--help"]
