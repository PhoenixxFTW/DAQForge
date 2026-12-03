FROM python:3.12-slim-bookworm

LABEL io.daqforge.devcontainer=true

# libuldaq is the native MCC library behind the `uldaq` Python package, which
# drives the USB-1808X on Linux. `make install` runs `udevadm`, which does not
# work during an image build, so a no-op stub stands in for it.
ARG LIBULDAQ_VERSION=1.2.2
ARG LIBULDAQ_SHA256=f2113cf8eb7d722c2943883fc16a8d8eab1019568fd408c01d3c629bf67ab8bd

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bzip2 build-essential ca-certificates curl git libusb-1.0-0-dev usbutils \
    && rm -rf /var/lib/apt/lists/* \
    && cd "$(mktemp -d)" \
    && curl -fsSLO "https://github.com/mccdaq/uldaq/releases/download/v${LIBULDAQ_VERSION}/libuldaq-${LIBULDAQ_VERSION}.tar.bz2" \
    && echo "${LIBULDAQ_SHA256}  libuldaq-${LIBULDAQ_VERSION}.tar.bz2" | sha256sum -c - \
    && tar -xjf "libuldaq-${LIBULDAQ_VERSION}.tar.bz2" \
    && cd "libuldaq-${LIBULDAQ_VERSION}" \
    && ./configure --disable-examples \
    && make -j"$(nproc)" \
    && mkdir /tmp/udevadm-stub \
    && printf '#!/bin/sh\nexit 0\n' > /tmp/udevadm-stub/udevadm \
    && chmod +x /tmp/udevadm-stub/udevadm \
    && PATH="/tmp/udevadm-stub:$PATH" make install \
    && ldconfig \
    && rm -rf /tmp/udevadm-stub /tmp/tmp.* \
    && useradd --create-home --user-group --shell /bin/bash vscode \
    && install -d -o vscode -g vscode /opt/daqforge-venv

ENV VIRTUAL_ENV=/opt/daqforge-venv \
    PIP_NO_CACHE_DIR=1
ENV PATH="${VIRTUAL_ENV}/bin:${PATH}"

USER vscode
