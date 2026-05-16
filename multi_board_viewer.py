"""
Multi Board Camera Streaming Viewer
PC에서 여러 보드의 카메라 스트림을 동시에 모니터링 + 대시보드

Usage:
    python3 multi_board_viewer.py --web
"""

import os
import cv2
import threading
import numpy as np
import time
import json
import argparse
import subprocess
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

# ──── 보드 설정 ────
# lan: 같은 네트워크에서 접속 (빠름)
# tailscale: 외부에서 접속 (어디서든)
BOARDS = {
    "Jetson Orin Nano": {
        "stream_lan": "http://100.77.67.60:8080/stream",
        "stream_tailscale": "http://100.77.67.60:8080/stream",
        "ssh_lan": "jetson-nx@100.77.67.60",
        "ssh_tailscale": "jetson-nx@100.77.67.60",
        "journal_units": ["yolo-stream", "fall-detection"],
        "modes": {
            "yolo": {"service": "yolo-stream", "port": 8080, "label": "YOLOv8 Detection"},
            "fall": {"service": "fall-detection", "port": 8081, "label": "Fall Detection"},
        },
        "current_mode": "fall",
        "audio": {
            "tx_port": 5004,        # 보드 mic → PC: PC가 이 포트로 받음
            "rx_port": 5010,        # PC mic → 보드: 모든 엣지 공통 (옵시디언 노트 계획)
            "alsa_in": "plughw:0,0",
            "alsa_out": "plughw:0,0",
            "label": "USB Headset",
        },
    },
    "Raspberry Pi 3B": {
        "stream_lan": "http://192.168.0.13:8080/stream",
        "stream_tailscale": "http://100.123.127.114:8080/stream",
        "ssh_lan": "rbpi3b@192.168.0.13",
        "ssh_tailscale": "rbpi3b@100.123.127.114",
        "dvr_url_lan": "http://192.168.0.13:8090/player/",
        "dvr_url_tailscale": "http://100.123.127.114:8090/player/",
        # 8080 MJPEG는 DVR 마이그레이션 때 제거됨. 그리드 미리보기는 nginx의 0.5fps snapshot으로.
        "snapshot_url_lan": "http://192.168.0.13:8090/snapshot.jpg",
        "snapshot_url_tailscale": "http://100.123.127.114:8090/snapshot.jpg",
        "journal_units": ["camera-stream", "snapshot-loop", "mediamtx", "nginx"],
    },
    "Jetson Nano": {
        "stream_lan": "http://192.168.0.11:8080/stream",
        "stream_tailscale": "http://100.125.186.100:8080/stream",
        "ssh_lan": "hhj@192.168.0.11",
        "ssh_tailscale": "hhj@100.125.186.100",
        "journal_units": ["camera-stream"],
    },
    "Raspberry Pi 5": {
        "stream_lan": "http://100.83.130.99:8080/stream",
        "stream_tailscale": "http://100.83.130.99:8080/stream",
        "ssh_lan": "hyeonjun@192.168.0.9",
        "ssh_tailscale": "hyeonjun@100.83.130.99",
        # 초기 상태: rpi5-camera-stream.service (rpicam-vid + hailo_yolov8_pose.json 시각화)의 8080 MJPEG를 capture_stream으로 받음.
        # pose_server.py + snapshot polling은 안정성 검증 후 별도로.
        "journal_units": ["rpi5-camera-stream"],
    },
    # Zybo Z7-20: PetaLinux 미설치 상태 → 비활성. Linux 셋업 후 주석 해제.
    # "Zybo Z7-20": {
    #     "stream_lan": "http://192.168.0.14:8080/stream",
    #     "stream_tailscale": "http://192.168.0.14:8080/stream",
    #     "ssh_lan": "root@192.168.0.14",
    #     "ssh_tailscale": "root@192.168.0.14",
    # },
}

def is_lan():
    """LAN에 있는지 자동 감지 (게이트웨이 ping)"""
    try:
        result = subprocess.run(
            ["ping", "-c", "1", "-W", "1", "192.168.0.1"],
            capture_output=True, timeout=3
        )
        return result.returncode == 0
    except Exception:
        return False

USE_LAN = is_lan()


def get_pc_ip_for_board():
    """Orin이 PC로 RTP 보낼 때 쓸 IP. LAN이면 LAN IP, 아니면 Tailscale IP."""
    try:
        out = subprocess.check_output(["tailscale", "ip", "-4"], timeout=2).decode().strip()
        ts_ip = out.splitlines()[0] if out else ""
    except Exception:
        ts_ip = os.environ.get("PC_TAILSCALE_IP", "")  # PC의 Tailscale IP fallback
    if USE_LAN:
        try:
            out = subprocess.check_output(
                ["ip", "-4", "-o", "addr", "show"], timeout=2
            ).decode()
            for line in out.splitlines():
                if "192.168.0." in line:
                    return line.split()[3].split("/")[0]
        except Exception:
            pass
    return ts_ip


PC_IP_FOR_BOARDS = get_pc_ip_for_board()

# 네트워크에 맞게 stream/ssh/dvr_url/snapshot_url 필드 자동 설정
for name, cfg in BOARDS.items():
    suffix = "lan" if USE_LAN else "tailscale"
    cfg["stream"] = cfg.get(f"stream_{suffix}", "")
    cfg["ssh"] = cfg.get(f"ssh_{suffix}", "")
    cfg["dvr_url"] = cfg.get(f"dvr_url_{suffix}", "")
    cfg["snapshot_url"] = cfg.get(f"snapshot_url_{suffix}", "")

# 현재 모드에 맞게 스트림 URL 설정
def get_stream_url(board_name):
    cfg = BOARDS[board_name]
    if "modes" in cfg:
        mode = cfg["current_mode"]
        port = cfg["modes"][mode]["port"]
        host = cfg["ssh"].split("@")[1]
        return f"http://{host}:{port}/stream"
    return cfg["stream"]

CELL_W, CELL_H = 640, 360
frames = {}
lock = threading.Lock()
board_status = {}
status_lock = threading.Lock()
board_fps = {}
fps_lock = threading.Lock()
board_logs = []  # 시간순 merge된 로그 라인 list, 최대 LOG_BUFFER_MAX
LOG_BUFFER_MAX = 500
logs_lock = threading.Lock()
board_events = []  # AI 이벤트 (객체 검출, 추락 감지 등) — 보드가 POST로 보냄
EVENT_BUFFER_MAX = 300
events_lock = threading.Lock()
latest_event_per_board = {}  # name -> 최근 이벤트 dict (EventSnapshot 카드 표시용)

COLORS = [
    (0, 255, 0),
    (0, 200, 255),
    (255, 100, 100),
    (0, 255, 255),
    (255, 0, 255),
]

# ──── SSH 상태 수집 ────
def collect_status(name, ssh_target):
    """SSH로 보드 상태를 주기적으로 수집."""
    while True:
        try:
            cmd = (
                f"ssh -o ConnectTimeout=3 -o StrictHostKeyChecking=no {ssh_target} "
                f"\"cat /proc/loadavg; echo '|||'; free -b; echo '|||'; "
                f"cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null || echo 0; echo '|||'; "
                f"uptime -p 2>/dev/null || uptime; echo '|||'; "
                f"nproc\""
            )
            result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=8)
            if result.returncode == 0:
                parts = result.stdout.split("|||")
                # CPU load
                load_parts = parts[0].strip().split()
                load_1m = float(load_parts[0])

                # Memory
                mem_lines = parts[1].strip().split("\n")
                mem_parts = mem_lines[1].split()
                mem_total = int(mem_parts[1])
                mem_used = int(mem_parts[2])

                # Temperature
                temp_raw = parts[2].strip().split("\n")[0]
                temp_c = int(temp_raw) / 1000.0 if int(temp_raw) > 1000 else float(temp_raw)

                # Uptime
                uptime_str = parts[3].strip()

                # CPU cores
                nproc = int(parts[4].strip())
                cpu_pct = (load_1m / nproc) * 100

                with status_lock:
                    board_status[name] = {
                        "online": True,
                        "cpu_pct": round(min(cpu_pct, 100), 1),
                        "mem_total_gb": round(mem_total / 1e9, 1),
                        "mem_used_gb": round(mem_used / 1e9, 1),
                        "mem_pct": round(mem_used / mem_total * 100, 1),
                        "temp_c": round(temp_c, 1),
                        "uptime": uptime_str,
                        "updated": time.strftime("%H:%M:%S"),
                    }
            else:
                with status_lock:
                    board_status[name] = {"online": False, "updated": time.strftime("%H:%M:%S")}
        except Exception:
            with status_lock:
                board_status[name] = {"online": False, "updated": time.strftime("%H:%M:%S")}
        time.sleep(5)


# ──── 로그 수집 (보드별 journalctl SSH) ────
def collect_logs():
    """주기적으로 모든 보드의 journal_units 로그를 SSH로 가져와 시간순 merge."""
    import re
    last_cursors = {}  # (board, unit) -> 마지막 본 timestamp string

    while True:
        new_lines = []
        for name, cfg in BOARDS.items():
            units = cfg.get("journal_units") or []
            if not units:
                continue
            ssh_target = cfg.get("ssh") or cfg.get("ssh_tailscale") or ""
            if not ssh_target:
                continue
            for unit in units:
                key = (name, unit)
                # 첫 번째는 1분치, 이후는 30초치 (overlap 허용 — dedup은 timestamp+line으로)
                since = "30 seconds ago" if key in last_cursors else "1 minute ago"
                cmd = (
                    f"ssh -o ConnectTimeout=3 -o StrictHostKeyChecking=no -o BatchMode=yes "
                    f"{ssh_target} \"journalctl -u {unit} --no-pager --since '{since}' "
                    f"-o short-iso 2>/dev/null | tail -50\""
                )
                try:
                    result = subprocess.run(cmd, shell=True, capture_output=True,
                                            text=True, timeout=10)
                    if result.returncode != 0:
                        continue
                    for raw in result.stdout.splitlines():
                        line = raw.rstrip()
                        if not line or line.startswith("-- ") or "No entries" in line:
                            continue
                        # short-iso: "2026-05-16T11:39:11+0900 hostname unit[pid]: message"
                        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+\-\d:]+)\s+\S+\s+(.+)$", line)
                        ts = m.group(1) if m else ""
                        msg = m.group(2) if m else line
                        new_lines.append({
                            "ts": ts,
                            "board": name,
                            "unit": unit,
                            "msg": msg,
                            "raw": line,
                        })
                    last_cursors[key] = True
                except Exception:
                    pass

        if new_lines:
            with logs_lock:
                # 기존과 합치고 dedup (raw 키 기준 + 마지막 N개만 유지)
                seen = {ln["raw"] for ln in board_logs}
                for ln in new_lines:
                    if ln["raw"] not in seen:
                        board_logs.append(ln)
                        seen.add(ln["raw"])
                # 시간순 정렬
                board_logs.sort(key=lambda x: x["ts"])
                # 버퍼 cap
                if len(board_logs) > LOG_BUFFER_MAX:
                    del board_logs[:len(board_logs) - LOG_BUFFER_MAX]
        time.sleep(5)


# ──── Snapshot poll 캡처 (저부담 보드 — RPi 3B DVR 박스 등) ────
def capture_snapshot(name, snapshot_url, color):
    """주기 JPEG snapshot을 poll해서 frames[name]에 채움. MJPEG 스트림 못 띄우는 보드용."""
    print(f"[CAP {name}] snapshot-poll mode, url={snapshot_url}", flush=True)
    blank = np.zeros((CELL_H, CELL_W, 3), dtype=np.uint8)
    with lock:
        frames[name] = blank.copy()
    with fps_lock:
        board_fps[name] = 0.5  # snapshot 주기 고정 (0.5fps = 2초 1회)

    while True:
        try:
            with urllib.request.urlopen(snapshot_url, timeout=4) as resp:
                data = resp.read()
            arr = np.frombuffer(data, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is not None:
                if img.shape[1] != CELL_W or img.shape[0] != CELL_H:
                    img = cv2.resize(img, (CELL_W, CELL_H))
                with lock:
                    frames[name] = img
        except Exception as e:
            print(f"[CAP {name}] snapshot fetch failed: {type(e).__name__}: {e}", flush=True)
        time.sleep(2)


# ──── 스트림 캡처 (HTTP MJPEG 직접 파싱) ────
def capture_stream(name, initial_url, color):
    print(f"[CAP {name}] thread started, initial_url={initial_url}", flush=True)
    blank = np.zeros((CELL_H, CELL_W, 3), dtype=np.uint8)
    with lock:
        frames[name] = blank.copy()
    with fps_lock:
        board_fps[name] = 0.0

    while True:
        try:
            url = get_stream_url(name) if name in BOARDS else initial_url
            print(f"[CAP {name}] connecting to {url}", flush=True)
            req = urllib.request.Request(url)
            resp = urllib.request.urlopen(req, timeout=5)
            # socket-level read timeout + TCP keepalive (LTE NAT 끊김 빨리 감지)
            try:
                sock = resp.fp.raw._sock if hasattr(resp.fp, 'raw') else resp.fp._sock
                sock.settimeout(3.0)
                import socket as _s
                sock.setsockopt(_s.SOL_SOCKET, _s.SO_KEEPALIVE, 1)
                if hasattr(_s, 'TCP_KEEPIDLE'):
                    sock.setsockopt(_s.IPPROTO_TCP, _s.TCP_KEEPIDLE, 5)
                    sock.setsockopt(_s.IPPROTO_TCP, _s.TCP_KEEPINTVL, 2)
                    sock.setsockopt(_s.IPPROTO_TCP, _s.TCP_KEEPCNT, 3)
            except Exception:
                pass
            print(f"[CAP {name}] connected, status={resp.status}", flush=True)
            buf = b""
            fps_time = time.monotonic()
            fps_count = 0
            current_fps = 0.0

            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                buf += chunk
                # JPEG SOI/EOI 마커로 프레임 추출
                while True:
                    soi = buf.find(b"\xff\xd8")
                    eoi = buf.find(b"\xff\xd9", soi + 2) if soi >= 0 else -1
                    if soi >= 0 and eoi >= 0:
                        jpg = buf[soi:eoi + 2]
                        buf = buf[eoi + 2:]
                        arr = np.frombuffer(jpg, dtype=np.uint8)
                        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                        if frame is not None:
                            frame = cv2.resize(frame, (CELL_W, CELL_H))
                            fps_count += 1
                            elapsed = time.monotonic() - fps_time
                            if elapsed >= 1.0:
                                current_fps = fps_count / elapsed
                                fps_count = 0
                                fps_time = time.monotonic()
                                with fps_lock:
                                    board_fps[name] = current_fps
                            with lock:
                                frames[name] = frame
                    else:
                        break
            resp.close()
            print(f"[CAP {name}] resp closed cleanly", flush=True)
        except Exception as e:
            import traceback
            print(f"[CAP {name}] EXCEPTION: {type(e).__name__}: {e}", flush=True)
            traceback.print_exc()

        with lock:
            frames[name] = blank.copy()
        with fps_lock:
            board_fps[name] = 0.0
        time.sleep(1)


# ──── 모드 전환 ────
capture_threads = {}

def switch_board_mode(board_name, mode):
    """SSH로 Jetson의 서비스를 전환하고 캡처 스레드를 재시작."""
    cfg = BOARDS.get(board_name)
    if not cfg or "modes" not in cfg:
        return {"ok": False, "error": "Board not found or no modes"}
    if mode not in cfg["modes"]:
        return {"ok": False, "error": f"Unknown mode: {mode}"}
    if mode == cfg["current_mode"]:
        return {"ok": True, "message": "Already in this mode"}

    ssh_target = cfg["ssh"]
    old_mode = cfg["current_mode"]
    old_service = cfg["modes"][old_mode]["service"]
    new_service = cfg["modes"][mode]["service"]

    try:
        # 이전 서비스 중지 + 새 서비스 시작
        cmd = (
            f"ssh -o ConnectTimeout=5 {ssh_target} "
            f"\"echo $BOARD_SUDO_PW | sudo -S bash -c '"
            f"systemctl stop {old_service}; "
            f"sleep 2; "
            f"systemctl start {new_service}"
            f"'\""
        )
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=30)

        # 현재 모드 업데이트
        cfg["current_mode"] = mode
        new_port = cfg["modes"][mode]["port"]
        host = ssh_target.split("@")[1]
        cfg["stream"] = f"http://{host}:{new_port}/stream"

        # 캡처 스레드가 자동으로 새 URL에 재연결됨 (disconnect → reconnect)
        return {"ok": True, "message": f"Switched to {mode}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ──── 오디오 ────
# 모델:
#   엣지 (헤드리스): TX(자기말 송출) + RX(PC말 받기) 모두 뷰어 시작 시 SSH로 always-on
#   PC: 보드별 Listen 토글 (디코드+재생) + 글로벌 Mic 토글 (모든 엣지로 동시 송출)
audio_lock = threading.Lock()
edge_audio = {}      # name -> {"tx_ssh": Popen, "rx_ssh": Popen, "started": str}
pc_listen = {}       # name -> {"proc": Popen, "since": str}
pc_mic_state = {"proc": None, "since": None}
audio_supervisor_running = False


def _start_edge_tx_rx(board_name):
    """엣지에 TX/RX 파이프를 SSH로 띄움. always-on."""
    cfg = BOARDS.get(board_name) or {}
    a = cfg.get("audio") or {}
    if not a:
        return
    ssh_target = cfg["ssh"]
    alsa_in = a.get("alsa_in", "plughw:0,0")
    alsa_out = a.get("alsa_out", "plughw:0,0")
    tx_port = a["tx_port"]
    rx_port = a["rx_port"]

    # 엣지 TX: 자기 mic → PC tx_port
    tx_remote = (
        f"gst-launch-1.0 -q alsasrc device={alsa_in} ! "
        f"audioconvert ! audioresample ! "
        f"opusenc bitrate=32000 inband-fec=true ! "
        f"rtpopuspay pt=96 ! "
        f"udpsink host={PC_IP_FOR_BOARDS} port={tx_port}"
    )
    # 엣지 RX: PC mic 받기 → 자기 spk
    rx_remote = (
        f"gst-launch-1.0 -q udpsrc port={rx_port} "
        f"caps='application/x-rtp,media=audio,encoding-name=OPUS,payload=96,clock-rate=48000' ! "
        f"rtpjitterbuffer latency=60 ! rtpopusdepay ! opusdec plc=true ! "
        f"audioconvert ! audioresample ! "
        f"alsasink device={alsa_out} sync=false"
    )

    def ssh_popen(remote):
        return subprocess.Popen(
            [
                "ssh", "-o", "StrictHostKeyChecking=no",
                "-o", "ConnectTimeout=5",
                "-o", "ServerAliveInterval=20",
                "-o", "ServerAliveCountMax=2",
                ssh_target, remote,
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    tx = ssh_popen(tx_remote)
    rx = ssh_popen(rx_remote)
    edge_audio[board_name] = {
        "tx_ssh": tx, "rx_ssh": rx, "started": time.strftime("%H:%M:%S"),
    }


def _audio_supervisor_loop():
    """엣지 TX/RX 죽으면 재시작. 보드 재부팅/네트워크 끊김 자동 복구."""
    while True:
        try:
            with audio_lock:
                for name, cfg in BOARDS.items():
                    if "audio" not in cfg:
                        continue
                    st = edge_audio.get(name)
                    needs_restart = (
                        st is None
                        or st["tx_ssh"].poll() is not None
                        or st["rx_ssh"].poll() is not None
                    )
                    if needs_restart:
                        # 죽은 거 청소
                        if st:
                            for key in ("tx_ssh", "rx_ssh"):
                                p = st.get(key)
                                if p and p.poll() is None:
                                    try:
                                        p.terminate()
                                    except Exception:
                                        pass
                        _start_edge_tx_rx(name)
        except Exception as e:
            print(f"[audio supervisor] {e}", flush=True)
        time.sleep(8)


def start_audio_supervisor():
    global audio_supervisor_running
    if audio_supervisor_running:
        return
    audio_supervisor_running = True
    t = threading.Thread(target=_audio_supervisor_loop, daemon=True)
    t.start()


def listen_start(board_name):
    """PC측 디코드+재생 ON (해당 보드 음성을 PC 스피커로)."""
    cfg = BOARDS.get(board_name) or {}
    a = cfg.get("audio")
    if not a:
        return {"ok": False, "error": "No audio config"}
    with audio_lock:
        st = pc_listen.get(board_name)
        if st and st["proc"].poll() is None:
            return {"ok": True, "active": True, "message": "Already listening"}
        port = a["tx_port"]
        proc = subprocess.Popen(
            [
                "gst-launch-1.0", "-q",
                "udpsrc", f"port={port}",
                "caps=application/x-rtp,media=audio,encoding-name=OPUS,payload=96,clock-rate=48000",
                "!", "rtpjitterbuffer", "latency=60",
                "!", "rtpopusdepay", "!", "opusdec", "plc=true",
                "!", "audioconvert", "!", "audioresample",
                "!", "autoaudiosink", "sync=false",
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        pc_listen[board_name] = {"proc": proc, "since": time.strftime("%H:%M:%S")}
    return {"ok": True, "active": True}


def listen_stop(board_name):
    with audio_lock:
        st = pc_listen.pop(board_name, None)
        if st:
            p = st["proc"]
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=2)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
    return {"ok": True, "active": False}


def listen_status(board_name):
    st = pc_listen.get(board_name)
    if not st or st["proc"].poll() is not None:
        return {"active": False}
    return {"active": True, "since": st.get("since")}


def pc_mic_start():
    """PC mic → opusenc → tee → 모든 audio 보드의 rx_port로 동시 송출."""
    with audio_lock:
        if pc_mic_state["proc"] and pc_mic_state["proc"].poll() is None:
            return {"ok": True, "active": True, "message": "Already on"}
        targets = []
        for name, cfg in BOARDS.items():
            a = cfg.get("audio")
            if not a:
                continue
            host = cfg["ssh"].split("@")[1]
            targets.append((host, a["rx_port"], name))
        if not targets:
            return {"ok": False, "error": "No audio-capable boards"}

        # 단일 GStreamer 파이프라인: pulsesrc ! ... ! tee name=t  t. ! queue ! rtpopuspay ! udpsink ...
        pipeline = (
            "pulsesrc ! audioconvert ! audioresample ! "
            "opusenc bitrate=32000 inband-fec=true ! tee name=t"
        )
        for host, port, _ in targets:
            pipeline += f" t. ! queue ! rtpopuspay pt=96 ! udpsink host={host} port={port}"

        proc = subprocess.Popen(
            ["gst-launch-1.0", "-q"] + pipeline.split(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        pc_mic_state["proc"] = proc
        pc_mic_state["since"] = time.strftime("%H:%M:%S")
        pc_mic_state["targets"] = [n for _, _, n in targets]
    return {"ok": True, "active": True, "targets": pc_mic_state["targets"]}


def pc_mic_stop():
    with audio_lock:
        p = pc_mic_state.get("proc")
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        pc_mic_state["proc"] = None
        pc_mic_state["since"] = None
    return {"ok": True, "active": False}


def pc_mic_status():
    p = pc_mic_state.get("proc")
    if not p or p.poll() is not None:
        return {"active": False}
    return {
        "active": True,
        "since": pc_mic_state.get("since"),
        "targets": pc_mic_state.get("targets", []),
    }


def edge_audio_status(board_name):
    """엣지 TX/RX 상태 (디버깅용)."""
    st = edge_audio.get(board_name)
    if not st:
        return {"tx_alive": False, "rx_alive": False}
    return {
        "tx_alive": st["tx_ssh"].poll() is None,
        "rx_alive": st["rx_ssh"].poll() is None,
        "started": st.get("started"),
    }


def shutdown_all_audio():
    """뷰어 종료 시 호출."""
    with audio_lock:
        for name, st in list(edge_audio.items()):
            for key in ("tx_ssh", "rx_ssh"):
                p = st.get(key)
                if p and p.poll() is None:
                    try:
                        p.terminate()
                    except Exception:
                        pass
        for name, st in list(pc_listen.items()):
            p = st.get("proc")
            if p and p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        p = pc_mic_state.get("proc")
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass


def build_grid(names):
    n = len(names)
    cols = 2 if n >= 2 else 1
    rows = (n + cols - 1) // cols

    with lock:
        cells = [frames.get(name, np.zeros((CELL_H, CELL_W, 3), dtype=np.uint8)) for name in names]
    while len(cells) < rows * cols:
        cells.append(np.zeros((CELL_H, CELL_W, 3), dtype=np.uint8))

    row_imgs = []
    for r in range(rows):
        row_imgs.append(np.hstack(cells[r * cols:(r + 1) * cols]))
    return np.vstack(row_imgs)


# ──── 웹 서버 (ThreadingHTTPServer = 멀티스레드) ────
latest_grid_jpg = None
grid_lock = threading.Lock()

HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>uos-cctv · Multi Board Viewer</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
html,body{height:100%}
body{
  background:#1e2832;color:#dbe2ea;
  font-family:'Segoe UI','Noto Sans KR',system-ui,sans-serif;
  font-size:13px;overflow:hidden;
}
.app{
  display:grid;
  grid-template-columns:240px 1fr 300px;
  grid-template-rows:44px 1fr 200px;
  grid-template-areas:
    "top top top"
    "left main right"
    "bottom bottom bottom";
  height:100vh;
}
.top{
  grid-area:top;
  background:linear-gradient(180deg,#172029 0%,#1a232d 100%);
  border-bottom:1px solid #0d141a;
  display:flex;align-items:center;padding:0 14px;gap:18px;
}
.brand{font-weight:600;color:#fff;letter-spacing:.5px}
.brand .sep{color:#3b4d5f;margin:0 8px}
.menu{display:flex;gap:2px;color:#8d9caf;font-size:12px;position:relative}
.menu-item{
  position:relative;padding:6px 10px;cursor:pointer;
  border-radius:3px;user-select:none;
}
.menu-item:hover, .menu-item.open{background:#243240;color:#dbe2ea}
.menu-dropdown{
  display:none;position:absolute;top:100%;left:0;margin-top:2px;
  min-width:200px;background:#1f2a36;border:1px solid #3b4d5f;
  border-radius:3px;box-shadow:0 4px 16px rgba(0,0,0,.4);
  z-index:1000;padding:4px 0;
}
.menu-item.open .menu-dropdown{display:block}
.menu-dd-item{
  padding:7px 14px;color:#dbe2ea;font-size:12px;cursor:pointer;
  display:flex;align-items:center;justify-content:space-between;gap:14px;
}
.menu-dd-item:hover{background:#2f3e4f}
.menu-dd-item.disabled{color:#5b6877;cursor:default}
.menu-dd-item.disabled:hover{background:transparent}
.menu-dd-item .kbd{color:#7d8d9f;font-size:10px;font-family:monospace}
.menu-dd-sep{height:1px;background:#0d141a;margin:4px 0}
.spacer{flex:1}
.actions{display:flex;gap:8px}
.btn{
  background:#2b3a4a;color:#dbe2ea;border:1px solid #3b4d5f;
  padding:5px 12px;border-radius:3px;cursor:pointer;font-size:12px;
}
.btn:hover{background:#34465a}
.btn.danger{background:#c63a3a;border-color:#c63a3a;color:#fff}

.left{
  grid-area:left;background:#1a232c;border-right:1px solid #0d141a;
  display:flex;flex-direction:column;min-height:0;
}
.panel-title{
  padding:10px 14px;font-size:11px;letter-spacing:.8px;
  color:#7d8d9f;text-transform:uppercase;border-bottom:1px solid #0d141a;
  display:flex;justify-content:space-between;align-items:center;
}
.panel-title .count{color:#5eb1ff;font-weight:600;text-transform:none;letter-spacing:0}
.tabs{display:flex;border-bottom:1px solid #0d141a;background:#172029}
.tab{flex:1;padding:7px 0;text-align:center;color:#7d8d9f;font-size:12px;cursor:pointer;border-bottom:2px solid transparent}
.tab.active{color:#dbe2ea;border-bottom-color:#1f6feb}
.search{padding:8px 10px}
.search input{
  width:100%;background:#0f161d;color:#dbe2ea;border:1px solid #2a3744;
  padding:6px 8px;border-radius:2px;font-size:12px;outline:none;
}
.cam-list{flex:1;overflow-y:auto;padding:4px 0;min-height:0}
.cam-group{user-select:none}
.cam-group-head{
  display:flex;align-items:center;gap:6px;padding:6px 14px;
  color:#7d8d9f;font-size:11px;text-transform:uppercase;letter-spacing:.6px;
  cursor:pointer;background:#172029;border-top:1px solid #0d141a;
}
.cam-group-head:first-child{border-top:none}
.cam-group-head .caret{display:inline-block;width:10px;transition:transform .15s;color:#5eb1ff}
.cam-group.collapsed .caret{transform:rotate(-90deg)}
.cam-group.collapsed .cam-group-body{display:none}
.cam-group-head .gname{flex:1;color:#9aa8b8}
.cam-group-head .gcount{color:#5eb1ff;font-weight:600;font-size:11px;letter-spacing:0}
.cam-item{
  display:flex;align-items:center;gap:8px;padding:6px 14px 6px 24px;cursor:pointer;
  border-left:3px solid transparent;
}
.cam-item:hover{background:#222e3a}
.cam-item.active{background:#243a52;border-left-color:#1f6feb}
.cam-item .name{flex:1;color:#dbe2ea;font-size:12px}
.cam-item .tags{display:flex;gap:4px;flex-shrink:0}
.cam-item .tag{
  font-size:9px;letter-spacing:.4px;font-weight:600;
  padding:1px 5px;border-radius:2px;text-transform:uppercase;
}
.cam-item .tag.dvr{background:rgba(94,177,255,.15);color:#5eb1ff;border:1px solid rgba(94,177,255,.35)}
.cam-item .tag.ai{background:rgba(34,197,94,.15);color:#5ed68a;border:1px solid rgba(34,197,94,.35)}
.dot{width:8px;height:8px;border-radius:50%;flex-shrink:0;display:inline-block}
.dot.on{background:#22c55e;box-shadow:0 0 4px rgba(34,197,94,.5)}
.dot.off{background:#ef4444}
.layout-list{border-top:1px solid #0d141a;padding:8px 14px;color:#7d8d9f;font-size:11px;letter-spacing:.5px}

.main{grid-area:main;background:#0d1419;padding:6px;overflow:hidden;min-height:0}
.main-grid{display:grid;height:100%;grid-template-columns:3fr 1fr;gap:4px}
.cell{
  background:#000;border:1px solid #243240;position:relative;overflow:hidden;
  display:flex;align-items:center;justify-content:center;cursor:pointer;
}
.cell img{width:100%;height:100%;object-fit:contain;display:block;background:#000}
@font-face{
  font-family:'Galmuri11';
  src:url('https://cdn.jsdelivr.net/gh/quiple/galmuri/dist/Galmuri11.woff2') format('woff2');
  font-display:swap;
}
.cell .caption{
  position:absolute;left:8px;top:6px;
  background:rgba(0,0,0,0.65);color:#dbe2ea;
  font-family:'Galmuri11',monospace;
  font-size:14px;padding:3px 10px;border-radius:2px;
  pointer-events:none;letter-spacing:0;
  display:inline-flex;align-items:center;gap:8px;
}
.cell .caption .live-dot{
  display:inline-block;width:6px;height:6px;border-radius:50%;
  background:#ef4444;flex-shrink:0;
  animation:livePulse 1.5s infinite;
}
.cell .caption .fps{
  color:#9aa8b8;
  font-family:'Galmuri11',monospace;
  font-size:13px;
  padding-left:8px;border-left:1px solid #2f3e4f;
}
.cell .caption .fps:empty{display:none}
@keyframes livePulse{0%,100%{opacity:1}50%{opacity:.3}}
.main-side{display:grid;grid-template-rows:repeat(var(--side-count,3),1fr);gap:4px}

.right{
  grid-area:right;background:#1a232c;border-left:1px solid #0d141a;
  display:flex;flex-direction:column;min-height:0;
}
.event-list{flex:1;overflow-y:auto;padding:6px 10px;min-height:0}
.event-card{
  background:#243240;border:1px solid #2f3e4f;border-radius:3px;
  padding:10px;margin-bottom:8px;cursor:pointer;transition:border-color .15s;
}
.event-card:hover{border-color:#1f6feb}
.event-card.active{border-color:#1f6feb;background:#27374a}
.ev-title{display:flex;align-items:center;gap:6px;font-size:12px;color:#dbe2ea;font-weight:500}
.ev-meta{color:#7d8d9f;font-size:10px;margin-top:3px}
.ev-stats{display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px;margin-top:8px}
.ev-stats > div{background:#1a232c;padding:4px 6px;border-radius:2px}
.ev-stats .s-label{color:#6b7c8e;display:block;font-size:9px;letter-spacing:.5px}
.ev-stats .s-value{color:#dbe2ea;font-weight:600;font-size:11px}
.ev-latest{
  margin-top:8px;padding:6px 8px;background:#1a232c;border-radius:2px;
  border-left:2px solid #5eb1ff;font-size:10px;color:#9aa8b8;
  display:flex;align-items:center;gap:6px;
}
.ev-latest .icon{font-size:11px;flex-shrink:0}
.ev-latest .lbl{color:#dbe2ea;font-weight:600}
.ev-latest .conf{color:#5ed68a}
.ev-latest .ago{color:#6b7c8e;margin-left:auto;font-size:9px}
.ev-latest.flash{animation:evFlash 1.2s ease-out 1}
@keyframes evFlash{0%{background:#1f6feb;color:#fff}100%{background:#1a232c}}
/* type=fall 강조 */
.ev-latest.fall{
  background:#3a1418;border-left-color:#ef4444;color:#ffb4b4;
  border:1px solid #c63a3a;padding:8px 10px;font-size:11px;
}
.ev-latest.fall .icon{font-size:14px;color:#fff}
.ev-latest.fall .lbl{color:#fff;text-transform:uppercase;letter-spacing:.5px}
.ev-latest.fall .conf{color:#ffd24a}
.ev-latest.fall.flash{animation:fallFlash 1.5s ease-out 3}
@keyframes fallFlash{
  0%,100%{background:#c63a3a;color:#fff;box-shadow:0 0 12px rgba(198,58,58,.8)}
  50%{background:#3a1418;color:#ffb4b4;box-shadow:0 0 0 rgba(198,58,58,0)}
}
.event-card.fall-alert{border-color:#c63a3a;background:#2a1418}
.event-card.fall-alert h3,.event-card.fall-alert .ev-title{color:#ffb4b4}
.mode-toggle{
  display:flex;margin-top:8px;border:1px solid #2f3e4f;
  border-radius:3px;overflow:hidden;
}
.mode-btn{
  flex:1;background:transparent;color:#7d8d9f;border:none;
  padding:5px 6px;font-size:10px;cursor:pointer;
  border-right:1px solid #2f3e4f;letter-spacing:.3px;
  transition:background .15s,color .15s;
}
.mode-btn:last-child{border-right:none}
.mode-btn:hover{background:#2f3e4f;color:#dbe2ea}
.mode-btn.active{background:#1f6feb;color:#fff;font-weight:600}

.bottom{
  grid-area:bottom;background:#1a232c;border-top:1px solid #0d141a;
  display:flex;flex-direction:column;min-height:0;
}
.bottom-head{display:flex;border-bottom:1px solid #0d141a;background:#172029}
.b-tab{padding:8px 16px;color:#7d8d9f;font-size:12px;cursor:pointer;border-bottom:2px solid transparent}
.b-tab:hover{color:#dbe2ea}
.b-tab.active{color:#dbe2ea;border-bottom-color:#1f6feb}
.b-tab .badge{margin-left:6px;background:#2f3e4f;color:#9aa8b8;font-size:9px;
  padding:1px 5px;border-radius:8px;letter-spacing:0;font-weight:600;vertical-align:middle}
.bottom-pane{flex:1;overflow:auto;min-height:0;display:none}
.bottom-pane.active{display:flex;flex-direction:column}
.evt-table-wrap{flex:1;overflow:auto;min-height:0}
.log-toolbar{display:flex;gap:8px;align-items:center;padding:6px 12px;
  background:#172029;border-bottom:1px solid #0d141a;font-size:11px;color:#7d8d9f}
.log-toolbar select, .log-toolbar input[type=text]{
  background:#0f161d;color:#dbe2ea;border:1px solid #2a3744;
  padding:3px 6px;border-radius:2px;font-size:11px;outline:none;
}
.log-toolbar label{display:flex;align-items:center;gap:4px;cursor:pointer}
.log-toolbar .pause-btn{
  background:#2b3a4a;color:#dbe2ea;border:1px solid #3b4d5f;
  padding:3px 10px;border-radius:2px;cursor:pointer;font-size:11px;
}
.log-toolbar .pause-btn.paused{background:#c63a3a;border-color:#c63a3a;color:#fff}
.log-body{flex:1;overflow:auto;padding:6px 0;font-family:'Galmuri11',ui-monospace,monospace;
  font-size:12px;background:#0d1419;line-height:1.45;min-height:0}
.log-line{padding:1px 12px;display:flex;gap:8px;white-space:nowrap}
.log-line:hover{background:#172029}
.log-line .l-ts{color:#5b6877;flex-shrink:0;font-size:11px}
.log-line .l-board{flex-shrink:0;font-size:11px;min-width:140px;font-weight:600}
.log-line .l-unit{color:#7d8d9f;flex-shrink:0;font-size:11px;min-width:130px}
.log-line .l-msg{color:#dbe2ea;overflow:hidden;text-overflow:ellipsis;flex:1}
.log-line.brd-orin .l-board{color:#5ed68a}
.log-line.brd-rpi3b .l-board{color:#5eb1ff}
.log-line.brd-nano .l-board{color:#c084ff}
.log-line.brd-rpi5 .l-board{color:#f5a524}
.log-empty{padding:30px;text-align:center;color:#5b6877;font-size:12px}
table.evt-table{width:100%;border-collapse:collapse;font-size:11px}
table.evt-table th{
  background:#1f2a36;color:#7d8d9f;font-weight:500;text-align:left;
  padding:7px 12px;border-bottom:1px solid #0d141a;
  text-transform:uppercase;letter-spacing:.5px;position:sticky;top:0;
}
table.evt-table td{padding:7px 12px;border-bottom:1px solid #1f2a36;color:#dbe2ea;white-space:nowrap}
table.evt-table tr{cursor:pointer}
table.evt-table tr:hover td{background:#222e3a}
.bar{display:inline-block;width:60px;height:6px;background:#2a3744;border-radius:3px;vertical-align:middle;overflow:hidden;margin-left:6px}
.bar > div{height:100%;background:#1f6feb;transition:width .4s}
.bar.mem > div{background:#f59e0b}
.bar.temp > div{background:#22c55e}
.bar.temp.warn > div{background:#f59e0b}
.bar.temp.hot > div{background:#ef4444}
.muted{color:#7d8d9f}

#bigModal{display:none;position:fixed;inset:0;background:#000;z-index:9999;cursor:pointer}
#bigModal.show{display:block}
#bigModal img{position:absolute;inset:0;margin:auto;width:100%;height:100%;object-fit:contain}
#bigModal .hint{position:absolute;left:50%;bottom:12px;transform:translateX(-50%);color:#bbb;font-size:11px;background:rgba(0,0,0,.55);padding:4px 12px;border-radius:3px}

::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-track{background:#172029}
::-webkit-scrollbar-thumb{background:#2f3e4f;border-radius:4px}
::-webkit-scrollbar-thumb:hover{background:#3d5067}
</style>
</head>
<body>
<div class="app">
  <div class="top">
    <div class="brand">uos-cctv<span class="sep">·</span>Multi Board Viewer</div>
    <div class="menu">
      <div class="menu-item" data-menu="system">System
        <div class="menu-dropdown">
          <div class="menu-dd-item" onclick="menuAction('logs')">Show Logs <span class="kbd">C2</span></div>
          <div class="menu-dd-item disabled">Certificate Settings</div>
          <div class="menu-dd-sep"></div>
          <div class="menu-dd-item" onclick="menuAction('about')">About uos-cctv</div>
        </div>
      </div>
      <div class="menu-item" data-menu="view">View
        <div class="menu-dropdown">
          <div class="menu-dd-item" onclick="menuAction('layout-main-side')">Layout: 1 Main + Side ✓</div>
          <div class="menu-dd-item disabled">Layout: 2×2 Grid</div>
          <div class="menu-dd-item disabled">Layout: Single</div>
          <div class="menu-dd-sep"></div>
          <div class="menu-dd-item" onclick="toggleFs()">Fullscreen</div>
        </div>
      </div>
      <div class="menu-item" data-menu="config">Configuration
        <div class="menu-dropdown">
          <div class="menu-dd-item" onclick="menuAction('backup')">Backup... <span class="kbd">C3</span></div>
          <div class="menu-dd-item" onclick="menuAction('restore')">Restore... <span class="kbd">C3</span></div>
          <div class="menu-dd-sep"></div>
          <div class="menu-dd-item disabled">Project Settings</div>
        </div>
      </div>
    </div>
    <div class="spacer"></div>
    <div class="actions">
      <button id="micBtn" class="btn" onclick="togglePcMic()">🎤 Mic OFF</button>
      <button id="fsBtn" class="btn" onclick="toggleFs()">⛶ Fullscreen</button>
    </div>
  </div>

  <div class="left">
    <div class="panel-title"><span>Camera List</span><span class="count" id="camCount">0</span></div>
    <div class="tabs">
      <div class="tab active" data-filter="all">All</div>
      <div class="tab" data-filter="online">Online</div>
      <div class="tab" data-filter="offline">Offline</div>
    </div>
    <div class="search"><input id="camSearch" placeholder="Search for camera..."></div>
    <div class="cam-list" id="camList"></div>
    <div class="layout-list">LAYOUT &middot; 1 main + side</div>
  </div>

  <div class="main">
    <div class="main-grid">
      <div class="cell" id="cellMain" onclick="openBig(currentMain)">
        <img id="mainImg" src="">
        <div class="caption"><span class="live-dot"></span><span id="mainCap">-</span><span class="fps" id="mainFps"></span></div>
      </div>
      <div class="main-side" id="sideCells"></div>
    </div>
  </div>

  <div class="right">
    <div class="panel-title"><span>Event Snapshot</span></div>
    <div class="event-list" id="eventList"></div>
  </div>

  <div class="bottom">
    <div class="bottom-head">
      <div class="b-tab active" data-bottom-tab="events">Events</div>
      <div class="b-tab" data-bottom-tab="logs">Logs<span class="badge" id="logBadge">0</span></div>
      <div class="b-tab" data-bottom-tab="ai">AI Events<span class="badge" id="aiBadge">0</span></div>
    </div>
    <div id="pane-events" class="bottom-pane active">
      <div class="evt-table-wrap">
        <table class="evt-table">
          <thead><tr>
            <th>Device name</th><th>Status</th><th>Stream</th>
            <th>CPU</th><th>Memory</th><th>Temp</th><th>Uptime</th><th>Updated</th>
          </tr></thead>
          <tbody id="evtBody"></tbody>
        </table>
      </div>
    </div>
    <div id="pane-ai" class="bottom-pane">
      <div class="log-toolbar">
        <span>Filter</span>
        <select id="aiBoardFilter"><option value="">All boards</option></select>
        <select id="aiLabelFilter"><option value="">All labels</option></select>
        <span style="flex:1"></span>
        <button class="pause-btn" onclick="emitMockEvent()">＋ Mock</button>
        <button class="pause-btn" onclick="clearAiEvents()">✕ Clear</button>
      </div>
      <div class="evt-table-wrap">
        <table class="evt-table">
          <thead><tr>
            <th>Time</th><th>Board</th><th>Type</th><th>Label</th><th>Confidence</th><th>BBox</th>
          </tr></thead>
          <tbody id="aiBody"><tr><td colspan="6" class="log-empty">No AI events yet. Boards push to POST /api/events.</td></tr></tbody>
        </table>
      </div>
    </div>
    <div id="pane-logs" class="bottom-pane">
      <div class="log-toolbar">
        <span>Filter</span>
        <select id="logBoardFilter">
          <option value="">All boards</option>
        </select>
        <select id="logUnitFilter">
          <option value="">All units</option>
        </select>
        <input type="text" id="logSearch" placeholder="search..." style="flex:1;max-width:200px">
        <span style="flex:1"></span>
        <button class="pause-btn" id="logPauseBtn" onclick="toggleLogPause()">⏸ Pause</button>
        <button class="pause-btn" onclick="clearLogs()">✕ Clear</button>
      </div>
      <div class="log-body" id="logBody"><div class="log-empty">Waiting for logs from boards...</div></div>
    </div>
  </div>
</div>

<div id="bigModal" onclick="closeBig()">
  <img id="bigImg" src="">
  <div class="hint">click anywhere or press Esc to close</div>
</div>

<script>
const BOARDS = __BOARDS_JSON__;
const STREAMS = __STREAMS_JSON__;
const DVR_URLS = __DVR_URLS_JSON__;
let currentMain = BOARDS[0];
let currentFilter = 'all';
let lastStatus = {};
const cellSrc = {};

function cellUrl(name){
  if (!cellSrc[name]) cellSrc[name] = '/cell/' + encodeURIComponent(name);
  return cellSrc[name];
}

function tempBarClass(t){
  if (t == null) return 'temp';
  if (t < 50) return 'temp';
  if (t < 70) return 'temp warn';
  return 'temp hot';
}

function buildLayout(){
  const sides = BOARDS.filter(n => n !== currentMain);
  const sideEl = document.getElementById('sideCells');
  sideEl.style.setProperty('--side-count', String(Math.max(sides.length,1)));
  sideEl.innerHTML = '';
  sides.forEach(name => {
    const div = document.createElement('div');
    div.className = 'cell';
    div.onclick = () => setMain(name);
    div.innerHTML = '<img src="'+cellUrl(name)+'"><div class="caption"><span class="live-dot"></span>'+name+'<span class="fps" data-cap-fps="'+name+'"></span></div>';
    sideEl.appendChild(div);
  });
  document.getElementById('mainImg').src = cellUrl(currentMain);
  document.getElementById('mainCap').textContent = currentMain;
}

function setMain(name){
  if (name === currentMain) return;
  currentMain = name;
  buildLayout();
  refreshCamList();
  refreshEventPanel();
}

const lastEventTsByBoard = {};       // 카드 flash animation 트리거용
let fallAlarmEnabled = true;
let fallAlarmCtx = null;
function playFallAlarm(){
  try {
    if (!fallAlarmCtx) fallAlarmCtx = new (window.AudioContext || window.webkitAudioContext)();
    const ctx = fallAlarmCtx;
    const now = ctx.currentTime;
    // 2-tone alarm (sweep)
    [0, 0.25, 0.5].forEach(t => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'square';
      osc.frequency.setValueAtTime(880, now + t);
      osc.frequency.exponentialRampToValueAtTime(440, now + t + 0.2);
      gain.gain.setValueAtTime(0.001, now + t);
      gain.gain.exponentialRampToValueAtTime(0.18, now + t + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + t + 0.2);
      osc.connect(gain); gain.connect(ctx.destination);
      osc.start(now + t); osc.stop(now + t + 0.22);
    });
  } catch(e){ console.warn('alarm:', e); }
}
function fmtAgo(tsStr){
  try {
    const t = new Date(tsStr.replace(/(\+|-)\d{4}$/, '')).getTime();
    const sec = Math.max(0, Math.round((Date.now() - t) / 1000));
    if (sec < 60) return sec + 's ago';
    if (sec < 3600) return Math.round(sec/60) + 'm ago';
    return Math.round(sec/3600) + 'h ago';
  } catch(e){ return ''; }
}
const collapsedGroups = new Set();   // 어떤 그룹이 collapsed인지 (사용자 클릭으로 토글)
function refreshCamList(){
  const q = (document.getElementById('camSearch').value || '').toLowerCase();
  const list = document.getElementById('camList');
  list.innerHTML = '';

  // 필터 + 검색 통과한 보드들
  const visible = BOARDS.filter(name => {
    if (q && !name.toLowerCase().includes(q)) return false;
    const s = lastStatus[name] || {};
    const online = !!s.online;
    if (currentFilter === 'online' && !online) return false;
    if (currentFilter === 'offline' && online) return false;
    return true;
  });

  // 상태별 그룹화
  const liveBoards = visible.filter(n => (lastStatus[n] || {}).online);
  const offBoards = visible.filter(n => !(lastStatus[n] || {}).online);

  function renderGroup(key, label, boards){
    if (boards.length === 0 && currentFilter !== 'all') return;  // 빈 그룹은 필터일 때만 숨김
    if (boards.length === 0) return;
    const group = document.createElement('div');
    group.className = 'cam-group' + (collapsedGroups.has(key) ? ' collapsed' : '');
    const head = document.createElement('div');
    head.className = 'cam-group-head';
    head.innerHTML = '<span class="caret">▾</span><span class="gname">'+label+'</span><span class="gcount">'+boards.length+'</span>';
    head.onclick = () => {
      if (collapsedGroups.has(key)) collapsedGroups.delete(key); else collapsedGroups.add(key);
      refreshCamList();
    };
    const body = document.createElement('div');
    body.className = 'cam-group-body';
    boards.forEach(name => {
      const s = lastStatus[name] || {};
      const online = !!s.online;
      const dotCls = online ? 'on' : 'off';
      const tags = [];
      if (DVR_URLS[name]) tags.push('<span class="tag dvr">DVR</span>');
      if (s.modes && Object.keys(s.modes).length > 0) tags.push('<span class="tag ai">AI</span>');
      const tagHtml = tags.length ? '<span class="tags">'+tags.join('')+'</span>' : '';
      const item = document.createElement('div');
      item.className = 'cam-item' + (name === currentMain ? ' active' : '');
      item.innerHTML = '<span class="dot '+dotCls+'"></span><span class="name">'+name+'</span>'+tagHtml;
      item.onclick = () => setMain(name);
      item.ondblclick = () => { if (DVR_URLS[name]) window.open(DVR_URLS[name], '_blank', 'noopener'); };
      body.appendChild(item);
    });
    group.appendChild(head);
    group.appendChild(body);
    list.appendChild(group);
  }

  renderGroup('live', 'Live', liveBoards);
  renderGroup('off', 'Offline', offBoards);

  document.getElementById('camCount').textContent = visible.length + '/' + BOARDS.length;
}

function refreshEventPanel(){
  const el = document.getElementById('eventList');
  el.innerHTML = '';
  BOARDS.forEach(name => {
    const s = lastStatus[name] || {};
    const online = !!s.online;
    const dotCls = online ? 'on' : 'off';
    const cpu = online ? s.cpu_pct + '%' : '—';
    const temp = online ? s.temp_c + '°C' : '—';
    const mem = online ? s.mem_pct + '%' : '—';
    let modeToggle = '';
    const escAttr = (s) => String(s).replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;');
    if (s.modes && Object.keys(s.modes).length > 0) {
      const cur = s.current_mode;
      const btns = Object.entries(s.modes).map(([key, info]) => {
        const active = key === cur ? ' active' : '';
        const label = escAttr(info.label || key);
        return '<button class="mode-btn'+active+'" data-mode-board="'+escAttr(name)+'" data-mode-key="'+escAttr(key)+'" onclick="event.stopPropagation(); switchMode(this.dataset.modeBoard, this.dataset.modeKey)">'+label+'</button>';
      }).join('');
      modeToggle = '<div class="mode-toggle">'+btns+'</div>';
    }
    // 최근 AI 이벤트 라벨
    let latestEv = '';
    let isFall = false;
    const ev = s.latest_event;
    if (ev){
      const ago = fmtAgo(ev.ts);
      const conf = ev.confidence != null ? ' <span class="conf">'+(ev.confidence*100).toFixed(0)+'%</span>' : '';
      isFall = (ev.type === 'fall');
      const icon = isFall ? '⚠' : '🎯';
      const isNew = (lastEventTsByBoard[name] !== ev.ts);
      lastEventTsByBoard[name] = ev.ts;
      // fall 이벤트는 새로 들어왔을 때 사운드 알람
      if (isFall && isNew && fallAlarmEnabled){
        playFallAlarm();
      }
      const cls = 'ev-latest' + (isFall?' fall':'') + (isNew?' flash':'');
      latestEv = '<div class="'+cls+'">'
        + '<span class="icon">'+icon+'</span>'
        + '<span class="lbl">'+escAttr(ev.label || ev.type || '')+'</span>'
        + conf
        + '<span class="ago">'+escAttr(ago)+'</span>'
        + '</div>';
    }
    const card = document.createElement('div');
    card.className = 'event-card' + (name === currentMain ? ' active' : '') + (isFall ? ' fall-alert' : '');
    card.onclick = () => setMain(name);
    card.innerHTML =
      '<div class="ev-title"><span class="dot '+dotCls+'"></span>'+name+'</div>'
      + '<div class="ev-meta">'+(online?'Live':'Disconnected')+' · '+(s.updated||'—')+'</div>'
      + '<div class="ev-stats">'
      +   '<div><span class="s-label">CPU</span><span class="s-value">'+cpu+'</span></div>'
      +   '<div><span class="s-label">MEM</span><span class="s-value">'+mem+'</span></div>'
      +   '<div><span class="s-label">TEMP</span><span class="s-value">'+temp+'</span></div>'
      + '</div>'
      + latestEv
      + modeToggle;
    el.appendChild(card);
  });
}

function switchMode(board, mode){
  fetch('/api/switch?board='+encodeURIComponent(board)+'&mode='+encodeURIComponent(mode))
    .then(r=>r.json())
    .then(d=>{
      if (!d.ok) alert('Mode switch failed: '+(d.error||''));
      setTimeout(fetchStatus, 400);
    })
    .catch(e=>alert('Error: '+e));
}

function refreshTable(){
  const tb = document.getElementById('evtBody');
  tb.innerHTML = '';
  BOARDS.forEach(name => {
    const s = lastStatus[name] || {};
    const online = !!s.online;
    const dotCls = online ? 'on' : 'off';
    const status = online ? 'Live' : 'Disconnected';
    const cpu = online ? s.cpu_pct : 0;
    const mem = online ? s.mem_pct : 0;
    const memUsed = online ? (s.mem_used_gb+'/'+s.mem_total_gb+'GB') : '—';
    const temp = online ? s.temp_c : null;
    const tempPct = temp == null ? 0 : Math.min(100, temp);
    const uptime = online ? s.uptime : '—';
    const stream = (STREAMS[name] || '').replace(/^[a-z]+:\/\//,'').split('/')[0] || '—';
    const tr = document.createElement('tr');
    tr.onclick = () => setMain(name);
    tr.innerHTML =
      '<td><span class="dot '+dotCls+'" style="margin-right:6px"></span>'+name+'</td>'
      + '<td>'+status+'</td>'
      + '<td class="muted">'+stream+'</td>'
      + '<td>'+(online?cpu+'%':'—')+' <span class="bar"><div style="width:'+cpu+'%"></div></span></td>'
      + '<td>'+memUsed+' <span class="bar mem"><div style="width:'+mem+'%"></div></span></td>'
      + '<td>'+(online?temp+'°C':'—')+' <span class="bar '+tempBarClass(temp)+'"><div style="width:'+tempPct+'%"></div></span></td>'
      + '<td>'+uptime+'</td>'
      + '<td class="muted">'+(s.updated||'—')+'</td>';
    tb.appendChild(tr);
  });
}

function fetchStatus(){
  fetch('/api/status').then(r=>r.json()).then(data=>{
    const mic = data._pc_mic || {};
    const btn = document.getElementById('micBtn');
    if (mic.active){
      btn.textContent = '🎤 Mic ON → ' + (mic.targets||[]).length;
      btn.classList.add('danger');
    } else {
      btn.textContent = '🎤 Mic OFF';
      btn.classList.remove('danger');
    }
    delete data._pc_mic;
    lastStatus = data;
    refreshCamList();
    refreshEventPanel();
    refreshTable();
    refreshCaptions();
  }).catch(()=>{});
}

function fmtFps(f){
  if (f == null || isNaN(f) || f <= 0) return '';
  return f.toFixed(1) + ' fps';
}
let liveFps = {};
function refreshCaptions(){
  const mEl = document.getElementById('mainFps');
  if (mEl) mEl.textContent = fmtFps(liveFps[currentMain]);
  document.querySelectorAll('[data-cap-fps]').forEach(el => {
    el.textContent = fmtFps(liveFps[el.dataset.capFps]);
  });
}
function pollFps(){
  fetch('/api/fps').then(r=>r.json()).then(data=>{
    liveFps = data;
    refreshCaptions();
  }).catch(()=>{});
}

// ──── Logs (C2) ────
let logsPaused = false;
let lastLogCount = 0;
let logSeenViewedCount = 0;   // 사용자가 마지막으로 본 시점의 라인 수
const BOARD_CLS = {
  'Jetson Orin Nano': 'brd-orin',
  'Raspberry Pi 3B':  'brd-rpi3b',
  'Jetson Nano':      'brd-nano',
  'Raspberry Pi 5':   'brd-rpi5',
};
function escapeHtml(s){
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}
function fmtTs(ts){
  // "2026-05-16T11:39:11+0900" -> "11:39:11"
  const m = String(ts).match(/T(\d{2}:\d{2}:\d{2})/);
  return m ? m[1] : ts;
}
function renderLogs(lines){
  const body = document.getElementById('logBody');
  const boardF = document.getElementById('logBoardFilter').value;
  const unitF  = document.getElementById('logUnitFilter').value;
  const q = (document.getElementById('logSearch').value || '').toLowerCase();
  const filtered = lines.filter(ln => {
    if (boardF && ln.board !== boardF) return false;
    if (unitF && ln.unit !== unitF) return false;
    if (q && !ln.msg.toLowerCase().includes(q) && !ln.unit.toLowerCase().includes(q)) return false;
    return true;
  });
  if (filtered.length === 0){
    body.innerHTML = '<div class="log-empty">No log entries match the current filter.</div>';
    return;
  }
  const wasNearBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 60;
  body.innerHTML = filtered.map(ln => {
    const cls = BOARD_CLS[ln.board] || '';
    return '<div class="log-line '+cls+'">'
      + '<span class="l-ts">'+escapeHtml(fmtTs(ln.ts))+'</span>'
      + '<span class="l-board">'+escapeHtml(ln.board)+'</span>'
      + '<span class="l-unit">'+escapeHtml(ln.unit)+'</span>'
      + '<span class="l-msg">'+escapeHtml(ln.msg)+'</span>'
      + '</div>';
  }).join('');
  if (wasNearBottom) body.scrollTop = body.scrollHeight;
}
let lastLogs = [];
function pollLogs(){
  if (logsPaused) return;
  fetch('/api/logs').then(r=>r.json()).then(lines=>{
    lastLogs = lines;
    // 필터 옵션 채우기 (한 번만)
    const boardSel = document.getElementById('logBoardFilter');
    const unitSel = document.getElementById('logUnitFilter');
    const boards = Array.from(new Set(lines.map(l => l.board))).sort();
    const units = Array.from(new Set(lines.map(l => l.unit))).sort();
    if (boardSel.options.length - 1 !== boards.length){
      boardSel.innerHTML = '<option value="">All boards</option>' + boards.map(b=>'<option>'+escapeHtml(b)+'</option>').join('');
    }
    if (unitSel.options.length - 1 !== units.length){
      unitSel.innerHTML = '<option value="">All units</option>' + units.map(u=>'<option>'+escapeHtml(u)+'</option>').join('');
    }
    renderLogs(lines);
    // 뱃지: Logs 탭이 비활성일 때 새 라인 카운트 표시
    const logsTabActive = document.querySelector('.b-tab[data-bottom-tab="logs"]').classList.contains('active');
    if (!logsTabActive){
      const delta = lines.length - logSeenViewedCount;
      const badge = document.getElementById('logBadge');
      if (delta > 0){ badge.textContent = delta > 99 ? '99+' : delta; badge.style.background = '#1f6feb'; badge.style.color = '#fff'; }
      else { badge.textContent = '0'; badge.style.background = '#2f3e4f'; badge.style.color = '#9aa8b8'; }
    } else {
      logSeenViewedCount = lines.length;
      const badge = document.getElementById('logBadge');
      badge.textContent = '0'; badge.style.background = '#2f3e4f'; badge.style.color = '#9aa8b8';
    }
  }).catch(()=>{});
}
function toggleLogPause(){
  logsPaused = !logsPaused;
  const btn = document.getElementById('logPauseBtn');
  if (logsPaused){ btn.textContent = '▶ Resume'; btn.classList.add('paused'); }
  else { btn.textContent = '⏸ Pause'; btn.classList.remove('paused'); pollLogs(); }
}
function clearLogs(){
  lastLogs = [];
  document.getElementById('logBody').innerHTML = '<div class="log-empty">Cleared. New entries will appear below.</div>';
}

// 하단 탭 전환
document.querySelectorAll('.b-tab').forEach(tab => {
  tab.addEventListener('click', () => {
    const key = tab.dataset.bottomTab;
    document.querySelectorAll('.b-tab').forEach(x => x.classList.toggle('active', x === tab));
    document.querySelectorAll('.bottom-pane').forEach(p => p.classList.toggle('active', p.id === 'pane-' + key));
    if (key === 'logs'){
      logSeenViewedCount = lastLogs.length;
      const badge = document.getElementById('logBadge');
      badge.textContent = '0'; badge.style.background = '#2f3e4f'; badge.style.color = '#9aa8b8';
      pollLogs();
    } else if (key === 'ai'){
      aiSeenViewedCount = lastAiEvents.length;
      const badge = document.getElementById('aiBadge');
      badge.textContent = '0'; badge.style.background = '#2f3e4f'; badge.style.color = '#9aa8b8';
      pollAiEvents();
    }
  });
});

// ──── AI Events (C4a) ────
let lastAiEvents = [];
let aiSeenViewedCount = 0;
function renderAiEvents(events){
  const tb = document.getElementById('aiBody');
  const boardF = document.getElementById('aiBoardFilter').value;
  const labelF = document.getElementById('aiLabelFilter').value;
  const filtered = events.filter(e => {
    if (boardF && e.board !== boardF) return false;
    if (labelF && (e.label || e.type) !== labelF) return false;
    return true;
  });
  if (filtered.length === 0){
    tb.innerHTML = '<tr><td colspan="6" class="log-empty">No AI events match filter.</td></tr>';
    return;
  }
  // 최신이 위로
  tb.innerHTML = filtered.slice().reverse().map(e => {
    const conf = e.confidence != null ? (e.confidence*100).toFixed(0) + '%' : '—';
    const bbox = Array.isArray(e.bbox) ? e.bbox.join(',') : '—';
    return '<tr>'
      + '<td class="muted">'+escapeHtml(fmtTs(e.ts))+'</td>'
      + '<td>'+escapeHtml(e.board||'')+'</td>'
      + '<td class="muted">'+escapeHtml(e.type||'')+'</td>'
      + '<td><b>'+escapeHtml(e.label||'')+'</b></td>'
      + '<td>'+conf+'</td>'
      + '<td class="muted" style="font-family:ui-monospace,monospace;font-size:10px">'+escapeHtml(bbox)+'</td>'
      + '</tr>';
  }).join('');
}
function pollAiEvents(){
  fetch('/api/events').then(r=>r.json()).then(events=>{
    lastAiEvents = events;
    // 필터 옵션
    const bSel = document.getElementById('aiBoardFilter');
    const lSel = document.getElementById('aiLabelFilter');
    const boards = Array.from(new Set(events.map(e=>e.board).filter(Boolean))).sort();
    const labels = Array.from(new Set(events.map(e=>e.label||e.type).filter(Boolean))).sort();
    if (bSel.options.length - 1 !== boards.length){
      bSel.innerHTML = '<option value="">All boards</option>' + boards.map(b=>'<option>'+escapeHtml(b)+'</option>').join('');
    }
    if (lSel.options.length - 1 !== labels.length){
      lSel.innerHTML = '<option value="">All labels</option>' + labels.map(l=>'<option>'+escapeHtml(l)+'</option>').join('');
    }
    renderAiEvents(events);
    // 뱃지
    const aiTabActive = document.querySelector('.b-tab[data-bottom-tab="ai"]').classList.contains('active');
    if (!aiTabActive){
      const delta = events.length - aiSeenViewedCount;
      const badge = document.getElementById('aiBadge');
      if (delta > 0){ badge.textContent = delta > 99 ? '99+' : delta; badge.style.background = '#1f6feb'; badge.style.color = '#fff'; }
      else { badge.textContent = '0'; badge.style.background = '#2f3e4f'; badge.style.color = '#9aa8b8'; }
    } else {
      aiSeenViewedCount = events.length;
    }
  }).catch(()=>{});
}
function emitMockEvent(){
  fetch('/api/events/mock').then(r=>r.json()).then(d=>{
    if (d.ok) pollAiEvents();
  });
}
function clearAiEvents(){
  lastAiEvents = [];
  document.getElementById('aiBody').innerHTML = '<tr><td colspan="6" class="log-empty">Cleared (client-side). Server buffer retained.</td></tr>';
}
['aiBoardFilter','aiLabelFilter'].forEach(id => {
  document.getElementById(id).addEventListener('change', () => renderAiEvents(lastAiEvents));
});
['logBoardFilter','logUnitFilter','logSearch'].forEach(id => {
  document.getElementById(id).addEventListener('input', () => renderLogs(lastLogs));
  document.getElementById(id).addEventListener('change', () => renderLogs(lastLogs));
});

function togglePcMic(){
  const btn = document.getElementById('micBtn');
  const action = btn.classList.contains('danger') ? 'stop' : 'start';
  fetch('/api/mic?action='+action).then(r=>r.json()).then(d=>{
    if (!d.ok) alert('Mic ' + action + ' failed: ' + (d.error||''));
    setTimeout(fetchStatus, 300);
  }).catch(e=>alert('Error: '+e));
}

function toggleFs(){
  const el = document.documentElement;
  if (!document.fullscreenElement){
    (el.requestFullscreen || el.webkitRequestFullscreen).call(el).catch(()=>{});
  } else {
    document.exitFullscreen().catch(()=>{});
  }
}

function openBig(name){
  document.getElementById('bigImg').src = '/cell/' + encodeURIComponent(name);
  document.getElementById('bigModal').classList.add('show');
}
function closeBig(){
  document.getElementById('bigModal').classList.remove('show');
  document.getElementById('bigImg').src = '';
}
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeBig(); });

// 상단 메뉴 드롭다운
document.querySelectorAll('.menu-item').forEach(mi => {
  mi.addEventListener('click', e => {
    e.stopPropagation();
    const wasOpen = mi.classList.contains('open');
    document.querySelectorAll('.menu-item.open').forEach(x => x.classList.remove('open'));
    if (!wasOpen) mi.classList.add('open');
  });
});
document.addEventListener('click', () => {
  document.querySelectorAll('.menu-item.open').forEach(x => x.classList.remove('open'));
});
function menuAction(key){
  document.querySelectorAll('.menu-item.open').forEach(x => x.classList.remove('open'));
  if (key === 'about'){
    alert('uos-cctv · Multi Board Viewer\\n\\nWisenet-style integrated dashboard for 4-board edge AI system.\\n(Jetson Orin Nano · Raspberry Pi 3B · Jetson Nano · Raspberry Pi 5)');
  } else if (key === 'logs'){
    alert('Show Logs — coming in Phase C2.\\nAggregated journalctl from all boards will appear in the bottom panel.');
  } else if (key === 'backup'){
    alert('Backup — coming in Phase C3.\\nSSH+rsync of each board\\'s config files to ~/board_integration/backups/<date>/');
  } else if (key === 'restore'){
    alert('Restore — coming in Phase C3.');
  } else if (key === 'layout-main-side'){
    /* already active */
  }
}

document.getElementById('camSearch').addEventListener('input', refreshCamList);
document.querySelectorAll('.tabs .tab').forEach(t => {
  t.onclick = () => {
    document.querySelectorAll('.tabs .tab').forEach(x=>x.classList.remove('active'));
    t.classList.add('active');
    currentFilter = t.dataset.filter;
    refreshCamList();
  };
});

buildLayout();
refreshCamList();
fetchStatus();
pollFps();
setInterval(fetchStatus, 3000);
setInterval(pollFps, 1000);
pollLogs();
setInterval(pollLogs, 5000);
pollAiEvents();
setInterval(pollAiEvents, 3000);
</script>
</body>
</html>
"""


class ViewerHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # 너무 많은 access log 출력 억제 (capture/poll endpoint들이 시끄러움)
        pass

    def do_POST(self):
        if self.path == "/api/events":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = self.rfile.read(length).decode() if length > 0 else "{}"
                ev = json.loads(body)
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "error": str(e)}).encode())
                return
            if not ev.get("ts"):
                ev["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            board = ev.get("board")
            with events_lock:
                board_events.append(ev)
                if board:
                    latest_event_per_board[board] = ev
                if len(board_events) > EVENT_BUFFER_MAX:
                    del board_events[:len(board_events) - EVENT_BUFFER_MAX]
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True}).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-type", "text/html")
            self.end_headers()
            stream_map = {n: BOARDS[n].get("stream_tailscale") or BOARDS[n].get("stream_lan") or "" for n in BOARDS}
            dvr_map = {n: BOARDS[n].get("dvr_url", "") for n in BOARDS}
            html = (HTML_PAGE
                    .replace("BOARD_COUNT", str(len(BOARDS)))
                    .replace("__BOARDS_JSON__", json.dumps(list(BOARDS.keys())))
                    .replace("__STREAMS_JSON__", json.dumps(stream_map))
                    .replace("__DVR_URLS_JSON__", json.dumps(dvr_map)))
            self.wfile.write(html.encode())
        elif self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            try:
                while True:
                    with grid_lock:
                        jpg = latest_grid_jpg
                    if jpg:
                        self.wfile.write(b"--frame\r\n")
                        self.wfile.write(b"Content-Type: image/jpeg\r\n\r\n")
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                    time.sleep(0.05)
            except BrokenPipeError:
                pass
        elif self.path.startswith("/cell/"):
            from urllib.parse import unquote
            name = unquote(self.path[len("/cell/"):])
            if name not in BOARDS:
                self.send_error(404); return
            self.send_response(200)
            self.send_header("Content-type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            try:
                while True:
                    with lock:
                        cell = frames.get(name)
                    if cell is not None:
                        _, jpg = cv2.imencode(".jpg", cell, [cv2.IMWRITE_JPEG_QUALITY, 80])
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n\r\n")
                        self.wfile.write(jpg.tobytes())
                        self.wfile.write(b"\r\n")
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif self.path == "/api/events":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with events_lock:
                data = list(board_events[-100:])
            self.wfile.write(json.dumps(data).encode())
        elif self.path.startswith("/api/events/mock"):
            # 테스트용: GET /api/events/mock?board=Jetson%20Orin%20Nano&label=person
            from urllib.parse import urlparse, parse_qs
            params = parse_qs(urlparse(self.path).query)
            import random
            board = params.get("board", [random.choice(list(BOARDS.keys()))])[0]
            label = params.get("label", [random.choice(["person", "chair", "laptop", "mouse", "cup"])])[0]
            ev = {
                "board": board,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "type": "object_detection",
                "label": label,
                "confidence": round(random.uniform(0.5, 0.98), 2),
                "bbox": [random.randint(0, 400), random.randint(0, 200),
                         random.randint(420, 800), random.randint(220, 600)],
            }
            with events_lock:
                board_events.append(ev)
                latest_event_per_board[board] = ev
                if len(board_events) > EVENT_BUFFER_MAX:
                    del board_events[:len(board_events) - EVENT_BUFFER_MAX]
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "event": ev}).encode())
        elif self.path == "/api/logs":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with logs_lock:
                data = list(board_logs[-200:])  # 최근 200줄만
            self.wfile.write(json.dumps(data).encode())
        elif self.path == "/api/fps":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with fps_lock:
                data = {n: round(f, 1) for n, f in board_fps.items()}
            self.wfile.write(json.dumps(data).encode())
        elif self.path == "/api/status":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            with status_lock:
                data = {}
                for name, s in board_status.items():
                    data[name] = dict(s)
                    cfg = BOARDS.get(name, {})
                    if "modes" in cfg:
                        data[name]["modes"] = cfg["modes"]
                        data[name]["current_mode"] = cfg["current_mode"]
                    if "audio" in cfg:
                        data[name]["audio"] = {
                            "label": cfg["audio"].get("label", "Audio"),
                            "edge": edge_audio_status(name),
                            "listen": listen_status(name),
                        }
                data["_pc_mic"] = pc_mic_status()
            with fps_lock:
                for name, fps in board_fps.items():
                    if name in data:
                        data[name]["fps"] = round(fps, 1)
            with events_lock:
                for name, ev in latest_event_per_board.items():
                    if name in data:
                        data[name]["latest_event"] = ev
            self.wfile.write(json.dumps(data).encode())
        elif self.path.startswith("/api/switch"):
            from urllib.parse import urlparse, parse_qs
            params = parse_qs(urlparse(self.path).query)
            board_name = params.get("board", [""])[0]
            mode = params.get("mode", [""])[0]
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            result = switch_board_mode(board_name, mode)
            self.wfile.write(json.dumps(result).encode())
        elif self.path.startswith("/api/listen"):
            from urllib.parse import urlparse, parse_qs
            params = parse_qs(urlparse(self.path).query)
            board_name = params.get("board", [""])[0]
            action = params.get("action", [""])[0]
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            if action == "start":
                result = listen_start(board_name)
            elif action == "stop":
                result = listen_stop(board_name)
            else:
                result = {"ok": False, "error": "action must be start|stop"}
            self.wfile.write(json.dumps(result).encode())
        elif self.path.startswith("/api/mic"):
            from urllib.parse import urlparse, parse_qs
            params = parse_qs(urlparse(self.path).query)
            action = params.get("action", [""])[0]
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            if action == "start":
                result = pc_mic_start()
            elif action == "stop":
                result = pc_mic_stop()
            else:
                result = {"ok": False, "error": "action must be start|stop"}
            self.wfile.write(json.dumps(result).encode())
        else:
            self.send_error(404)

    def log_message(self, format, *args):
        pass


def grid_update_loop(names):
    global latest_grid_jpg
    while True:
        grid = build_grid(names)
        _, jpg = cv2.imencode(".jpg", grid, [cv2.IMWRITE_JPEG_QUALITY, 75])
        with grid_lock:
            latest_grid_jpg = jpg.tobytes()
        time.sleep(0.033)


def main():
    parser = argparse.ArgumentParser(description="Multi Board Camera Viewer")
    parser.add_argument("--web", action="store_true", help="웹 브라우저 모드 (port 9090)")
    args = parser.parse_args()

    names = list(BOARDS.keys())
    mode = "LAN" if USE_LAN else "Tailscale"
    print(f"Starting Multi Board Viewer ({len(names)} boards, {mode} mode)")

    # 캡처 스레드 (snapshot_url 있는 보드는 poll 모드, 없으면 기존 MJPEG)
    for i, (name, cfg) in enumerate(BOARDS.items()):
        color = COLORS[i % len(COLORS)]
        snap_url = cfg.get("snapshot_url", "")
        if snap_url:
            t = threading.Thread(target=capture_snapshot, args=(name, snap_url, color), daemon=True)
            src = snap_url + "  (snapshot poll)"
        else:
            t = threading.Thread(target=capture_stream, args=(name, cfg["stream"], color), daemon=True)
            src = cfg["stream"]
        t.start()
        print(f"  [{i+1}] {name} <- {src}")

    # 상태 수집 스레드
    for name, cfg in BOARDS.items():
        t = threading.Thread(target=collect_status, args=(name, cfg["ssh"]), daemon=True)
        t.start()

    # 로그 수집 스레드 (보드별 journalctl, 시간순 merge)
    log_thread = threading.Thread(target=collect_logs, daemon=True)
    log_thread.start()

    # 오디오: audio 있는 보드의 TX/RX 항상 ON (supervisor가 죽으면 재시작)
    audio_boards = [n for n, c in BOARDS.items() if "audio" in c]
    if audio_boards:
        print(f"  audio always-on: {audio_boards}")
        start_audio_supervisor()

    import atexit
    atexit.register(shutdown_all_audio)

    if args.web:
        t = threading.Thread(target=grid_update_loop, args=(names,), daemon=True)
        t.start()
        print(f"\nWeb viewer at http://localhost:9090")
        print("Dashboard: click 'Dashboard' button on the page")
        server = ThreadingHTTPServer(("0.0.0.0", 9090), ViewerHandler)
        server.serve_forever()
    else:
        print("\nPress ESC to quit")
        while True:
            grid = build_grid(names)
            cv2.imshow("Multi Board Viewer", grid)
            if cv2.waitKey(1) == 27:
                break
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
