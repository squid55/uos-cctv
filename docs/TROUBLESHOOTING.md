# Troubleshooting — Encountered Pitfalls & Fixes

본 문서는 uos-cctv 구축 + Phase F1 fall detection PoC 진행 중 만난 9개 결정적 함정과 해결책을 기록.

---

## P1. RPi 5 Hailo post-process 단순 교체 → Qt platform plugin "xcb" 에러

### Symptom
`rpi5-camera-stream.service`의 `rpicam-vid` 옵션을 `hailo_yolov8_inference.json` → `hailo_yolov8_pose.json` 한 줄 변경 후 service 즉시 죽음.

```
qt.qpa.plugin: Could not load the Qt platform plugin "xcb" in ""
Available platform plugins are: eglfs, linuxfb, minimal, minimalegl, offscreen, vnc, wayland-egl, wayland, ...
This application failed to start because no Qt platform plugin could be initialized.
rpicam-vid died, restarting in 2s
```

### Cause
`hailo_yolov8_pose.json` post-process가 내부적으로 Qt GUI 라이브러리 의존. systemd headless 환경에선 X display 없어 `xcb` plugin load 불가. detection JSON (`hailo_yolov8_inference.json`)은 이 의존 없어서 동작.

### Fix
systemd unit drop-in:
```bash
sudo mkdir -p /etc/systemd/system/rpi5-camera-stream.service.d/
echo '[Service]
Environment=QT_QPA_PLATFORM=offscreen' | sudo tee /etc/systemd/system/rpi5-camera-stream.service.d/override.conf
sudo systemctl daemon-reload
sudo systemctl restart rpi5-camera-stream
```

### Verification
```
Hailo device: HAILO8L
QStandardPaths: XDG_RUNTIME_DIR not set, defaulting to '/tmp/runtime-hyeonjun'
This plugin does not support propagateSizeHints()
(영상 정상 송출)
```

---

## P2. mnist_server.py 105% CPU 자원 충돌

### Symptom
RPi 5에서 `pose_server.py` 가동 시 영상 stream 5초에 2 frames (0.4 fps). PC 뷰어 메인 패널 정지.

### Cause
별도 트랙 [[RPi5-MNIST-카메라-인식-구현-2026-05-14]] 의 `mnist_server.py` 가 nohup 백그라운드로 1시간 36분 가동 중. `localhost:8080` MJPEG consume → OpenCV 디코드 + ONNX 추론 + 재인코딩으로 **1 코어 풀로드 (105% CPU)**. RPi 5의 4코어 LOAD 1.39 → pose_server.py 영상 lane이 throttle.

```bash
$ ps -eo pid,etime,pcpu,cmd --sort=-pcpu | head
  2526918    01:35:50  105  python3 -u mnist_server.py
  2689249       01:46  5.5  python3 -u pose_server.py
```

### Fix
```bash
ssh hyeonjun@<rpi5> "pkill -f mnist_server.py"
# LOAD 1.39 → 0.08 즉시 감소
```

mnist_server.py는 systemd 등록 안 됨 (재부팅 시 자동 시작 X), 사용자 결정에 따라 수동 가동/종료.

### Lesson
같은 보드에서 동시 가동하는 SW inference 트랙은 CPU 자원 경합 주의. mnist (CPU ONNX) + pose (Hailo NPU) 는 NPU/CPU가 분리돼있어도 SW 후처리 (jpegenc/디코드)가 같은 CPU. 한 트랙씩 운영하거나 systemd 별도 control.

---

## P3. PC `capture_stream` MJPEG 시간 지나면 stall (TCP backpressure)

### Symptom
RPi 5의 `pose_server.py` 첫 8초 26 fps → 20초 후 0.4 fps. 30분~1시간 후 거의 완전 stall.

```bash
$ curl -s http://100.83.130.99:8080/stream -o /tmp/probe.bin --max-time 5
# 처음: 130 frames in 5s
# 시간 후: 2 frames in 5s
```

콘솔 측 추론 callback FPS는 26.3 유지 — pipeline 자체는 살아있음.

### Cause
GStreamer `appsink emit-signals=true drop=true max-buffers=2` 콤보의 알려진 함정 + PC `urllib` socket의 TCP backpressure. PC가 frame 못 따라가면 보드 측 `wfile.write` blocked → http_thread stuck → 새 callback 호출 안 됨 → 영상 lane 사실상 정지.

### Fixes (단계적)

#### Fix A — output throttle
```
hailooverlay → videoconvert → videoscale 320x320
  → videorate → video/x-raw,framerate=1/1   ← 1 fps cap
  → jpegenc quality=40
  → appsink ...
```

snapshot polling 모드의 PC 폴링 (2초)에 충분. videorate가 input buffer 가득 차면 frame drop.

#### Fix B — snapshot polling 모드 (`/snapshot` HTTP poll)
PC `BOARDS` dict의 RPi 5에 `snapshot_url_*` 추가 → `capture_snapshot` 분기. MJPEG 무한 stream 대신 2초마다 `/snapshot` HTTP GET. stuck 회피.

#### Fix C (TBD) — `appsink try-pull-sample` polling 패턴
`emit-signals` 끄고 별도 Python thread가 `try-pull-sample(timeout)` 폴링 → callback GIL/blocking 제거.

### Status
A+B 적용 후 30분 운영 OK. 4분~1시간 후 다시 stall 패턴 발견 → 재시작 또는 watchdog 필요. C는 미적용.

### Stall 메커니즘 (diagram)

```mermaid
flowchart LR
    Cam[(Camera)] --> Hailo
    Hailo[Hailo NPU<br/>26 fps] --> Tee
    Tee{tee fork}
    Tee -- "callback lane<br/>(fakesink)" --> Cb[on_buffer<br/>POST events<br/>📈 26 fps 유지]
    Tee -- "영상 lane" --> Overlay[hailooverlay]
    Overlay --> Conv[videoconvert]
    Conv --> Scale[videoscale 320x320]
    Scale --> Rate[videorate 1/1]
    Rate --> Enc[jpegenc q=40]
    Enc --> Sink[appsink<br/>emit-signals=true<br/>drop=true max-buffers=2]
    Sink -. emit new-sample .-> NewCb[on_new_jpeg callback<br/>_latest_jpeg = data<br/>notify_all]
    NewCb --> Cv[_jpeg_cv]
    Cv -. wait .-> Handler[/stream HTTP handler<br/>wfile.write JPEG/]
    Handler --> TCP{{TCP socket<br/>to PC}}
    TCP -. backpressure<br/>(클라이언트 못 따라옴) .-> Handler
    Handler -. wfile.write blocked .-> NewCb
    NewCb -. callback hang .-> Sink
    Sink -. buffer full + drop .-> Enc
    Enc -. throttle .-> Rate
    Rate -. throttle .-> Scale

    classDef ok fill:#5ed68a,color:#0d2418
    classDef stall fill:#c63a3a,color:#fff
    classDef neutral fill:#243240,color:#dbe2ea
    class Cb ok
    class Handler,TCP,NewCb,Sink,Enc,Rate,Scale,Conv,Overlay stall
    class Cam,Hailo,Tee,Cv neutral
```

callback lane은 fakesink로 즉시 흡수되어 부담 0 → **fall event POST는 시간 지나도 정상**. 영상 lane은 PC 클라이언트가 못 받으면 backpressure 누적되어 stall.

---

## P4. AI 모드 토글 timing race (TensorRT warm-up)

### Symptom
사용자가 EventSnapshot 카드의 `YOLOv8 Detection` ↔ `Fall Detection` 토글 클릭 → 영상 검정. capture_stream 에러:
```
[CAP Jetson Orin Nano] EXCEPTION: URLError: <urlopen error [Errno 111] Connection refused>
```

### Cause
`/api/switch` endpoint의 `switch_board_mode` 가 SSH로:
```bash
systemctl stop fall-detection
sleep 2
systemctl start yolo-stream
```
실행. `yolo-stream` 의 `ExecStart=yolo_stream2.py` 가 시작되면서 **TensorRT engine load + warming up 5~8초** 소요. viewer는 즉시 새 URL(8080)로 reconnect → 무한 `Connection refused`.

journalctl:
```
Loading TensorRT engine...
Warming up...
Loaded engine size: 5 MiB
[TRT] [I] [MemUsageChange] TensorRT-managed allocation: CPU +0, GPU +9, ...
(5~8초 후) HTTP server :8080
```

### Fix (즉시)
```bash
ssh jetson-nx@<orin> bash -c "'
echo $BOARD_SUDO_PW | sudo -S systemctl stop fall-detection
sleep 3
echo $BOARD_SUDO_PW | sudo -S systemctl start yolo-stream
'"
sleep 10                                       # TensorRT warm-up
ssh jetson-nx@<orin> 'ss -tlnp | grep 8080'    # listen 확인
```

### Fix (장기, TBD)
`switch_board_mode` 가 새 port listen polling까지 확인 후 `cfg["current_mode"]` 갱신:
```python
def switch_board_mode(board, mode):
    ...
    subprocess.run([... stop/start ssh cmd ...])
    # poll port listen up to 20s
    for _ in range(20):
        if check_port_listen(host, new_port):
            cfg["current_mode"] = mode
            cfg["stream"] = f"http://{host}:{new_port}/stream"
            return {"ok": True}
        time.sleep(1)
    return {"ok": False, "error": "service did not bind to new port within 20s"}
```

---

## P5. nose conf < 0.3 → UNKNOWN → 회전 자세 fall 검출 실패

### Symptom
사용자 시뮬레이션 — 45도 이상 옆으로 누움 → `pose.log` 에 `UNKNOWN person#0 head_y=... conf=0.05` 만 print. FALLING/FALLEN 트리거 X. PC에 fall event POST 0건.

### Cause
`FallDetector.analyze()`:
```python
nose = keypoints[0]
if nose[2] < 0.3:
    return "UNKNOWN"   # 즉시 종료 — 그 이후 로직 (head_y velocity, h/w ratio) 실행 안 됨
```

옆으로 누우면 카메라에 얼굴 안 보임 → nose keypoint confidence < 0.15 (보통 0.01~0.10) → UNKNOWN 즉시 반환. fall 판별 자체가 안 됨.

### Fix (A5 patch)
1. nose threshold **0.3 → 0.15** 완화
2. nose 안 보여도 bbox aspect ratio로 fallback:
```python
def _bbox_fallen(self, person_id, bbox_wh):
    if bbox_wh is None: return "UNKNOWN"
    bw, bh = bbox_wh
    if bh <= 0: return "UNKNOWN"
    if bw > bh * 1.4:                          # 가로 > 세로 × 1.4 → 누움
        self.fallen_counter[person_id] = self.fallen_counter.get(person_id, 0) + 1
        if self.fallen_counter[person_id] > self.fallen_hold:
            return "FALLEN"
        return "WARNING"
    self.fallen_counter[person_id] = 0
    return "NORMAL"

def analyze(self, person_id, keypoints, bbox_wh=None):
    if len(keypoints) < 17 or keypoints[0][2] < 0.15:
        return self._bbox_fallen(person_id, bbox_wh)
    ...
```

### Verification
A5 patch 후 사용자 누운 자세 시뮬레이션 → RPi 5 fall event 3건 잡힘 (4분 내):
```
[19:47:43] falling conf=0.64
[19:47:49] falling conf=0.71
[19:47:57] falling conf=0.73
```

Jetson Orin 카드 라벨도 `FALLING 90%` → **`FALLEN 90%`** 로 갱신 (A5의 hold 카운터가 누운 자세 확정).

### A5 Decision Flow (analyze)

```mermaid
flowchart TD
    Start([on_buffer callback<br/>person detection]) --> Lms{landmarks<br/>17 keypoints?}
    Lms -- No --> Fb[_bbox_fallen<br/>fallback]
    Lms -- Yes --> Nose{nose conf<br/>>= 0.15?}
    Nose -- No --> Fb
    Nose -- Yes --> Kine[kinematic 검사]

    Fb --> BboxRatio{bw / bh > 1.4?}
    BboxRatio -- No --> Reset[fallen_counter=0<br/>return NORMAL]
    BboxRatio -- Yes --> Inc[fallen_counter++]
    Inc --> Hold{counter > 8<br/>fallen_hold?}
    Hold -- No --> Warn[return WARNING]
    Hold -- Yes --> Fallen[return FALLEN]

    Kine --> Height[body_height = nose_y - ankle_y_avg]
    Height --> ShW[shoulder_w = abs L_sh_x - R_sh_x]
    ShW --> Ratio{body_h / sh_w<br/>< 0.7?}
    Ratio -- No --> Velo
    Ratio -- Yes --> Inc2[fallen_counter++]
    Inc2 --> Hold2{counter > 8?}
    Hold2 -- Yes --> Fallen
    Hold2 -- No --> Warn

    Velo[velocity = head_y - prev_head_y]
    Velo --> Speed{velocity<br/>> 0.025?<br/>(5% 화면/frame)}
    Speed -- Yes --> Falling[return FALLING<br/>+ POST event]
    Speed -- No --> NoRet[return NORMAL]

    Fallen --> Post[post_fall_event<br/>rate-limit 2s/person]
    Falling --> Post

    classDef fall fill:#c63a3a,color:#fff
    classDef warn fill:#f5a524,color:#0d2418
    classDef normal fill:#5ed68a,color:#0d2418
    classDef fb fill:#5eb1ff,color:#0d2418
    class Fallen,Falling fall
    class Warn warn
    class Reset,NoRet normal
    class Fb,BboxRatio,Inc,Hold,Inc2,Hold2 fb
```

**A5 = 좌측 파랑 lane** (nose 못 보일 때 bbox aspect ratio 단독). 우측 초록 lane은 원래 kinematic.

---

## P6. YOLOv8-Pose Small object 검출 한계 (화면 세로 1/3 이하)

### Symptom
관절 인형을 카메라에서 멀리 두면 (화면 세로 1/3 이하) → person detection 자체 안 됨. confidence 0 또는 매우 낮음. fall 검증 불가.

### Cause
- YOLOv8-Pose 입력 640×640. feature pyramid의 깊은 layer에서 작은 person은 1-2 pixel로 축소 → information loss
- COCO "small object" bbox 면적 < 32×32 px (0.25% 미만)
- Hailo HEF 입력 크기 고정 (재컴파일 없이 변경 불가)

### Fixes
- **즉시 (B6)**: 카메라 위치 최적화 — 작업자 ≤15m, 화면 1/3+ 보장
- **중기 (B3)**: ROI crop overlay UI — 사용자가 위험구역 사각형 그리기 → 보드 inference crop
- **장기 (B1/B2)**: 1280×1280 HEF 재컴파일 (Hailo Dataflow Compiler) / SAHI tile inference (4-tile × 320×320)

---

## P7. cellUrl cache-buster path 오염 → 404

### Symptom
9090 뷰어 그리드 카드들이 모두 검정. `/cell/<name>` endpoint를 직접 호출하면 정상 응답하지만 그리드는 검정.

### Cause
초기 JS 코드:
```js
function cellUrl(name){
  if (!cellSrc[name]) cellSrc[name] = '/cell/' + encodeURIComponent(name) + '?t=' + Date.now();
  return cellSrc[name];
}
```

`?t=Date.now()` cache buster가 path에 그대로 박혀서 서버측 `self.path[len("/cell/"):]` = `"Jetson Orin Nano?t=12345"` → unquote → `BOARDS` dict lookup 실패 → 404.

큰 모달(`openBig`)은 cache buster 없이 호출해서 OK였음. 그래서 "클릭하면 보임 / 그리드는 검정" 미스터리.

### Fix
```js
function cellUrl(name){
  if (!cellSrc[name]) cellSrc[name] = '/cell/' + encodeURIComponent(name);  // ?t= 제거
  return cellSrc[name];
}
```

MJPEG `multipart/x-mixed-replace`는 어차피 캐시 안 됨. cache buster 불필요.

---

## P8. JS quote escape 깨짐 → 전체 JS SyntaxError

### Symptom
좌측 카메라 리스트 `0` 개로 표시. 9090 뷰어가 BOARDS JSON inject 정상이지만 화면 빈 상태.

### Cause
모드 토글 button onclick 문자열을 Python source에서 escape 처리하다가:
```python
return '<button class="mode-btn'+active+'" onclick="event.stopPropagation(); switchMode(\''+name.replace(/'/g,"\\\\'")+'\', \''+key+'\')">'+label+'</button>'
```

Python `\'` escape가 JS source로 inject되면서 quote 깨짐:
```js
onclick="event.stopPropagation(); switchMode(''+name.replace(/'/g,"\\'")+'', ''+key+'')"
```

JS parser SyntaxError → 전체 JS halt → `buildLayout()` 호출 안 됨 → 카메라 리스트 0개.

### Fix
`data-*` attribute + `this.dataset.*` 패턴으로 escape hell 회피:
```js
'<button class="mode-btn'+active+'" data-mode-board="'+escAttr(name)+'" data-mode-key="'+escAttr(key)+'" onclick="event.stopPropagation(); switchMode(this.dataset.modeBoard, this.dataset.modeKey)">'+label+'</button>'
```

HTML attribute escape만 신경 (`&amp;` `&quot;` `&lt;`). JS quote 회피.

---

## P9. ssh -f / nohup background detach 실패

### Symptom
```bash
ssh hyeonjun@<rpi5> "nohup python3 -u pose_server.py > /tmp/pose.log 2>&1 & disown"
```
명령이 끝나지 않고 SSH 명령이 hang. 또는 SSH 끊긴 후 process 같이 죽음.

### Cause
- nohup만으로는 SIGHUP 회피하지만 SSH session이 stdout/stderr 닫히길 기다림
- `&` background + `disown`은 shell이 다음 명령으로 진행만 시키지 SSH server side에서 EOF 전달 시점이 명확치 않음

### Fix
```bash
ssh -fn hyeonjun@<rpi5> 'cd /home/hyeonjun/rpi5-camera-stream && nohup python3 -u pose_server.py > /tmp/pose.log 2>&1 < /dev/null'
```

핵심 3가지:
- `-f` ssh client fork + background
- `-n` stdin → /dev/null (interactive 안 함)
- 원격 명령 끝의 `< /dev/null` 명시 (stdin 차단)

검증:
```bash
ssh hyeonjun@<rpi5> "ps -eo pid,etime,cmd | grep pose_server | grep -v grep"
# 살아남
```

---

## 시뮬레이션 발견 한계 (사용자 검증, 2026-05-16)

P5/P6과 중복되지만, 사용자가 직접 관절 인형 + 본인 자세 시뮬레이션으로 발견한 두 가지 시스템 한계의 학술적 정리는 [docs/ADR.md](ADR.md) ADR #6 또는 옵시디언 [[낙상감지-Phase-F1-구현+B-mini-PoC-2026-05-16]] §10·11 참고.

요약:
1. **회전 자세 (45도+)**: YOLOv8-Pose가 직립 학습 편향. 누운 사람 keypoint regression 실패 → A5 bbox aspect ratio fallback 으로 우회
2. **작은 person (1/3 이하)**: 640×640 입력의 feature loss → 카메라 위치 최적화 (B6) 또는 ROI crop (B3) 또는 SAHI (B2)

장기 해결책: YOLOv8-OBB / RTMPose / 자체 fine-tune.
