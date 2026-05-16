"""
Jetson Nano Object Detection Streaming Server
IMX219 CSI -> GStreamer capture -> TFLite SSD MobileNet -> MJPEG HTTP
"""
import subprocess
import threading
import time
import struct
import socketserver
import numpy as np
import cv2
from http.server import HTTPServer, BaseHTTPRequestHandler
import tflite_runtime.interpreter as tflite

class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True

# ──── TFLite Model ────
MODEL_PATH = "/home/hhj/models/detect.tflite"
LABEL_PATH = "/home/hhj/models/labelmap.txt"
CONF_THRESHOLD = 0.5

def load_labels(path):
    with open(path, 'r') as f:
        return [line.strip() for line in f.readlines()]

labels = load_labels(LABEL_PATH)
interpreter = tflite.Interpreter(model_path=MODEL_PATH, num_threads=4)
interpreter.allocate_tensors()
input_details = interpreter.get_input_details()
output_details = interpreter.get_output_details()
input_h = input_details[0]['shape'][1]
input_w = input_details[0]['shape'][2]

COLORS = [
    (0, 255, 0), (255, 0, 0), (0, 0, 255), (255, 255, 0),
    (255, 0, 255), (0, 255, 255), (128, 255, 0), (255, 128, 0),
]

last_detections = []

def run_detect(frame):
    """Run inference only, return detection results."""
    global last_detections
    h, w = frame.shape[:2]
    resized = cv2.resize(frame, (input_w, input_h))
    input_data = np.expand_dims(resized, axis=0)

    interpreter.set_tensor(input_details[0]['index'], input_data)
    interpreter.invoke()

    boxes = interpreter.get_tensor(output_details[0]['index'])[0]
    classes = interpreter.get_tensor(output_details[1]['index'])[0]
    scores = interpreter.get_tensor(output_details[2]['index'])[0]

    dets = []
    for i in range(len(scores)):
        if scores[i] < CONF_THRESHOLD:
            continue
        cls_id = int(classes[i])
        dets.append((boxes[i], cls_id, scores[i]))
    last_detections = dets
    return dets

def draw_detections(frame, dets):
    """Draw detection boxes on frame."""
    h, w = frame.shape[:2]
    for box, cls_id, score in dets:
        label = labels[cls_id] if cls_id < len(labels) else str(cls_id)
        color = COLORS[cls_id % len(COLORS)]
        y1 = int(box[0] * h)
        x1 = int(box[1] * w)
        y2 = int(box[2] * h)
        x2 = int(box[3] * w)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
        text = "%s %.0f%%" % (label, score * 100)
        cv2.putText(frame, text, (x1, y1 - 8),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)
    return frame

# ──── GStreamer Capture ────
frame_jpg = None
frame_lock = threading.Lock()

def capture_loop():
    global frame_jpg
    while True:
        try:
            proc = subprocess.Popen(
                "gst-launch-1.0 -q nvarguscamerasrc sensor-id=0 ! "
                "'video/x-raw(memory:NVMM),width=1280,height=720,framerate=30/1' ! "
                "nvvidconv ! 'video/x-raw,format=I420' ! "
                "jpegenc quality=70 ! filesink location=/dev/stdout",
                shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            print("GStreamer pipeline started")
            buf = b""
            frame_count = 0
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                while True:
                    soi = buf.find(b"\xff\xd8")
                    eoi = buf.find(b"\xff\xd9", soi + 2) if soi >= 0 else -1
                    if soi >= 0 and eoi >= 0:
                        jpg = buf[soi:eoi + 2]
                        buf = buf[eoi + 2:]
                        frame_count += 1
                        arr = np.frombuffer(jpg, dtype=np.uint8)
                        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                        if frame is not None:
                            # Run detection every 3rd frame, reuse results on others
                            if frame_count % 3 == 0:
                                run_detect(frame)
                            frame = draw_detections(frame, last_detections)
                            _, out_jpg = cv2.imencode('.jpg', frame,
                                [cv2.IMWRITE_JPEG_QUALITY, 70])
                            with frame_lock:
                                frame_jpg = out_jpg.tobytes()
                    else:
                        break
            proc.wait()
        except Exception as e:
            print("Error:", e)
        print("Restarting pipeline in 3s...")
        time.sleep(3)

# ──── HTTP Server ────
class StreamHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            try:
                prev = None
                while True:
                    with frame_lock:
                        jpg = frame_jpg
                    if jpg is not None and jpg is not prev:
                        self.wfile.write(b"--frame\r\n")
                        self.wfile.write(b"Content-Type: image/jpeg\r\n\r\n")
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                        prev = jpg
                    time.sleep(0.066)
                    pass
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif self.path == "/":
            self.send_response(200)
            self.send_header("Content-type", "text/html")
            self.end_headers()
            self.wfile.write(b'<html><body style="margin:0;background:#000">'
                             b'<img src="/stream" style="width:100%"></body></html>')
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):
        pass

if __name__ == "__main__":
    print("Loading TFLite model...")
    # Warm up
    dummy = np.zeros((1, input_h, input_w, 3), dtype=np.uint8)
    interpreter.set_tensor(input_details[0]['index'], dummy)
    interpreter.invoke()
    print("Model ready: SSD MobileNet V1 (%dx%d)" % (input_w, input_h))

    t = threading.Thread(target=capture_loop, daemon=True)
    t.start()
    time.sleep(5)
    if frame_jpg:
        print("Camera OK")
    else:
        print("WARNING: No frames yet")
    print("Detection stream at http://0.0.0.0:8081/stream")
    server = ThreadingHTTPServer(("0.0.0.0", 8081), StreamHandler)
    server.serve_forever()
