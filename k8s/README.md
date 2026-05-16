# Kubernetes Manifests — Phase D

본 디렉터리는 Phase D ([PHASE_D_K3S_PLAN.md](../docs/PHASE_D_K3S_PLAN.md)) 의 K3s edge cluster 용 manifest.

## 디렉터리 구조

```
k8s/                          # cluster-wide 리소스
├── 00-namespace.yaml         # uos-cctv namespace + ConfigMap
└── README.md                 # 본 파일

boards/orin/k8s/              # Jetson Orin 전용
└── fall-detection.yaml       # fall-detection Deployment + yolo-stream Deployment (toggle)

boards/rpi5/k8s/              # Raspberry Pi 5 전용
└── pose-server.yaml          # Hailo-8L pose-server Deployment

boards/nano/k8s/              # Jetson Nano 전용
└── camera-stream.yaml        # 단순 MJPEG (AI 없음)
```

RPi 3B 는 K3s 에 합류 안 함 ([ADR #8](../docs/ADR.md#adr-8--docker-compose--k3s-edge-cluster-phase-d) — 1GB RAM 제약). 외부 RTSP source 로 격리.

## 적용 순서 (Phase D-1 ~ D-3)

### D-1 — PC 만 K3s master (Orin/RPi5 는 Phase B 그대로)
```bash
kubectl apply -f k8s/00-namespace.yaml
```

### D-2 — Orin 합류 (Phase B compose down 후)
```bash
ssh jetson-nx@orin "cd ~/uos-cctv/boards/orin && docker compose down"
kubectl apply -f boards/orin/k8s/fall-detection.yaml
kubectl -n uos-cctv get pods -o wide -w
```

### D-3 — RPi 5 + Nano 합류
```bash
ssh hyeonjun@rpi5 "cd ~/uos-cctv/boards/rpi5 && docker compose down"
kubectl apply -f boards/rpi5/k8s/pose-server.yaml
# Nano L4T R32 호환 검증 후
kubectl apply -f boards/nano/k8s/camera-stream.yaml
```

## 모드 토글 (Orin 만)

Phase B 의 `systemctl stop yolo-stream && systemctl start fall-detection` 패턴이 K8s 에선:
```bash
kubectl -n uos-cctv scale deployment/fall-detection --replicas=0
kubectl -n uos-cctv scale deployment/yolo-stream    --replicas=1
```

PC 의 `/api/switch` endpoint 는 ssh 명령 대신 `kubectl scale` 로 교체 필요 (Phase D-4).

## Manifest 설계 결정

| 결정 | 이유 | 강의 인용 |
|---|---|---|
| `replicas: 1` + `strategy: Recreate` | 카메라 단일 점유. RollingUpdate 시 두 Pod 동시 카메라 잡으면 conflict | — |
| `hostNetwork: true` | Phase B 의 host 모드와 동일. NodePort/ClusterIP 추가 layer 회피 | Week 11 p.30 (Service Types) 의 대안 |
| `securityContext.privileged: true` | /dev/video0 + /dev/hailo0 + nvarguscamerasrc IPC 모두 root 필요 | — |
| `nodeSelector: accelerator=...` | 보드 하드웨어 매칭 (Orin GPU vs RPi5 Hailo) | **Week 11 p.24 "DaemonSet Example YAML — nodeSelector"** |
| TensorRT engine `hostPath` | named volume 으로는 보드별 GPU 최적화된 engine 보존 X | — |
| Hailo `/dev/hailo0` hostPath + privileged | 공식 device plugin 부재 | PHASE_D_K3S_PLAN.md §6 |

## Rollback (Phase B 복귀)

```bash
kubectl delete -f boards/orin/k8s/fall-detection.yaml
kubectl delete -f boards/rpi5/k8s/pose-server.yaml
kubectl delete -f k8s/00-namespace.yaml         # cascading delete

ssh jetson-nx@orin "cd ~/uos-cctv/boards/orin && docker compose up -d fall-detection"
ssh hyeonjun@rpi5  "cd ~/uos-cctv/boards/rpi5 && docker compose up -d pose-server"
```

K3s 자체 제거:
- PC: `/usr/local/bin/k3s-uninstall.sh`
- worker: `/usr/local/bin/k3s-agent-uninstall.sh`

## 미해결 (Phase D-3 이후 결정)

- **PC `multi_board_viewer.py` 컨테이너화** — Phase D-1 의 (A) 옵션 (PHASE_D_K3S_PLAN.md §8 참고) 으로 일단 native systemd 유지. 진짜 MSA 분리는 Phase E
- **NVIDIA k8s-device-plugin DaemonSet** — manifest 미포함. 공식 v0.14.5 그대로 `kubectl apply -f https://...` (PHASE_D_K3S_PLAN.md §6)
- **모드 토글 endpoint 갱신** — PC `/api/switch` 의 ssh 명령 → `kubectl scale` 로 코드 변경 (Phase D-4)
- **Hailo K8s device plugin** — 공식 등장 시 manifest 갱신
