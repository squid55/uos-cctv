# Phase D — K3s Edge Cluster PoC 설계

본 문서는 멀티보드 뷰어 (`uos-cctv`) 의 다음 단계로 **K3s 기반 edge cluster** 도입을 설계한다. Phase B 의 보드별 Docker Compose 는 단일 host orchestration 까지만 커버하며, 이번 단계는 그것을 cluster-level 로 끌어올린다.

> **참고**: 본 설계는 UoS Cloud Computing (TNS Lab, Myoungsung You, 2026 Spring) 강의의 Week 4/11 자료에 직접 매핑되어 있다. 각 의사결정에 강의 슬라이드 page 를 인용한다.

---

## 1. Motivation — 왜 K3s 인가

Week 11 "Why an Orchestrator?" (p.4) 슬라이드의 핵심 진술이 **현재 멀티보드 뷰어의 정확한 한계**이다:

> *"Docker by itself manages containers on one host. If the host dies, every container on it dies with it. Scaling out means manually starting more containers, on more hosts, with more port wiring."*  — Week 11, p.4

현재(Phase B 완료) 상태:
- 4 SBC 각자 독립된 systemd / Docker Compose
- 한 보드 죽으면 PC 대시보드의 해당 cell 만 빈 화면 — auto-reschedule 없음
- 코드 배포는 SSH ×4 또는 `git pull` ×4
- 보드별 health 상태는 PC 가 polling 으로만 확인

Week 11 "Capabilities in Detail" (p.6) 6개 요소 중 **5개가 현재 미충족**:

| 강의 요소 (p.5-6) | 현재 (Phase B) | Phase D 후 |
|---|---|---|
| Auto Scale Out/In | ✗ | ⚠ (보드 수 고정, GPU/NPU pool 한정) |
| Load Balancing | ✗ | ✓ (Service IP) |
| Auto Rolling Update | ✗ (SSH push) | ✓ (`kubectl rollout`) |
| **Auto Healing** | ✗ | ✓ (kubelet restart, ReplicaSet) |
| Persistence Volume | △ (host bind) | ✓ (PV/PVC + NFS) |
| Container Orchestration | △ (per-host compose) | ✓ (cluster-wide) |

Reconciliation Model (Week 11, p.8) — observe → diff → act 루프 — 가 SBC fleet 운영에 필요한 가장 큰 이유.

---

## 2. 왜 K3s (vs 다른 distribution)

| Distribution | 적합도 | 이유 |
|---|---|---|
| **K3s** (Rancher) | ★★★ | ARM64 first-class. 단일 바이너리 70MB. SQLite default (etcd 옵션). 본 PoC default |
| MicroK8s (Canonical) | ★★ | snap 기반, RPi 친화. 다만 Jetson L4T 에서 snap 충돌 보고됨 |
| KubeEdge | ★ | edge 특화 분산. cloud-edge 분리 모델, 본 PoC 규모엔 과함 |
| Vanilla kubeadm | ☆ | 컨트롤 플레인 무겁고, SBC RAM 부담 (etcd 단독 ~1GB) |

K3s 의 component 매핑 (Week 11 p.9 Architecture):
- **Master**: api-server, scheduler, controller-manager, datastore(SQLite ↔ 강의의 etcd 대응) — PC 에서 동작
- **Worker**: kubelet, kube-proxy, container runtime(containerd) — 각 SBC

---

## 3. Cluster Topology

```
                   ┌─────────────────────────────────┐
                   │  X13 (PC)  —  K3s control plane │
                   │  - api-server / scheduler       │
                   │  - controller-manager           │
                   │  - SQLite datastore             │
                   │  - multi_board_viewer.py (Pod)  │
                   └────────────┬────────────────────┘
                                │
              ┌─────────┬───────┴───────┬─────────────┐
              │         │               │             │
          ┌───▼───┐ ┌───▼────┐    ┌─────▼─────┐  ┌────▼────┐
          │ Orin  │ │ RPi 5  │    │  Nano     │  │ RPi 3B  │
          │ worker│ │ worker │    │  worker   │  │ agent   │
          │  GPU  │ │ Hailo  │    │ (stream)  │  │ (1GB)†  │
          └───────┘ └────────┘    └───────────┘  └─────────┘
```

† RPi 3B (1GB RAM, Cortex-A53) 는 **K3s worker 부적합** — kubelet 만 ~150MB, 카메라 + HLS + WebRTC 와 경합. 두 옵션:
- (a) cluster 에서 제외, 현재대로 `rpi-camera-dvr` (외부 systemd) 유지
- (b) k3s **agent only** 모드로 합류시키되 nodeSelector 로 무거운 pod 배제

본 PoC 는 **(a) 채택** — RPi 3B 는 cluster 외부의 "외부 RTSP source" 로 격리.

---

## 4. 보드별 노드 라벨링

Week 11 p.24 "DaemonSet Example YAML" 의 nodeSelector / tolerations 패턴을 그대로 사용. Pod 가 잘못된 보드에 스케줄링되면 GPU/NPU 없어 즉시 fail.

```bash
kubectl label node orin   accelerator=nvidia-tegra-orin board=orin
kubectl label node rpi5   accelerator=hailo-8l        board=rpi5
kubectl label node nano   accelerator=nvidia-tegra-maxwell board=nano
```

각 보드 Deployment 의 `spec.template.spec.nodeSelector` 로 핀고정.

---

## 5. Manifest 구조

### 5.1 보드별 Deployment (Orin 예시)

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: fall-detection
  namespace: uos-cctv
spec:
  replicas: 1                          # 보드 1대 = pod 1개
  selector: { matchLabels: { app: fall-detection } }
  template:
    metadata: { labels: { app: fall-detection } }
    spec:
      nodeSelector:
        accelerator: nvidia-tegra-orin
      hostNetwork: true                # 현 Phase B 와 동일 (host network)
      containers:
      - name: fall-detection
        image: ghcr.io/squid55/uos-cctv-orin:latest
        resources:
          limits:
            nvidia.com/gpu: 1          # NVIDIA device plugin 전제
        env:
        - name: PC_EVENTS_URL
          value: "http://uos-cctv-pc.uos-cctv.svc.cluster.local:9090/api/events"
        volumeMounts:
        - name: tensorrt-cache
          mountPath: /root
      volumes:
      - name: tensorrt-cache
        persistentVolumeClaim: { claimName: orin-tensorrt-cache }
```

### 5.2 PC dashboard — Deployment + Service

Week 11 p.30 "Service Types": NodePort 채택 (외부 노트북에서 PC IP:30090 직접 접근).

```yaml
apiVersion: v1
kind: Service
metadata: { name: uos-cctv-pc, namespace: uos-cctv }
spec:
  type: NodePort
  selector: { app: multi-board-viewer }
  ports:
  - { port: 9090, targetPort: 9090, nodePort: 30090 }
```

### 5.3 DaemonSet — 노드 health agent

각 보드의 CPU/MEM/temp/카메라-up 신호를 PC 의 `/api/status` 로 push 하는 sidecar. Week 11 p.24 DaemonSet 슬라이드 그대로 — *"하나의 인스턴스를 각 node 에 띄움 (log shipper, agent 용)"*.

---

## 6. Device Plugin (강의 외 자료 필요)

Week 11 자료는 **GPU/NPU device plugin 을 다루지 않음**. 다음은 외부 docs 인용:

| 보드 | Plugin | 설치 |
|---|---|---|
| Orin Nano | [k8s-device-plugin (NVIDIA)](https://github.com/NVIDIA/k8s-device-plugin) | `kubectl apply -f nvidia-device-plugin.yml` (Orin L4T 호환 버전 확인 필요) |
| RPi 5 | (공식 없음) — `hostPath: /dev/hailo0` 으로 raw device 노출 + `securityContext.privileged: true` | privileged pod 패턴, Phase B compose 와 동일 |
| Nano | (사용 안 함, MJPEG only) | n/a |

Hailo 의 공식 K8s device plugin 부재가 Phase D 의 가장 큰 미해결점.

---

## 7. Networking — Tailscale vs Flannel/Calico

Week 11 p.28 "Kubernetes Networking" + Week 6 VXLAN 슬라이드의 자연스러운 연결:

| 옵션 | Pod-to-Pod overlay | 외부 (PC) 접근 | 설치 비용 |
|---|---|---|---|
| **Tailscale (current)** | 보드 본체 ↔ PC 만 mesh, pod 내부엔 없음 | MagicDNS `uos-cctv` 그대로 | 0 (이미 동작) |
| Flannel (VXLAN) | ✓ pod CIDR 자동 | LoadBalancer 없음 → NodePort 만 | K3s default |
| Calico | ✓ + NetworkPolicy | + L7 | K3s install option |

**기본 K3s default = Flannel VXLAN** (Week 6 의 VXLAN 캡슐화 그대로). Phase D-PoC 는 default 사용. Tailscale 은 cluster 외부 (사용자 노트북) 접근 경로로만 유지.

---

## 8. PoC 단계별 계획

### Phase D-1 — Single-node K3s on PC (반나절)

**중요**: 본 PoC 에서 `multi_board_viewer.py` (PC 모놀리식) 는 **컨테이너화 안 함**. PC native systemd 그대로. 컨테이너화는 가치 대비 비용 (1800 LOC + SSH key + .env) 이 큼 — Phase E 에서 MSA 분리 검토.

- PC: `curl -sfL https://get.k3s.io | sh -`
- `~/.kube/config` 셋업 (`sudo cp /etc/rancher/k3s/k3s.yaml ~/.kube/config && sudo chown $USER:$USER ~/.kube/config`)
- Namespace + ConfigMap 적용:  `kubectl apply -f k8s/00-namespace.yaml`
- 보드 4개는 Phase B Docker Compose 그대로 유지
- **목표**: `kubectl get nodes` 가 x13 Ready, dashboard 정상 동작 (영향 0 검증)

### Phase D-2 — Orin worker 합류 (1-2일)
- Orin 위: `curl -sfL https://get.k3s.io | K3S_URL=https://<PC>:6443 K3S_TOKEN=<token> sh -`
- PC: `kubectl label node orin accelerator=nvidia-tegra-orin board=orin`
- NVIDIA device plugin: `kubectl apply -f https://raw.githubusercontent.com/NVIDIA/k8s-device-plugin/v0.14.5/nvidia-device-plugin.yml`
- Orin Phase B compose down: `ssh jetson-nx@orin "cd ~/uos-cctv/boards/orin && docker compose down"`
- Manifest 적용: `kubectl apply -f boards/orin/k8s/fall-detection.yaml`
- **목표**: Orin pod Running + PC `/api/events` 에 fall event 정상 POST

### Phase D-3 — RPi 5 + Nano worker 합류 (1-2일)
- 동일 방식. RPi 5 는 manifest 의 hostPath 로 `/dev/hailo0` 노출
- Nano L4T R32 호환 미검증 → 호환 실패 시 cluster 외부 격리 유지
- 적용: `kubectl apply -f boards/rpi5/k8s/pose-server.yaml`
- **목표**: 3 worker 모두 Ready, 보드별 Pod 정상 동작

### Phase D-4 — RollOut & self-heal **+ KPI 측정** (1일)
- `kubectl rollout restart deployment/fall-detection`
- Orin SSH 로 강제 reboot → kubelet restart 시 pod auto-recover 확인
- **목표**: Week 11 p.6 "Auto Healing" 시연 영상 + 아래 KPI 3개 정량 측정

#### KPI 1 — 보드 fault 복구 시간 (Auto Healing)
Phase B 의 수동 SSH 재시작 vs K3s kubelet 자동 복구 비교.

```bash
# 측정: Pod 강제 종료 → 새 Pod Running 까지
T0=$(date +%s)
kubectl -n uos-cctv delete pod -l app=fall-detection --grace-period=0 --force
while [ "$(kubectl -n uos-cctv get pod -l app=fall-detection -o jsonpath='{.items[0].status.phase}')" != "Running" ]; do
  sleep 1
done
T1=$(date +%s)
echo "Recover time: $((T1 - T0))s"
```

- Phase B baseline (수동 SSH): 사용자 인지 시간 5분 + SSH + systemctl ~30초 = **~5~10분**
- Phase D 기대값: **~30~60초** (image cached, TensorRT engine hostPath 보존 전제)
- 측정 3회 평균을 README §4 표에 기재

#### KPI 2 — 4보드 동시 배포 시간 (Atomic Rollout)
새 이미지 (예: `:v1.1`) 를 4보드 동시 갱신 — Phase B (SSH 순차) vs K3s (kubectl 한 번) 비교.

```bash
# Phase B 시뮬레이션: SSH 순차 (~예상 측정)
T0=$(date +%s)
for board in orin rpi5 nano; do
  ssh $board "cd ~/uos-cctv/boards/$board && docker compose pull && docker compose up -d"
done
T1=$(date +%s); echo "Phase B deploy: $((T1-T0))s"

# Phase D: image tag 갱신 후 atomic apply
T0=$(date +%s)
kubectl set image deployment/fall-detection fall-detection=ghcr.io/squid55/uos-cctv-orin:v1.1 -n uos-cctv
kubectl set image deployment/pose-server   pose-server=ghcr.io/squid55/uos-cctv-rpi5:v1.1   -n uos-cctv
kubectl -n uos-cctv rollout status deployment/fall-detection
kubectl -n uos-cctv rollout status deployment/pose-server
T1=$(date +%s); echo "Phase D deploy: $((T1-T0))s"
```

- Phase B baseline: **~10분** (4×SSH + 4×image pull 직렬)
- Phase D 기대값: **~1-2분** (병렬 + atomic rollback 가능)

#### KPI 3 — 새 보드 추가 셋업 시간
보드 1대 cluster 합류 + 첫 Pod Running 까지.

```bash
# 새 보드에서 stopwatch:
# 1) k3s agent install:  curl -sfL https://get.k3s.io | K3S_URL=... K3S_TOKEN=... sh -
# 2) PC 에서:             kubectl label node <new> board=<type>
# 3) PC 에서:             kubectl apply -f boards/<type>/k8s/<deploy>.yaml
# 4) Pod Running 까지 대기

# 측정: 1~4 총 wall-clock
```

- Phase B baseline: **~4시간** (apt install + systemd unit + .env + SSH key + 코드 git pull + 수동 검증)
- Phase D 기대값: **~10-15분** (k3s install + label + apply)

#### KPI 표 (README §4 에 박을 형태 — 측정 완료 후 채움)

| KPI | Phase B (측정) | Phase D (측정) | 개선 비율 |
|---|---|---|---|
| 보드 fault 복구 시간 | _측정 예정_ | _측정 예정_ | — |
| 4보드 동시 배포 시간 | _측정 예정_ | _측정 예정_ | — |
| 새 보드 추가 셋업 시간 | _측정 예정_ | _측정 예정_ | — |

검증 영상/스크린샷 3개를 README §4 에 link (학기 과제 결과물).

### Phase D-5 — Helm chart (선택, 2-3일)
- `charts/uos-cctv/` 작성, `helm install uos-cctv ./charts/uos-cctv`
- 보드 수, 라벨, 이미지 태그를 `values.yaml` 로 외부화

---

## 9. 강의 슬라이드 ↔ Phase D 매핑

| 강의 슬라이드 (Week.page) | Phase D 적용 |
|---|---|
| Week 4 p.16 "Containers: cons — Host OS dependency" | Orin L4T vs RPi Debian 커널 차이 → nodeSelector 필수 (§4) |
| Week 4 p.45 "Image versioning with tags" | ghcr.io tag pinning (Phase C CI 가 자동 부여) |
| Week 11 p.4 "Why an Orchestrator?" | Phase D motivation (§1) |
| Week 11 p.5-6 "Key Capabilities" | Auto Healing / Rolling Update 가 Phase D 핵심 |
| Week 11 p.8 "Reconciliation Model" | observe→diff→act 루프 — auto-restart 정당화 (§1) |
| Week 11 p.9 "Architecture" | PC=master, SBC=worker 분리 (§3) |
| Week 11 p.10-11 "Master/Worker Node" | K3s component 매핑 (§2) |
| Week 11 p.13 "Kubernetes Objects" | Pod/Service/Volume/Namespace 사용 (§5) |
| Week 11 p.20-23 "Controllers" | Deployment (보드별) + DaemonSet (health agent) (§5.1, §5.3) |
| Week 11 p.24 "DaemonSet Example YAML — nodeSelector" | 보드 라벨링 패턴 (§4) |
| Week 11 p.28 "Kubernetes Networking" | Flannel VXLAN 선택 (§7) |
| Week 11 p.30 "Service Types" | NodePort (PC dashboard) (§5.2) |
| Week 11 p.35 "Pod-to-Pod Networking (VXLAN)" | Week 6 VXLAN 과 직접 연결 |
| Week 11 p.42-43 "Service Routing in iptables" | kube-proxy iptables 디버깅 시 참조 |
| Week 6 (Modern Network Virt) — VXLAN | Flannel overlay 이론적 근거 |

---

## 10. Risk / Open Questions

1. **Hailo K8s device plugin 부재** — `hostPath + privileged` 로 일단 우회, 공식 plugin 등장하면 교체
2. **L4T R32 (Nano) 의 containerd 버전** — kubelet 1.30 호환 미확인 → 우선 Nano 는 cluster 제외, 또는 R36 으로 업그레이드 평가
3. **etcd vs SQLite** — PoC 는 SQLite, 노드 5개 이상으로 확장 시 etcd 필요 (현재 규모엔 SQLite 충분)
4. **multi_board_viewer.py 모놀리식** — 1800 LOC 단일 프로세스. K8s 로 띄워도 monolith 유지. 진짜 MSA 분리 (capture / status / events / dashboard 4 service) 는 Phase E 후보
5. **GitHub Actions CI 와의 통합** — Phase C 의 multi-arch image build 결과를 K3s pod 가 자동 pull 하는 흐름 검증 필요
6. **ITX/X13 의 PC 신뢰성** — 마스터 단일 노드 (HA 없음). PC 죽으면 cluster 자체 down. 운영에서는 control plane HA (etcd 3노드) 필요하나 PoC 규모 아님

---

## 11. Decision Log

- 2026-05-16 — 본 PoC 계획 수립. Cloud Computing 강의 Week 11 (p.4 "Why an Orchestrator?") 이 motivation 직접 인용
- 2026-05-16 — RPi 3B 는 cluster 외부 격리 (1GB RAM 제약, ADR #7 와 일관)
- 2026-05-16 — K3s default 채택 (MicroK8s/KubeEdge 대안 검토 후)

다음 결정 예정:
- Helm chart 사용 vs raw YAML (Phase D-5 시점)
- Hailo device plugin 자체 작성 vs hostPath 유지

---

## 참고 문서 (강의 외)

- [K3s docs](https://docs.k3s.io/) — installation, ARM64 notes
- [NVIDIA k8s-device-plugin](https://github.com/NVIDIA/k8s-device-plugin)
- [Flannel](https://github.com/flannel-io/flannel) — VXLAN backend 기본
- [본 repo ADR #8](ADR.md#adr-8--docker-compose--k3s-edge-cluster-phase-d) — 본 결정의 ADR 형식 요약
