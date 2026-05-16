# Architectural Decision Records (ADR)

본 문서는 [README §3 Engineering Decisions](../README.md#3-engineering-decisions-7-adrs) 의 확장. 각 결정에 대한 context, alternatives, decision, rationale, consequence, verification 기록.

각 ADR은 [MADR](https://adr.github.io/madr/) 포맷 차용.

---

## Threading topology (overview)

```mermaid
flowchart TB
    Main([main thread<br/>HTTPServer.serve_forever])
    Main --> Cap1[Thread capture_stream<br/>Jetson Orin :8081]
    Main --> Cap2[Thread capture_snapshot<br/>RPi 3B :8090/snapshot]
    Main --> Cap3[Thread capture_stream<br/>Jetson Nano :8080]
    Main --> Cap4[Thread capture_stream<br/>RPi 5 :8080]
    Main --> St1[Thread collect_status × 4<br/>SSH 5s/board]
    Main --> Lg[Thread collect_logs<br/>SSH journalctl merge 5s]
    Main --> Gr[Thread grid_update_loop<br/>compose /stream]
    Main --> Au[Thread audio supervisor<br/>SSH + GStreamer]

    Cap1 --> Frames[(frames dict<br/>+ lock)]
    Cap2 --> Frames
    Cap3 --> Frames
    Cap4 --> Frames

    Cap1 -. fps_count .-> Fps[(board_fps<br/>+ fps_lock)]
    Cap3 -. fps_count .-> Fps
    Cap4 -. fps_count .-> Fps

    St1 --> Status[(board_status<br/>+ status_lock)]
    Lg --> Logs[(board_logs<br/>+ logs_lock)]

    HTTP[ThreadingHTTPServer<br/>thread per request]
    Main -. spawns .-> HTTP
    HTTP -- "/cell/<name>" --> Frames
    HTTP -- "/api/status" --> Status
    HTTP -- "/api/status" --> Fps
    HTTP -- "/api/logs" --> Logs
    HTTP -- "POST /api/events" --> Events[(board_events<br/>+ events_lock)]

    Gr --> Frames

    classDef thr fill:#5eb1ff,color:#0d2418
    classDef store fill:#243240,color:#dbe2ea
    classDef http fill:#5ed68a,color:#0d2418
    class Cap1,Cap2,Cap3,Cap4,St1,Lg,Gr,Au thr
    class Frames,Fps,Status,Logs,Events store
    class HTTP,Main http
```

각 thread는 자기 lock만 잡고 dict update. lock 경합 최소화 (`fps_lock` `status_lock` `logs_lock` `events_lock` 분리).

---

## ADR #1 — Threading model: 보드별 capture_stream thread + ThreadingHTTPServer

### Status
Accepted

### Context
N 보드 × 동시 MJPEG fetch (4보드 × 26~30 fps × ~30KB/frame ≈ 3 MB/s 처리) + PC 9090 multi-client (브라우저 1+ 탭, 다른 디바이스, mock POST 등) 동시 접속.

### Decision Drivers
- 코드 단순성 (asyncio 학습 비용 회피)
- IO-bound 워크로드 (urllib socket read + JPEG decode/encode)
- Python GIL의 영향이 cv2 NumPy 연산에서 풀리는 점

### Considered Alternatives
| 옵션 | Pros | Cons |
|---|---|---|
| **(A) threading + ThreadingHTTPServer** ★ | stdlib 만, simple, GIL release in cv2/numpy | thread N개 OS 부담 (실측: 30개 정도 OK) |
| (B) asyncio + aiohttp | thread overhead 0, 이상적 IO-bound model | cv2 sync API → wrapper 필요, urllib → aiohttp/httpx 의존성 |
| (C) gevent | monkey-patch로 sync 코드 그대로 | 의존성 + 모니터링 어려움 |
| (D) multiprocessing | GIL 우회 | shared state (frames dict) 어려움, IPC overhead |

### Decision
**(A) threading.Thread + ThreadingHTTPServer** 채택.

### Consequences
- (+) 코드 직관적, 디버깅 쉬움. `print` 로 동작 확인.
- (+) cv2 ndarray 작업이 GIL 풀어줘 실측 CPU 효율 OK
- (−) thread N개 동시 → OS scheduler 부담. 4보드 + audio supervisor + grid update + N HTTP clients = ~10 thread. 측정 결과 PC CPU < 50% (X13 Intel i5).
- (−) 더 큰 N (예: 16+ 보드) 으로 확장 시 asyncio로 리팩터 필요할 수도

### Verification
```bash
$ ps -eLo pid,nlwp,cmd | grep multi_board_viewer
123456 11 python3 -u multi_board_viewer.py --web
```
11 threads (main + 4 capture + 4 status + audio + log collect). PC CPU 35~50%, 메모리 250 MB.

---

## ADR #2 — Frontend: vanilla JS, no framework

### Status
Accepted

### Context
보드별 카드 + 그리드 + 통합 logs/events. 상태 dynamic (3초 status 폴링, 1초 fps, 3초 AI events). HTML page는 Python `http.server`가 inline string으로 반환.

### Considered Alternatives
| 옵션 | Pros | Cons |
|---|---|---|
| **(A) vanilla JS + fetch + DOM** ★ | 의존성 0, 빌드 step 없음, Python http.server 친화 | 큰 state machine 어려움 |
| (B) React SPA | 컴포넌트 재사용, dev tools | 빌드 (webpack/vite), routing, hydration |
| (C) Vue/Svelte | (B)와 유사 trade-off | (B)와 유사 |
| (D) HTMX | server-side rendered fragments | 동적 polling 패턴이 SSE/WebSocket 필요 |

### Decision
**(A) vanilla JS** 채택.

### Rationale
- Python `http.server`가 HTML 문자열을 inline `.replace()` 으로 BOARDS JSON 주입 → React 빌드 step과 양립 어려움
- 상태가 grid + cards + tabs + logs 정도라 5개 정도의 main function (`buildLayout`, `refreshCamList`, `refreshEventPanel`, `refreshCaptions`, `refreshTable`) 으로 충분
- 의존성 0이라 GitHub release 시 단일 .py 파일 + assets 만

### Consequences
- (+) 빌드 0, `python3 multi_board_viewer.py --web` 한 줄로 끝
- (−) 1500+ LOC HTML+CSS+JS가 단일 Python triple-quoted string 안에 — IDE 신택스 하이라이팅 약함
- (−) JS escape 함정 ([P8 in TROUBLESHOOTING.md](TROUBLESHOOTING.md#p8-js-quote-escape-깨짐--전체-js-syntaxerror))

### Verification
1500 LOC inline HTML+JS. 빌드 시간 0. Cold start: 보드 detect ~5초, UI fully populated ~7초.

---

## ADR #3 — AI Events: POST 보드 → PC, polling 안 함

### Status
Accepted

### Context
Edge AI 보드 (Jetson Orin TensorRT, RPi 5 Hailo NPU) 추론 결과를 PC 뷰어에 알릴 방법.

### Considered Alternatives
| 옵션 | Pros | Cons |
|---|---|---|
| **(A) HTTP POST 보드 → PC** ★ | 보드가 자기 페이스로 send, PC 부담 0 | rate-limit 필요 (dedup) |
| (B) PC가 `/detections` 폴링 | request 일정 | PC CPU + network ×N, latency 폴링 간격 |
| (C) WebSocket bidirectional | 실시간성 우수 | 보드 측 WS client 라이브러리 필요, 4보드 정도엔 과도 |
| (D) MQTT broker (Mosquitto) | pub/sub, multi-consumer | broker 추가 service, 학습 비용 |
| (E) ZeroMQ pub/sub | broker-less, fast | 라이브러리 + 보드별 setup |

### Decision
**(A) HTTP POST** 채택. `POST /api/events` endpoint + JSON schema 표준화.

### Rationale
- PC가 server이므로 보드는 client (NAT/방화벽 문제 보드 측에 없음, Tailscale direct P2P)
- 보드 측 코드 한 줄: `urllib.request.Request(URL, data=json_bytes)` — 의존성 0
- rate-limit은 보드 측에서 `_last_post_time[person_id]` dict 으로 간단
- 4보드 × 0.5 event/s = 2 req/s → PC HTTP handler 부담 무시 가능
- multi-consumer 필요 시 향후 broker로 마이그레이션 가능 (보드 측 endpoint URL만 변경)

### Consequences
- (+) 보드별 코드 fragment에 의존성 0
- (+) PC HTTP server가 단일 truth source
- (−) 보드 → PC 단방향. PC → 보드 명령(`/api/switch`)은 별도 SSH 경로
- (−) 보드가 PC IP를 알아야 (ENV `PC_EVENTS_URL` 또는 mDNS)

### Verification
- Mock event: `curl http://localhost:9090/api/events/mock?board=...&label=...` → 즉시 `latest_event_per_board` 갱신 → UI 카드 빨강
- 실제 fall: Jetson Orin POST → 100ms 내 도착 → 카드 flash + 알람
- Burst test: 100 events/s 까지 ThreadingHTTPServer 무리 없음

---

## ADR #4 — 보드별 inference offloading: edge에서 처리, PC는 receiver

### Status
Accepted

### Context
4 channel 동시 fall detection 어디서 실행할까.

### Considered Alternatives
| 옵션 | 보드별 추론 자원 | PC CPU/GPU 부담 | latency |
|---|---|---|---|
| **(A) 보드 자체** ★ | Orin 20 TOPS, RPi 5 Hailo 13 TOPS, Nano (낮음, 안 함), RPi 3B (없음) | 0 (receiver만) | 100ms (POST 왕복) |
| (B) PC 전체 추론 (CPU) | 0 | yolov8n-pose CPU ~3 fps × 4 = 큰 부담 | 디코드 + 추론 + alert ~500ms |
| (C) PC 전체 추론 (GPU) | 0 | X13는 Intel iGPU만, dGPU 없음 | OpenVINO ~8 fps × 4 |
| (D) 보드 + PC hybrid | partial | 일부 | 복잡 |

### Decision
**(A) 보드 자체** 채택.

### Rationale
- PC = X13 ThinkPad Intel i5 (Iris Xe iGPU). 4 채널 YOLOv8-Pose CPU 추론 불가능
- 보드 측엔 dedicated NPU/GPU 있음 (Orin Tegra, RPi 5 Hailo)
- ADR #3의 표준 schema로 보드별 코드 fragment를 normalize → uniform API

### Consequences
- (+) PC 부담 최소, 노트북에서 동작
- (+) 보드 추가 시 다른 보드 영향 0
- (−) 보드별 코드 다름 (Ultralytics + TensorRT vs GStreamer + Hailo) — 단 모두 `POST /api/events` 표준 사용
- (−) 보드 성능 한계가 그대로 시스템 한계 (예: RPi 3B 는 추론 안 함)

---

### State machine — capture mode 자동 분기

```mermaid
stateDiagram-v2
    [*] --> Detect
    Detect: capture mode 결정<br/>(보드 시작 시)
    Detect --> SnapshotPoll: snapshot_url 필드 있음
    Detect --> MJPEGStream: snapshot_url 없음

    state MJPEGStream {
        [*] --> Connecting
        Connecting --> Connected: HTTP 200
        Connecting --> Reconnect: refused/timeout
        Reconnect --> Connecting: sleep 1s
        Connected --> Parsing
        Parsing --> Connected: JPEG SOI/EOI 발견
        Parsing --> Stall: TCP backpressure<br/>(P3 함정)
        Stall --> Reconnect: socket timeout
    }

    state SnapshotPoll {
        [*] --> Sleep
        Sleep --> Fetch: 2s 경과
        Fetch --> Decoded: HTTP 200 + imdecode OK
        Fetch --> Sleep: 실패 (log + sleep)
        Decoded --> Sleep: frames dict 갱신
    }

    MJPEGStream --> [*]
    SnapshotPoll --> [*]
```

---

## ADR #5 — RPi 5 Hailo: GStreamer + hailofilter `.so` 직접 사용, hailo-apps-infra 의존 회피

### Status
Accepted

### Context
RPi 5에서 Hailo NPU + YOLOv8-Pose keypoint **메타데이터** 추출 (시각화만이 아니라).

### Considered Alternatives
| 옵션 | 메타데이터 | 의존성 | 코드량 |
|---|---|---|---|
| (A) `rpicam-vid --post-process-file hailo_yolov8_pose.json` | **시각화만** (외부 노출 X) | rpicam-apps-hailo-postprocess | 0 (config) |
| (B) [hailo-apps-infra](https://github.com/hailo-ai/hailo-apps-infra) Python framework | OK | lancedb, tokenizers, loguru 등 LLM/multimodal framework 통째 (~250MB) | 50~100 LOC |
| **(C) GStreamer + `libyolov8pose_post.so` 직접 Python callback** ★ | OK | hailo-tappas-core (시스템 패키지) + python3-hailo-tappas | 245 LOC |
| (D) HailoRT Python API 직접 (NPU 추론 + 후처리 직접) | OK | python3-hailort | Per-FPN 디코딩 직접 구현 (1~3시간) |

### Decision
**(C)** 채택.

### Rationale
- (A)는 메타데이터 외부 노출 X → fall event POST 불가
- (B)는 LLM framework 통째 → uos-cctv pose 작업엔 과도. dependency 학습 비용 큼
- (C)는 시스템에 이미 설치된 `libyolov8pose_post.so` 가 Per-FPN dequantize + NMS + scale 모두 처리 (`hailofilter` GStreamer element 안에서 native C++ 호출). Python 측은 `point.x() / y() / confidence()` 만 받음
- (D)는 가능하나 후처리 직접 구현 부담

### Consequences
- (+) 의존성 = 시스템 apt 패키지 + `pip install` 0
- (+) 245 LOC pose_server.py 단일 파일
- (+) YOLOv8-Pose Per-FPN HEF layout(`conv70/71/72 × 3 scales`) 후처리 회피 (가장 어려운 부분)
- (−) GStreamer pipeline `parse_launch()` syntax 디버깅 필요 시 GST_DEBUG=3 로

### Verification
```python
roi = hailo.get_roi_from_buffer(buf)
detections = roi.get_objects_typed(hailo.HAILO_DETECTION)
for det in detections:
    if det.get_label() != "person": continue
    landmarks = det.get_objects_typed(hailo.HAILO_LANDMARKS)[0]
    pts = landmarks.get_points()
    kpts = [(p.x(), p.y(), p.confidence()) for p in pts]
    # → COCO 17 keypoint, normalized 0~1
```

### GStreamer pipeline 구조

```mermaid
flowchart LR
    libcam[libcamerasrc<br/>IMX477 1280×720] --> conv1[videoconvert<br/>n-threads=2]
    conv1 --> scale1[videoscale<br/>640×640]
    scale1 --> hailonet[hailonet<br/>HEF inference]
    hailonet --> q1[queue leaky]
    q1 --> hailofilter[hailofilter<br/>libyolov8pose_post.so]
    hailofilter --> tee{tee}

    tee -- callback fast lane --> q2[queue]
    q2 --> id[identity<br/>name=cb]
    id --> fakesink[fakesink<br/>sync=false]
    id -. PadProbe BUFFER .-> py["Python on_buffer<br/>roi → detections → kpts<br/>→ analyze() → POST"]

    tee -- 영상 lane --> q3[queue]
    q3 --> overlay[hailooverlay]
    overlay --> conv2[videoconvert]
    conv2 --> scale2[videoscale<br/>320×320]
    scale2 --> rate[videorate<br/>1/1 cap]
    rate --> jpegenc[jpegenc q=40]
    jpegenc --> appsink[appsink<br/>name=jpegsink]
    appsink -. emit new-sample .-> http["Python HTTP /stream /snapshot<br/>(MJPEG multipart serve)"]

    classDef npu fill:#c084ff,color:#1a0f24
    classDef cb fill:#5ed68a,color:#0d2418
    classDef img fill:#5eb1ff,color:#0d2418
    class hailonet,hailofilter npu
    class id,py cb
    class overlay,conv2,scale2,rate,jpegenc,appsink,http img
```

핵심:
- **`hailofilter` 가 후처리** (.so가 NMS + scale + dequantize) → Python 후처리 코드 0
- **callback fast lane** (보라) — `tee` 첫 갈래, `fakesink` 로 즉시 흡수, 부담 0
- **영상 lane** (파랑) — SW jpegenc 부담 큼 → `videorate 1/1` 로 throttle
- 두 lane 분리로 영상 stall이 callback POST에 영향 X

---

## ADR #6 — Fall detection: kinematic 임계값 + bbox aspect ratio fallback (A5)

### Status
Accepted (Phase F1 PoC)

### Context
YOLOv8-Pose keypoint 시계열에서 fall 판별. 사용자 표현 "head 부분의 프레임당 벡터 변화의 미분값" + 회전 자세 한계 해결.

### Considered Alternatives
| 옵션 | 학습 데이터 | 정확도 | 실시간성 | 회전 자세 |
|---|---|---|---|---|
| **(A) Kinematic 임계값 (head_y velocity + h/w ratio)** ★ | 0 (임계값 튜닝만) | 보통 | 즉시 | UNKNOWN 처리 |
| (B) bbox aspect ratio 단독 | 0 | 낮음 | 즉시 | OK |
| **(A)+(B) hybrid** ★ (A5) | 0 | 중간 | 즉시 | **OK** |
| (C) LSTM 시계열 분류 (FallNet) | 데이터 수집 필요 | 90~95% | ~50ms | 일반화 |
| (D) ST-GCN (YOSAP-LSTM) | 데이터 수집 + 학습 | 98.66% | 6 fps | 강함 |
| (E) Transformer 시계열 | (C)와 유사 | 95%+ | 느림 | 강함 |

### Decision
**(A)+(B) hybrid** (A5) 채택. (C/D/E는 Phase F2로 후속).

알고리즘:
1. nose keypoint conf ≥ 0.15 → kinematic 로직 (head_y velocity > 0.025 → FALLING, h/w ratio < 0.7 + hold 8 frames → FALLEN)
2. nose conf < 0.15 → bbox aspect ratio fallback (bw > bh × 1.4 + hold 8 frames → FALLEN)

### Rationale (사용자 시뮬레이션 발견)
1. 사용자 시뮬레이션 한계 발견: **45도+ 회전 자세에서 nose conf < 0.15** → UNKNOWN 즉시 반환 → fall 판별 안 됨 ([P5 in TROUBLESHOOTING.md](TROUBLESHOOTING.md#p5-nose-conf--03--unknown--회전-자세-fall-검출-실패))
2. 학습 데이터 0 — 즉시 적용 가능
3. ([Nature 2025 hip impact velocity paper](https://www.nature.com/articles/s41598-025-85934-y))에서도 head_y velocity 기반 fall 판별이 학술적으로 검증됨

### Consequences
- (+) 학습 데이터 0, 즉시 적용
- (+) 회전 자세도 detection (A5 patch 후 fall event 4건 정상 잡힘)
- (−) LSTM 대비 정확도 ↓ (false positive 가능 — 의자에 앉아 노트북 보다가 자세 낮으면 fall로 오탐 가능)
- (−) 임계값 환경별 튜닝 필요 (`fall_speed`, `fallen_ratio`, `fallen_hold`, `bbox aspect ratio 1.4x`)

### Verification
사용자 시뮬레이션 (옆으로 누움 + 5초 유지) → `>> FALLING ... 3건 + Jetson Orin "FALLING" → "FALLEN" 라벨 변화` 확인됨 ([P5](TROUBLESHOOTING.md#p5-nose-conf--03--unknown--회전-자세-fall-검출-실패)).

### Future
Phase F2 — LSTM 후처리 학습. kinematic feature (velocity, body_tilt, h/w ratio, COM acceleration) × 시간 window (0.5~1s) → LSTM 출력 binary fall/non-fall. 데이터 누적 1주 후 학습.

---

## ADR #7 — RPi 3B: 8080 MJPEG 제거 + snapshot.jpg polling 모드

### Status
Accepted

### Context
RPi 3B (BCM2837 Cortex-A53 ×4 1.2GHz, 1GB RAM) 에 [rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr) (HLS 4h + WebRTC live) 통합 후, **CPU LOAD 7.8 폭증** (4코어 capacity 초과). MJPEG (8080) + HLS + WebRTC 동시 운영 불가.

### Considered Alternatives
| 옵션 | LOAD | 그리드 미리보기 | DVR 기능 |
|---|---|---|---|
| (A) MJPEG 유지 + LOAD 견디기 | 7.8 → SD I/O thrash | OK | 불안정 |
| **(B) MJPEG 제거 + snapshot.jpg polling** ★ | 1.8 (안정) | 0.5 fps | OK |
| (C) DVR 포기 | 1.5 | 30 fps | X |

### Decision
**(B)** 채택. ([rpi-camera-dvr ADR #4](https://github.com/squid55/rpi-camera-dvr) 와 일관)

구현:
- 보드 측 `/srv/dvr/snapshot.jpg` 를 `snapshot_loop.sh` 가 매 2초 .ts에서 첫 frame을 320×180 JPEG로 추출
- nginx `:8090/snapshot.jpg` 정적 서빙
- uos-cctv `BOARDS["Raspberry Pi 3B"]["snapshot_url_*"]` 에 endpoint 박음 → `capture_snapshot` 모드 분기 (2초 HTTP poll, MJPEG 무한 stream 안 함)

### Consequences
- (+) RPi 3B LOAD 1.8 안정 (4코어 capacity 안)
- (+) DVR 기능 유지 (그리드 click → 새 탭 8090/player/ HLS+WebRTC)
- (−) 메인 패널 fps 0.5 (다른 보드 30 fps 대비)
- (−) 사용자 입장 시각 효과 ↓ — 미리보기 수준

### Verification
- `top` LOAD 1.8 안정 (24h+)
- `/snapshot.jpg` 2초마다 새 md5 검증
- 8090/player WebRTC 정상 (~0.2s latency)

---

## ADR #8 — Docker Compose → K3s edge cluster (Phase D)

### Status
Proposed (2026-05-16). PoC 단계, 구현 미시작. 상세 설계는 [PHASE_D_K3S_PLAN.md](PHASE_D_K3S_PLAN.md).

### Context
Phase B (Docker Compose per board) 도입 후 다음 한계가 드러남:

- 보드 1대 죽으면 PC 대시보드 cell 빈 화면 — auto-reschedule 없음
- 코드 배포는 SSH ×4 또는 보드별 `git pull` — atomic rollout 불가능
- 보드별 health 상태는 PC polling 으로만 — kubelet-style watch 없음

UoS Cloud Computing 강의 (Myoungsung You, 2026 Spring) Week 11 "Why an Orchestrator?" (p.4) 슬라이드의 진술이 본 한계를 정확히 기술:

> *"Docker by itself manages containers on one host. If the host dies, every container on it dies with it."*

같은 자료 p.6 의 6개 capability (Auto Scale, Load Balancing, **Auto Rolling Update**, **Auto Healing**, Persistence Volume, Container Orchestration) 중 5개가 Phase B 미충족.

### Considered Alternatives

| 옵션 | Auto-heal | Rolling Update | ARM64 SBC 친화 | RAM 비용 | 비고 |
|---|---|---|---|---|---|
| (A) Phase B 유지 (Docker Compose) | ✗ | ✗ (SSH push) | ✓ | 0 | 현재 상태, 한계 위와 같음 |
| **(B) K3s cluster (PC master, SBC worker)** ★ | ✓ | ✓ (kubectl rollout) | ✓✓ (단일 70MB 바이너리, ARM64 first-class) | ~150MB/worker | 강의 Week 11 일관, 실습 연계 |
| (C) MicroK8s | ✓ | ✓ | △ (snap, Jetson L4T 충돌 보고) | ~300MB | Ubuntu Server 친화 |
| (D) KubeEdge | ✓ | △ | ✓ | ~200MB | cloud-edge 분리 모델, 본 규모엔 과함 |
| (E) Nomad | ✓ | ✓ | ✓ | 100MB | 강의 자료 없음, 학습 비용 |

### Decision

**(B) K3s** 채택. 단계적 PoC ([PHASE_D_K3S_PLAN.md](PHASE_D_K3S_PLAN.md) §8):
- D-1: PC single-node K3s + multi_board_viewer Pod
- D-2: Orin worker 합류 + NVIDIA device plugin
- D-3: RPi 5 + Nano worker 합류 (Hailo 는 hostPath + privileged 우회)
- D-4: rollout + self-heal 검증
- D-5: Helm chart (선택)

**제외**: RPi 3B (1GB RAM, kubelet 단독 ~150MB 가 카메라/HLS/WebRTC 와 경합). ADR #7 와 일관 — cluster 외부의 외부 RTSP source 로 격리.

### Consequences

(+)
- 보드 죽으면 kubelet 이 pod 재시작 — Week 11 p.6 "Auto Healing" 시연 가능
- `kubectl rollout` 으로 보드 4개 동시 atomic deploy
- 강의 자료 ↔ 실 프로젝트 매핑 (학기 과제/포트폴리오)
- nodeSelector 로 보드별 hardware 분리 — Week 11 p.24 DaemonSet 패턴 그대로

(−)
- 각 보드 RAM ~150MB 증가 (kubelet+containerd)
- Hailo 공식 K8s device plugin 부재 → privileged pod 유지 (보안 trade-off)
- PC 마스터 단일 노드 (HA 없음) — PC 죽으면 cluster down. 운영 단계 아닌 PoC 한정
- Phase B 의 simplicity 손실 — `docker compose up` → `kubectl apply -f` 복잡도 증가

### Verification (계획)
- D-1: `kubectl get pods -n uos-cctv` 정상 + NodePort 30090 dashboard 접근
- D-2: Orin pod 에서 `nvidia-smi` 동작 + fall_detection log 정상
- D-4: Orin SSH 강제 reboot → kubelet restart 시 pod auto-recover 영상 캡처

### 강의 슬라이드 인용

- Week 11 p.4 "Why an Orchestrator?" — motivation
- Week 11 p.5-6 "Key Capabilities" / "Capabilities in Detail" — Auto Healing / Rolling Update 정당화
- Week 11 p.8 "Reconciliation Model" — observe→diff→act 루프
- Week 11 p.9-11 "Architecture / Master / Worker Node" — PC=master, SBC=worker 매핑
- Week 11 p.13, 20, 23, 24 "Pod / Controllers / DaemonSet" — manifest 설계
- Week 11 p.28, 30, 35 "Networking / Service Types / Pod-to-Pod VXLAN" — Flannel 선택
- Week 6 VXLAN — Pod overlay 이론
- Week 4 p.16 "Containers: cons — Host OS dependency" — 보드별 커널 차이로 nodeSelector 필수
