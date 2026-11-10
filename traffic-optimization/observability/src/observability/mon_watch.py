# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
mon_watch — 통합 모니터링 실시간 터미널 watch (perf+sysfs / gpu / 통합).

모드:
  --mode perf   perf+sysfs 축만 (PCIe 경로별 BW · mem · UPI · mlx5/PFC 델타)
  --mode gpu    GPU 축만 (DCGM PCIe rx/tx)
  --mode all    통합 실시간 (기본)

perf+sysfs = lib_spine.collect_row 재사용(매 interval 화면 갱신).
gpu        = dcgmi dmon 을 백그라운드 스트림으로 띄워 최신값을 읽음.
CSV 저장/사후 병합 없이 터미널에서 바로 본다(Ctrl-C 종료).

전제: perf 권한(paranoid<=0), nv-hostengine 실행(gpu/all 모드).
용법: python -m observability.mon_watch [--mode all] [-i 0.5] [--dev mlx5_0] [--netdev ens9f0np0] [--ms 500]
"""
import argparse, os, re, subprocess, sys, threading, time

from .pcie_pathmon import discover_paths
from .lib_spine import collect_row


def _short_gpu(n):
    n = n.replace("NVIDIA ", "").strip()
    if "A100" in n:
        return "A100"
    m = re.search(r"RTX\D*(\w+)", n)
    if m:
        return "RTX" + m.group(1)
    return n[:12]

def _short_dev(name, label):
    n = name or ""
    if "Mellanox" in n or "ConnectX" in n:       # lspci 38자 컷에 [ConnectX-6] 짤림 대비
        return "ConnectX-6"
    m = re.search(r"\[([^\]]+)\]", n)
    if m:
        return m.group(1)
    if label == "NVMe":
        return "NVMe"
    if "Intel" in n and label == "NIC":
        return "Intel-NIC"
    return n[:10]

def _shortbus(bdf):
    return bdf.lower().split(":", 1)[-1]          # "0000:31:00.0" → "31:00.0"

def build_names(paths):
    """{짧은버스 → 친근한 이름}. GPU는 nvidia-smi, NIC/NVMe는 lspci."""
    names = {}
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=pci.bus_id,name",
                              "--format=csv,noheader"], capture_output=True, text=True).stdout
        for l in out.splitlines():
            p = [x.strip() for x in l.split(",", 1)]
            if len(p) == 2:
                names[_shortbus(p[0])] = _short_gpu(p[1])
    except Exception:
        pass
    for p in paths:
        k = _shortbus(p["bdf"])
        names.setdefault(k, _short_dev(p.get("name", ""), p["label"]))
    return names


class DcgmStream(threading.Thread):
    """dcgmi dmon 을 백그라운드로 띄워 GPU별 (rx,tx) GB/s 최신값 유지."""
    def __init__(self, ms):
        super().__init__(daemon=True)
        self.ms = ms
        self.latest = {}          # gpu -> (rx_GBps, tx_GBps)
        self.busmap = self._busmap()
        self.err = None

    def _busmap(self):
        out = subprocess.run(["nvidia-smi", "--query-gpu=index,pci.bus_id",
                              "--format=csv,noheader"], capture_output=True, text=True).stdout
        m = {}
        for l in out.splitlines():
            p = [x.strip() for x in l.split(",")]
            if len(p) == 2:
                m[p[0]] = p[1]
        return m

    def run(self):
        try:
            p = subprocess.Popen(["dcgmi", "dmon", "-e", "1009,1010", "-d", str(self.ms)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except FileNotFoundError:
            self.err = "dcgmi 없음"; return
        got = False
        for line in p.stdout:
            m = re.match(r"GPU\s+(\d+)\s+(\S+)\s+(\S+)", line.strip())
            if not m:
                continue
            try:
                tx = float(m.group(2)) / 1e9   # bytes/s → GB/s
                rx = float(m.group(3)) / 1e9
            except ValueError:
                continue
            self.latest[m.group(1)] = (rx, tx)
            got = True
        if not got and self.err is None:
            self.err = "DCGM 데이터 없음 (nv-hostengine 실행 확인)"


def render(mode, ts, paths, row, gpu, names):
    out = ["\033[2J\033[H"]   # 화면 클리어 + 홈
    out.append(f"── mon_watch  mode={mode}  {ts} ──   (Ctrl-C 종료)\n")

    if mode in ("perf", "all") and row is not None:
        out.append("[perf+sysfs]")
        cap = {p["bdf"]: (p["cap_gbps"] or 0) for p in paths}
        for p in paths:
            bi = row.get(f"pcie.{p['label']}.{p['bdf']}.in", 0.0)
            bo = row.get(f"pcie.{p['label']}.{p['bdf']}.out", 0.0)
            c = cap[p["bdf"]]
            ip = f"{100*bi/c:3.0f}%" if c else "  -"
            op = f"{100*bo/c:3.0f}%" if c else "  -"
            nm = names.get(_shortbus(p["bdf"]), "")
            out.append(f"  {p['label']:<8}{nm:<11}{p['bdf']}  in {bi:6.2f}({ip})  out {bo:6.2f}({op})  cap {c:.0f}")
        out.append(f"  mem  R {row.get('mem.read',0):5.1f}  W {row.get('mem.write',0):5.1f}   "
                   f"UPI {row.get('upi.tx',0):5.2f}  GB/s")
        nz = [(k.split('.', 1)[1], row[k]) for k in row
              if k.startswith(("mlx.", "pfc.")) and isinstance(row[k], (int, float)) and row[k]]
        out.append("  경계Δ: " + (" ".join(f"{k}={v}" for k, v in nz) if nz else "0 (oob/cnp/pfc 무)"))

    if mode in ("gpu", "all") and gpu is not None:
        out.append("\n[GPU / DCGM]")
        if gpu.err and not gpu.latest:
            out.append(f"  ⚠️ {gpu.err}")
        for g in sorted(gpu.latest):
            rx, tx = gpu.latest[g]
            bus = gpu.busmap.get(g, "?")
            nm = names.get(_shortbus(bus), "")
            out.append(f"  GPU{g} {nm:<9}{bus}  rx {rx:6.2f}  tx {tx:6.2f}  GB/s")
    print("\n".join(out), flush=True)


def main():
    ap = argparse.ArgumentParser(description="통합 모니터링 실시간 watch")
    ap.add_argument("--mode", choices=["perf", "gpu", "all"], default="all")
    ap.add_argument("-i", "--interval", type=float, default=0.5, help="화면 갱신 주기(초)")
    ap.add_argument("--dev", default=os.environ.get("EXP_IB_DEV", "mlx5_0"))
    ap.add_argument("--netdev", default=os.environ.get("EXP_NETDEV", "ens9f0np0"))
    ap.add_argument("--ms", type=int, default=500, help="DCGM 샘플 간격(ms)")
    args = ap.parse_args()

    paths = discover_paths() if args.mode in ("perf", "all") else []
    names = build_names(paths)
    gpu = None
    if args.mode in ("gpu", "all"):
        gpu = DcgmStream(args.ms); gpu.start()

    try:
        while True:
            if args.mode in ("perf", "all"):
                row = collect_row(paths, args.dev, args.netdev, args.interval)  # interval 만큼 블록
                ts = row["ts"]
            else:
                time.sleep(args.interval)
                ts = time.strftime("%H:%M:%S")
                row = None
            render(args.mode, ts, paths, row, gpu, names)
    except KeyboardInterrupt:
        print("\n종료.")


if __name__ == "__main__":
    main()
