#!/usr/bin/env python3
import subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CMD = ['rpicam-vid','-t','0','--codec','mjpeg','--inline','-n',
       '--post-process-file','/usr/share/rpi-camera-assets/hailo_yolov8_pose.json',
       '--width','1280','--height','720','--framerate','30','-o','-']

INDEX = b'<html><body style=margin:0;background:#111><img src="/stream" style=width:100%></body></html>'

_lock = threading.Condition()
_frame = [None]   # latest JPEG bytes
_seq = [0]

def reader():
    while True:
        p = subprocess.Popen(CMD, stdout=subprocess.PIPE, bufsize=0)
        print('rpicam-vid started', flush=True)
        buf = b''
        try:
            while True:
                c = p.stdout.read(8192)
                if not c: break
                buf += c
                while True:
                    s = buf.find(b'\xff\xd8')
                    if s < 0: buf = b''; break
                    e = buf.find(b'\xff\xd9', s+2)
                    if e < 0:
                        if s > 0: buf = buf[s:]
                        break
                    f = buf[s:e+2]; buf = buf[e+2:]
                    with _lock:
                        _frame[0] = f
                        _seq[0] += 1
                        _lock.notify_all()
        finally:
            try: p.terminate(); p.wait(timeout=2)
            except Exception: pass
        print('rpicam-vid died, restarting in 2s', flush=True)
        time.sleep(2)

class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        if self.path == '/' or self.path == '/index.html':
            self.send_response(200); self.send_header('Content-Type','text/html'); self.end_headers()
            self.wfile.write(INDEX); return
        if self.path == '/snapshot':
            with _lock:
                while _frame[0] is None: _lock.wait(timeout=5); break
                f = _frame[0]
            if f is None: self.send_error(503); return
            self.send_response(200); self.send_header('Content-Type','image/jpeg')
            self.send_header('Content-Length',str(len(f))); self.end_headers()
            self.wfile.write(f); return
        if self.path != '/stream':
            self.send_error(404); return
        self.send_response(200)
        self.send_header('Content-Type','multipart/x-mixed-replace; boundary=f')
        self.end_headers()
        last = -1
        try:
            while True:
                with _lock:
                    while _seq[0] == last:
                        if not _lock.wait(timeout=10): return
                    f = _frame[0]; last = _seq[0]
                self.wfile.write(b'--f\r\nContent-Type: image/jpeg\r\nContent-Length: '+str(len(f)).encode()+b'\r\n\r\n'+f+b'\r\n')
        except Exception:
            return

threading.Thread(target=reader, daemon=True).start()
print('serving http://0.0.0.0:8080/', flush=True)
ThreadingHTTPServer(('0.0.0.0', 8080), H).serve_forever()
