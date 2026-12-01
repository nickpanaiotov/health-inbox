# Multi-arch Home Assistant base image (amd64 and aarch64) with Python.
# Pinned so builds are repeatable; it already includes tzdata and bashio.
FROM ghcr.io/home-assistant/base-python:3.14-alpine3.24

ARG BUILD_VERSION=dev
ARG BUILD_ARCH=unknown

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# The app uses the Python standard library only: there is nothing to install.
WORKDIR /opt/health_inbox
COPY app ./app
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]

LABEL \
    io.hass.version="${BUILD_VERSION}" \
    io.hass.type="app" \
    io.hass.arch="${BUILD_ARCH}"
