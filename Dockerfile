FROM docker.io/library/node:24-bookworm-slim

ARG PI_VERSION=1.7.0
ARG GH_VERSION=2.106.0
LABEL org.opencontainers.image.source="https://github.com/tomusdrw/sadoc"
RUN apt-get update \
    && apt-get install -y --no-install-recommends bash bubblewrap ca-certificates curl git openssl python3 ripgrep tzdata \
    && arch=$(dpkg --print-architecture) \
    && case "$arch" in \
        amd64) digest=d76d387b8fe7619b9b7bfdf40883fa2b38f6e80cf773a3f4b1fcd5e8070ab346 ;; \
        arm64) digest=8951c515bd53f48b5b98803441d88673651beac96cebbc07a04c3311867148e5 ;; \
        *) echo "Unsupported GitHub CLI architecture: $arch" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.deb" -o /tmp/gh.deb \
    && echo "$digest  /tmp/gh.deb" | sha256sum -c - \
    && dpkg -i /tmp/gh.deb && rm /tmp/gh.deb \
    && gh pr checks --help | grep -q -- "--json" \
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
EXPOSE 8765
USER node
ENTRYPOINT ["sadoc"]
CMD ["serve"]
