# Protocol & API Reference

`multi_board_viewer.py` 의 HTTP endpoint 전체 명세 + sequence diagram.

본 문서는 [README §8 API Reference](../README.md#8-api-reference) 의 확장.

---

## Endpoint 요약 (포트 9090)

| Method | Path | 용도 | 응답 |
|---|---|---|---|
| GET | `/` | HTML 메인 UI | text/html (single SPA) |
| GET | `/stream` | 통합 그리드 MJPEG | multipart/x-mixed-replace |
| GET | `/cell/<URL-encoded board>` | 보드별 개별 영상 | multipart/x-mixed-replace |
| GET | `/api/status` | 보드 종합 상태 (CPU/MEM/Temp/fps/event) | application/json |
| GET | `/api/fps` | 보드별 실시간 fps (lightweight) | application/json |
| GET | `/api/events` | AI 이벤트 최근 100건 | application/json |
| **POST** | `/api/events` | 보드측 AI 이벤트 push | application/json |
| GET | `/api/events/mock?board=X&label=Y` | 테스트용 mock event | application/json |
| GET | `/api/logs` | 보드별 통합 journalctl (최근 200건) | application/json |
| GET | `/api/switch?board=X&mode=Y` | AI 모드 전환 (SSH systemctl) | application/json |
| GET | `/api/listen?board=X&action=start|stop` | 보드 mic → PC 스피커 토글 | application/json |
| GET | `/api/mic?action=start|stop` | PC mic → 모든 audio 보드 송출 | application/json |

---

## 1. `GET /api/status`

3초 주기 UI 폴링. 가장 무거운 endpoint — SSH per-board status collect 결과 + AI event + fps + mode 모두 포함.

### Response Schema

```typescript
type StatusResponse = {
  [boardName: string]: {
    online: boolean;
    cpu_pct: number;                  // 0~100
    mem_used_gb: number;
    mem_total_gb: number;
    mem_pct: number;
    temp_c: number;
    uptime: string;                   // "up 1 day, 4 hours, 45 minutes"
    updated: string;                  // "HH:MM:SS"
    fps?: number;                     // 보드별 capture fps (1초 주기 갱신)
    modes?: {                         // 옵션 (AI 모드 토글 있는 보드만)
      [modeKey: string]: {service: string, port: number, label: string};
    };
    current_mode?: string;
    latest_event?: AIEvent;
    audio?: {label: string, edge: any, listen: any};
  };
  _pc_mic: {active: boolean, targets: string[]};
};
```

### Example
```bash
$ curl -s http://localhost:9090/api/status | jq
```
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
      "board": "Jetson Orin Nano",
      "type": "fall",
      "label": "FALLEN",
      "confidence": 0.90,
      "extra": {"person_id": 0, "fps": 29.8, "engine": "YOLOv8n-Pose"}
    }
  },
  "_pc_mic": {"active": false}
}
```

---

## 2. `POST /api/events` — AI Event Receiver

보드측 inference 결과를 PC로 push.

### Request

```http
POST /api/events HTTP/1.1
Content-Type: application/json

{
  "board": "Raspberry Pi 5",
  "type": "fall",
  "label": "falling",
  "confidence": 0.73,
  "bbox": [120, 80, 480, 580],
  "extra": {
    "engine": "Hailo-8L YOLOv8s-Pose",
    "person_id": 0,
    "fps": 26.3
  }
}
```

### Required fields
- `board` (string): `BOARDS` dict의 key와 일치
- `type` (string): "fall" / "object_detection" / "motion" / "tamper" 등
- `label` (string): 사람 친화적 라벨 (예: "person", "falling", "FALLEN")
- `confidence` (number): 0~1

### Optional fields
- `ts` (string, ISO-8601): 생략 시 서버에서 채움
- `bbox` (number[4]): [x1, y1, x2, y2] 픽셀 좌표
- `extra` (object): 임의 메타데이터

### Response
```json
{"ok": true}
```

또는 (JSON parse 실패):
```http
HTTP/1.1 400 Bad Request
{"ok": false, "error": "..."}
```

### Server-side processing
1. JSON parse, 실패 시 400
2. `ts` 누락 → `time.strftime("%Y-%m-%dT%H:%M:%S")` 채움
3. `with events_lock:`
   - `board_events.append(ev)` (최대 300건 ring buffer — 초과 시 oldest 제거)
   - `latest_event_per_board[board] = ev`
4. 200 OK 반환

### Side effects (1초 후 UI 폴링 시점)
- `/api/status` 의 `latest_event` 갱신
- 우측 EventSnapshot 카드의 `Raspberry Pi 5`가 `<ev-latest fall>` class로 빨강
- 카드 `<event-card fall-alert>` 추가 → 카드 자체 배경 빨강
- `lastEventTsByBoard[name]` 이 새 ts와 다름 → `.flash` animation 1.5s × 3
- `isFall && isNew && fallAlarmEnabled` → `playFallAlarm()` (WebAudio 2-tone)
- 하단 AI Events 탭의 뱃지 +1, 다음 폴링 시 새 행 추가

### Rate limiting (보드 측 추천)
같은 person_id 에 대해 **2초당 최대 1건** post (서버 측은 처리하지만 UI 알람이 burst 보면 사용자 피로). 예시:
```python
_last_post_time = {}
def post_fall_event(person_id, status, conf):
    now = time.time()
    if now - _last_post_time.get(person_id, 0) < 2.0:
        return
    _last_post_time[person_id] = now
    # ... POST ...
```

---

## 3. Sequence Diagram — Fall Event Flow

```mermaid
sequenceDiagram
    autonumber
    actor User as 사용자
    participant Cam as IMX477 (rpi/pisp)
    participant Gst as GStreamer pipeline<br/>(libcamerasrc → hailonet)
    participant Hailo as Hailo-8L NPU<br/>(yolov8s_pose_h8l_pi.hef)
    participant Post as libyolov8pose_post.so<br/>(hailofilter)
    participant Cb as Python on_buffer<br/>callback
    participant Det as FallDetector<br/>(analyze)
    participant PC as PC :9090<br/>do_POST /api/events
    participant Store as board_events<br/>+ latest_event_per_board
    participant Poll as JS fetchStatus(3s)
    participant UI as EventSnapshot<br/>card render

    User->>Cam: 옆으로 누움
    Cam->>Gst: BGR 1280×720@30fps
    Gst->>Hailo: 640×640 UINT8 tensor
    Hailo-->>Post: Per-FPN raw INT8<br/>conv70/71/72 × 3 scales
    Note over Post: native C++:<br/>dequantize<br/>+ anchor-free decode<br/>+ NMS IoU=0.45<br/>+ keypoint scale to original
    Post-->>Cb: HAILO_DETECTION roi<br/>+ HAILO_LANDMARKS (17 kpts)

    Cb->>Det: analyze(person_id,<br/>  [(x,y,conf)×17], (bw,bh))

    Note over Det: nose conf 0.05 < 0.15<br/>→ _bbox_fallen() fallback (A5)<br/>→ bw / bh = 2.1 > 1.4<br/>→ fallen_counter++<br/>→ counter > 8 → "FALLEN"

    Det-->>Cb: "FALLEN", color
    Cb->>Cb: post_fall_event(0, "FALLEN", 0.73)<br/>rate-limit 2s/person_id<br/>spawn daemon Thread

    Cb->>+PC: POST /api/events<br/>{"board":"Raspberry Pi 5",<br/>  "type":"fall", "label":"FALLEN",<br/>  "confidence":0.73,<br/>  "extra":{"engine":"Hailo-8L"}}
    Note over PC: HTTP keep-alive over<br/>Tailscale direct P2P<br/>WireGuard tunnel<br/>RTT ~80ms

    PC->>Store: with events_lock:<br/>  board_events.append(ev)<br/>  latest_event_per_board["RPi 5"]=ev<br/>  (ts 누락 시 server time 채움)
    PC-->>-Cb: 200 {"ok": true}

    rect rgba(94, 177, 255, 0.1)
        loop every 3s (UI polling)
            Poll->>+PC: GET /api/status
            PC->>Store: read latest_event_per_board
            PC-->>-Poll: {"Raspberry Pi 5":{<br/>  "latest_event": {...}, ...}}
        end
    end

    Poll->>UI: refreshEventPanel()
    Note over UI: isFall = (ev.type === "fall")<br/>isNew = (lastEventTs[name] !== ev.ts)<br/>if (isFall && isNew) playFallAlarm()<br/>card.className += " fall-alert"<br/>div.className += " ev-latest fall flash"

    UI-->>User: 🔊 2-tone alarm<br/>+ 빨강 카드 + ⚠ FALLEN 73%<br/>+ 1.5s × 3 flash animation
```

### Latency Budget

| Step | Time | Note |
|---|---|---|
| 카메라 capture | 33 ms | 30 fps frame interval |
| Hailo NPU inference | 35 ms | yolov8s_pose_h8l_pi.hef |
| Post-process (`.so`) | 5 ms | NMS + scale, native C++ |
| Python `on_buffer` + `analyze` | 1 ms | GIL release in NumPy |
| POST RTT (Tailscale direct) | 80 ms | WireGuard P2P |
| PC `do_POST` 처리 | 2 ms | lock + dict update |
| **UI polling worst-case** | **3000 ms** | `/api/status` 폴링 간격 |
| UI render + audio | 10 ms | DOM + WebAudio |
| **Total worst-case** | **~3.2 s** | Polling이 지배 |

### 향후 개선
PC가 `/api/status` 폴링 대신 **WebSocket push** 받으면 worst case → 200ms. 그러나 ADR #3에서 polling 채택 (단순성 + 4보드 규모에서 충분).

---

## 3.1 `POST /api/events` 처리 흐름 (서버 internal)

```mermaid
flowchart TD
    Start([POST /api/events 도착])
    --> ReadBody[self.rfile.read body]
    --> Parse{json.loads<br/>성공?}
    Parse -- No --> Err400[400 Bad Request<br/>+ {ok:false, error}]
    Parse -- Yes --> CheckTs{ts 필드<br/>있나?}
    CheckTs -- No --> FillTs[ev.ts = time.strftime<br/>%Y-%m-%dT%H:%M:%S]
    CheckTs -- Yes --> Lock
    FillTs --> Lock[acquire events_lock]
    Lock --> Append[board_events.append ev]
    Append --> Update[latest_event_per_board<br/>name = ev]
    Update --> CapCheck{len > 300<br/>EVENT_BUFFER_MAX?}
    CapCheck -- Yes --> Trim[del board_events 0:overflow]
    CapCheck -- No --> Release
    Trim --> Release[release events_lock]
    Release --> Resp[200 OK<br/>+ {ok:true}]
    Resp --> End([end])
    Err400 --> End

    classDef ok fill:#5ed68a,color:#0d2418
    classDef err fill:#c63a3a,color:#fff
    classDef store fill:#243240,color:#dbe2ea
    class Resp ok
    class Err400 err
    class Append,Update,Trim store
```

---

## 4. `GET /api/fps` — Lightweight FPS polling

`/api/status` 와 분리한 이유: status는 SSH 호출이 무거워서(보드 4개 × 5초 주기 SSH = 4 RTT/5s) UI fps 표시를 **1초 주기로** 갱신하려면 별도 endpoint 필요.

### Response
```json
{
  "Jetson Orin Nano": 29.0,
  "Raspberry Pi 3B": 0.5,
  "Jetson Nano": 28.7,
  "Raspberry Pi 5": 24.7
}
```

### Server-side
```python
elif self.path == "/api/fps":
    self.send_response(200)
    self.send_header("Content-type", "application/json")
    self.send_header("Cache-Control", "no-store")
    self.end_headers()
    with fps_lock:
        data = {n: round(f, 1) for n, f in board_fps.items()}
    self.wfile.write(json.dumps(data).encode())
```

`board_fps` 글로벌 dict가 `capture_stream` 의 fps_count/elapsed 로 갱신됨. capture_snapshot 모드는 고정 0.5.

---

## 5. `GET /api/logs` — Aggregated journalctl

`collect_logs()` background thread가 5초 주기로 보드별 `journalctl -u <unit> --since "30 seconds ago" -o short-iso | tail -50` SSH 호출 → 시간순 merge + dedup → 최대 500 라인 ring buffer.

### Response (최근 200건)
```json
[
  {
    "ts": "2026-05-16T19:47:43+0900",
    "board": "Raspberry Pi 5",
    "unit": "rpi5-camera-stream",
    "msg": "python3[2691279]: [FPS  26.3] persons=1",
    "raw": "2026-05-16T19:47:43+0900 hyeonjun python3[2691279]: [FPS  26.3] persons=1"
  },
  ...
]
```

### Required board config
```python
BOARDS["Board Name"]["journal_units"] = ["service1", "service2"]
```

### SSH 권한
보드 사용자가 `adm` 그룹 (또는 `systemd-journal`) 멤버여야 sudo 없이 journalctl 접근. RPi/Jetson 기본 사용자는 보통 `adm` 그룹 포함.

---

## 6. `GET /api/switch?board=X&mode=Y` — Mode toggle

### Server-side
```python
def switch_board_mode(board_name, mode):
    cfg = BOARDS.get(board_name)
    if cfg is None or "modes" not in cfg:
        return {"ok": False, "error": "board has no modes"}
    if mode not in cfg["modes"]:
        return {"ok": False, "error": "unknown mode"}
    if mode == cfg["current_mode"]:
        return {"ok": True, "message": "already in mode"}

    ssh_target = cfg["ssh"]
    old_service = cfg["modes"][cfg["current_mode"]]["service"]
    new_service = cfg["modes"][mode]["service"]

    cmd = (
        f"ssh -o ConnectTimeout=5 {ssh_target} "
        f"\"echo $BOARD_SUDO_PW | sudo -S bash -c '"
        f"systemctl stop {old_service}; sleep 2; "
        f"systemctl start {new_service}'\""
    )
    subprocess.run(cmd, shell=True, ...)
    cfg["current_mode"] = mode
    new_port = cfg["modes"][mode]["port"]
    cfg["stream"] = f"http://{host}:{new_port}/stream"
    return {"ok": True}
```

### Race condition
TensorRT engine warm-up 5~8초 동안 viewer가 새 URL에 connection refused. [P4 in TROUBLESHOOTING.md](TROUBLESHOOTING.md#p4-ai-모드-토글-timing-race) 참고.

### 향후 개선 (TBD)
새 port listen polling까지 확인 후 cfg 갱신 (현재 즉시 갱신):
```python
for _ in range(20):
    if port_listen_check(host, new_port):
        cfg["current_mode"] = mode
        return {"ok": True}
    time.sleep(1)
return {"ok": False, "error": "did not bind within 20s"}
```

---

## 7. `GET /cell/<URL-encoded board name>` — Per-board MJPEG

UI 그리드 각 카드의 `<img src="/cell/...">` 가 받는 endpoint.

### Response
```http
HTTP/1.1 200 OK
Content-Type: multipart/x-mixed-replace; boundary=frame

--frame
Content-Type: image/jpeg

<JPEG bytes>
--frame
...
```

### Server-side loop
```python
elif self.path.startswith("/cell/"):
    name = unquote(self.path[len("/cell/"):])
    if name not in BOARDS:
        self.send_error(404); return
    self.send_response(200)
    self.send_header("Content-type", "multipart/x-mixed-replace; boundary=frame")
    self.end_headers()
    while True:
        with lock:
            cell = frames.get(name)
        if cell is not None:
            _, jpg = cv2.imencode(".jpg", cell, [cv2.IMWRITE_JPEG_QUALITY, 80])
            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n\r\n")
            self.wfile.write(jpg.tobytes())
            self.wfile.write(b"\r\n")
        time.sleep(0.05)   # ~20 fps server-side
```

### Known pitfall
URL에 query string 추가 시 path matching 실패 → 404 ([P7 in TROUBLESHOOTING.md](TROUBLESHOOTING.md#p7-cellurl-cache-buster-path-오염--404)).

---

## 8. Mock testing without boards

PC만 있고 보드 없이 UI 검증 가능:

```bash
# 1) mock 이벤트 생성
curl "http://localhost:9090/api/events/mock?board=Jetson%20Orin%20Nano&label=person"

# 2) 실제 POST 시뮬레이션
curl -X POST -H "Content-Type: application/json" \
     -d '{"board":"Jetson Orin Nano","type":"fall","label":"FALLEN","confidence":0.92}' \
     http://localhost:9090/api/events

# 3) UI 확인
# 브라우저: 우측 EventSnapshot의 Jetson Orin Nano 카드가 빨강
# 하단 AI Events 탭에 새 행
```
