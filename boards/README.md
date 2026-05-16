# Boards — Per-Board Code & Setup

본 디렉터리는 uos-cctv 시스템의 보드 측 코드 + systemd unit + 보드별 셋업 가이드.

PC측은 repo root의 `multi_board_viewer.py` + [README.md](../README.md) + [ARCHITECTURE.md](../ARCHITECTURE.md). 본 디렉터리는 **edge boards** (각 보드에서 동작하는 inference / streaming 코드).

---

## 보드 Inventory

| 보드 | 폴더 | 핵심 코드 | 언어 | 역할 |
|---|---|---|---|---|
| **Jetson Orin Nano** | [`orin/`](orin/) | `fall_detection.py`, `yolo_stream2.py` | Python | YOLOv8n-Pose TensorRT FP16 + Fall Detection (head_y velocity + bbox aspect ratio A5) |
| **Raspberry Pi 5** | [`rpi5/`](rpi5/) | `pose_server.py` (245 LOC) | Python | Hailo-8L NPU + YOLOv8s-Pose HEF + GStreamer `hailofilter` + Python callback + Fall Detection |
| **Jetson Nano** | [`nano/`](nano/) | `stream_server.py`, `detect_server.py` | Python | 단순 MJPEG 송출 (R32 L4T Maxwell GPU). TFLite detection은 옵션 |
| **Raspberry Pi 3B** | [`rpi3b/`](rpi3b/) | (외부 repo link) | — | HLS 4h DVR + WebRTC live. [squid55/rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr) 참고 |

---

## 코드 언어 구성 (집계)

> "임베디드 = C/Assembly" 라는 일반적 인식과 달리, **SBC + Linux** 환경에선 application layer가 거의 Python.

| 언어 | LOC (보드 측 합산) | 비율 | 비고 |
|---|---|---|---|
| **Python** | ~975 | 92% | 4 보드 모두. cv2, ultralytics, hailo, gstreamer Python binding |
| **bash** | ~20 | 2% | RPi 3B `snapshot_loop.sh` 등 |
| **YAML / nginx config / systemd unit** | ~55 | 5% | 설정 |
| **C / C++ (시스템 외부 의존)** | — | (apt 패키지) | `libyolov8pose_post.so` (Hailo), `ffmpeg`, `MediaMTX`, `nginx`, libcamera, OpenCV, TensorRT runtime — 모두 시스템 패키지 (apt). 우리 작성 X |
| **C / Assembly (우리 작성)** | 0 | 0% | 없음 |
| **Makefile (우리 작성)** | 0 | 0% | 빌드는 apt + pip + Docker (선택). Makefile 사용 X |

### 왜 C/Assembly가 없는가
- 우리 보드 = **Linux SBC** (Jetson L4T Ubuntu, Raspberry Pi OS Debian) — bare-metal MCU 아님
- 하드웨어 access (camera, NPU, GPU) 는 모두 kernel driver + user-space library를 거침 — 우리는 라이브러리 호출만
- CPython의 GIL 해제는 cv2/numpy/GStreamer 내부 C++ 부분에서 자연히 일어남
- 어셈블리는 OpenCV/numpy/H.264 인코더 등의 내부 SIMD (NEON for aarch64) — 우리 작성 X

C/Asm/Makefile은 다음 시나리오에만:
- **Bare-metal MCU** (STM32, ESP32 등) — 우리 보드 아님
- **Linux kernel module** (Hailo PCIe driver 등) — 사용만, 작성 X
- **FPGA RTL** (VHDL/Verilog, Zybo Z7-20) — 본 PoC에선 미사용

---

## 보드 셋업 매트릭스

| 단계 | Orin | RPi 5 | Nano | RPi 3B |
|---|---|---|---|---|
| OS | JetPack 6 / L4T R36 (Ubuntu 22.04 ARM64) | RPi OS Bookworm/Trixie (Debian 13) | JetPack 4.6.1 / L4T R32.7.1 (Ubuntu 18.04) | RPi OS Bookworm/Trixie |
| 시스템 패키지 install | `nvidia-jetpack` `python3-opencv` | `hailo-all` (5.1.1) `gstreamer1.0-libcamera` `python3-opencv` | `python3-opencv` `gstreamer1.0-tools` | `rpicam-apps` `ffmpeg` `mediamtx` `nginx` |
| Python pip install | `ultralytics` (AGPL) | (없음, 시스템 패키지만) | `tflite-runtime` (옵션) | (없음) |
| AI 모델 | `yolov8n-pose.engine` (FP16 TensorRT, 첫 실행 시 build) | `yolov8s_pose_h8l_pi.hef` (hailo-models apt) | `detect.tflite` (SSD MobileNet, 옵션) | (없음) |
| 카메라 | IMX219 CSI (Pi Cam v2) | IMX477 (Pi Cam HQ) | IMX219 CSI | IMX219 CSI |
| 카메라 stack | `nvarguscamerasrc` (GStreamer) | `libcamera` (rpicam-vid + libcamerasrc) | `nvarguscamerasrc` | `libcamera` (rpicam-vid) |
| 추론 가속 | Tegra Orin GPU (20 TOPS) + TensorRT | Hailo-8L NPU (13 TOPS, PCIe) | Maxwell GPU (사용 안 함 — single MJPEG로만) | (없음, 1GB RAM) |
| Service | `fall-detection.service` / `yolo-stream.service` (모드별 분기) | `rpi5-camera-stream.service` (+ optional `pose_server.py` background) | `camera-stream.service` | `camera-stream.service` + `mediamtx.service` + `nginx` |

---

## 사용자 / 경로 정보 (각 보드)

보드별 systemd unit의 `User=` 와 `WorkingDirectory=` 가 다름. 다른 환경에 배포 시 수정 필요:

| 보드 | User | Working dir |
|---|---|---|
| Orin | `jetson-nx` | `/home/jetson-nx` |
| RPi 5 | `hyeonjun` | `/home/hyeonjun/rpi5-camera-stream` |
| Jetson Nano | `hhj` | `/home/hhj` |
| RPi 3B | `rbpi3b` | `/home/rbpi3b` |

---

## 보드 → PC 통신

모든 보드의 inference 코드는 fall event를 PC로 HTTP POST. 환경변수로 PC endpoint 주입:

```bash
# 보드에서
export PC_EVENTS_URL="http://uos-cctv:9090/api/events"   # Tailscale MagicDNS
# 또는
export PC_EVENTS_URL="http://100.125.10.87:9090/api/events"   # Tailscale IP
```

코드에선:
```python
PC_EVENTS_URL = os.environ.get("PC_EVENTS_URL", "http://uos-cctv:9090/api/events")
```

PC 측 `/api/events` schema 는 [docs/PROTOCOL.md §2](../docs/PROTOCOL.md#2-post-apievents--ai-event-receiver) 참고.

---

## 다음: Docker Compose per 보드 (Phase B, TBD)

각 보드 셋업을 image registry로 더 쉽게:
- `boards/orin/Dockerfile` — `FROM nvcr.io/nvidia/l4t-tensorrt:r8.5.x` + ultralytics + fall_detection.py
- `boards/rpi5/Dockerfile` — `FROM hailo-ai/hailort-base:4.23.0` + gst-libcamera plugins + pose_server.py
- `boards/orin/docker-compose.yml`, `boards/rpi5/docker-compose.yml`
- 보드 셋업: `git clone uos-cctv && cd boards/<name> && docker compose up -d`

자세한 검토는 README §11 의 "Roadmap" + 본 repo의 [Roadmap 표](../README.md#121-roadmap) 참고.
