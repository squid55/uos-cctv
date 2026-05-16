# uos-cctv — Multi-Board CCTV & Edge-AI Dashboard

> 5종 이기종 임베디드 보드(Jetson Orin Nano · Jetson Nano · Raspberry Pi 3B · Raspberry Pi 5 · Zybo)의 카메라 영상, 시스템 메트릭, AI 검출 이벤트를 **단일 PC 대시보드**에서 통합 운영. [Hanwha Wisenet Device Manager](https://www.hanwhavision.com/en/support/online-tool) 톤의 CCTV UI + **보드 측 edge inference** + **`POST /api/events` AI Events receiver** + Tailscale mesh.
>
> 영상 그리드(`multipart/x-mixed-replace` MJPEG), 통합 `journalctl` 뷰, **YOLOv8-Pose 기반 낙상 감지 PoC**(Phase F1 — Jetson Orin TensorRT + RPi 5 Hailo-8L NPU), 그리고 모드 토글(`YOLOv8 ↔ Fall Detection`)을 한 화면에 통합.

![uos-cctv dashboard — 4 boards live](docs/dashboard_uos_cctv_4boards.png)
*4보드 동시 운영: Jetson Orin (YOLOv8-Pose fall detection, 30 fps TensorRT) · Raspberry Pi 3B (HLS 4h DVR + 0.5fps snapshot) · Jetson Nano (MJPEG) · Raspberry Pi 5 (Hailo YOLOv8-Pose 시각화). 좌측 트리 — 우측 EventSnapshot + 모드 토글 — 하단 Events/Logs/AI Events 3-탭.*

---

## Table of Contents

1. [System Architecture](#1-system-architecture)
2. [Tech Stack](#2-tech-stack)
3. [Engineering Decisions (8 ADRs)](#3-engineering-decisions-8-adrs)
4. [Performance & Resource Budget](#4-performance--resource-budget)
5. [Repository Layout](#5-repository-layout)
6. [Quick Install](#6-quick-install)
7. [Usage & Operations](#7-usage--operations)
8. [API Reference](#8-api-reference)
9. [Boards Configuration Deep-Dive](#9-boards-configuration-deep-dive)
10. [Known Limitations & Trade-offs](#10-known-limitations--trade-offs)
11. [Related Projects & Comparison](#11-related-projects--comparison)
12. [Cloud Computing 강의 매핑](#12-cloud-computing-강의-매핑)
13. [Roadmap, License, References](#13-roadmap-license-references)

---

## 1. System Architecture

```
                       ┌───────────────────────────────────────────────────────┐
                       │   PC (X13, "uos-cctv" Tailscale node)                 │
                       │   multi_board_viewer.py — ThreadingHTTPServer :9090   │
                       │   ┌─────────────────────────────────────────────────┐ │
                       │   │ Frontend (Wisenet-style CCTV UI, vanilla JS)    │ │
                       │   │  · Left tree (Live/Offline + AI/DVR tags)       │ │
                       │   │  · Main grid (1 main + N side, /cell/<name>)    │ │
                       │   │  · Right EventSnapshot cards + mode toggle      │ │
                       │   │  · Bottom 3-tabs: Events / Logs / AI Events     │ │
                       │   └─────────────────────────────────────────────────┘ │
                       │   ┌─────────────────────────────────────────────────┐ │
                       │   │ Backend threads:                                │ │
                       │   │  · capture_stream(name) × N  (MJPEG parse loop) │ │
                       │   │  · capture_snapshot(name)    (JPEG poll loop)   │ │
                       │   │  · collect_status(name) SSH  (5s, CPU/MEM/T)    │ │
                       │   │  · collect_logs() SSH journalctl  (5s, merge)   │ │
                       │   │  · grid_update_loop          (compose /stream)  │ │
                       │   │  · audio supervisor          (Opus/RTP, GStreamer) │
                       │   │  · /api/events POST receiver  (no thread, sync) │ │
                       │   └─────────────────────────────────────────────────┘ │
                       └────┬────────────────────────────────────────────┬────┘
                            │ Tailscale (WireGuard mesh) or LAN auto-switch
       ┌────────────────────┼────────────────────────┬───────────────────┼────────────────┐
       │                    │                        │                   │                │
┌──────▼────────┐    ┌──────▼───────────┐   ┌────────▼────────┐  ┌──────▼─────────┐  ┌───▼──────┐
│ Jetson Orin   │    │ Jetson Nano      │   │ Raspberry Pi 3B │  │ Raspberry Pi 5 │  │ Zybo Z7  │
│ Nano (8GB)    │    │ (R32 L4T 4GB)    │   │ (BCM2837 1GB)   │  │ (BCM2712 8GB)  │  │ (옵션,   │
│ Tegra Orin    │    │ Maxwell GPU      │   │ Cortex-A53 ×4   │  │ + Hailo-8L NPU │  │ PetaLinux)│
│               │    │                  │   │                 │  │                │  │          │
│ YOLOv8n-Pose  │    │ GStreamer MJPEG  │   │ rpicam-vid +    │  │ rpicam +       │  │ FPGA CNN │
│ TensorRT FP16 │    │ nvjpegenc HW     │   │ ffmpeg H.264    │  │ Hailo HEF      │  │ (RTSP    │
│   (28 fps)    │    │ (30 fps)         │   │ → HLS + RTSP    │  │ yolov8s_pose   │  │ TBD)     │
│               │    │                  │   │                 │  │ + GStreamer    │  │          │
│ fall_detect.py│    │ stream_server.py │   │ MediaMTX :8554  │  │ hailofilter    │  │          │
│   :8081       │    │   :8080          │   │ + nginx :8090   │  │   :8080        │  │          │
│               │    │                  │   │   /player/      │  │ (pose_server)  │  │          │
│ POST /api/events  │                  │   │   (WebRTC+HLS)  │  │ POST /api/events│ │          │
└───────────────┘    └──────────────────┘   └─────────────────┘  └────────────────┘  └──────────┘

데이터 흐름:
  (1) [영상]   board:8080/stream  →MJPEG→  PC.capture_stream → frames[name] →compose→ :9090/cell/<name>
  (2) [메트릭] PC SSH 5s ←——————────────  cat /proc/loadavg + free -b + thermal + uptime
  (3) [로그]   PC SSH 5s ←——————────────  journalctl -u <unit> --since 30s -o short-iso
  (4) [AI]    board fall_event   →POST {board,ts,type,label,confidence,bbox}→  :9090/api/events
              → latest_event_per_board[name] → /api/status → 우측 카드 + flash + 알람
  (5) [모드]   브라우저 토글 → :9090/api/switch → SSH systemctl stop/start → cfg.stream port 갱신
```

설계 의도, 컴포넌트 책임 분담, 음성 supervisor, 자동 LAN/Tailscale 전환의 정확한 휴리스틱 — [docs/ARCHITECTURE.md](ARCHITECTURE.md) 참고 (11 섹션, 441 lines).

### 1.1 컴포넌트 그래프 (flowchart)

```mermaid
flowchart TB
    subgraph PC ["PC (uos-cctv host) — Python ThreadingHTTPServer :9090"]
        UI["Frontend SPA<br/>(vanilla JS, Galmuri11 font)"]
        BACK["Backend threads"]
        UI -. fetch /api/* .-> BACK
        BACK --> FRAMES[("frames dict<br/>per-board JPEG")]
        BACK --> STATUS[("board_status<br/>CPU/MEM/TEMP")]
        BACK --> EVENTS[("board_events<br/>AI ring buffer")]
        BACK --> LOGS[("board_logs<br/>journalctl merge")]
    end

    subgraph EDGE ["Edge Boards (Tailscale mesh)"]
        ORIN["Jetson Orin Nano<br/>20 TOPS Tegra<br/>YOLOv8n-Pose TensorRT FP16"]
        RPI5["Raspberry Pi 5<br/>+ Hailo-8L 13 TOPS NPU<br/>YOLOv8s-Pose HEF"]
        RPI3["Raspberry Pi 3B<br/>HLS 4h DVR<br/>+ WebRTC live"]
        NANO["Jetson Nano<br/>R32 L4T<br/>MJPEG only"]
        ZYBO["Zybo Z7-20<br/>(opt, PetaLinux)"]
    end

    BACK -- "GET /stream MJPEG (capture_stream)" --> ORIN
    BACK -- "GET /snapshot.jpg (capture_snapshot)" --> RPI3
    BACK -- "GET /stream MJPEG" --> NANO
    BACK -- "GET /stream MJPEG" --> RPI5
    BACK -- "SSH journalctl 5s" --> ORIN & RPI5 & NANO & RPI3
    BACK -- "SSH stat 5s" --> ORIN & RPI5 & NANO & RPI3

    ORIN -. "POST /api/events fall" .-> BACK
    RPI5 -. "POST /api/events fall" .-> BACK

    UI -- "click cell" --> RPI3_WEBRTC["Browser → RPi 3B :8090/player<br/>(WebRTC ~0.2s, HLS 4h)"]
    RPI3 --- RPI3_WEBRTC

    classDef pc fill:#1f6feb,color:#fff,stroke:#0d4ba8
    classDef edge fill:#5ed68a,color:#0d2418,stroke:#2f8050
    classDef store fill:#243240,color:#dbe2ea,stroke:#3b4d5f
    class PC pc
    class ORIN,RPI5,RPI3,NANO,ZYBO edge
    class FRAMES,STATUS,EVENTS,LOGS store
```

### 1.2 Fall Detection End-to-End (sequence)

사용자가 옆으로 누우면 — 카메라 frame → NPU 추론 → Python callback → fall 판별 → HTTP POST → PC 카드 빨강 알람까지 약 3.2초.

```mermaid
sequenceDiagram
    autonumber
    participant User as 사용자<br/>(카메라 앞)
    participant Cam as IMX477<br/>camera
    participant Hailo as Hailo-8L NPU<br/>+ libyolov8pose_post.so
    participant PoseServer as RPi 5 pose_server.py<br/>(Python GStreamer)
    participant PC as PC :9090<br/>multi_board_viewer.py
    participant Browser as Browser<br/>(EventSnapshot)

    User->>Cam: 옆으로 누움
    Note over Cam: 1280×720 @ 30fps<br/>libcamerasrc → RGB
    Cam->>Hailo: 640×640 RGB tensor
    Hailo->>Hailo: NPU inference 35ms<br/>Per-FPN dequantize<br/>+ NMS + scale
    Hailo-->>PoseServer: HAILO_DETECTION roi<br/>+ HAILO_LANDMARKS (17 kpts)

    Note over PoseServer: detector.analyze(<br/>  person_id, kpts, bbox_wh)
    PoseServer->>PoseServer: nose conf 0.05 < 0.15<br/>→ _bbox_fallen() fallback<br/>→ bw > bh × 1.4<br/>→ counter > 8 → "FALLEN"

    PoseServer->>+PC: POST /api/events<br/>{"type":"fall", "label":"FALLEN",<br/>  "confidence":0.73, ...}
    Note right of PC: events_lock:<br/>  board_events.append()<br/>  latest_event_per_board[name]=ev
    PC-->>-PoseServer: 200 {"ok": true}

    loop UI polling 3s
        Browser->>PC: GET /api/status
        PC-->>Browser: {"latest_event": {...}}
    end

    Note over Browser: refreshEventPanel():<br/>  isFall && isNew<br/>  → playFallAlarm()<br/>  → card.fall-alert class<br/>  → flash 1.5s × 3
    Browser->>User: 🔊 알람 + 카드 빨강
```

**Worst-case latency budget**: 카메라 33ms + NPU 35ms + 후처리 5ms + Python 1ms + POST 80ms (Tailscale direct) + UI poll **최대 3s** + render 10ms = **~3.2초**. (대부분 UI polling 간격이 지배. WebSocket push로 향상 가능, ADR #3 미래)

---

## 2. Tech Stack

### 2.1 PC 호스트 (X13 ThinkPad / Ubuntu 22.04)

| 도구 | 버전 | 라이선스 | 역할 |
|---|---|---|---|
| Python | 3.10+ | PSF | 메인 (`multi_board_viewer.py` ~1800 LOC) |
| OpenCV (`python3-opencv`) | apt 4.x | Apache-2.0 | JPEG decode/encode (`cv2.imdecode`, `cv2.imencode`), 그리드 compose (`cv2.resize`, `cv2.rectangle` 등) |
| NumPy | apt 1.x | BSD-3 | frame buffer ndarray |
| `http.server` (stdlib `ThreadingHTTPServer`) | stdlib | PSF | 9090 HTTP server, multipart/x-mixed-replace 송출, multi-client thread-per-request |
| `urllib.request` | stdlib | PSF | 보드 MJPEG/snapshot fetch (Keep-Alive HTTP) |
| `subprocess` + SSH (OpenSSH client) | apt | BSD-2 | 상태 수집 + journalctl + 모드 전환 + 음성 supervisor |
| GStreamer 1.20 (`gst-launch-1.0`, plugins-good/bad/ugly) | apt | LGPL-2.1 | 음성: `alsasrc`/`alsasink` + `opusenc`/`opusdec` + `rtpopuspay`/`udpsink` |
| Tailscale | 1.78+ | BSD-3 | mesh VPN. `tailscale ip -4` 로 PC IP 추출, MagicDNS 호스트네임 (`uos-cctv`) |
| **Frontend** (HTML/CSS/JS) | — | — | vanilla, no framework. `fetch` polling (1s fps, 3s status, 3s AI events, 5s logs). `<img src="/cell/<name>">` 으로 MJPEG 그리드 |
| **Galmuri11** font (CDN: jsDelivr) | — | OFL-1.1 | 픽셀 폰트 — caption + fps 표시 |
| WebAudio API | 브라우저 native | — | type=fall 시 2-tone alarm (`OscillatorNode` square wave) |

### 2.2 Jetson Orin Nano — Fall Detection 보드

| 도구 | 버전 | 라이선스 | 역할 |
|---|---|---|---|
| L4T (JetPack) | R36 (Ubuntu 22.04 ARM64) | NVIDIA EULA + OSS | OS |
| [Ultralytics YOLO](https://github.com/ultralytics/ultralytics) | 8.x | AGPL-3.0 | YOLOv8n-Pose 추론 wrapper |
| TensorRT | 8.5+ (JetPack 내장) | NVIDIA EULA | FP16 engine (`yolov8n-pose.engine`, 5.5MB) |
| OpenCV with CUDA | 4.5+ (JetPack 내장) | Apache-2.0 | `cv2.VideoCapture(nvarguscamerasrc + GStreamer)` → frame, annotated `cv2.imencode("jpg")` |
| `nvarguscamerasrc` GStreamer plugin | NVIDIA | — | IMX219 MIPI CSI hardware capture |
| Python `urllib.request` | stdlib | PSF | `POST /api/events` to PC |
| systemd | — | LGPL | `yolo-stream.service` + `fall-detection.service` (mode 별) |

### 2.3 Raspberry Pi 5 — Hailo NPU Pose 보드

| 도구 | 버전 | 라이선스 | 역할 |
|---|---|---|---|
| Raspberry Pi OS Bookworm/Trixie (Debian 13) aarch64 | — | DFSG-free | OS |
| `hailo-all` 메타패키지 | 5.1.1 | Hailo BSD-like + 일부 closed | NPU runtime + tappas |
| `hailort` (HailoRT) | 4.23.0 | Hailo permissive | NPU device interface (`hailo_platform` Python) |
| `hailo-tappas-core` | 5.1.0 | LGPL-2.1 | GStreamer plugins: `hailonet`, `hailofilter`, `hailooverlay`, `hailocropper`, ... |
| `python3-hailo-tappas` | 5.1.0 | LGPL | Python binding — `hailo.get_roi_from_buffer()`, `landmarks.get_points()` |
| GStreamer 1.22 + `gstreamer1.0-libcamera` | apt | LGPL-2.1 | `libcamerasrc` → `hailonet` → `hailofilter` (`.so` 후처리) → `hailooverlay` → `jpegenc` → `appsink` |
| `libyolov8pose_post.so` | hailo-tappas-core 5.1.0 | (Hailo tappas) | YOLOv8-Pose Per-FPN dequantize + NMS + keypoint scale (★ NPU 출력 디코딩 핵심) |
| `yolov8s_pose_h8l_pi.hef` (Hailo NPU 모델) | hailo-models 1.0.0 | (NPU compiled) | Hailo-8L용 사전 컴파일된 YOLOv8s-Pose. 입력 640×640, Per-FPN 출력 (conv70/71/72 × 3 scales) |
| Hailo-8L hardware (PCIe AI Kit) | — | — | 13 TOPS INT8 NPU |

### 2.4 Raspberry Pi 3B — DVR 보드 (HLS + WebRTC)

[squid55/rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr) 참고. 핵심 요약:

| 도구 | 라이선스 | 역할 |
|---|---|---|
| `rpicam-vid` (rpicam-apps) | BSD-2 | H.264 Baseline 1280×720@15 1Mbps, `--inline` SPS/PPS, `--intra 30` 2s GOP |
| FFmpeg 6.x | LGPL/GPL | demux + HLS muxer + RTSP push (`-c:v copy`, 재인코딩 0) |
| MediaMTX v1.18.1 | MIT | RTSP ingest + WebRTC WHEP publish |
| nginx | BSD-2 | `/dvr.m3u8`, `/seg_*.ts`, `/player/` 정적 서빙 |
| 자체 `snapshot_loop.sh` + ffmpeg | — | 2초 주기 .ts 마지막 프레임 → `/srv/dvr/snapshot.jpg` (uos-cctv 그리드 미리보기용) |

### 2.5 Jetson Nano — MJPEG 카메라 보드

| 도구 | 라이선스 | 역할 |
|---|---|---|
| L4T R32 (Ubuntu 18.04) | NVIDIA + OSS | OS (older, GPU Maxwell) |
| GStreamer + `nvarguscamerasrc` + `nvjpegenc` | LGPL/NVIDIA | HW-accelerated MJPEG via `jpegenc` |
| `stream_server.py` (`http.server`) | PSF | 8080 MJPEG ThreadingHTTPServer |

### 2.6 프로토콜 / 표준

| 프로토콜 | RFC / 표준 | 용도 |
|---|---|---|
| HTTP/1.1 + chunked transfer | [RFC 9112](https://datatracker.ietf.org/doc/html/rfc9112) | 모든 endpoint |
| `multipart/x-mixed-replace; boundary=frame` | [RFC 2046 §5.1.1](https://datatracker.ietf.org/doc/html/rfc2046#section-5.1.1) + [HTML Living Standard](https://html.spec.whatwg.org/multipage/embedded-content.html) | MJPEG live stream (보드 8080 + PC /cell/) |
| JPEG (JFIF) | [ITU-T T.81 / ISO 10918](https://www.itu.int/rec/T-REC-T.81/en) | 그리드 frame format |
| H.264 (Baseline) | ITU-T H.264 / ISO 14496-10 | RPi 3B/5 인코딩 (Hailo HEF/TensorRT 입력 디코딩) |
| JSON | [RFC 8259](https://datatracker.ietf.org/doc/html/rfc8259) | `POST /api/events`, `/api/status`, `/api/fps`, `/api/logs` |
| WireGuard | [Donenfeld 2017](https://www.wireguard.com/papers/wireguard.pdf) | Tailscale underlying VPN |
| Opus / RTP | [RFC 7587](https://datatracker.ietf.org/doc/html/rfc7587) + [RFC 3550](https://datatracker.ietf.org/doc/html/rfc3550) | 음성 인터콤 (양방향 USB 헤드셋) |

### 2.7 포트 맵 (PC측)

| 포트 | 프로토콜 | 노출 | 용도 |
|---|---|---|---|
| **9090/TCP** | HTTP (Python `ThreadingHTTPServer`) | LAN / Tailscale | UI + API (`/`, `/stream`, `/cell/<name>`, `/api/*`) |
| 5004-5010/UDP | RTP Opus | Tailscale | 보드 mic → PC speakers (Jetson Orin 헤드셋) |

### 2.8 포트 맵 (보드측)

| 보드 | 포트 | 프로토콜 | 노출 |
|---|---|---|---|
| Jetson Orin | 8080 | MJPEG (yolo-stream mode) | LAN/Tailscale |
| Jetson Orin | 8081 | MJPEG (fall-detection mode) | LAN/Tailscale |
| Jetson Nano | 8080 | MJPEG | LAN/Tailscale |
| RPi 3B | 8090 | HTTP (nginx, HLS .m3u8/.ts + WebRTC player + `/snapshot.jpg`) | LAN/Tailscale |
| RPi 3B | 8889 | HTTP WHEP (MediaMTX) | LAN/Tailscale |
| RPi 3B | 8189 | UDP SRTP | LAN/Tailscale |
| RPi 3B | 8554 | RTSP | **localhost only** |
| RPi 5 | 8080 | MJPEG (rpicam-vid + Hailo post-process **OR** pose_server.py) | LAN/Tailscale |

---

## 3. Engineering Decisions (8 ADRs)

이 시스템이 지금의 모습이 된 결정들. 각 ADR에는 context, alternatives, 채택 사유, consequence.

### ADR #1 — Threading model: 보드 별 `capture_stream` thread + `ThreadingHTTPServer`

| | |
|---|---|
| **Context** | N 보드 × 동시 MJPEG fetch + PC 측 multi-client (브라우저 + 다른 디바이스) 동시 접속 |
| **Alternatives** | (a) asyncio (b) gevent (c) multiprocessing |
| **Decision** | `threading.Thread(target=capture_stream, ...)` per 보드 + `ThreadingHTTPServer` thread-per-request |
| **Rationale** | (1) cv2.imdecode/imencode는 GIL 풀어줌 (NumPy ndarray operations) (2) urllib 통신은 IO-bound — GIL 무관 (3) 코드 simple, asyncio 학습/디버깅 비용 회피 |
| **Consequence** | Python GIL 영향이 의외로 작음 (1800 LOC 코드에서 측정 시 8 thread × 4 보드 + HTTP threads에서도 PC CPU < 50%) |

### ADR #2 — Frontend: vanilla JS, no framework (React/Vue 등 안 씀)

| | |
|---|---|
| **Context** | 보드 6개 카드 + 그리드 + 통합 logs/events. 상태 dynamic. |
| **Alternatives** | React/Vue/Svelte SPA |
| **Decision** | vanilla JS + `fetch` polling + `document.createElement` 직접 DOM 조작 |
| **Rationale** | (1) 빌드 step 없음 (Python `http.server`가 HTML inline 반환) (2) frame rate-bound가 아니라 status update 1-3s polling으로 충분 (3) 의존성 0 |
| **Consequence** | 다국어/큰 state machine 도입 시 한계. 현 규모(~1000 LOC HTML+JS)에서는 OK |

### ADR #3 — AI Events: `POST /api/events` push (보드 → PC), polling 안 함

| | |
|---|---|
| **Context** | 보드 측 inference(YOLOv8-Pose, TensorRT/Hailo NPU) 결과를 PC 뷰어에 알림 |
| **Alternatives** | (a) PC가 보드의 `/detections` 폴링 (b) WebSocket (c) MQTT broker (d) ZeroMQ |
| **Decision** | **HTTP POST 보드 → PC** (rate-limit 2초/person_id) |
| **Rationale** | (1) PC가 server이므로 보드들이 client (PC NAT 문제 없음, Tailscale로 직통) (2) MQTT broker 추가 의존성 회피 (3) WebSocket은 4보드 정도엔 과도 (4) 즉시성 충분 — POST 왕복 < 100ms 측정 |
| **Consequence** | 보드 측 코드에 `urllib.request.Request` 한 줄 + `PC_EVENTS_URL` ENV. 가벼움 |

### ADR #3.1 — Mode toggle race (P4 visualization)

```mermaid
sequenceDiagram
    autonumber
    participant User as 사용자
    participant Browser as Browser<br/>EventSnapshot
    participant PC as PC<br/>/api/switch
    participant SSH as SSH session
    participant Orin as Jetson Orin
    participant Cap as PC capture_stream<br/>(별도 thread)

    User->>Browser: 토글 클릭<br/>(YOLOv8 → Fall)
    Browser->>+PC: GET /api/switch?board=Orin&mode=fall
    PC->>+SSH: ssh "systemctl stop yolo-stream;<br/>  sleep 2;<br/>  systemctl start fall-detection"
    SSH->>+Orin: stop yolo-stream
    Orin-->>-SSH: stopped
    Note over Orin: 2초 대기
    SSH->>+Orin: start fall-detection
    Note over Orin: TensorRT engine load<br/>+ warming up 5~8s
    PC->>PC: cfg["current_mode"]="fall"<br/>cfg["stream"]=":8081/stream"
    PC-->>-Browser: 200 {"ok": true}

    par viewer reconnect (race!)
        Cap->>Orin: GET /stream (8081)
        Orin--xCap: Connection refused<br/>(아직 binding 안 됨)
        Cap->>Cap: sleep 1, retry
        Cap->>Orin: GET /stream (8081)
        Orin--xCap: Connection refused
        Note over Cap: 5~8s 동안 무한 refused
    end

    Orin-->>SSH: started ✓
    Orin->>Orin: 8081 LISTEN
    Cap->>Orin: GET /stream (8081)
    Orin-->>Cap: 200 OK MJPEG
```

→ [P4 fix (장기, TBD)](docs/TROUBLESHOOTING.md#p4-ai-모드-토글-timing-race-tensorrt-warm-up): switch endpoint가 새 port `LISTEN` polling까지 확인 후 cfg 갱신 (현재 즉시 갱신).

### ADR #4 — 보드별 inference offloading: edge에서 처리, PC는 receiver

| | |
|---|---|
| **Context** | 4 채널 동시 fall detection 어디서 |
| **Alternatives** | (a) PC가 ultralytics CPU/GPU 추론 모두 (b) 각 보드 자체 inference |
| **Decision** | **각 보드 자체** (Orin TensorRT, RPi 5 Hailo NPU) — PC는 receiver만 |
| **Rationale** | (1) PC는 ThinkPad X13 (Intel iGPU만, 큰 GPU 없음) — 4채널 동시 추론 무리 (2) Orin은 20 TOPS, RPi 5 Hailo 13 TOPS — 보드 측이 더 적합 (3) latency 향상 (encode → 보내고 → decode → 추론 cycle 회피) |
| **Consequence** | 보드별 코드 fragment — 통합 어려움. 그러나 ADR #3의 표준 schema(`POST /api/events`)로 normalize |

### ADR #5 — RPi 5 Hailo: GStreamer Python(`hailo` module) 직접 사용, `hailo-apps-infra` 의존 회피

| | |
|---|---|
| **Context** | RPi 5에서 Hailo NPU + YOLOv8-Pose keypoint 메타데이터 추출 |
| **Alternatives** | (a) `rpicam-vid --post-process-file hailo_yolov8_pose.json` (메타데이터 외부 노출 X, 시각화만) (b) [hailo-apps-infra](https://github.com/hailo-ai/hailo-apps-infra) (LLM/multimodal 통합, dependency lancedb/tokenizers 등 거대) (c) GStreamer + `hailofilter` `.so` + Python callback (직접) |
| **Decision** | (c) — `libyolov8pose_post.so`(Hailo tappas-core 시스템 설치본)로 후처리 + Python `hailo.get_roi_from_buffer()` callback |
| **Rationale** | (a)는 메타데이터 외부 노출 X (b)는 LLM framework 통째 (250MB+) 학습 진입 비용 큼 (c)는 245 LOC + 시스템 부품만으로 동작 |
| **Consequence** | YOLOv8-Pose의 **Per-FPN HEF layout dequantize + NMS + keypoint scale** 모든 후처리를 `.so`가 GStreamer 내부에서 처리. Python은 `point.x()/y()/confidence()` 만 받음 — [원래 어려운 문제](docs/STACK.md#hailo-yolov8-pose-output-decoding)의 우회 |

### ADR #6 — Fall detection: kinematic 임계값 + bbox aspect ratio fallback

| | |
|---|---|
| **Context** | YOLOv8-Pose keypoint에서 fall 판별 |
| **Alternatives** | (a) head_y velocity 단독 (b) h/w ratio + fall_hold frames (c) LSTM 시계열 분류 (d) ST-GCN |
| **Decision** | (a)+(b) 결합 + **nose conf < 0.15일 때 bbox aspect ratio fallback** (`bw > bh × 1.4` → FALLEN) |
| **Rationale** | (a) 단독은 머리 움직임 빠르면 false positive (b) 단독은 검출 느림 (15 frames hold ≈ 0.6s) (c)(d)는 학습 데이터 필요 (Phase F2). 사용자 시뮬레이션에서 **45도+ 회전 자세에서 nose 안 보이는 한계** 직접 검증 → A5 fallback 추가 |
| **Consequence** | 누운 사람도 bbox만으로 검출. 정확도는 LSTM 대비 ↓ 이지만 학습 비용 0 |
| **Verification** | [docs/TROUBLESHOOTING.md §시뮬레이션 발견 한계](docs/TROUBLESHOOTING.md) |

### ADR #7 — RPi 3B: 8080 MJPEG 제거 + `snapshot.jpg` polling 모드

| | |
|---|---|
| **Context** | RPi 3B에 DVR(HLS+WebRTC) 추가 시 LOAD 7.8 폭증 (4코어 capacity 초과) |
| **Alternatives** | (a) MJPEG 유지 + LOAD 견디기 (b) MJPEG 제거 + 별도 미리보기 endpoint (c) DVR 포기 |
| **Decision** | (b) — 8080 MJPEG 제거. nginx + `snapshot_loop.sh` (ffmpeg가 2초 주기 .ts 마지막 프레임 → /srv/dvr/snapshot.jpg). 뷰어 측 `capture_snapshot` (HTTP poll) 모드 |
| **Rationale** | RPi 3B의 SW H.264 디코드가 MJPEG 출력에 필요 — DVR pipeline과 동시에 4코어 한계. 미리보기엔 0.5fps 정도면 충분 |
| **Consequence** | RPi 3B 메인 패널 fps 0.5 (다른 보드 30fps). 시각 효과 ↓ 이지만 LOAD 안정. [rpi-camera-dvr ADR #4](https://github.com/squid55/rpi-camera-dvr) 참고 |

### ADR #8 — Docker Compose → K3s edge cluster (Phase D, Proposed)

| | |
|---|---|
| **Context** | Phase B Docker Compose 한계 — 보드 죽으면 auto-reschedule 없음, 코드 배포는 SSH ×4, rollout atomic 불가. Week 11 p.4 "Why an Orchestrator?" 가 정확히 이 한계를 진술 |
| **Alternatives** | (A) Phase B 유지 (B) **K3s** (C) MicroK8s (D) KubeEdge (E) Nomad |
| **Decision** | **(B) K3s**. ARM64 first-class, 단일 70MB 바이너리, 강의 Week 11 일관. PoC 5단계 (D-1 single-node ~ D-5 Helm) |
| **Rationale** | (1) Week 11 p.6 capability 5개 (Auto Healing/Rolling Update/LB/PV/Orchestration) 모두 충족 (2) nodeSelector (Week 11 p.24) 로 보드별 GPU/NPU 핀고정 (3) Flannel VXLAN 이 Week 6 직접 연장 (4) RPi 3B는 1GB RAM 제약으로 cluster 외부 격리 |
| **Consequence** | (+) auto-heal, atomic rollout, 강의-실 매핑. (−) 보드당 RAM ~150MB↑, Hailo K8s device plugin 부재(privileged 우회), PC 마스터 단일 노드(HA 없음) |
| **상세** | [PHASE_D_K3S_PLAN.md](docs/PHASE_D_K3S_PLAN.md) — 토폴로지, manifest, device plugin, 단계별 PoC |

---

## 4. Performance & Resource Budget

이미지 37 스크린샷 기준 (2026-05-16 20:02, 4보드 동시 운영):

| 보드 | CPU | MEM | Temp | fps (영상) | fps (추론) | Uptime |
|---|---|---|---|---|---|---|
| Jetson Orin Nano | 33.8% | 56.2% (2.1/3.8 GB) | 51.8°C | 29.0 | 28~30 TensorRT | 1d 4h 45m |
| Raspberry Pi 3B | **76.2%** | 81.2% (0.8/1 GB) | 56.4°C | 0.5 (snapshot) | — | 1d 4h 45m |
| Jetson Nano | 25.8% | 41.2% (0.9/2.1 GB) | 49.5°C | 28.7 | — | 1d 4h 43m |
| Raspberry Pi 5 | 14.8% | 8.6% (0.7/8.5 GB) | 54.5°C | 24.7 | 26.3 Hailo NPU | 9m (재부팅 후) |

PC X13 (대시보드 호스트):
- Python 프로세스 CPU **35~50%** (4보드 동시 capture + UI compose)
- 메모리 ~250 MB
- network: 보드 4 × ~1 Mbps = 4 Mbps inbound

Fall detection latency (보드 → PC `/api/events` 도달):
- Jetson Orin: 측정 시 **< 100 ms** (Tailscale direct P2P)
- RPi 5: **< 80 ms** (가까운 망)

### 4.1 Phase D KPI (Orchestration 효과 측정 — 채울 예정)

[Phase D — K3s edge cluster](docs/PHASE_D_K3S_PLAN.md) 시연 시 다음 3개 KPI 를 정량 측정해 강의 자료의 추상적 capability ("Auto Healing", "Rolling Update") 가 본 프로젝트에서 입증된 형태로 기록한다. 측정 절차는 [PHASE_D_K3S_PLAN.md §8 Phase D-4](docs/PHASE_D_K3S_PLAN.md#phase-d-4--rollout--self-heal--kpi-측정-1일).

| KPI | Phase B (현재) | Phase D (목표) | 측정 |
|---|---|---|---|
| **보드 fault → 복구 시간** (Week 11 p.6 Auto Healing) | ~5~10분 (사용자 인지 + 수동 SSH `systemctl restart`) | **~30~60초** (kubelet 자동) | Pod `delete --force` 후 새 Pod Running 까지 wall-clock |
| **4보드 동시 코드 배포 시간** (Week 11 p.6 Rolling Update) | ~10분 (SSH×4 + image pull 직렬) | **~1-2분** (`kubectl set image` + atomic) | image tag 갱신 후 `kubectl rollout status` 완료까지 |
| **새 보드 추가 셋업 시간** (Week 11 p.6 Orchestration) | ~4시간 (apt + systemd unit + SSH key + .env + git pull + 수동 검증) | **~10-15분** (k3s install + label + apply) | `curl get.k3s.io \| sh` 시작부터 Pod Running 까지 |

값은 **Phase D-4 완료 시 3회 평균으로 채움**. 측정 영상/스크린샷 link 도 추가 (학기 과제 결과물).

---

## 5. Repository Layout

```
uos-cctv/
├── README.md                          ← 본 문서
├── ARCHITECTURE.md                    ← 11 섹션 디자인 문서 (441 lines)
├── multi_board_viewer.py              ← PC 메인 ~1800 LOC
├── .gitignore
├── docs/
│   ├── dashboard_uos_cctv_4boards.png ← 운영 스크린샷 (이미지 37)
│   ├── dashboard_demo.png             ← 초기 데모
│   ├── STACK.md                       ← 패키지별 버전·라이선스 자세히
│   ├── ADR.md                         ← 본 README §3 확장
│   ├── PROTOCOL.md                    ← /api/* 명세 + 시퀀스 다이어그램
│   └── TROUBLESHOOTING.md             ← 9개 함정 + 시뮬레이션 발견 한계
└── (선택) systemd unit, deploy scripts — TBD
```

보드 측 코드 (별도 repo / 별도 위치):

| 보드 | 코드 | 위치 |
|---|---|---|
| RPi 3B DVR | full HLS+WebRTC server | [squid55/rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr) |
| Jetson Orin | `fall_detection.py` (YOLOv8-Pose TensorRT + POST) | 보드 `~/fall_detection.py` (운영 환경) |
| RPi 5 | `pose_server.py` (GStreamer + Hailo + POST) | 보드 `~/rpi5-camera-stream/pose_server.py` (PoC) |
| Jetson Nano | `stream_server.py` (MJPEG only) | 보드 `~/stream_server.py` |

---

## 6. Quick Install

### 6.1 PC 의존성

```bash
sudo apt install -y python3-opencv python3-numpy openssh-client \
                    gstreamer1.0-tools gstreamer1.0-plugins-good \
                    gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly
```

### 6.2 Tailscale (권장 — 외부 망 접근)

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale set --hostname=uos-cctv
```

### 6.3 환경변수 (보드 sudo 명령 + Tailscale fallback)

```bash
export BOARD_SUDO_PW="<your-board-sudo-password>"
export PC_TAILSCALE_IP="$(tailscale ip -4 | head -1)"   # 또는 hardcode
```

### 6.4 실행

```bash
git clone https://github.com/squid55/uos-cctv.git
cd uos-cctv
python3 multi_board_viewer.py --web
# 브라우저: http://localhost:9090
# 또는 다른 기기에서: http://uos-cctv:9090 (Tailscale MagicDNS)
```

---

## 7. Usage & Operations

### 7.1 운영 명령

```bash
# 뷰어 재시작 (기존 종료 후)
for pid in $(ps -eo pid,cmd | awk '$2=="python3" && /multi_board_viewer\.py/ {print $1}'); do kill $pid; done
sleep 2
nohup python3 -u multi_board_viewer.py --web > /tmp/viewer.log 2>&1 < /dev/null &
disown

# 보드 상태 점검
curl -s http://localhost:9090/api/fps                          # 보드별 fps
curl -s http://localhost:9090/api/status | jq                  # 전체 상태
curl -s http://localhost:9090/api/events | jq '.[-3:]'         # 최근 AI 이벤트 3건
curl -s http://localhost:9090/api/logs | jq 'length'           # 로그 라인 수

# 모드 토글 (예: Jetson Orin yolo → fall)
curl -s "http://localhost:9090/api/switch?board=Jetson%20Orin%20Nano&mode=fall"

# AI Events mock (시각화 검증)
curl -s "http://localhost:9090/api/events/mock?board=Raspberry%20Pi%205&label=person"

# Board측 service 직접 (Jetson Orin 모드 전환 실패 시 수동 복구)
ssh jetson-nx@<orin-ip> bash -c "'
echo $BOARD_SUDO_PW | sudo -S systemctl stop fall-detection 2>/dev/null
sleep 3
echo $BOARD_SUDO_PW | sudo -S systemctl start yolo-stream
'"
sleep 10   # TensorRT engine warm-up
ssh jetson-nx@<orin-ip> 'ss -tlnp | grep 8080'   # listen 확인
```

### 7.2 UI 사용

- **좌측 카메라 트리**: 그룹 헤더 click으로 collapse/expand. 카메라 click으로 main 패널 변경
- **상단 메뉴 (System/View/Configuration)**: 드롭다운. `Configuration > Backup/Restore` 는 TODO (C3)
- **그리드 영상 click**:
  - DVR 보드 (RPi 3B) → 새 탭으로 `<board>:8090/player/` (WebRTC 0.2s 라이브 + HLS 4h 시크백)
  - 그 외 → 큰 모달
- **우측 EventSnapshot 카드**:
  - 카드 click → 그 보드를 main으로 swap
  - Jetson Orin 카드 하단 `YOLOv8 Detection` / `Fall Detection` 토글
  - type=fall event 들어오면 카드 빨강 fall-alert + ⚠ + 1.5s × 3회 flash + WebAudio 알람
- **하단 3 탭**:
  - **Events**: 보드별 CPU/MEM/TEMP/Uptime/Updated 표
  - **Logs**: 보드 unit별 통합 journalctl (5초 polling, dedup, board color)
  - **AI Events**: type/label/confidence/bbox + Mock/Clear 버튼

### 7.3 정상 동작 시그널

```
[CAP <board>] thread started, ...
[CAP <board>] connecting to http://...
[CAP <board>] connected, status=200
```

비정상:
```
[CAP <board>] EXCEPTION: URLError: <urlopen error timed out>   ← 보드 reachable X
[CAP <board>] EXCEPTION: URLError: <Errno 111> Connection refused ← 보드측 service 죽음
```

---

## 8. API Reference

### 8.1 `GET /api/status` — 보드 종합 상태 (3초 주기 UI 폴링)

```json
{
  "Jetson Orin Nano": {
    "online": true,
    "cpu_pct": 33.8,
    "mem_used_gb": 2.1,
    "mem_total_gb": 3.8,
    "mem_pct": 56.2,
    "temp_c": 51.8,
    "uptime": "up 1 day, 4 hours, 45 minutes",
    "updated": "20:02:51",
    "fps": 29.0,
    "modes": {
      "yolo": {"service": "yolo-stream", "port": 8080, "label": "YOLOv8 Detection"},
      "fall": {"service": "fall-detection", "port": 8081, "label": "Fall Detection"}
    },
    "current_mode": "fall",
    "latest_event": {
      "ts": "2026-05-16T19:47:57",
      "type": "fall",
      "label": "falling",
      "confidence": 0.73,
      "extra": {"engine": "Hailo-8L YOLOv8s-Pose"}
    }
  },
  "_pc_mic": {"active": false, "targets": []}
}
```

### 8.2 `POST /api/events` — 보드측 AI 이벤트 push

Request:
```bash
curl -X POST -H "Content-Type: application/json" -d '{
  "board": "Raspberry Pi 5",
  "type": "fall",
  "label": "falling",
  "confidence": 0.73,
  "bbox": [120, 80, 480, 580],
  "extra": {"engine": "Hailo-8L YOLOv8s-Pose", "person_id": 0, "fps": 26.3}
}' http://<PC>:9090/api/events
```

Response: `{"ok": true}` (또는 `{"ok": false, "error": "..."}` HTTP 400).

서버 처리:
1. `ts` 누락 시 서버가 `time.strftime("%Y-%m-%dT%H:%M:%S")` 채움
2. `board_events` list append (최대 300건 ring buffer)
3. `latest_event_per_board[board] = event` 갱신
4. `/api/status`의 latest_event 즉시 노출
5. JS 폴링이 1초 후 카드 빨강 강조 + flash + 알람 trigger

### 8.3 `GET /api/events` — 누적 이벤트 조회 (최근 100건)

```json
[
  {"ts":"2026-05-16T19:47:43","board":"Raspberry Pi 5","type":"fall","label":"falling","confidence":0.64},
  {"ts":"2026-05-16T19:47:49","board":"Raspberry Pi 5","type":"fall","label":"falling","confidence":0.71}
]
```

### 8.4 `GET /api/events/mock?board=<name>&label=<l>` — 테스트용

랜덤 confidence + bbox로 mock event 생성. 보드 측 코드 없이 UI 검증용.

### 8.5 `GET /api/fps` — 실시간 fps (1초 주기 폴링)

```json
{
  "Jetson Orin Nano": 29.0,
  "Raspberry Pi 3B": 0.5,
  "Jetson Nano": 28.7,
  "Raspberry Pi 5": 24.7
}
```

### 8.6 `GET /api/logs` — 보드별 통합 journalctl (최근 200건)

```json
[
  {"ts":"2026-05-16T19:47:43+0900","board":"Raspberry Pi 5","unit":"rpi5-camera-stream","msg":"python3[2691279]: [FPS  26.3] persons=1"},
  ...
]
```

### 8.7 `GET /api/switch?board=<name>&mode=<key>` — AI 모드 전환

`modes` 필드가 정의된 보드만 동작. SSH로 `systemctl stop OLD; sleep 2; start NEW` 실행 후 `cfg["current_mode"]` 갱신. **TensorRT warm-up 5~8초 동안 stream connection refused 발생** (알려진 함정, [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)).

### 8.8 `GET /stream`, `GET /cell/<name>` — MJPEG 영상

- `/stream` — 전체 그리드 (1280×720, 합성)
- `/cell/<URL-encoded board name>` — 개별 보드 (한 영상)

```
Content-Type: multipart/x-mixed-replace; boundary=frame
--frame
Content-Type: image/jpeg

<JPEG bytes>
--frame
...
```

---

## 9. Boards Configuration Deep-Dive

### 9.1 BOARDS dict 스키마

`multi_board_viewer.py` 상단에 hardcoded. 보드 추가 시 5개 필드 + 옵션 4개:

```python
BOARDS = {
    "Board Display Name": {
        # 필수 (영상 + SSH)
        "stream_lan":       "http://<lan-ip>:<port>/stream",
        "stream_tailscale": "http://<ts-ip>:<port>/stream",
        "ssh_lan":          "<user>@<lan-ip>",
        "ssh_tailscale":    "<user>@<ts-ip>",
        "journal_units":    ["service-1", "service-2"],   # journalctl 통합

        # 옵션: AI 모드 토글 (EventSnapshot 카드에 segmented control)
        "modes": {
            "yolo": {"service": "yolo-stream",    "port": 8080, "label": "YOLOv8 Detection"},
            "fall": {"service": "fall-detection", "port": 8081, "label": "Fall Detection"},
        },
        "current_mode": "fall",   # 시작 모드

        # 옵션: DVR (그리드 click → 새 탭)
        "dvr_url_lan":       "http://<lan-ip>:8090/player/",
        "dvr_url_tailscale": "http://<ts-ip>:8090/player/",

        # 옵션: snapshot polling (capture_stream 대신 capture_snapshot)
        "snapshot_url_lan":       "http://<lan-ip>:8090/snapshot.jpg",
        "snapshot_url_tailscale": "http://<ts-ip>:8090/snapshot.jpg",

        # 옵션: 음성 (USB 헤드셋 보드)
        "audio": {
            "tx_port": 5004, "rx_port": 5010,
            "alsa_in": "plughw:0,0", "alsa_out": "plughw:0,0",
            "label": "USB Headset",
        },
    },
}
```

### 9.2 LAN / Tailscale 자동 전환 (`is_lan()`)

시작 시 한 번 `ping -c 1 -W 1 192.168.0.1` 실행. 성공 → `_lan` suffix 선택, 실패 → `_tailscale` 선택. 한 번만 평가됨 (실행 중 X13 Wi-Fi 옮기면 재시작 필요).

향후: 보드별 `direct/indirect` 자동 fallback (TBD).

---

## 10. Known Limitations & Trade-offs

### 10.1 YOLOv8-Pose의 회전 자세 (45도+) 검출 실패

- COCO-Pose 학습 데이터의 ~95%가 직립 → 누운 사람 keypoint regression 부정확
- nose conf < 0.15 (얼굴 가려짐) → analyze() 즉시 UNKNOWN 반환
- **현재 우회**: ADR #6 bbox aspect ratio fallback (`bw > bh × 1.4` → FALLEN)
- **장기 해결**: YOLOv8-OBB / RTMPose / 자체 fine-tune ([docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md))

### 10.2 Small object detection (화면 세로 1/3 이하)

- YOLOv8 입력 640×640 + feature pyramid 정보 손실 → 작은 person 검출 못 함
- **현재 우회**: 카메라 위치 최적화 (작업자 ≤15m, 화면 1/3+ 보장)
- **장기 해결**: SAHI tile inference / 1280 HEF 재컴파일 / YOLOv8 P2 head

### 10.3 RPi 5 영상 lane stall (~30분~1시간 후)

- GStreamer `appsink emit-signals=true + drop=true max-buffers=2` 콤보의 알려진 함정
- snapshot polling + videorate 1fps cap 적용해도 시간 지나면 재발
- **현재 우회**: 수동 재시작 (또는 watchdog TBD)
- **장기 해결**: `appsink try-pull-sample` polling 패턴으로 변경 (옵션 C/D)

### 10.4 모드 토글 timing race

- `switch_board_mode`가 SSH로 `stop OLD; sleep 2; start NEW`
- TensorRT engine warming **5~8초** 동안 stream connection refused
- viewer는 즉시 새 URL 시도 → 무한 refused 루프
- **현재 우회**: 사용자 10초 대기 후 새로고침 또는 수동 SSH start
- **장기 해결**: switch endpoint가 새 port listen polling 후 반환 (`ss -tlnp | grep PORT` 확인 후 cfg 갱신)

### 10.5 `BOARD_SUDO_PW` ENV 누설 위험

- shell history, `ps -ef`에 노출 가능
- **권장**: sudoers NOPASSWD 설정으로 비번 없이 systemctl 실행 (보드별):
  ```bash
  echo "<user> ALL=(ALL) NOPASSWD: /bin/systemctl stop *, /bin/systemctl start *, /bin/systemctl restart *" | sudo tee /etc/sudoers.d/uos-cctv
  ```

---

## 11. Related Projects & Comparison

| 프로젝트 | 비교 |
|---|---|
| [hailo-rpi5-examples](https://github.com/hailo-ai/hailo-rpi5-examples) | Hailo 공식 RPi 5 sample. `pose_estimation.py` 등. uos-cctv는 이 example의 GStreamer 구조 따르되 `hailo-apps-infra` dependency(LLM framework 통째)는 회피하고 시스템 부품만 사용 |
| [squid55/rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr) | RPi 3B DVR 단독 — HLS 4h + WebRTC. uos-cctv는 이걸 component로 통합 (그리드의 "DVR" 라벨 보드) |
| [MediaMTX](https://github.com/bluenviron/mediamtx) | RTSP / WebRTC / HLS 통합 서버. RPi 3B DVR에서 사용 |
| [Frigate NVR](https://github.com/blakeblackshear/frigate) | Coral TPU 기반 NVR. 객체 검출 + 녹화. uos-cctv는 보드별 분산 inference + UI 통합으로 다른 방향 |
| [Hanwha Wisenet Device Manager](https://www.hanwhavision.com/en/support/online-tool) | 본 UI의 톤 참조 (다크 + 좌측 트리 + 그리드 + 사이드 + 하단). 단 Wisenet은 카메라 관리 도구 (장비 검색 / 펌웨어 / 인증서), uos-cctv는 영상 뷰어 + AI 통합 |

---

## 12. Cloud Computing 강의 매핑

본 프로젝트는 University of Seoul TNS Lab "Cloud Computing" (Myoungsung You, 2026 Spring) 강의의 핵심 개념을 실제 edge AI 멀티보드 환경에 적용한 사례다. 강의 Week ↔ repo phase 의 직접 매핑:

| Week | 주제 | 본 repo 적용 | 위치 |
|---|---|---|---|
| 1 | Introduction | — | — |
| 2 | Cloud Services & Technologies (on-device AI, PaaS/SaaS) | Edge AI inference 분리 (PC = receiver, board = on-device YOLOv8/Hailo) | [README §1](#1-system-architecture), [ADR #4](docs/ADR.md#adr-4--보드별-inference-offloading-edge에서-처리-pc는-receiver) |
| 3 | Server Virtualization (VM, hypervisor) | (사용 안 함 — 보드는 bare-metal Linux) | — |
| **4** | **Container (cgroup, namespace, Docker)** | Phase B Docker Compose per 보드 | [boards/orin/Dockerfile](boards/orin/Dockerfile), [boards/rpi5/Dockerfile](boards/rpi5/Dockerfile) |
| 5 | Network Virtualization (LAN/WAN/Switch) | 현재 iptime LAN + Tailscale 토폴로지의 이론적 기반 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| 6 | Modern Network Virt (VXLAN) | Tailscale (WireGuard) vs Flannel (VXLAN) 비교, K8s overlay 선택 근거 | [PHASE_D_K3S_PLAN.md §7](docs/PHASE_D_K3S_PLAN.md#7-networking--tailscale-vs-flannelcalico) |
| 7 | "Kubernetes Lab-1" (실제 내용: Docker/namespace lab) | Phase B Dockerfile 작성 시 reference (Flask 패턴) | — |
| 9 | Storage Virtualization (RDMA, DPU 일부) | (사용 안 함 — DPU/RDMA는 DC scale, 본 PoC 규모 외) | — |
| **11** | **Kubernetes (architecture, Pod/Service/DaemonSet, networking)** | **Phase D K3s cluster (PoC 단계)** | [PHASE_D_K3S_PLAN.md](docs/PHASE_D_K3S_PLAN.md), [ADR #8](docs/ADR.md#adr-8--docker-compose--k3s-edge-cluster-phase-d) |

### 12.1 Phase별 강의 인용 트레이스

- **Phase B (완료)** → Week 4 p.16 "Containers: cons — Host OS dependency" 가 Jetson L4T / RPi Debian 의 multi-arch 빌드 분기 결정의 근거
- **Phase D (PoC 설계 완료)** → Week 11 p.4 "Why an Orchestrator?" 가 Phase B 의 한계를 정확히 진술
- **Phase D 보드 라벨링** → Week 11 p.24 "DaemonSet Example YAML" 의 nodeSelector 패턴 그대로
- **Phase D networking** → Week 11 p.35 "Pod-to-Pod Networking (VXLAN)" 가 Week 6 VXLAN 의 직접 연장

자세한 슬라이드 페이지 매핑은 [PHASE_D_K3S_PLAN.md §9](docs/PHASE_D_K3S_PLAN.md#9-강의-슬라이드--phase-d-매핑) 참조.

---

## 13. Roadmap, License, References

### 13.1 Roadmap

- [ ] **Phase D — K3s edge cluster PoC** ([설계 완료](docs/PHASE_D_K3S_PLAN.md), 구현 D-1~D-4)
- [ ] **RPi 5 pose_server.py systemd watchdog** — 30초 갱신 없으면 self-exit + auto-restart
- [ ] **PC 측 임계값 slider UI** — `fall_speed`/`fallen_ratio`/`fallen_hold` 동적 조정
- [ ] **ROI crop overlay** — 그리드에서 사용자가 위험구역 사각형 그리기 → 보드 inference crop
- [ ] **LSTM fall 후처리 학습** (Phase F2) — kinematic + 시계열, false positive 감소
- [ ] **Custom YOLOv8-Pose fine-tuning** — Le2i + NTU RGB+D + 자체 데이터
- [ ] **Severity 등급 + 외부 알림** — Telegram / Slack webhook (type=fall + confidence ≥ 0.8)
- [ ] **Zybo Z7-20 합류** — PetaLinux + GStreamer RTSP (현재 토폴로지에 자리만)
- [ ] **Configuration backup/restore** — 상단 메뉴 `Configuration`의 placeholder 채우기

### 13.2 References

#### 학술 (낙상 감지)
- [Estimating hip impact velocity and acceleration from video-captured falls using a pose estimation algorithm](https://www.nature.com/articles/s41598-025-85934-y) — Nature Scientific Reports 2025. uos-cctv의 head_y velocity 기반 fall_speed 임계값의 이론적 근거
- [Robust skeleton-based AI for automatic multi-person fall detection on construction sites with occlusions (YOSAP-LSTM)](https://www.sciencedirect.com/science/article/abs/pii/S0926580525002560) — 공사 현장 fall detection SOTA (98.66% acc, 6.44 FPS edge)
- [Fall Detection for Industrial Setups using YOLOv8 variants](https://arxiv.org/html/2408.04605) — 산업 환경 YOLOv8 variant 비교

#### 기술 표준
- [RFC 9112 — HTTP/1.1](https://datatracker.ietf.org/doc/html/rfc9112)
- [RFC 2046 §5.1.1 — multipart](https://datatracker.ietf.org/doc/html/rfc2046#section-5.1.1) — MJPEG over HTTP
- [WireGuard whitepaper](https://www.wireguard.com/papers/wireguard.pdf) — Tailscale 기반 프로토콜

#### Hailo
- [Hailo-8L datasheet](https://hailo.ai/products/ai-accelerators/hailo-8l-edge-ai-accelerator/)
- [hailo-rpi5-examples](https://github.com/hailo-ai/hailo-rpi5-examples)

### 13.3 License

MIT.

본 repository의 코드는 MIT 라이선스. 사용된 외부 의존성 라이선스는 [docs/STACK.md](docs/STACK.md) 참고.

### 13.4 Contributing

이슈/PR 환영. 큰 변경은 사전 이슈로 논의.

---

*Maintained by [@squid55](https://github.com/squid55). 본 README는 [squid55/rpi-camera-dvr README](https://github.com/squid55/rpi-camera-dvr) 의 구조를 참고했습니다.*
