# syntax=docker/dockerfile:1
FROM python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PROXY_LISTEN_PORT=3128

RUN /usr/sbin/groupadd --gid 10043 hermesresearch \
 && /usr/sbin/useradd --uid 10043 --gid 10043 --no-create-home \
        --shell /usr/sbin/nologin hermesresearch

WORKDIR /app
COPY research_proxy.py /app/research_proxy.py
RUN chown -R 10043:10043 /app
USER 10043:10043

ENTRYPOINT ["python3", "/app/research_proxy.py"]
