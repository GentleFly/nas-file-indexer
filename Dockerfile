FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        plocate \
        python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY src/ /app/src/

ENV PYTHONPATH=/app/src
ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python3", "-m", "nas_file_indexer"]
