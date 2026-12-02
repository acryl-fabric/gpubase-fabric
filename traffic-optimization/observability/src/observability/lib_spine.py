# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
lib_spine — 노드 내/경계 통합 "시간정렬" 진단 수집기 (진단 substrate 의 척추)

한 샘플(row) = 한 타임스탬프에 정렬된 feature vector:
  [노드 내]  경로별 PCIe BW(iio) · UPI BW · 메모리 BW(imc)   ← perf uncore, 한 번의 perf stat
  [경계]     RNIC out_of_buffer / CNP / ECN                  ← mlx5 hw_counters delta
  [패브릭]   PFC 방출 vs 수신                                  ← ethtool -S delta

정렬 방식: 매 interval 마다
    A = sysfs 카운터 스냅샷
    perf stat -a -e <iio+imc+upi> sleep <interval>   ← 이 창이 "표준시"
    B = sysfs 카운터 스냅샷
    row = { ts, perf BW..., (B-A) delta... }
  sysfs delta 가 perf 창을 감싸므로 한 행이 자동 정렬된다.

권한: perf uncore(iio/imc/upi) 는 perf_event_paranoid<=0 또는 CAP_PERFMON 필요.
      없으면 그 값들만 0 이 되고(_perf_denied=1), mlx5/ethtool 은 root 없이 읽힌다.

한계: UPI 는 flit 수에 고정 계수(GPUBASE_FABRIC_UPI_MULT, 기본 7.111 B/flit)를 곱한 값이다.
      이 계수는 참값과 대조해 보정하지 않았으므로 upi.tx 는 상대 비교에만 쓴다.
"""
import argparse, glob, os, re, subprocess, sys, time

from . import pcie_pathmon
from .pcie_pathmon import (discover_paths, _perf_events, _read, _parse_perf_csv,  # 코어 재사용
                           _perf_stat, iio_sample, sample_get)
from .timestamps import ts_ms

SYS_IB = "/sys/class/infiniband"
IMC_BYTES_PER_CAS = 64
UPI_BYTES_PER_FLIT = float(os.environ.get("GPUBASE_FABRIC_UPI_MULT", "7.111"))  # 보정하지 않은 계수

MLX5_COUNTERS = [
    "out_of_buffer", "rx_discards",                                  # M1 역압
    "np_cnp_sent", "rp_cnp_handled", "np_ecn_marked_roce_packets",   # 외부 혼잡(ECN/CNP)
    "local_ack_timeout_err", "packet_seq_err", "implied_nak_seq_err",# 재전송(M2)
    "req_cqe_error", "resp_cqe_error",
    "rx_write_requests", "rx_read_requests",                         # 부하 정규화용
]

def _uncore_ns(prefix):
    ns = set()
    for d in glob.glob(f"{pcie_pathmon.SYS_UNC}/{prefix}_*"):
        m = re.search(re.escape(prefix) + r"_(\d+)$", d)
        if m:
            ns.add(int(m.group(1)))
    return sorted(ns)

def build_perf_events(paths):
    ev = list(_perf_events(paths))  # iio bw_in/out per path
    for n in _uncore_ns("uncore_imc"):
        ev += [f"uncore_imc_{n}/cas_count_read/", f"uncore_imc_{n}/cas_count_write/"]
    for n in _uncore_ns("uncore_upi"):
        # UNC_UPI_TxL_FLITS.ALL_DATA = event 0x02, umask 0x0f (Ice Lake 에서 값이 읽히는 것을 확인)
        ev.append(f"uncore_upi_{n}/event=0x02,umask=0x0f/")
    seen, out = set(), []
    for e in ev:
        if e not in seen:
            seen.add(e); out.append(e)
    return out

def _run_perf(events, interval):
    """--per-socket 로 die 분리 수집. 반환: ([(die,val,unit,ev), ...], denied)."""
    out = _perf_stat(events, interval)
    denied = ("perf_event_paranoid" in out) or ("Permission denied" in out) or ("Access denied" in out)
    return list(_parse_perf_csv(out)), denied

def default_rdma_dev():
    """RNIC 카운터를 읽을 RDMA 장치: 포트가 ACTIVE 인 첫 장치, 없으면 이름순 첫 장치,
    RDMA 장치가 없으면 빈 문자열."""
    try:
        devs = sorted(os.listdir(SYS_IB))
    except OSError:
        return ""
    port = os.environ.get("GPUBASE_FABRIC_IB_PORT", "1")
    for d in devs:
        if "ACTIVE" in (_read(f"{SYS_IB}/{d}/ports/{port}/state") or ""):
            return d
    return devs[0] if devs else ""

def default_netdev(dev):
    """RDMA 장치와 같은 PCI 기능에 달린 네트워크 인터페이스(pause 카운터용). 없으면 빈 문자열."""
    if not dev:
        return ""
    try:
        nets = sorted(os.listdir(f"{SYS_IB}/{dev}/device/net"))
    except OSError:
        return ""
    return nets[0] if nets else ""

def resolve_rdma(dev=None, netdev=None):
    """--dev/--netdev 가 주어지지 않았으면(None) 이 노드에서 찾는다.
    빈 문자열은 그 카운터를 읽지 않는다는 뜻이라 그대로 둔다."""
    if dev is None:
        dev = default_rdma_dev()
    if netdev is None:
        netdev = default_netdev(dev)
    return dev, netdev

def mlx5_snapshot(dev):
    if not dev:
        return {}
    port = os.environ.get("GPUBASE_FABRIC_IB_PORT", "1")
    base = f"{SYS_IB}/{dev}/ports/{port}/hw_counters"
    snap = {}
    for c in MLX5_COUNTERS:
        v = _read(f"{base}/{c}")
        if v is not None:
            try:
                snap[c] = int(v)
            except ValueError:
                pass
    return snap

ETHTOOL_TIMEOUT = 5.0   # 초. ethtool -S 는 보통 수십 ms 안에 끝난다

def ethtool_pause(netdev):
    if not netdev:
        return {}
    try:
        r = subprocess.run(["ethtool", "-S", netdev], capture_output=True, text=True,
                           timeout=ETHTOOL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ethtool -S {netdev} 가 {ETHTOOL_TIMEOUT:g}초 안에 끝나지 않아 중단한다") from None
    return parse_pause(r.stdout)

def parse_pause(text):
    """`ethtool -S` 출력 → {pause 카운터 이름: 값}."""
    snap = {}
    for line in text.splitlines():
        if "pause" in line.lower():
            k, _, val = line.strip().partition(":")
            try:
                snap[k.strip()] = int(val.strip())
            except ValueError:
                pass
    return snap

def _ordered_union(a, b):
    """a 의 키 순서를 따르고, b 에만 있는 키를 뒤에 붙인다(set 과 달리 실행마다 순서가 같다)."""
    return list(a) + [k for k in b if k not in a]

def collect_row(paths, dev, netdev, interval, tag=""):
    a_m = mlx5_snapshot(dev); a_e = ethtool_pause(netdev)
    t0 = ts_ms()   # ms 해상도(서브초 병합용) — merge_timeseries 와 동일 포맷
    rows, denied = _run_perf(build_perf_events(paths), interval)
    b_m = mlx5_snapshot(dev); b_e = ethtool_pause(netdev)

    row = {"ts": t0, "tag": tag}
    # perf 결과를 분류. iio 는 (die,stack) 단위, imc/upi 는 노드 합.
    iio = iio_sample(rows, interval)
    imc_r = imc_w = upi = 0.0
    for die, val, unit, ev in rows:
        if re.search(r"uncore_imc_\d+/cas_count_read", ev):
            imc_r += val * 1024 * 1024 if unit.upper().startswith("MI") else val * IMC_BYTES_PER_CAS
        elif re.search(r"uncore_imc_\d+/cas_count_write", ev):
            imc_w += val * 1024 * 1024 if unit.upper().startswith("MI") else val * IMC_BYTES_PER_CAS
        elif re.search(r"(uncore_upi_\d+|upi\d+_data)", ev):
            upi += val * UPI_BYTES_PER_FLIT
    # PCIe iio: pcie_pathmon 과 같은 조회(sample_get). 방향별로 따로 찾으면 한 소켓에 없는
    # 방향의 값을 같은 stack 번호를 쓰는 다른 소켓에서 가져오게 된다.
    for p in paths:
        s = sample_get(iio, p)
        for d in ("in", "out"):
            row[f"pcie.{p['label']}.{p['bdf']}.{d}"] = round(s[d], 3)
    row["mem.read"] = round(imc_r / 1e9 / interval, 3)
    row["mem.write"] = round(imc_w / 1e9 / interval, 3)
    row["upi.tx"] = round(upi / 1e9 / interval, 3)
    # 경계/패브릭 delta. 열 순서는 실행마다 같아야 한다: mlx 는 MLX5_COUNTERS 순, pause 는 ethtool 출력 순.
    for c in _ordered_union(a_m, b_m):
        row[f"mlx.{c}"] = b_m.get(c, 0) - a_m.get(c, 0)
    for c in _ordered_union(a_e, b_e):
        row[f"pfc.{c}"] = b_e.get(c, 0) - a_e.get(c, 0)
    row["_perf_denied"] = int(denied)
    return row

def _csv_header(path):
    """이미 있는 CSV 의 헤더 열 목록. 파일이 없거나 비어 있으면 None."""
    try:
        with open(path) as f:
            first = f.readline().strip()
    except OSError:
        return None
    return first.split(",") if first else None

def main():
    ap = argparse.ArgumentParser(prog="python -m observability.lib_spine",
                                 description="통합 시간정렬 진단 수집기(spine)")
    ap.add_argument("--dev", default=os.environ.get("GPUBASE_FABRIC_IB_DEV"),
                    help="RNIC 카운터를 읽을 RDMA 장치 (기본: 자동 탐지, ACTIVE 포트 우선. '' 이면 읽지 않음)")
    ap.add_argument("--netdev", default=os.environ.get("GPUBASE_FABRIC_NETDEV"),
                    help="pause 카운터를 읽을 인터페이스 (기본: --dev 장치의 인터페이스. '' 이면 읽지 않음)")
    ap.add_argument("-i", "--interval", type=float,
                    default=float(os.environ.get("GPUBASE_FABRIC_INTERVAL", "0.2")))
    ap.add_argument("--duration", type=float, default=0.0, help="초; 0이면 무한(Ctrl-C까지)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--csv")
    ap.add_argument("--tag", default="")
    args = ap.parse_args()

    paths = discover_paths()
    if not paths:
        print("경로 발견 실패 — Intel IIO uncore 없는 서버?", file=sys.stderr)
        sys.exit(2)

    dev, netdev = resolve_rdma(args.dev, args.netdev)
    if args.dev is None and dev:
        print(f"# RNIC 자동 탐지: {dev}" + (f" / {netdev}" if netdev else ""), file=sys.stderr)

    if pcie_pathmon.iio_scale_note(paths):
        print(f"# {pcie_pathmon.iio_scale_note(paths)}", file=sys.stderr)

    cols = None; f = None; appending = False
    if args.csv:
        cols = _csv_header(args.csv)     # 기존 파일에 덧붙일 때는 그 파일의 열 순서를 따른다
        appending = cols is not None
        f = open(args.csv, "a")
    warned = False; start = time.time()
    try:
        while True:
            row = collect_row(paths, dev, netdev, args.interval, args.tag)
            if row.get("_perf_denied") and not warned:
                print("⚠️ perf uncore 접근 거부 → PCIe/UPI/mem=0. "
                      "sudo sysctl kernel.perf_event_paranoid=-1", file=sys.stderr)
                warned = True
            if f:
                if cols is None:
                    cols = [k for k in row.keys() if not k.startswith("_")]
                    f.write(",".join(cols) + "\n")
                elif appending:
                    appending = False
                    extra = [k for k in row if not k.startswith("_") and k not in cols]
                    if extra:
                        print(f"⚠️ {args.csv} 의 헤더에 없는 열 {len(extra)}개는 기록하지 않는다: "
                              + ", ".join(extra), file=sys.stderr)
                f.write(",".join(str(row.get(c, "")) for c in cols) + "\n"); f.flush()
            else:
                print("  ".join(f"{k}={row[k]}" for k in row if not k.startswith("_")))
            if args.once:
                break
            if args.duration and (time.time() - start) >= args.duration:
                break
    except KeyboardInterrupt:
        pass
    except RuntimeError as e:      # perf·ethtool 이 멈추거나 실패: 0 을 쓰며 계속하지 않는다
        print(e, file=sys.stderr)
        sys.exit(2)
    finally:
        if f:
            f.close()

if __name__ == "__main__":
    main()
