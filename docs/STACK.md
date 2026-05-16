# Tech Stack — Detailed Package Reference

본 문서는 [README §2 Tech Stack](../README.md#2-tech-stack)의 확장. 각 패키지의 정확한 버전, 의존성, 라이선스, 사용 코드 위치, 대안과 채택 사유를 기록.

## 1. PC 호스트 (X13 / Ubuntu 22.04)

### Python stdlib
| Module | 사용 위치 |
|---|---|
| `http.server.ThreadingHTTPServer` | `ViewerHandler` — 9090 multi-client serve |
| `socketserver.ThreadingMixIn` | (위와 동일) — thread-per-request |
| `urllib.request` | `capture_stream` (보드 MJPEG fetch), `capture_snapshot` (JPEG poll), 보드 측 `post_fall_event` |
| `threading.Thread` | per-board capture, status collect, log collect, audio supervisor |
| `threading.Lock`, `Condition` | `lock`/`status_lock`/`fps_lock`/`logs_lock`/`events_lock` |
| `subprocess.Popen/run` | SSH, GStreamer audio pipeline |
| `json` | `/api/*` JSON 직렬화 |

### 외부 (apt 패키지)

#### `python3-opencv` (4.5.x ~ 4.10.x)
- License: Apache-2.0
- 사용:
  - `cv2.imdecode(np.frombuffer(jpg), cv2.IMREAD_COLOR)` — 보드 MJPEG 디코드
  - `cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])` — 그리드 합성 출력
  - `cv2.resize`, `cv2.rectangle`, `cv2.putText` — 합성 frame (현재는 cv2 텍스트 제거하고 CSS caption만 사용)
  - `cv2.dnn.NMSBoxes` — (보드 측 YOLOv8-Pose 후처리에 사용 가능, 현재 우리 코드엔 안 씀)
- 대안: PIL/Pillow는 속도 느림 (NumPy SIMD), VideoFrame.av_packet 등은 의존성 큼

#### `python3-numpy` (1.x)
- License: BSD-3
- ndarray frame buffer

#### `openssh-client`
- License: BSD-2
- `ssh` CLI 사용. 키 기반 인증 (보드별 `~/.ssh/authorized_keys`에 X13 공개키 등록 필요)

#### GStreamer 1.20+
- `gstreamer1.0-tools` `gstreamer1.0-plugins-good` `gstreamer1.0-plugins-bad` `gstreamer1.0-plugins-ugly` `gstreamer1.0-libav`
- License: LGPL-2.1+
- 용도: PC 음성 supervisor. `gst-launch-1.0` subprocess로:
  - 송신: `alsasrc ! opusenc bitrate=32000 ! rtpopuspay ! udpsink`
  - 수신: `udpsrc ! rtpopusdepay ! opusdec ! alsasink`

#### Tailscale (apt 또는 공식 install.sh)
- License: BSD-3 (client open source, control plane closed)
- 사용:
  - `tailscale ip -4` — PC IP fallback
  - `--hostname=uos-cctv` — MagicDNS

### 외부 (browser CDN)

#### Galmuri11
- License: OFL-1.1 (open font)
- URL: `https://cdn.jsdelivr.net/gh/quiple/galmuri/dist/Galmuri11.woff2`
- 한국 픽셀 폰트 — caption + fps span에 적용
- 사용 위치: HTML CSS `@font-face` (jsDelivr CDN)

### 외부 (browser native)
| API | 용도 |
|---|---|
| `<img src="multipart/x-mixed-replace">` | MJPEG live (브라우저 native) |
| `fetch(url)` | `/api/*` 폴링 |
| `WebAudio (OscillatorNode + GainNode)` | type=fall 시 2-tone alarm. 첫 user gesture 후만 가능 (Chrome AudioContext suspended 정책) |
| `RTCPeerConnection` | DVR player의 WebRTC (RPi 3B 페이지, uos-cctv는 클릭 시 새 탭으로 열림) |

---

## 2. Jetson Orin Nano (Fall Detection 보드)

### NVIDIA / JetPack (R36+)
| Component | 라이선스 | 용도 |
|---|---|---|
| L4T 36 (Ubuntu 22.04 ARM64) | NVIDIA EULA + OSS | OS |
| CUDA 12.x | NVIDIA EULA | TensorRT backend |
| cuDNN 8.9+ | NVIDIA EULA | DL primitives |
| TensorRT 8.5+ | NVIDIA EULA | FP16 engine 실행 (`yolov8n-pose.engine`) |
| OpenCV (CUDA build) | Apache-2.0 | GStreamer integration |
| `nvarguscamerasrc` (GStreamer) | NVIDIA | IMX219 CSI HW capture |
| `nvvidconv` (GStreamer) | NVIDIA | NVMM ↔ system memory + format convert |

### Python
| 패키지 | 버전 | 용도 |
|---|---|---|
| [ultralytics](https://github.com/ultralytics/ultralytics) | 8.x | `YOLO("yolov8n-pose.engine", task="pose")` wrapper. `model.predict(frame, imgsz=640, conf=0.25)` |
| `urllib.request` (stdlib) | — | `post_fall_event` HTTP POST |
| `cv2` (`python3-opencv`) | apt | `VideoCapture(PIPELINE, CAP_GSTREAMER)`, `cv2.imencode("jpg")` |

### 모델
- **`yolov8n-pose.engine`** (5.5 MB FP16) — `yolov8n-pose.pt` → ONNX → TensorRT 변환
- COCO-Pose 17 keypoints (nose, eye×2, ear×2, shoulder×2, elbow×2, wrist×2, hip×2, knee×2, ankle×2)
- Input 640×640, NCHW BGR

### Service
```ini
# /etc/systemd/system/fall-detection.service
[Service]
Environment=LD_LIBRARY_PATH=/home/jetson-nx/.local/lib/python3.10/site-packages/nvidia/cusparselt/lib
ExecStart=/usr/bin/python3 -u /home/jetson-nx/fall_detection.py
Restart=always
RestartSec=10
```

---

## 3. Raspberry Pi 5 (Hailo NPU Pose 보드)

### OS
- Raspberry Pi OS Bookworm/Trixie (Debian 13) aarch64
- 커널 6.12.x with PCIe device tree overlay (`/boot/firmware/config.txt`: `dtparam=pciex1`)

### Hailo 스택 (Debian package, hailo apt repo)

| 패키지 | 버전 | 라이선스 | 역할 |
|---|---|---|---|
| `hailo-all` | 5.1.1 | (meta) | umbrella |
| `hailort` | 4.23.0 | Hailo permissive (sources open) | NPU runtime daemon + CLI (`hailortcli`) |
| `hailo-pcie-driver` | (kernel-bundled) | — | Linux kernel module — PCIe Hailo-8L 인터페이스 |
| `hailo-tappas-core` | 5.1.0 | LGPL-2.1 | GStreamer plugins (`hailotools` namespace): `hailonet`, `hailofilter`, `hailooverlay`, `hailocropper`, `hailotileaggregator`, `hailotracker`, ... |
| `python3-hailo-tappas` | 5.1.0 | LGPL | Python `hailo` module — `get_roi_from_buffer`, `HAILO_DETECTION`, `HAILO_LANDMARKS` |
| `python3-hailort` | 4.23.0 | (Hailo) | Python `hailo_platform` — VDevice, HEF, InferVStreams (직접 추론 시 사용. uos-cctv는 GStreamer 경로) |
| `hailo-models` | 1.0.0 | — | 사전 컴파일 HEF 모델 모음 (`/usr/share/hailo-models/`) |
| `rpicam-apps-hailo-postprocess` | 1.11.1 | — | rpicam-vid용 Hailo post-process plugin (시각화 only — 본 PoC는 사용 안 함) |

### GStreamer + Camera

| 패키지 | 용도 |
|---|---|
| `gstreamer1.0-libcamera` | `libcamerasrc` element — libcamera 기반 CSI 카메라 |
| `libcamera0.7` | libcamera library (IMX477) |
| `libcamera-ipa` | image processing algorithm (IPA) plugins |
| `gstreamer1.0-plugins-good` | `videoconvert`, `videoscale`, `jpegenc`, `appsink`, `fakesink`, `identity`, `tee`, `queue`, `videorate` |

### 모델 (Hailo HEF)

`/usr/share/hailo-models/yolov8s_pose_h8l_pi.hef`:
- Architecture: HAILO8L
- Network: yolov8s_pose
- Multi Context: 4
- Input: `yolov8s_pose/input_layer1` UINT8 NHWC 640×640×3
- Output **Per-FPN layout** (직접 디코딩 어려움 — `hailofilter`의 `.so`가 처리):
  - `conv70` UINT8 FCR 20×20×64 — bbox
  - `conv71` UINT8 NHWC 20×20×1 — objectness
  - `conv72` UINT8 FCR 20×20×51 — keypoints (17×3)
  - `conv57/58/59` — 40×40 scale (medium)
  - `conv43/44/45` — 80×80 scale (small)

### Hailo YOLOv8-Pose Output Decoding

후처리는 모두 `libyolov8pose_post.so`에 native C++ 구현:
1. **Dequantize** — Hailo INT8 → FP32 (HEF 안의 scale/zero_point per-layer)
2. **Decode boxes** — anchor-free YOLOv8 (grid + stride per FPN scale)
3. **Decode keypoints** — 17 × (x, y, conf) per detection
4. **NMS** — IoU 0.45 (default in `.so`)
5. **Scale to original** — letterbox 역변환

Python 측은 `hailo.get_roi_from_buffer(buf).get_objects_typed(hailo.HAILO_DETECTION)` 호출 후 `landmarks[0].get_points()` 로 final keypoints 받음. **이게 GStreamer hailofilter 사용의 결정적 가치**. 직접 구현이면 1~3시간 추가 작업.

### Pipeline (`pose_server.py`)

```
libcamerasrc → video/x-raw,RGB,1280x720,30/1
  → videoconvert n-threads=2
  → videoscale → 640x640
  → hailonet hef-path=/usr/share/hailo-models/yolov8s_pose_h8l_pi.hef
  → queue leaky=downstream max-size-buffers=4
  → hailofilter so-path=libyolov8pose_post.so qos=false
  → tee name=t
       t. → queue → identity name=cb → fakesink (callback fast lane)
       t. → queue → hailooverlay
              → videoconvert → videoscale → 320x320
              → videorate → 1/1 (cap 1 fps to avoid SW jpegenc stall)
              → jpegenc quality=40
              → appsink name=jpegsink emit-signals=true drop=true max-buffers=2
```

### systemd override

```ini
# /etc/systemd/system/rpi5-camera-stream.service.d/override.conf
[Service]
Environment=QT_QPA_PLATFORM=offscreen
```

(`hailo_yolov8_pose.json` post-process가 Qt GUI 의존 — headless에서 `offscreen` platform으로 회피. pose_server.py 직접 사용 시엔 불필요하나 호환을 위해 유지)

---

## 4. Raspberry Pi 3B (DVR 보드) — 별도 repo

상세는 [squid55/rpi-camera-dvr README](https://github.com/squid55/rpi-camera-dvr) 참고. 본 uos-cctv 통합 부분:

- `/srv/dvr/snapshot.jpg` — `snapshot_loop.sh` 가 매 2초 .ts에서 첫 frame을 320×180 JPEG 추출
- nginx `:8090` 가 정적 서빙 → uos-cctv가 `capture_snapshot` 폴링 (0.5 fps 미리보기)
- nginx `:8090/player/` — 그리드 click 시 새 탭 (WebRTC live + HLS 4h seekback)

---

## 5. 라이선스 요약

| 항목 | 라이선스 | 카테고리 |
|---|---|---|
| 본 코드 (uos-cctv repo) | MIT | permissive |
| Python stdlib | PSF | permissive |
| OpenCV | Apache-2.0 | permissive |
| NumPy | BSD-3 | permissive |
| GStreamer + plugins | LGPL-2.1+ | weak copyleft (dynamic link OK) |
| Ultralytics | **AGPL-3.0** | strong copyleft. 상용/SaaS 시 주의 |
| TensorRT | NVIDIA EULA | proprietary (Jetson에 한정) |
| Hailo SDK | Hailo permissive + 일부 closed | mostly open |
| Galmuri11 | OFL-1.1 | font open license |
| MediaMTX | MIT | permissive |
| nginx | BSD-2 | permissive |
| ffmpeg | LGPL-2.1+ (+ optional GPL components) | weak copyleft |

**AGPL 주의**: Ultralytics YOLO 사용 (Jetson Orin `fall_detection.py`). 본 repo는 PC 뷰어 중심이라 Ultralytics 코드 포함 X. 상용 fork 시 Ultralytics Enterprise 라이선스 검토.
