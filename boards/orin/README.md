# Jetson Orin Nano — Fall Detection Board

YOLOv8n-Pose TensorRT FP16 + Fall Detection (head_y velocity + bbox aspect ratio A5 fallback) + PC에 `POST /api/events`.

`fall-detection.service` 와 `yolo-stream.service` 두 모드. PC 뷰어의 EventSnapshot 카드 토글로 전환 — TensorRT engine warm-up 5~8초 race 주의 ([P4 in TROUBLESHOOTING.md](../../docs/TROUBLESHOOTING.md#p4-ai-모드-토글-timing-race-tensorrt-warm-up)).

---

## Hardware

- NVIDIA Jetson Orin Nano 8GB Developer Kit
- IMX219 CSI 카메라 (Pi Cam v2 호환)
- 20 TOPS (sparse INT8) — TensorRT FP16 사용

## Software

### OS / Runtime
- JetPack 6 / L4T R36 (Ubuntu 22.04 ARM64)
- Python 3.10 (시스템)
- CUDA 12.x / cuDNN 8.9+ / TensorRT 8.5+ (JetPack 내장)
- OpenCV (CUDA build, JetPack 내장)

### Python 의존성

```bash
pip3 install --user ultralytics
# 또는 venv 사용 권장 (시스템 OpenCV와 충돌 회피)
```

| 패키지 | 라이선스 | 역할 |
|---|---|---|
| ultralytics | **AGPL-3.0** ⚠ | YOLO wrapper, TensorRT engine 호출 |
| 시스템 cv2 (`python3-opencv`) | Apache-2.0 | GStreamer integration, frame encode |
| 시스템 numpy | BSD-3 | ndarray |

**AGPL 주의**: Ultralytics는 strong copyleft. 상용/SaaS 배포 시 Ultralytics Enterprise 라이선스 검토 필수.

### 모델 (자동 빌드)
- `yolov8n-pose.pt` (Ultralytics 자동 다운로드, MIT-COCO 학습)
- 첫 실행 시: `yolov8n-pose.pt` → `.onnx` → `.engine` (TensorRT FP16, ~5MB)
- 빌드 시간: 첫 실행 ~5분, 이후 cached

---

## Files in this folder

| File | 역할 |
|---|---|
| [`fall_detection.py`](fall_detection.py) | Fall Detection 메인 (kinematic + A5 bbox fallback + POST). 8081 MJPEG 송출 |
| [`yolo_stream2.py`](yolo_stream2.py) | YOLOv8 object detection 메인. 8080 MJPEG 송출. mode toggle 시 사용 |
| [`systemd/fall-detection.service`](systemd/fall-detection.service) | `fall_detection.py` 자동 시작 |
| [`systemd/yolo-stream.service`](systemd/yolo-stream.service) | `yolo_stream2.py` 자동 시작 (두 service 중 하나만 active. 카메라 단일 점유) |

---

## Fall Detection 알고리즘

`fall_detection.py`의 `FallDetector` 클래스:

1. **nose / hip confidence > 0.3** → kinematic 로직
   - **수직 속도** (`head_y - prev_head_y`) > `fall_speed_threshold` (300 px/frame) → **FALLING**
   - **수평 자세** (`body_height / shoulder_width < 0.6`) 가 `fallen_hold` (15 frames) 지속 → **FALLEN**
   - **머리가 엉덩이보다 아래** → **ABNORMAL**
2. **nose / hip conf < 0.3** → **A5 bbox aspect ratio fallback** (회전 자세 회피, [docs/TROUBLESHOOTING.md P5](../../docs/TROUBLESHOOTING.md#p5-nose-conf--03--unknown--회전-자세-fall-검출-실패))
   - `bbox_width > bbox_height × 1.4` 가 `fallen_hold` 지속 → **FALLEN**

`FALLEN` / `FALLING` 발생 시 `post_fall_event(person_id, status, fps)` → PC `POST /api/events` (rate-limit 2초/person_id).

---

## Setup

### 1. JetPack 6 셋업 (보드 첫 부팅 시)

[NVIDIA SDK Manager](https://developer.nvidia.com/sdk-manager) 또는 SD 이미지로.

### 2. Python 의존성

```bash
sudo apt update
sudo apt install -y python3-opencv python3-numpy
pip3 install --user "ultralytics<8.4"   # 큰 변경 회피
```

### 3. 코드 배포

```bash
mkdir -p ~/uos-cctv-orin
git clone https://github.com/squid55/uos-cctv.git /tmp/uos-cctv
cp /tmp/uos-cctv/boards/orin/*.py ~/uos-cctv-orin/
```

### 4. TensorRT engine 빌드 (첫 실행)

```bash
cd ~/uos-cctv-orin
python3 -c "from ultralytics import YOLO; YOLO('yolov8n-pose.pt').export(format='engine', half=True, imgsz=640)"
# yolov8n-pose.engine 생성 (~5분)
```

또는 `python3 fall_detection.py` 첫 실행 시 자동 빌드. 단 `fall_detection.py`는 `~/yolov8n-pose.engine` 고정 경로 — 위 명령으로 미리 빌드 권장.

### 5. PC IP 환경변수

```bash
export PC_EVENTS_URL="http://uos-cctv:9090/api/events"   # Tailscale MagicDNS
```

systemd로 영구 설정:
```bash
sudo systemctl edit fall-detection.service
# 안에:
# [Service]
# Environment=PC_EVENTS_URL=http://uos-cctv:9090/api/events
```

### 6. systemd 등록

```bash
sudo cp boards/orin/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fall-detection
# 또는 yolo-stream (둘 중 하나만)
```

---

## Verification

```bash
# 1. service active
systemctl is-active fall-detection            # → active

# 2. port listen
ss -tlnp | grep 8081                           # → LISTEN

# 3. journalctl
journalctl -u fall-detection --no-pager -n 20
# 기대 출력:
#   Loading YOLOv8-Pose TensorRT engine...
#   Warming up...
#   Camera ready!
#   Fall detection running!
#   http://0.0.0.0:8081

# 4. PC에서 8081 stream 확인
curl -s -o /dev/null -w "%{http_code}\n" --max-time 5 http://<orin-tailscale>:8081/stream
# → 200

# 5. Fall event 시뮬레이션 (의자에서 옆으로 누움) → PC 9090 뷰어 → 카드 빨강 + 알람
```

---

## Mode Toggle

PC 뷰어의 EventSnapshot 카드 하단 `YOLOv8 Detection ↔ Fall Detection` 버튼 클릭 → `/api/switch` 호출 → SSH `systemctl stop OLD; sleep 2; start NEW` 실행.

**timing race 주의**: TensorRT engine warming up 5~8초. 너무 빨리 새로고침하면 connection refused. [docs/TROUBLESHOOTING.md P4](../../docs/TROUBLESHOOTING.md#p4-ai-모드-토글-timing-race-tensorrt-warm-up) 참고.

수동 mode 전환:
```bash
# yolo → fall
echo $SUDO_PW | sudo -S systemctl stop yolo-stream
sleep 3
echo $SUDO_PW | sudo -S systemctl start fall-detection
sleep 10   # TensorRT warm-up
ss -tlnp | grep 8081   # listen 확인
```

---

## Known Limitations

- **AGPL-3.0** (Ultralytics): 상용 배포 시 enterprise 라이선스
- **모드 토글 timing**: TensorRT warm-up 5~8s race. [P4](../../docs/TROUBLESHOOTING.md#p4-ai-모드-토글-timing-race-tensorrt-warm-up) 미해결 (TBD)
- **회전 자세**: A5 bbox fallback로 일부 해결. 완전 해결은 OBB / RTMPose / fine-tune ([docs/TROUBLESHOOTING.md P5](../../docs/TROUBLESHOOTING.md#p5-nose-conf--03--unknown--회전-자세-fall-검출-실패))
