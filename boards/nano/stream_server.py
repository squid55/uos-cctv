"""
Jetson Nano Camera Streaming Server
IMX219 CSI camera -> MJPEG HTTP stream
"""
import subprocess
import threading
import time
import socketserver
from http.server import HTTPServer, BaseHTTPRequestHandler

class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True

frame_jpg = None
frame_lock = threading.Lock()

def capture_loop():
    """Capture JPEG frames using gst-launch and nvjpegenc."""
    global frame_jpg
    while True:
        try:
            # Use appsink -> stdout raw jpeg frames separated by custom pipeline
            proc = subprocess.Popen(
                "gst-launch-1.0 -q nvarguscamerasrc sensor-id=0 ! "
                "'video/x-raw(memory:NVMM),width=1280,height=720,framerate=30/1' ! "
                "nvvidconv ! 'video/x-raw,format=I420' ! "
                "jpegenc quality=70 ! filesink location=/dev/stdout",
                shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            print("GStreamer pipeline started (1280x720@30fps)")
            buf = b""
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
                        with frame_lock:
                            frame_jpg = jpg
                    else:
                        break
            proc.wait()
        except Exception as e:
            print("Error:", e)
        print("Restarting pipeline in 3s...")
        time.sleep(3)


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
                    time.sleep(0.033)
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
    t = threading.Thread(target=capture_loop, daemon=True)
    t.start()
    time.sleep(4)
    if frame_jpg:
        print("Camera OK, first frame captured")
    else:
        print("WARNING: No frames yet, camera may need more time")
    print("Streaming at http://0.0.0.0:8080/stream")
    server = ThreadingHTTPServer(("0.0.0.0", 8080), StreamHandler)
    server.serve_forever()
