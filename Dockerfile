FROM python:3.12-slim

WORKDIR /opt/swarmboard
COPY . /opt/swarmboard

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SWARMBOARD_CONFIG=/data/config.json

VOLUME ["/data"]
EXPOSE 8765

ENTRYPOINT ["sh", "/opt/swarmboard/deploy/docker-entrypoint.sh"]
