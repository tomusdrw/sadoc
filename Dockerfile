FROM docker.io/library/node:24-bookworm-slim

ARG PI_VERSION=1.7.0
LABEL org.opencontainers.image.source="https://github.com/tomusdrw/sadoc"
RUN apt-get update \
    && apt-get install -y --no-install-recommends bash bubblewrap ca-certificates gh git openssl python3 ripgrep tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --prefix /opt/pi --omit=dev --no-audit --no-fund "@earendil-works/pi-coding-agent@${PI_VERSION}" \
    && npm cache clean --force \
    && chmod u-s /usr/bin/bwrap \
    && mkdir -p /run/user /opt/sadoc \
    && install -d -o node -g node -m 0700 /home/node/.sadoc

WORKDIR /opt/sadoc
COPY sadoc/ sadoc/
COPY extensions/ extensions/
COPY prompts/ prompts/
COPY bin/sadoc bin/sadoc
COPY deploy/pi /usr/local/bin/pi
COPY deploy/image-smoke.py /opt/sadoc/image-smoke.py
ENV PATH="/opt/sadoc/bin:${PATH}" HOME=/home/node PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER node
ENTRYPOINT ["sadoc"]
CMD ["serve"]
