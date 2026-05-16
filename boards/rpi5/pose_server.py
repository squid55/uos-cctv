#!/usr/bin/env python3
"""
RPi 5 Hailo YOLOv8-Pose Fall Detection Server (B-mini v2 — multifilesink)

v1 (appsink emit-signals) 의 영상 lane stall 근본 해결:
- appsink + Python on_new_jpeg callback 제거 → GStreamer 내부의 multifilesink가
  /dev/shm/pose_latest.jpg 에 매 frame atomic 덮어쓰기 (tmpfs, disk I/O 0)
- HTTP /snapshot, /stream 핸들러는 그 파일만 read → 클라이언트 TCP backpressure는
  그 클라이언트 thread에만 국한, GStreamer pipeline 영향 0

Pipeline:
  libcamerasrc → hailonet → hailofilter → tee
    ├ callback lane (fall detect + POST)
    └ video lane: hailooverlay → videorate 5fps → jpegenc → multifilesink
"""
import os, time, json, threading, urllib.request
import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gst, GLib
import hailo

Gst.init(None)

# ──── PC POST ────
PC_EVENTS_URL = os.environ.get("PC_EVENTS_URL", "http://100.125.10.87:9090/api/events")
_last_post_time = {}
def post_fall_event(person_id, status, conf=0.9, fps=0.0):
    now = time.time()
    if now - _last_post_time.get(person_id, 0) < 2.0:
        return
    _last_post_time[person_id] = now
    payload = {
        "board": "Raspberry Pi 5",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "type": "fall",
        "label": status.lower(),
        "confidence": float(conf),
        "extra": {"person_id": int(person_id), "fps": round(float(fps),1),
                  "engine": "Hailo-8L YOLOv8s-Pose"},
    }
    def _send(p=payload):
        try:
            data = json.dumps(p).encode()
            req = urllib.request.Request(PC_EVENTS_URL, data=data,
                                          headers={"Content-Type":"application/json"})
            urllib.request.urlopen(req, timeout=2).close()
        except Exception:
            pass
    threading.Thread(target=_send, daemon=True).start()


# ──── FallDetector (A5 patched: bbox aspect ratio fallback) ────
class FallDetector:
    """COCO-Pose 17 keypoints: 0=nose, 5,6=shoulders, 11,12=hips, 15,16=ankles."""
    def __init__(self, fall_speed=0.025, fallen_ratio=0.7, fallen_hold=8):
        self.prev_y = {}
        self.fallen_counter = {}
        self.fall_speed = fall_speed
        self.fallen_ratio = fallen_ratio
        self.fallen_hold = fallen_hold

    def _bbox_fallen(self, person_id, bbox_wh):
        if bbox_wh is None:
            return "UNKNOWN"
        bw, bh = bbox_wh
        if bh <= 0:
            return "UNKNOWN"
        if bw > bh * 1.4:
            self.fallen_counter[person_id] = self.fallen_counter.get(person_id, 0) + 1
            if self.fallen_counter[person_id] > self.fallen_hold:
                return "FALLEN"
            return "WARNING"
        self.fallen_counter[person_id] = 0
        return "NORMAL"

    def analyze(self, person_id, keypoints, bbox_wh=None):
        if len(keypoints) < 17:
            return self._bbox_fallen(person_id, bbox_wh)
        nose = keypoints[0]
        if nose[2] < 0.15:
            return self._bbox_fallen(person_id, bbox_wh)
        head_y = nose[1]
        l_sh, r_sh = keypoints[5], keypoints[6]
        l_an, r_an = keypoints[15], keypoints[16]
        sh_w = abs(l_sh[0] - r_sh[0])
        an_y = (l_an[1] + r_an[1]) / 2
        body_h = abs(head_y - an_y)
        status = "NORMAL"
        if body_h > 0 and sh_w > 0:
            ratio = body_h / max(sh_w, 0.01)
            if ratio < self.fallen_ratio:
                self.fallen_counter[person_id] = self.fallen_counter.get(person_id, 0) + 1
                if self.fallen_counter[person_id] > self.fallen_hold:
                    status = "FALLEN"
                else:
                    status = "WARNING"
            else:
                self.fallen_counter[person_id] = 0
        if person_id in self.prev_y:
            speed = head_y - self.prev_y[person_id]
            if speed > self.fall_speed:
                status = "FALLING"
        self.prev_y[person_id] = head_y
        return status

detector = FallDetector()

# ──── GStreamer pipeline ────
HEF = "/usr/share/hailo-models/yolov8s_pose_h8l_pi.hef"
POSTPROC = "/usr/lib/aarch64-linux-gnu/hailo/tappas/post_processes/libyolov8pose_post.so"
FRAME_DIR = "/dev/shm"
FRAME_PATTERN = FRAME_DIR + "/pose_%05d.jpg"  # GStreamer rolls these
FRAME_GLOB = FRAME_DIR + "/pose_*.jpg"

# multifilesink requires '%d' in location for per-buffer rotation.
# max-files=3 keeps a small rolling window; HTTP picks newest by mtime.
PIPELINE_STR = f"""
libcamerasrc !
 video/x-raw,format=RGB,width=1280,height=720,framerate=30/1 !
 videoconvert n-threads=2 !
 videoscale !
 video/x-raw,width=640,height=640 !
 hailonet hef-path={HEF} !
 queue leaky=downstream max-size-buffers=4 !
 hailofilter so-path={POSTPROC} qos=false !
 tee name=t

t. ! queue leaky=downstream max-size-buffers=2 !
 identity name=cb !
 fakesink sync=false async=false

t. ! queue leaky=downstream max-size-buffers=2 !
 hailooverlay !
 videorate drop-only=true !
 video/x-raw,framerate=5/1 !
 videoconvert n-threads=2 !
 videoscale !
 video/x-raw,width=480,height=480 !
 jpegenc quality=50 !
 multifilesink location={FRAME_PATTERN} index=0 next-file=buffer max-files=3 post-messages=false sync=false async=false
"""

# ──── Callback (fall detect + POST) — 영상 lane 과 완전 독립 ────
fps_time = [time.monotonic()]
fps_count = [0]
current_fps = [0.0]

def on_buffer(pad, info, user_data=None):
    buf = info.get_buffer()
    if buf is None:
        return Gst.PadProbeReturn.OK
    fps_count[0] += 1
    el = time.monotonic() - fps_time[0]
    if el >= 1.0:
        current_fps[0] = fps_count[0] / el
        fps_count[0] = 0
        fps_time[0] = time.monotonic()
        try:
            n_persons = sum(1 for d in hailo.get_roi_from_buffer(buf).get_objects_typed(hailo.HAILO_DETECTION) if d.get_label()=="person")
        except Exception:
            n_persons = -1
        print(f"[FPS {current_fps[0]:5.1f}] persons={n_persons}", flush=True)
    try:
        roi = hailo.get_roi_from_buffer(buf)
        dets = roi.get_objects_typed(hailo.HAILO_DETECTION)
        for i, det in enumerate(dets):
            try:
                if det.get_label() != "person":
                    continue
                lms = det.get_objects_typed(hailo.HAILO_LANDMARKS)
                if not lms:
                    continue
                pts = lms[0].get_points()
                if len(pts) < 17:
                    continue
                kpts = [(p.x(), p.y(), p.confidence()) for p in pts]
                bb = det.get_bbox()
                bbox_wh = (bb.width(), bb.height())
                status = detector.analyze(i, kpts, bbox_wh)
                if status in ("FALLEN", "FALLING"):
                    print(f"  >> {status} person#{i} (conf={det.get_confidence():.2f})", flush=True)
                    post_fall_event(i, status, conf=det.get_confidence(), fps=current_fps[0])
            except Exception:
                continue
    except Exception:
        pass
    return Gst.PadProbeReturn.OK

# ──── HTTP server (file-based, backpressure isolated) ────
import glob as _glob
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def _latest_path_and_mtime():
    """Pick the newest jpeg multifilesink has produced. Returns (path, mtime_ns) or (None, 0)."""
    best_p, best_m = None, 0
    for p in _glob.glob(FRAME_GLOB):
        try:
            m = os.stat(p).st_mtime_ns
            if m > best_m:
                best_p, best_m = p, m
        except OSError:
            continue
    return best_p, best_m

def _read_latest():
    p, _ = _latest_path_and_mtime()
    if p is None:
        return None
    try:
        with open(p, "rb") as fp:
            return fp.read()
    except (FileNotFoundError, OSError):
        return None

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send_jpeg(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b'<html><body style="margin:0;background:#111">'
                             b'<img src="/stream" style="width:100%"></body></html>')
            return

        if self.path == "/snapshot":
            data = _read_latest()
            if not data:
                self.send_error(503); return
            try:
                self._send_jpeg(data)
            except Exception:
                pass
            return

        if self.path == "/healthz":
            try:
                p, m_ns = _latest_path_and_mtime()
                if p is None:
                    self.send_error(503); return
                age_ms = int((time.time_ns() - m_ns) / 1_000_000)
                body = json.dumps({"ok": True, "frame_age_ms": age_ms,
                                   "callback_fps": round(current_fps[0],1),
                                   "latest": p}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                self.send_error(503)
            return

        if self.path != "/stream":
            self.send_error(404); return

        # MJPEG multipart — glob-watch loop, no GStreamer coupling.
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=f")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last_mtime_ns = 0
        try:
            while True:
                p, m_ns = _latest_path_and_mtime()
                if p is None or m_ns == last_mtime_ns:
                    time.sleep(0.03); continue
                last_mtime_ns = m_ns
                try:
                    with open(p, "rb") as fp:
                        data = fp.read()
                except OSError:
                    continue
                if not data:
                    continue
                try:
                    self.wfile.write(b"--f\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
        except Exception:
            return

def http_thread():
    print("HTTP server :8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()

# ──── Main ────
if __name__ == "__main__":
    print("Parsing pipeline (v2: multifilesink)...", flush=True)

    # cleanup stale frames from prior run
    for _p in _glob.glob(FRAME_GLOB):
        try: os.unlink(_p)
        except OSError: pass

    pipeline = Gst.parse_launch(PIPELINE_STR)

    cb = pipeline.get_by_name("cb")
    if cb is None:
        print("ERROR: cb identity element not found", flush=True); raise SystemExit(1)
    cb.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, on_buffer)

    threading.Thread(target=http_thread, daemon=True).start()

    bus = pipeline.get_bus()
    bus.add_signal_watch()
    loop = GLib.MainLoop()
    def on_bus(b, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            print(f"GST ERROR: {err}: {dbg}", flush=True)
            loop.quit()
        elif msg.type == Gst.MessageType.EOS:
            print("EOS", flush=True); loop.quit()
    bus.connect("message", on_bus)

    pipeline.set_state(Gst.State.PLAYING)
    print(f"Pipeline PLAYING. POST→{PC_EVENTS_URL}", flush=True)
    print(f"Latest jpeg: {LATEST_FILE}", flush=True)
    try:
        loop.run()
    finally:
        pipeline.set_state(Gst.State.NULL)
