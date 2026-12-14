FROM alpine:3.21

RUN apk add --no-cache \
      python3 \
      py3-jinja2 \
      py3-markupsafe \
      py3-lxml \
      py3-requests \
      ca-certificates \
      tzdata \
    && addgroup -S ao3 \
    && adduser -S -D -H -h /app -G ao3 ao3

WORKDIR /app
COPY config.py run.py requirements.txt ./
COPY ao3_archive ./ao3_archive

RUN mkdir -p /app/data && chown -R ao3:ao3 /app
USER ao3

ENV AO3_HOST=0.0.0.0 \
    AO3_PORT=8000 \
    AO3_DATA_DIR=/app/data \
    PYTHONUNBUFFERED=1

EXPOSE 8000
VOLUME ["/app/data"]

CMD ["python3", "-u", "run.py"]
