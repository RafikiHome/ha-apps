ARG BUILD_FROM
FROM $BUILD_FROM

# tzdata guarantees ZoneInfo("Asia/Dubai") works on Alpine.
RUN apk add --no-cache tzdata

COPY app/counter.py app/external_logger.py /app/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
