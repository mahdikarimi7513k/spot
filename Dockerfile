FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates xz-utils libffi8 && \
    rm -rf /var/lib/apt/lists/*

# Node v24 (matches the bundled decoder assets)
ARG NODE_VER=v24.21.0
RUN curl -fsSL "https://nodejs.org/dist/${NODE_VER}/node-${NODE_VER}-linux-$(uname -m | sed 's/x86_64/x64/;s/aarch64/arm64/').tar.xz" \
      | tar -xJ -C /opt --strip-components=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY spotplayer_bot ./spotplayer_bot
COPY runtime.bin ./runtime.bin

ENV SPOT_RUNTIME_BIN=/app/runtime.bin \
    SPOT_NODE_EXE=/opt/bin/node \
    PYTHONUNBUFFERED=1

CMD ["python", "-u", "-m", "spotplayer_bot"]
