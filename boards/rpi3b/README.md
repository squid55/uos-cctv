# Raspberry Pi 3B — DVR Board (HLS 4h + WebRTC live)

별도 repository로 운영 — **[squid55/rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr)** 참고.

uos-cctv 통합 부분만 본 폴더에서 안내.

---

## Hardware

- Raspberry Pi 3B (BCM2837 Cortex-A53 ×4 1.2GHz, **1GB LPDDR2**)
- Sony IMX219 8MP CSI 카메라

## 왜 별도 repo

- RPi 3B 단독으로 완결된 IP카메라 + DVR 시스템 ([squid55/rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr) 의 22-section README + 8 ADR)
- `rpicam-vid` + `ffmpeg` + `MediaMTX` + `nginx` 의 복잡한 multi-process pipeline — uos-cctv repo에 통째로 넣기 부담
- 보드 자체가 1GB RAM 한계 — Docker 적용 어려움 (Native systemd 유지가 정답)

---

## uos-cctv 통합 부분 (별도 repo의 일부)

### 1. `/srv/dvr/snapshot.jpg` — uos-cctv 그리드 미리보기용

별도 trick: rpi-camera-dvr의 ffmpeg HLS pipeline이 만든 `.ts` segment 의 마지막 frame을 매 2초 JPEG로 추출.

```bash
# /home/rbpi3b/snapshot_loop.sh (bash, ~20 LOC)
#!/bin/bash
while true; do
    SECOND=$(ls -t /srv/dvr/seg_*.ts 2>/dev/null | sed -n '2p')   # 가장 최근 .ts는 작성 중이라 두 번째
    if [ -n "$SECOND" ]; then
        ffmpeg -hide_banner -loglevel error -y \
            -i "$SECOND" \
            -vf 'scale=320:180,format=yuvj420p' \
            -frames:v 1 -update 1 -q:v 5 \
            /srv/dvr/snapshot.tmp.jpg 2>/dev/null && \
        mv /srv/dvr/snapshot.tmp.jpg /srv/dvr/snapshot.jpg
    fi
    sleep 2
done
```

systemd unit `snapshot-loop.service` 으로 영구 실행.

### 2. nginx 정적 서빙

기존 `/etc/nginx/sites-enabled/dvr` 가 이미 `/srv/dvr/` docroot 잡고 있음. `snapshot.jpg` 도 자동 노출 — 추가 설정 0.

uos-cctv의 BOARDS dict:
```python
"Raspberry Pi 3B": {
    "snapshot_url_lan":       "http://<rpi3b-lan>:8090/snapshot.jpg",
    "snapshot_url_tailscale": "http://<rpi3b-ts>:8090/snapshot.jpg",
    # ...
},
```

→ uos-cctv는 `capture_snapshot` 모드로 2초 폴링. ADR #7 ([docs/ADR.md](../../docs/ADR.md#adr-7--rpi-3b-8080-mjpeg-제거--snapshotjpg-polling-모드))

### 3. 그리드 click → DVR player 새 탭

```python
"dvr_url_lan":       "http://<rpi3b-lan>:8090/player/",
"dvr_url_tailscale": "http://<rpi3b-ts>:8090/player/",
```

PC 뷰어 그리드 click → 새 탭 → WebRTC live (~0.2s latency) + HLS 4h seekback. 단일 player가 두 video element를 toggle.

---

## Setup

전체 셋업은 [squid55/rpi-camera-dvr README](https://github.com/squid55/rpi-camera-dvr#6-quick-install) 참고.

uos-cctv 통합 추가 단계:
```bash
# 1. snapshot_loop.sh 배포 (rpi-camera-dvr 안에 이미 포함된 경우 skip)
cp scripts/snapshot_loop.sh /home/rbpi3b/

# 2. systemd unit
sudo tee /etc/systemd/system/snapshot-loop.service <<EOF
[Unit]
Description=DVR snapshot generator for uos-cctv grid preview
After=camera-stream.service
Wants=camera-stream.service

[Service]
Type=simple
User=rbpi3b
ExecStart=/home/rbpi3b/snapshot_loop.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now snapshot-loop
```

검증:
```bash
curl -s -o /tmp/snap.jpg -w "%{http_code} %{size_download}B\n" http://<rpi3b-ip>:8090/snapshot.jpg
# → 200 ~5KB
md5sum /tmp/snap.jpg; sleep 2; curl -s http://<rpi3b-ip>:8090/snapshot.jpg | md5sum
# 두 md5 다름 → 갱신 정상
```

---

## Files in this folder

본 폴더는 README만. 실제 코드는 [squid55/rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr).

---

## License

[squid55/rpi-camera-dvr](https://github.com/squid55/rpi-camera-dvr) 의 라이선스 따름 (현재 MIT).
