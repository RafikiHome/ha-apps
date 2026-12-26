FROM ghcr.io/home-assistant/aarch64-base-python:3.13-alpine3.21

# tzdata guarantees ZoneInfo("Asia/Dubai") works on Alpine.
RUN apk add --no-cache tzdata

COPY app/counter.py app/external_logger.py /app/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

ENTRYPOINT []
CMD [ "/run.sh" ]
