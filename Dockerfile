FROM debian:bookworm-slim

ARG VERSION=0.7.0
LABEL org.opencontainers.image.title="nas-file-indexer" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/GentleFly/nas-file-indexer"

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        plocate \
        python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY LICENSE /app/LICENSE
COPY THIRD_PARTY_NOTICES.md /app/THIRD_PARTY_NOTICES.md
COPY src/ /app/src/

ENV PYTHONPATH=/app/src
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

USER 568:568

ENTRYPOINT ["python3", "-m", "nas_file_indexer"]
