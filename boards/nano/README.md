# Jetson Nano — MJPEG Camera Board

단순 MJPEG 카메라 송출. AI inference 없음 (Maxwell GPU + 1.9GB RAM 한계로 fall PoC에서 제외, [docs/TROUBLESHOOTING.md](../../docs/TROUBLESHOOTING.md) 참고).

옵션으로 `detect_server.py` (TFLite SSD MobileNet) 가능 — 본 PoC 미사용.

---

## Hardware

- NVIDIA Jetson Nano Developer Kit (B01, 4GB)
- Tegra X1 (Maxwell GPU, 128 CUDA cores)
- IMX219 CSI 카메라

## Software

- L4T R32.7.1 / JetPack 4.6.1 (Ubuntu 18.04)
- OpenCV 3.2 (시스템, GStreamer 미지원 build)
- Python 3.6.9 (시스템 기본)
- GStreamer 1.14 + `nvarguscamerasrc` + `nvjpegenc` (HW-accelerated)

---

## Files in this folder

| File | 역할 |
|---|---|
| [`stream_server.py`](stream_server.py) | 메인. GStreamer pipeline (nvarguscamerasrc → nvjpegenc) + Python http.server :8080 |
| [`detect_server.py`](detect_server.py) | 옵션. TFLite SSD MobileNet object detection. 본 PoC 미사용 |
| [`systemd/camera-stream.service`](systemd/camera-stream.service) | `stream_server.py` 자동 시작 |

---

## GStreamer Pipeline (stream_server.py)

```
gst-launch-1.0 -q
  nvarguscamerasrc sensor-id=0 !
  video/x-raw(memory:NVMM),width=1280,height=720,framerate=30/1 !
  nvvidconv !
  video/x-raw,format=I420 !
  jpegenc quality=70 !
  filesink location=/dev/stdout
```

Python이 stdout pipe에서 JPEG SOI/EOI parsing → http.server `/stream` multipart serve.

`nvarguscamerasrc` 가 Tegra ISP HW에서 capture → `nvvidconv` 가 NVMM → I420 (CPU memory) → `jpegenc` SW 인코딩.

---

## Setup

### 1. JetPack 4.6.1 SD 이미지

[NVIDIA Jetson Nano JetPack 4.6.1](https://developer.nvidia.com/embedded/jetpack-archive) 이미지 SD에 굽기.

### 2. 시스템 패키지

```bash
sudo apt update
sudo apt install -y python3-opencv python3-pip
```

### 3. 코드 배포

```bash
git clone https://github.com/squid55/uos-cctv.git /tmp/uos-cctv
cp /tmp/uos-cctv/boards/nano/stream_server.py ~/
```

### 4. systemd 등록

```bash
sudo cp /tmp/uos-cctv/boards/nano/systemd/camera-stream.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now camera-stream
```

---

## Verification

```bash
# 1. service
systemctl is-active camera-stream

# 2. port + fps
ss -tlnp | grep 8080
timeout 5 curl -s http://<nano-ip>:8080/stream -o /tmp/probe.bin
python3 -c "d=open('/tmp/probe.bin','rb').read(); print(d.count(b'\xff\xd8'), 'frames in 5s')"
# 기대: ~150 frames (30 fps)

# 3. PC 9090 뷰어에서 Jetson Nano 카드에 영상 보임
```

---

## Why no AI on this board

| 한계 | 영향 |
|---|---|
| RAM 4GB → GUI 끄면 ~1.9GB available | TensorFlow / PyTorch 모델 로딩 시 swap 빈번 |
| Maxwell GPU (128 cores, 2014년 아키텍처) | TensorRT 지원하나 yolov8n-pose 14fps 미만 |
| L4T R32 / Ubuntu 18.04 / Python 3.6 | 최신 ultralytics/Hailo 등 의존성 호환 안 됨 |
| EOL 가까움 | NVIDIA 공식 지원 R32.7.1이 마지막 |

→ Jetson Nano는 **보조 카메라** 역할. AI inference는 Orin/RPi 5에 위임.

향후 옵션 (본 PoC 미적용):
- TFLite SSD MobileNet (`detect_server.py`) — 작은 모델 가능. 객체 검출만, fall detection 없음
- 단순 motion detection (frame difference) — fall 감지 보조 trigger
