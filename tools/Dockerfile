FROM alpine:3.22
# TODO (no deploy): fixar por digest -> alpine:3.22@sha256:...
RUN apk add --no-cache ffmpeg tzdata python3
WORKDIR /app
COPY common.sh recorder.sh cleaner.sh server.py camera_api.py /app/
RUN chmod 0555 /app/*
