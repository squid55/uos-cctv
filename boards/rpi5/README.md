# Raspberry Pi 5 + Hailo-8L — Pose & Fall Detection Board

GStreamer pipeline + Hailo-8L NPU `yolov8s_pose_h8l_pi.hef` + `hailofilter` (libyolov8pose_post.so) + Python callback + Fall Detection (kinematic + A5 bbox aspect ratio fallback) + PC에 `POST /api/events`.

[`pose_server.py`](pose_server.py) 245 LOC, GStreamer Python binding 으로 모든 처리.

핵심 결정 — [ADR #5 in docs/ADR.md](../../docs/ADR.md#adr-5--rpi-5-hailo-gstreamer--hailofilter-so-직접-사용-hailo-apps-infra-의존-회피): `hailo-apps-infra` 거대 dependency 회피, 시스템 부품(`hailo-tappas-core`, `libyolov8pose_post.so`)만으로 245 LOC 단일 파일.

---

## Hardware

- Raspberry Pi 5 (BCM2712, Cortex-A76 ×4 2.4GHz, 8GB LPDDR4)
- Hailo-8L AI Kit (M.2 PCIe NPU, 13 TOPS INT8)
- IMX477 (Pi Cam HQ, 12MP)

## Software Stack

### OS / Runtime
- Raspberry Pi OS Bookworm/Trixie (Debian 13) aarch64
- 커널 6.12.x with `dtparam=pciex1` (PCIe x1 활성, Hailo-8L PCIe 인식)
- Python 3.11+ (시스템)

### Hailo SDK (apt 시스템 패키지, [공식 apt repo](https://community.hailo.ai/t/raspberry-pi-5-setup/3068))

```bash
# Hailo apt repo 추가 후
sudo apt install -y hailo-all
# = hailort + hailo-pcie-driver + hailo-tappas-core + python3-hailo-tappas + hailo-models
```

| 패키지 | 버전 | 라이선스 | 역할 |
|---|---|---|---|
| `hailort` | 4.23.0 | Hailo permissive | NPU runtime + CLI (`hailortcli`) |
| `hailo-pcie-driver` | (kernel) | — | PCIe driver |
| `hailo-tappas-core` | 5.1.0 | LGPL-2.1 | GStreamer plugins (`hailotools` namespace) |
| `python3-hailo-tappas` | 5.1.0 | LGPL | Python `hailo` module — `get_roi_from_buffer`, `HAILO_DETECTION`, `HAILO_LANDMARKS` |
| `hailo-models` | 1.0.0 | — | 사전 컴파일 HEF (`/usr/share/hailo-models/yolov8s_pose_h8l_pi.hef`) |

### Camera stack

```bash
sudo apt install -y gstreamer1.0-libcamera   # libcamerasrc GStreamer plugin
```

기본 RPi OS에 `libcamera0.7` `libcamera-ipa` 이미 설치됨. `gstreamer1.0-libcamera`만 추가.

### 기타

- `cv2` (`python3-opencv` apt) — 사용 안 함 (GStreamer pipeline이 cv2 우회). 다만 future 디버그용.

---

## Files in this folder

| File | 역할 |
|---|---|
| [`pose_server.py`](pose_server.py) | **메인** (245 LOC). GStreamer pipeline + callback + FallDetector + MJPEG HTTP server :8080 |
| [`server_legacy.py`](server_legacy.py) | 이전 버전. `rpicam-vid` subprocess + Hailo post-process JSON 시각화만 (메타데이터 X). `pose_server.py` 가동 안 할 때 fallback으로 active |
| [`systemd/rpi5-camera-stream.service`](systemd/rpi5-camera-stream.service) | systemd unit. **현재는 `server.py` 가리키고 있음** — Phase 2에서 `pose_server.py` 로 갈음 예정 |
| [`systemd/override.conf`](systemd/override.conf) | `Environment=QT_QPA_PLATFORM=offscreen` — `server_legacy.py` 의 Qt 의존 회피 (P1 함정) |

---

## GStreamer Pipeline (pose_server.py 핵심)

```
libcamerasrc → video/x-raw,RGB,1280x720,30/1
  → videoconvert n-threads=2
  → videoscale → 640x640
  → hailonet hef-path=/usr/share/hailo-models/yolov8s_pose_h8l_pi.hef
  → queue leaky=downstream max-size-buffers=4
  → hailofilter so-path=/usr/lib/aarch64-linux-gnu/hailo/tappas/post_processes/libyolov8pose_post.so
  → tee name=t

t. ! queue leaky=downstream max-size-buffers=2 !
  identity name=cb !                                 ← PadProbe BUFFER 으로 Python callback
  fakesink sync=false async=false                    ← callback fast lane (부담 0)

t. ! queue leaky=downstream max-size-buffers=2 !
  hailooverlay !
  videoconvert !
  videoscale → 320x320 !
  videorate !
  video/x-raw,framerate=1/1 !                        ← 영상 lane 1 fps cap (P3 stall 회피)
  jpegenc quality=40 !
  appsink name=jpegsink emit-signals=true ...        ← MJPEG HTTP serve
```

**두-lane 분리 결정** ([ADR #5](../../docs/ADR.md#adr-5--rpi-5-hailo-gstreamer--hailofilter-so-직접-사용-hailo-apps-infra-의존-회피)):
- callback lane = NPU 추론 결과(`HAILO_LANDMARKS`)만 받음. 26 fps 유지. fall event POST 즉시.
- 영상 lane = SW jpegenc 부담 → 1 fps cap. PC 측 `capture_snapshot` 2초 폴링과 매칭.

---

## Setup

### 1. Hailo SDK 설치

[Hailo 공식 Pi 5 가이드](https://community.hailo.ai/t/raspberry-pi-5-setup/3068):
```bash
# /etc/apt/sources.list.d/ 에 hailo apt repo 추가 (가이드 참고)
sudo apt update
sudo apt install -y hailo-all
sudo reboot   # kernel module 로딩
```

설치 검증:
```bash
hailortcli fw-control identify
# 기대: Identifying ... HAILO8L FW 4.23.0
```

### 2. GStreamer libcamera plugin

```bash
sudo apt install -y gstreamer1.0-libcamera
gst-inspect-1.0 libcamerasrc   # 정상 출력
gst-inspect-1.0 hailofilter    # 정상 출력
ls /usr/lib/aarch64-linux-gnu/hailo/tappas/post_processes/libyolov8pose_post.so
ls /usr/share/hailo-models/yolov8s_pose_h8l_pi.hef
```

### 3. 코드 배포

```bash
mkdir -p ~/rpi5-camera-stream
git clone https://github.com/squid55/uos-cctv.git /tmp/uos-cctv
cp /tmp/uos-cctv/boards/rpi5/pose_server.py ~/rpi5-camera-stream/
```

### 4. PC IP 환경변수

```bash
export PC_EVENTS_URL="http://uos-cctv:9090/api/events"
```

### 5. 실행 (Phase 1 — nohup background, systemd 미등록)

```bash
cd ~/rpi5-camera-stream
nohup python3 -u pose_server.py > /tmp/pose.log 2>&1 < /dev/null &
disown
tail -f /tmp/pose.log
```

### 5'. 실행 (Phase 2 — systemd unit 갈음, TBD)

기존 `rpi5-camera-stream.service`의 ExecStart를 `pose_server.py`로 갈음:
```bash
sudo systemctl edit rpi5-camera-stream
# 안에:
# [Service]
# ExecStart=
# ExecStart=/usr/bin/python3 -u /home/<user>/rpi5-camera-stream/pose_server.py
# Environment=PC_EVENTS_URL=http://uos-cctv:9090/api/events
sudo systemctl daemon-reload
sudo systemctl restart rpi5-camera-stream
```

---

## Verification

```bash
# 1. process + port
ps -eo pid,etime,cmd | grep pose_server
ss -tlnp | grep 8080

# 2. 추론 fps print
tail -f /tmp/pose.log
# 기대:
#   Hailo device: HAILO8L
#   Pipeline PLAYING. POST→http://uos-cctv:9090/api/events
#   [FPS  26.3] persons=1
#   >> FALLING person#0 (conf=0.7x)   ← fall 시뮬레이션 시

# 3. /snapshot HTTP
curl -s -o /tmp/snap.jpg -w "%{http_code} %{size_download}B\n" http://<rpi5-tailscale>:8080/snapshot
# → 200 ~30KB

# 4. /stream MJPEG (5초 fps 측정)
timeout 5 curl -s http://<rpi5-tailscale>:8080/stream -o /tmp/probe.bin
python3 -c "d=open('/tmp/probe.bin','rb').read(); print(d.count(b'\xff\xd8'), 'frames')"

# 5. PC 9090 뷰어에서 fall 시뮬레이션 → 카드 빨강 + 알람
```

---

## Known Limitations

- **영상 lane stall**: `appsink emit-signals + drop=true` 콤보의 알려진 함정. 시간 지나면 정지. videorate 1fps cap + snapshot polling 으로 우회. [P3 in TROUBLESHOOTING.md](../../docs/TROUBLESHOOTING.md#p3-pc-capture_stream-mjpeg-시간-지나면-stall-tcp-backpressure)
- **회전 자세**: A5 bbox aspect ratio fallback로 일부 해결. [P5](../../docs/TROUBLESHOOTING.md#p5-nose-conf--03--unknown--회전-자세-fall-검출-실패)
- **small object**: 화면 세로 1/3 이하 person 검출 못 함. ROI crop UI 또는 카메라 위치 최적화 ([P6](../../docs/TROUBLESHOOTING.md))
- **다른 트랙과 자원 경합**: [`mnist_server.py`](https://github.com/squid55/rpi-camera-dvr) 같은 SW inference 동시 가동 시 CPU 충돌 ([P2](../../docs/TROUBLESHOOTING.md#p2-mnist_serverpy-105-cpu-자원-충돌))

---

## License

`pose_server.py` 는 MIT (본 repo). 시스템 의존성:
- Hailo SDK (hailort, hailo-tappas-core, python3-hailo-tappas) — Hailo permissive + 일부 closed-source (NPU firmware)
- GStreamer + plugins — LGPL-2.1+
- libcamera — LGPL-2.1+
