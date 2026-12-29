FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates unzip libffi8 wine64 && \
    rm -rf /var/lib/apt/lists/*

# Windows Node v24.21.0 run under Wine: the decoder's V8 bytecode only
# runs under the Windows Node build (Linux Node rejects the cache).
ARG NODE_VER=v24.21.0
RUN curl -fsSL "https://nodejs.org/dist/${NODE_VER}/node-${NODE_VER}-win-x64.zip" -o /tmp/node.zip && \
    unzip -q /tmp/node.zip -d /opt/node-win-tmp && \
    mv /opt/node-win-tmp/node-${NODE_VER}-win-x64/node.exe /opt/node-win/node.exe && \
    rm -rf /tmp/node.zip /opt/node-win-tmp && \
    WINEDEBUG=-all wine /opt/node-win/node.exe --version

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY spotplayer_bot ./spotplayer_bot
COPY runtime.bin ./runtime.bin

ENV SPOT_RUNTIME_BIN=/app/runtime.bin \
    SPOT_NODE_EXE=/opt/node-win/node.exe \
    PYTHONUNBUFFERED=1

CMD ["python", "-u", "-m", "spotplayer_bot"]
