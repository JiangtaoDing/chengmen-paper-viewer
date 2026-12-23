# Chengmen Paper Viewer — Multi-User Real-Time & Async Collaboration Server (v0.6.0)
# Includes Node.js 20 + Python 3 + PyMuPDF + TeX Live + latexdiff + ulem/xcolor.
# Build from plugin root:
#   docker build -f collab_server/Dockerfile -t chengmen-paper-collab:0.6.0 .

FROM node:20-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    CHENGMEN_COLLAB_HOST=0.0.0.0 \
    CHENGMEN_COLLAB_PORT=8790 \
    CHENGMEN_COLLAB_DATA_DIR=/data \
    CHENGMEN_COMPILE_SANDBOX=local \
    openin_any=p \
    openout_any=p \
    shell_escape=f

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    git \
    ca-certificates \
    curl \
    texlive-latex-base \
    texlive-latex-recommended \
    texlive-latex-extra \
    texlive-science \
    texlive-fonts-recommended \
    texlive-bibtex-extra \
    texlive-xetex \
    latexdiff \
    && pip3 install --no-cache-dir --break-system-packages pymupdf \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Non-root execution user
RUN useradd -m -u 10001 chengmen \
    && mkdir -p /app /data /papers \
    && chown -R chengmen:chengmen /app /data /papers

WORKDIR /app

COPY --chown=chengmen:chengmen paper_viewer.py paper_lock.py paper_collab.py mcp_server.py paper_updater.py venue_refs.py plugin.json ./
COPY --chown=chengmen:chengmen chengmen/ ./chengmen/
COPY --chown=chengmen:chengmen collab_server/ ./collab_server/

USER chengmen

EXPOSE 8790

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8790/healthz || exit 1

ENTRYPOINT ["node", "/app/collab_server/server.mjs"]
CMD ["--host", "0.0.0.0", "--port", "8790", "--paper-dir", "/papers", "--data-dir", "/data"]
