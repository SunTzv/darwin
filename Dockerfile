FROM python:3.12-slim AS base

ARG HOST_UID=1000
ARG HOST_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/darwin \
    PATH="/home/darwin/.local/bin:${PATH}"

RUN groupadd -g "${HOST_GID}" darwin \
    && useradd -m -u "${HOST_UID}" -g "${HOST_GID}" -d /home/darwin -s /bin/bash darwin \
    && mkdir -p /app/evolved /work/evolved /jobs /home/darwin/.gemini /home/darwin/.local/bin \
    && chown -R darwin:darwin /app /work /jobs /home/darwin

# ---- Bot image (no agy binary) ----
FROM base AS bot

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

USER darwin

COPY --chown=darwin:darwin bot.py config.py cogs_lint.py darwin_agy.py ./
COPY --chown=darwin:darwin cogs/ ./cogs/
COPY --chown=darwin:darwin evolved/.gitkeep ./evolved/

CMD ["python", "bot.py"]

# ---- Sandbox image (runs agy, holds no bot secrets or repo files) ----
FROM base AS sandbox

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /work

USER darwin

RUN curl -fsSL https://antigravity.google/cli/install.sh | bash

COPY --chown=darwin:darwin darwin_agy.py sandbox_worker.py /opt/sandbox/

CMD ["python", "/opt/sandbox/sandbox_worker.py"]
