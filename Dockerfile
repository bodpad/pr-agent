# Insygna packaging of PR-Agent: PR-Agent's own base image (docker/Dockerfile, stages base + service),
# plus a small loop (insygna/pr_poller.py) that runs the PR-Agent CLI once per new pull request commit.
# PR-Agent's code is copied as it is.
FROM python:3.14.10-slim@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /uvx /bin/

ENV LITELLM_LOCAL_MODEL_COST_MAP=True
RUN apt-get update && apt-get install --no-install-recommends -y git curl && apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev --extra all
COPY docs docs
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH=/app

RUN groupadd --gid 10001 pragent && \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin pragent && \
    mkdir -p /app/pr-agent-outputs /app/lancedb && \
    chown pragent:pragent /app/pr-agent-outputs /app/lancedb
ENV HOME=/home/pragent
USER 10001:10001

# The manifest's env.defaults, set in the image as well: the platform does not deliver them to the pod.
# Keep these equal to env.defaults in insygna.yaml.
ENV REPOS="bodpad/acme-landing,bodpad/acme-orders-api" \
    POLL_SECONDS="60" \
    PR_AGENT_COMMAND="review" \
    CONFIG__GIT_PROVIDER="github" \
    GITHUB__DEPLOYMENT_TYPE="user" \
    OTEL__IS_ENABLED="false"

COPY pr_agent pr_agent
COPY insygna/pr_poller.py insygna/pr_poller.py
EXPOSE 8080
CMD ["python", "insygna/pr_poller.py"]
