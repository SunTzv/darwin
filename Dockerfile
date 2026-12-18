FROM python:3.12-slim

ARG UID=1000
ARG GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/darwin \
    PATH="/home/darwin/.local/bin:${PATH}"

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g "${GID}" darwin \
    && useradd -m -u "${UID}" -g "${GID}" -d /home/darwin -s /bin/bash darwin \
    && mkdir -p /app/evolved /home/darwin/.gemini /home/darwin/.local/bin \
    && chown -R darwin:darwin /app /home/darwin

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

USER darwin

# Install Antigravity CLI (agy) into /home/darwin/.local/bin
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash

COPY --chown=darwin:darwin bot.py ./
COPY --chown=darwin:darwin cogs/ ./cogs/
COPY --chown=darwin:darwin evolved/.gitkeep ./evolved/

CMD ["python", "bot.py"]
