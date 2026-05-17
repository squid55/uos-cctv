# Raspberry Pi 5 + Hailo-8L — Pose & Fall Detection container
#
# Base: Debian 13 (Trixie) ARM64.
#
# Host volume mount 으로 가져오는 것 (compose/k8s manifest 참고):
#   - /usr/share/hailo-models               (HEF 모델 파일)
#   - /usr/lib/aarch64-linux-gnu/hailo      (libyolov8pose_post.so 등 tappas post)
#   - /usr/share/libcamera                  (IMX477 IPA tuning)
#   - /usr/lib/aarch64-linux-gnu/libcamera  (IPA 모듈)
#
# 그러므로 image 안에는 GStreamer 만 있으면 충분.
# libcamera 라이브러리는 host 가 제공 (보드 OS의 rpicam-apps 와 같은 0.7.x 버전 사용).
#
# 빌드 (Pi 5 위에서 또는 buildx + arm64):
#   docker build -t ghcr.io/squid55/uos-cctv-rpi5:1.0 .
#
# NOTE: Hailo PCIe 디바이스 (`/dev/hailo0`) host에 노출되어야.

FROM debian:trixie-slim

LABEL org.opencontainers.image.source="https://github.com/squid55/uos-cctv"
LABEL org.opencontainers.image.description="Raspberry Pi 5 — Hailo-8L YOLOv8-Pose + Fall Detection"
LABEL org.opencontainers.image.licenses="MIT"

ENV DEBIAN_FRONTEND=noninteractive

# 시스템 의존성 — GStreamer + Python (libcamera 는 host volume mount)
# libcamera0.4 는 debian:trixie 표준 (host 의 0.7 과 ABI 차이 가능하나 host mount 가 우선)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl gnupg2 \
        python3 python3-dev python3-pip \
        python3-gi python3-gi-cairo gir1.2-gstreamer-1.0 \
        gstreamer1.0-tools \
        gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
        gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly \
        gstreamer1.0-libcamera \
        libcamera0.4 \
    && rm -rf /var/lib/apt/lists/*

# Hailo apt repo 추가 + hailo-all install
# 참고: Hailo developer zone 또는 https://community.hailo.ai/t/raspberry-pi-5-setup/3068
# 보드 위에서 빌드하면 host의 apt source 그대로 사용. cross-build 시 별도 repo 추가:
#
# RUN curl -fsSL https://hailo.ai/repo/hailo.gpg | gpg --dearmor -o /usr/share/keyrings/hailo.gpg \
#  && echo "deb [signed-by=/usr/share/keyrings/hailo.gpg] https://hailo.ai/repo/<release> bookworm main" \
#       > /etc/apt/sources.list.d/hailo.list \
#  && apt-get update && apt-get install -y --no-install-recommends \
#         hailo-all \
#  && rm -rf /var/lib/apt/lists/*
#
# 또는 .deb 파일 직접 copy + dpkg install (사용자 환경 의존)
# 디렉터리 통째 복사 (glob *.deb 은 빈 디렉터리에서 build fail — RPi5 PoC 시 cache stub 빌드 지원)
COPY hailo-debs/ /tmp/hailo-debs/
RUN if ls /tmp/hailo-debs/*.deb 2>/dev/null; then \
        apt-get update && apt-get install -y --no-install-recommends /tmp/hailo-debs/*.deb \
        && rm -rf /var/lib/apt/lists/* /tmp/hailo-debs ; \
    else \
        echo "No Hailo .deb files — stub image. K8s runtime is hostPath mount." ; \
    fi

# 코드 배포
WORKDIR /opt/app
COPY pose_server.py /opt/app/pose_server.py

# 포트
EXPOSE 8080

# 기본 ENV (compose에서 override)
ENV PC_EVENTS_URL=http://uos-cctv:9090/api/events \
    QT_QPA_PLATFORM=offscreen \
    PYTHONUNBUFFERED=1 \
    GST_PLUGIN_PATH=/usr/lib/aarch64-linux-gnu/gstreamer-1.0

# Healthcheck
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -sf -o /dev/null --max-time 5 http://localhost:8080/snapshot || exit 1

CMD ["python3", "-u", "/opt/app/pose_server.py"]
