"""
Construction Site Fall Detection
YOLOv8-Pose TensorRT + 추락/쓰러짐 감지 + 웹 스트리밍
"""
import cv2
import time
import sys
import numpy as np
import threading
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
import http.server

class ThreadingHTTPServer(ThreadingMixIn, http.server.HTTPServer):
    pass

from ultralytics import YOLO
import urllib.request, json as _json, os as _os

# ──── PC 뷰어로 fall event POST ────
PC_EVENTS_URL = _os.environ.get("PC_EVENTS_URL", "http://100.125.10.87:9090/api/events")
_last_post_time = {}   # person_id -> last unix time (rate limiting)
def post_fall_event(person_id, status, fps=0.0):
    now = time.time()
    if now - _last_post_time.get(person_id, 0) < 2.0:
        return
    _last_post_time[person_id] = now
    payload = {
        "board": "Jetson Orin Nano",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "type": "fall",
        "label": status.lower(),
        "confidence": 0.90,
        "extra": {"person_id": int(person_id), "fps": round(fps,1), "engine": "YOLOv8n-Pose"},
    }
    def _send(p=payload):
        try:
            data = _json.dumps(p).encode()
            req = urllib.request.Request(PC_EVENTS_URL, data=data,
                                          headers={"Content-Type":"application/json"})
            urllib.request.urlopen(req, timeout=2).close()
        except Exception:
            pass
    threading.Thread(target=_send, daemon=True).start()



# ──── 추락 감지 로직 ────
class FallDetector:
    def __init__(self, fall_speed_threshold=300, fallen_ratio=0.6, fallen_hold_frames=15):
        self.prev_keypoints = {}
        self.fallen_counter = {}
        self.fall_speed_threshold = fall_speed_threshold
        self.fallen_ratio = fallen_ratio
        self.fallen_hold = fallen_hold_frames
        self.alerts = []
    def _bbox_fallen(self, person_id, bbox_xyxy):
        # nose/hip 안 보일 때 bbox로 누움 판정 (가로가 세로 1.4배+)
        if bbox_xyxy is None:
            return "UNKNOWN", (128, 128, 128)
        x1, y1, x2, y2 = bbox_xyxy
        bw, bh = abs(x2 - x1), abs(y2 - y1)
        if bh <= 0:
            return "UNKNOWN", (128, 128, 128)
        if bw > bh * 1.4:
            self.fallen_counter[person_id] = self.fallen_counter.get(person_id, 0) + 1
            if self.fallen_counter[person_id] > self.fallen_hold:
                return "FALLEN", (0, 0, 255)
            return "WARNING", (0, 165, 255)
        self.fallen_counter[person_id] = 0
        return "NORMAL", (0, 255, 0)


    def analyze(self, keypoints_list, frame_id, keypoints_list_bboxes=None):
        """각 사람의 관절 좌표 + bbox로 추락/쓰러짐 판단."""
        if keypoints_list_bboxes is None:
            keypoints_list_bboxes = [None] * len(keypoints_list)
        results = []
        for i, kp in enumerate(keypoints_list):
            if kp is None or len(kp) < 17:
                continue

            status = "NORMAL"
            color = (0, 255, 0)  # green

            nose = kp[0][:2]
            l_shoulder = kp[5][:2]
            r_shoulder = kp[6][:2]
            l_hip = kp[11][:2]
            r_hip = kp[12][:2]
            l_ankle = kp[15][:2]
            r_ankle = kp[16][:2]

            # 신뢰도 체크 — A5: nose/hip 안 보이면 bbox aspect ratio로 fallback
            if kp[0][2] < 0.3 or kp[11][2] < 0.3:
                bb = keypoints_list_bboxes[i] if i < len(keypoints_list_bboxes) else None
                fb_status, fb_color = self._bbox_fallen(i, bb)
                results.append({"id": i, "status": fb_status, "color": fb_color})
                continue

            head_y = nose[1]
            hip_y = (l_hip[1] + r_hip[1]) / 2
            ankle_y = (l_ankle[1] + r_ankle[1]) / 2
            shoulder_w = abs(l_shoulder[0] - r_shoulder[0])
            body_height = abs(head_y - ankle_y)

            # 1. 수평 자세 감지 (쓰러짐)
            if body_height > 0 and shoulder_w > 0:
                ratio = body_height / max(shoulder_w, 1)
                if ratio < self.fallen_ratio:
                    self.fallen_counter[i] = self.fallen_counter.get(i, 0) + 1
                    if self.fallen_counter[i] > self.fallen_hold:
                        status = "FALLEN"
                        color = (0, 0, 255)  # red
                    else:
                        status = "WARNING"
                        color = (0, 165, 255)  # orange
                else:
                    self.fallen_counter[i] = 0

            # 2. 머리가 엉덩이보다 아래 (비정상)
            if head_y > hip_y + 30 and status == "NORMAL":
                status = "ABNORMAL"
                color = (0, 200, 255)  # yellow

            # 3. 급격한 하강 감지
            if i in self.prev_keypoints:
                prev_head_y = self.prev_keypoints[i]
                fall_speed = head_y - prev_head_y
                if fall_speed > self.fall_speed_threshold:
                    status = "FALLING"
                    color = (0, 0, 255)  # red
            self.prev_keypoints[i] = head_y

            # 알림 기록
            if status in ("FALLEN", "FALLING"):
                self.alerts.append({
                    "time": time.strftime("%H:%M:%S"),
                    "status": status,
                    "person": i,
                })
                if len(self.alerts) > 50:
                    self.alerts.pop(0)

            results.append({"id": i, "status": status, "color": color})

        return results


# ──── 메인 ────
print("Loading YOLOv8-Pose TensorRT engine...", flush=True)
model = YOLO("/home/jetson-nx/yolov8n-pose.engine", task="pose")

print("Warming up...", flush=True)
dummy = np.zeros((720, 1280, 3), dtype=np.uint8)
for _ in range(3):
    model.predict(dummy, imgsz=640, conf=0.25, verbose=False)
print("Warmup done!", flush=True)

PIPELINE = (
    "nvarguscamerasrc sensor-id=0 ! "
    "video/x-raw(memory:NVMM),width=1280,height=720,framerate=30/1,format=NV12 ! "
    "nvvidconv ! video/x-raw,format=BGRx ! "
    "videoconvert ! video/x-raw,format=BGR ! appsink drop=1"
)

print("Opening camera...", flush=True)
cap = cv2.VideoCapture(PIPELINE, cv2.CAP_GSTREAMER)
if not cap.isOpened():
    print("ERROR: Cannot open camera", flush=True)
    sys.exit(1)
for _ in range(10):
    cap.read()
print("Camera ready!", flush=True)

detector = FallDetector()
latest_frame = None
lock = threading.Lock()

def inference_loop():
    global latest_frame
    fps_time = time.monotonic()
    fps_count = 0
    current_fps = 0.0
    frame_id = 0

    while True:
        ret, frame = cap.read()
        if not ret:
            continue

        results = model.predict(frame, imgsz=640, conf=0.25, verbose=False)
        annotated = results[0].plot()

        # 추락 감지
        if results[0].keypoints is not None:
            kps = results[0].keypoints.data.cpu().numpy()
            try:
                boxes_xyxy = results[0].boxes.xyxy.cpu().numpy() if results[0].boxes is not None else None
            except Exception:
                boxes_xyxy = None
            fall_results = detector.analyze(kps, frame_id, boxes_xyxy)

            for fr in fall_results:
                if fr["status"] != "NORMAL" and fr["status"] != "UNKNOWN":
                    # 상태 표시
                    text = fr["status"]
                    cv2.putText(annotated, text, (10, 70 + fr["id"] * 30),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.8, fr["color"], 2)

                    # FALLEN/FALLING이면 화면 테두리 빨간색
                    if fr["status"] in ("FALLEN", "FALLING"):
                        cv2.rectangle(annotated, (0, 0), (1279, 719), (0, 0, 255), 6)
                        cv2.putText(annotated, "!! FALL DETECTED !!", (350, 100),
                                    cv2.FONT_HERSHEY_SIMPLEX, 1.5, (0, 0, 255), 3)
                        post_fall_event(fr["id"], fr["status"], current_fps)

        # FPS
        fps_count += 1
        elapsed = time.monotonic() - fps_time
        if elapsed >= 1.0:
            current_fps = fps_count / elapsed
            fps_count = 0
            fps_time = time.monotonic()

        cv2.putText(annotated, f"FPS: {current_fps:.1f}", (10, 30),
                    cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
        cv2.putText(annotated, "Fall Detection Mode", (10, 710),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (200, 200, 200), 1)

        _, jpg = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 70])
        with lock:
            latest_frame = jpg.tobytes()

        frame_id += 1

t = threading.Thread(target=inference_loop, daemon=True)
t.start()
while latest_frame is None:
    time.sleep(0.1)
print("Fall detection running!", flush=True)

class FallHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-type", "text/html")
            self.end_headers()
            html = (
                "<html><head><title>Fall Detection</title></head>"
                "<body style='background:#111;color:#eee;text-align:center'>"
                "<h2>Jetson Orin Nano - Fall Detection (YOLOv8-Pose)</h2>"
                "<img src='/stream' width='1280'>"
                "</body></html>"
            )
            self.wfile.write(html.encode())
        elif self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            try:
                while True:
                    with lock:
                        jpg = latest_frame
                    if jpg:
                        self.wfile.write(b"--frame\r\n")
                        self.wfile.write(b"Content-Type: image/jpeg\r\n\r\n")
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                    time.sleep(0.033)
            except BrokenPipeError:
                pass
        else:
            self.send_error(404)
    def log_message(self, format, *args):
        pass

print("http://192.168.219.108:8081", flush=True)
ThreadingHTTPServer(("0.0.0.0", 8081), FallHandler).serve_forever()
