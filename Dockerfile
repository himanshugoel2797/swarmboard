FROM python:3.12-slim

WORKDIR /opt/swarmboard
COPY . /opt/swarmboard

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SWARMBOARD_DB=/data/swarmboard.db \
    SWARMBOARD_STORAGE=/data/storage \
    SWARMBOARD_AUTH=none \
    SWARMBOARD_HOST=0.0.0.0 \
    SWARMBOARD_PORT=8765

VOLUME ["/data"]
EXPOSE 8765

ENTRYPOINT ["sh", "/opt/swarmboard/deploy/docker-entrypoint.sh"]
