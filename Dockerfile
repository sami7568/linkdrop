FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY static ./static
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl unzip \
    && curl -fsSL -o /tmp/deno.zip -L https://github.com/denoland/deno/releases/download/v2.9.8/deno-x86_64-unknown-linux-gnu.zip \
    && unzip -o /tmp/deno.zip -d /usr/local/bin \
    && chmod +x /usr/local/bin/deno \
    && rm -rf /tmp/deno.zip /var/lib/apt/lists/*

ENV LINKDROP_NO_BROWSER=1 \
    LINKDROP_HOST=0.0.0.0 \
    LINKDROP_PORT=8787 \
    LINKDROP_DIR=/data

EXPOSE 8787
CMD ["python", "app.py"]
