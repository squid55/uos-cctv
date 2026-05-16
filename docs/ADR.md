# Architectural Decision Records (ADR)

본 문서는 [README §3 Engineering Decisions](../README.md#3-engineering-decisions-7-adrs) 의 확장. 각 결정에 대한 context, alternatives, decision, rationale, consequence, verification 기록.

각 ADR은 [MADR](https://adr.github.io/madr/) 포맷 차용.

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
