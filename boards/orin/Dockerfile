# Jetson Orin Nano — Fall Detection container
#
# Base: NVIDIA L4T JetPack (TensorRT, CUDA, cuDNN 통합)
#   https://catalog.ngc.nvidia.com/orgs/nvidia/containers/l4t-jetpack
#
# Why l4t-jetpack 대신 l4t-tensorrt 가 아닌가:
#   - l4t-tensorrt 는 NGC 에서 anonymous pull 불가 (private)
#   - l4t-jetpack 은 public + TensorRT/CUDA/cuDNN 모두 포함 (단 이미지 큼 ~10GB)
#   - Phase D-2 PoC 단계는 빌드 가능성이 image 크기보다 우선
#
# Tag 선택: Orin 보드의 실제 L4T R36 rev 5.0 (2026-01-16) ≈ JetPack 6.2 ≈ r36.4.0
#   docker manifest inspect 로 검증된 tag 만 사용
#
# 빌드:
#   docker build -t ghcr.io/squid55/uos-cctv-orin:1.0 .
#
# NOTE: 첫 실행 시 TensorRT engine build (~5분). 이후 cached.

ARG L4T_VERSION=r36.4.0
FROM nvcr.io/nvidia/l4t-jetpack:${L4T_VERSION}

LABEL org.opencontainers.image.source="https://github.com/squid55/uos-cctv"
LABEL org.opencontainers.image.description="Jetson Orin Nano — YOLOv8n-Pose TensorRT + Fall Detection + POST /api/events"
LABEL org.opencontainers.image.licenses="MIT (this code) + AGPL-3.0 (Ultralytics dep)"

ENV DEBIAN_FRONTEND=noninteractive

# 시스템 의존성 (apt) — JetPack base 이미 CUDA/TensorRT 포함, 추가만:
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-dev \
        python3-opencv python3-numpy \
        gstreamer1.0-tools gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
        libgstreamer1.0-dev \
        ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Python: Ultralytics (AGPL-3.0)
# 큰 변경 회피 위해 8.4 미만 pin
#
# pip 먼저 upgrade — l4t-jetpack:r36.4.0 의 base pip 가 옛 버전 (22.x)
# 이라 '--break-system-packages' 옵션 모름. 최신 pip 후 PEP 668 우회.
RUN python3 -m pip install --no-cache-dir --upgrade pip \
    && python3 -m pip install --no-cache-dir --break-system-packages "ultralytics<8.4"

# 모델 사전 다운로드 (이미지 빌드 시 한 번)
RUN python3 -c "from ultralytics import YOLO; YOLO('yolov8n-pose.pt')" \
    && mv yolov8n-pose.pt /opt/yolov8n-pose.pt 2>/dev/null \
    || (find / -name 'yolov8n-pose.pt' -exec mv {} /opt/yolov8n-pose.pt \;)

# 코드 배포
WORKDIR /opt/app
COPY fall_detection.py /opt/app/fall_detection.py
COPY yolo_stream2.py   /opt/app/yolo_stream2.py

# TensorRT engine은 첫 컨테이너 실행 시 생성됨 (보드별 GPU에 최적화 필요)
# /opt 의 .engine 캐시는 named volume 'orin-tensorrt-cache' 에 저장 (compose.yml 참조)

# 포트 (compose host network mode 권장이라 이 값은 documentation 용)
EXPOSE 8080 8081

# 기본 ENV (compose에서 override)
ENV PC_EVENTS_URL=http://uos-cctv:9090/api/events \
    MODEL_PATH=/opt/yolov8n-pose.pt \
    PYTHONUNBUFFERED=1

# Healthcheck — fall-detection mode면 8081, yolo-stream mode면 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD curl -sf -o /dev/null --max-time 5 http://localhost:${HEALTH_PORT:-8081}/ || exit 1

# 기본은 fall-detection. compose에서 service별 분기
CMD ["python3", "-u", "/opt/app/fall_detection.py"]
