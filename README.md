# uos-cctv — Multi Board CCTV / Edge AI Dashboard

> 5종 이기종 임베디드 보드(Jetson Orin Nano · Jetson Nano · Raspberry Pi 3B · Raspberry Pi 5 · Zybo)의 카메라 영상 + 메트릭 + AI 이벤트를 단일 PC 대시보드에서 통합 운영. Wisenet Device Manager 톤의 CCTV UI + 보드 측 inference + AI 이벤트 receiver.

![uos-cctv dashboard — 4 boards live](docs/dashboard_uos_cctv_4boards.png)
*Jetson Orin (YOLOv8-Pose fall detection) · Raspberry Pi 3B (DVR + snapshot) · Jetson Nano · Raspberry Pi 5 (Hailo YOLOv8-Pose 시각화) — 4 보드 동시 운영*

---

## Features

- **단일 화면 4 보드 그리드** (1 main + N side 레이아웃), Wisenet 스타일 다크 톤
- **좌측 카메라 트리** — 상태 그룹(Live/Offline) + capability 태그 (`AI`/`DVR`)
- **상단 메뉴바** — System / View / Configuration 드롭다운
- **하단 3 탭** — Events(보드별 메트릭) / Logs(통합 journalctl) / **AI Events**(낙상·객체 검출 push)
- **우측 EventSnapshot** — 보드별 카드 + 최신 AI 이벤트 라벨 + 모드 토글 (YOLOv8 ↔ Fall Detection)
- **AI 이벤트 receiver** — 보드가 `POST /api/events` 로 검출 push → 카드 빨강 강조 + flash + WebAudio 알람
- **자동 LAN/Tailscale 전환** — 같은 망이면 LAN, 외부면 Tailscale
- **Galmuri11 픽셀 폰트** — caption + fps
- **클릭 → DVR 새 탭** — DVR 보드는 그리드 클릭 시 8090/player/ (WebRTC ~0.2s + HLS 4h 시크백)

---

## System Topology

```
                     ┌─────────────────────────────┐
                     │   PC (X13, uos-cctv 호스트)  │
                     │   multi_board_viewer.py      │
                     │   :9090 ThreadingHTTPServer  │
                     │   / 9090 dashboard           │
                     │   /api/events POST(보드측 push) │
                     └────┬──────────────────────┬─┘
                          │ Tailscale / LAN       │
       ┌──────────────────┼─────────┬─────────────┼────────────┐
       │                  │         │             │            │
┌──────▼──────┐   ┌───────▼──────┐ ┌▼───────┐ ┌───▼────┐  ┌────▼────┐
│ Jetson Orin │   │ Jetson Nano  │ │ RPi 3B │ │ RPi 5  │  │ Zybo    │
│ (사령관)     │   │ (보조 추론)   │ │(감각)  │ │(반사+AI)│ │(FPGA)   │
│ YOLOv8-Pose │   │ MJPEG only   │ │ DVR    │ │ Hailo  │  │ (옵션)  │
│ TensorRT    │   │ (gst MJPEG)  │ │ HLS+   │ │ Pose   │  │         │
│ Fall mode   │   │              │ │ WebRTC │ │        │  │         │
└─────────────┘   └──────────────┘ └────────┘ └────────┘  └─────────┘
```

---

## Quick Start (PC)

### 의존성

```bash
sudo apt install -y python3-opencv python3-numpy \
                    gstreamer1.0-tools gstreamer1.0-plugins-good \
                    gstreamer1.0-plugins-bad openssh-client
```

### 환경변수 (선택, 보드 sudo 명령에 사용)

```bash
export BOARD_SUDO_PW="<your-board-sudo-password>"   # 모드 토글 시 보드 측 systemctl 호출에 사용
export PC_TAILSCALE_IP="100.125.10.87"               # PC의 Tailscale IP (Tailscale CLI 호출 안 될 때 fallback)
```

### 실행

```bash
python3 multi_board_viewer.py --web
# → http://localhost:9090
```

다른 기기에서 접속하려면 PC의 Tailscale 노드 이름(또는 IP)으로:
```
http://uos-cctv:9090
http://<PC-tailscale-ip>:9090
```

---

## Boards Configuration

`multi_board_viewer.py` 상단의 `BOARDS` dict에 보드별 설정. 예시(`Jetson Orin Nano`):

```python
"Jetson Orin Nano": {
    "stream_lan":       "http://<board-lan-ip>:8080/stream",
    "stream_tailscale": "http://<board-tailscale-ip>:8080/stream",
    "ssh_lan":          "<user>@<board-lan-ip>",
    "ssh_tailscale":    "<user>@<board-tailscale-ip>",
    "modes": {                          # AI 모드 토글 (Event Snapshot 카드에 표시)
        "yolo": {"service": "yolo-stream",     "port": 8080, "label": "YOLOv8 Detection"},
        "fall": {"service": "fall-detection",  "port": 8081, "label": "Fall Detection"},
    },
    "current_mode": "fall",
    "journal_units": ["yolo-stream", "fall-detection"],   # 하단 Logs 탭으로 SSH journalctl 통합
    # 옵션 필드:
    # "dvr_url_*":      "http://<board>:8090/player/"   # 클릭 시 DVR player 새 탭
    # "snapshot_url_*": "http://<board>:8090/snap.jpg"  # snapshot polling 모드 (capture_snapshot)
    # "audio": {...}                                    # USB 헤드셋 Opus/RTP 양방향
},
```

### LAN/Tailscale 자동 전환

`is_lan()` 이 `ping 192.168.0.1` 으로 같은 망인지 감지 → suffix `_lan` 또는 `_tailscale` 자동 선택. 다른 망이면 Tailscale, 같은 망이면 LAN 직접.

---

## AI Events API (보드 측 fall/object detection push)

보드 측 inference 코드가 검출 결과를 PC로 push:

```bash
curl -X POST -H "Content-Type: application/json" \
     -d '{"board":"Raspberry Pi 5",
          "type":"fall",
          "label":"falling",
          "confidence":0.92,
          "extra":{"engine":"Hailo-8L YOLOv8s-Pose"}}' \
     http://<PC>:9090/api/events
```

PC 뷰어 동작:
- `/api/status` 의 `latest_event` 필드로 우측 EventSnapshot 카드에 표시
- type=`fall` 일 때 카드 빨강 강조 + ⚠ icon + flash + 알람
- 하단 AI Events 탭에 누적 (시간/보드/type/label/conf/bbox)
- mock 테스트: `curl http://localhost:9090/api/events/mock?board=Jetson%20Orin%20Nano&label=person`

---

## 아키텍처 / 백엔드

| 영역 | 구현 |
|---|---|
| **그리드 영상** | `capture_stream` (MJPEG 무한 stream parsing) — boards.modes/port 자동 |
| **저비용 보드 (DVR 등)** | `capture_snapshot` (2초 polling) — `snapshot_url` 필드로 분기 |
| **상태 수집** | `collect_status` SSH per board (5초 주기) — CPU/MEM/TEMP/UPTIME |
| **로그 통합** | `collect_logs` SSH `journalctl -u <unit> --since "30 sec ago"` 5초 주기, dedup |
| **fps 실시간** | `/api/fps` 1초 polling (status 3초와 분리) |
| **AI 이벤트** | `POST /api/events` 수신 + `latest_event_per_board` dict |
| **HTTP 서버** | `ThreadingHTTPServer` (multi-client, MJPEG `/stream`, `/cell/<name>`, `/snapshot`) |
| **음성** | Opus/RTP via GStreamer subprocess + SSH supervisor (USB 헤드셋 보드) |

자세한 설계는 [ARCHITECTURE.md](ARCHITECTURE.md) 참고.

---

## 보드 측 코드 (선택)

본 repo는 PC 뷰어 메인. 보드 측 코드는 별도이지만 통합 흐름 참고용 위치:

| 보드 | 역할 | 코드 위치 (보드 측) |
|---|---|---|
| Jetson Orin | YOLOv8-Pose TensorRT + fall detection 로직 + `POST /api/events` | `~/fall_detection.py` (관절 keypoint head_y 미분 + bbox aspect ratio fallback) |
| RPi 5 | Hailo-8L `yolov8s_pose_h8l_pi.hef` + GStreamer hailofilter callback | `~/rpi5-camera-stream/pose_server.py` |
| RPi 3B | DVR (HLS 4h + WebRTC) | `~/rpi-camera-dvr/` (별도 repo `rpi-camera-dvr`) |
| Jetson Nano | 단순 MJPEG 카메라 | `~/stream_server.py` |

---

## 알려진 한계

- **회전 자세 (45도+)**: COCO-Pose 학습 데이터 직립 편향 → 누운 사람 keypoint regression 실패. **bbox aspect ratio fallback** (`bw > bh × 1.4` → FALLEN) 으로 우회. 학술 향상: YOLOv8-OBB, RTMPose, custom fine-tune
- **Small object (화면 1/3 이하)**: 입력 640×640 + feature pyramid 정보 손실. 우회: 카메라 가까이 + ROI crop UI (TBD)
- **RPi 5 영상 송출 stall**: GStreamer `appsink emit-signals + drop=true` 콤보의 시간 지나면 stall (1시간~4분). 우회: snapshot polling + 주기 재시작 (TBD: systemd watchdog)
- **모드 토글 timing**: TensorRT engine warming 5~8초. UI는 즉시 새 URL 시도 → 무한 refused. 우회: SSH 직접 stop/start + 10초 대기

---

## Roadmap

- [ ] systemd watchdog for pose_server.py self-healing (RPi 5 stall fix)
- [ ] PC 측 임계값 slider UI — fall_speed / fallen_ratio / fallen_hold 동적 조정
- [ ] ROI crop overlay — uos-cctv 그리드에서 사용자가 위험구역 그리기 → 보드 inference crop
- [ ] LSTM 후처리 학습 — kinematic + 시계열, false positive 감소
- [ ] Custom YOLOv8-Pose fine-tuning (Le2i + NTU + 자체)
- [ ] AI Events Severity 등급 + 알림 webhook (Telegram, Slack)

---

## License

MIT
