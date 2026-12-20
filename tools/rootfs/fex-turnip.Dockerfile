# SPDX-License-Identifier: GPL-2.0-only
FROM ubuntu:24.04
RUN sed -i '/^Types: deb/a Architectures: arm64' /etc/apt/sources.list.d/ubuntu.sources \
 && printf 'Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\nSuites: noble noble-updates noble-security\nComponents: main universe\nArchitectures: amd64\nSigned-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n' > /etc/apt/sources.list.d/amd64.sources \
 && dpkg --add-architecture amd64 \
 && apt-get -o Acquire::Retries=2 -o Acquire::http::Timeout=15 update \
 && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::http::Timeout=15 install -y --no-install-recommends \
    crossbuild-essential-amd64 python3 python3-venv ninja-build bison flex glslang-tools \
    pkg-config wayland-protocols libwayland-bin git curl ca-certificates xz-utils \
    libdrm-dev:amd64 libexpat1-dev:amd64 zlib1g-dev:amd64 libzstd-dev:amd64 \
    libx11-dev:amd64 libxcb1-dev:amd64 libx11-xcb-dev:amd64 libxcb-dri3-dev:amd64 libxcb-present-dev:amd64 \
    libxcb-randr0-dev:amd64 libxcb-shm0-dev:amd64 libxcb-sync-dev:amd64 libxcb-xfixes0-dev:amd64 \
    libxshmfence-dev:amd64 libxrandr-dev:amd64 libxxf86vm-dev:amd64 libwayland-dev:amd64 libudev-dev:amd64 \
 && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --timeout 15 --retries 2 meson==1.12.1 mako pyyaml packaging
ENV PATH=/opt/venv/bin:$PATH
