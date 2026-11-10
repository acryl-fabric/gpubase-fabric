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

⚠️ UNTESTED — *2 첫 실행 시 00_preflight.sh 로 검증 후 사용.
   특히 UPI 바이트 환산(EXP_UPI_MULT), imc/iio/upi 이벤트 문자열이 perf 출력과 맞는지 확인.
"""
import argparse, glob, os, re, subprocess, sys, time

from .pcie_pathmon import discover_paths, _perf_events, _read, _parse_perf_csv  # 코어 재사용

IMC_BYTES_PER_CAS = 64
UPI_BYTES_PER_FLIT = float(os.environ.get("EXP_UPI_MULT", "7.111"))  # ⚠️ *2에서 검증

MLX5_COUNTERS = [
    "out_of_buffer", "rx_discards",                                  # M1 역압
    "np_cnp_sent", "rp_cnp_handled", "np_ecn_marked_roce_packets",   # 외부 혼잡(ECN/CNP)
    "local_ack_timeout_err", "packet_seq_err", "implied_nak_seq_err",# 재전송(M2)
    "req_cqe_error", "resp_cqe_error",
    "rx_write_requests", "rx_read_requests",                         # 부하 정규화용
]

def _uncore_ns(prefix):
    ns = set()
    for d in glob.glob(f"/sys/devices/{prefix}_*"):
        m = re.search(re.escape(prefix) + r"_(\d+)$", d)
        if m:
            ns.add(int(m.group(1)))
    return sorted(ns)

def build_perf_events(paths):
    ev = list(_perf_events(paths))  # iio bw_in/out per path
    for n in _uncore_ns("uncore_imc"):
        ev += [f"uncore_imc_{n}/cas_count_read/", f"uncore_imc_{n}/cas_count_write/"]
    for n in _uncore_ns("uncore_upi"):
        # UNC_UPI_TxL_FLITS.ALL_DATA = event 0x02, umask 0x0f (Ice Lake). ⚠️ 검증 필요.
        ev.append(f"uncore_upi_{n}/event=0x02,umask=0x0f/")
    seen, out = set(), []
    for e in ev:
        if e not in seen:
            seen.add(e); out.append(e)
    return out

def _run_perf(events, interval):
    """--per-socket 로 die 분리 수집. 반환: ([(die,val,unit,ev), ...], denied)."""
    cmd = ["perf", "stat", "-a", "--per-socket", "-x", ","]  # 이벤트마다 -e 따로(콤마충돌 회피)
    for e in events:
        cmd += ["-e", e]
    cmd += ["sleep", str(interval)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    out = r.stderr  # perf stat -x 는 stderr
    denied = ("perf_event_paranoid" in out) or ("Permission denied" in out) or ("Access denied" in out)
    return list(_parse_perf_csv(out)), denied

def _iio_gbps(v, interval):
    val, unit = v
    if unit.upper().startswith("MI"):     # MiB
        return val * 1024 * 1024 / 1e9 / interval
    return val / 1e9 / interval

def mlx5_snapshot(dev):
    if not dev:
        return {}
    port = os.environ.get("EXP_IB_PORT", "1")
    base = f"/sys/class/infiniband/{dev}/ports/{port}/hw_counters"
    snap = {}
    for c in MLX5_COUNTERS:
        v = _read(f"{base}/{c}")
        if v is not None:
            try:
                snap[c] = int(v)
            except ValueError:
                pass
    return snap

def ethtool_pause(netdev):
    if not netdev:
        return {}
    r = subprocess.run(["ethtool", "-S", netdev], capture_output=True, text=True)
    snap = {}
    for line in r.stdout.splitlines():
        if "pause" in line.lower():
            k, _, val = line.strip().partition(":")
            try:
                snap[k.strip()] = int(val.strip())
            except ValueError:
                pass
    return snap

def collect_row(paths, dev, netdev, interval, tag=""):
    a_m = mlx5_snapshot(dev); a_e = ethtool_pause(netdev)
    _t = time.time()   # ms 해상도(서브초 병합용) — merge_timeseries 와 동일 포맷
    t0 = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(_t)) + f".{int((_t % 1) * 1000):03d}"
    rows, denied = _run_perf(build_perf_events(paths), interval)
    b_m = mlx5_snapshot(dev); b_e = ethtool_pause(netdev)

    row = {"ts": t0, "tag": tag}
    # perf 결과를 die-aware 로 분류. iio 는 (die,stack,dir,port), imc/upi 는 노드 합.
    iio = {}
    imc_r = imc_w = upi = 0.0
    for die, val, unit, ev in rows:
        m = re.search(r"free_running_(\d+)/(bw_in|bw_out)_port(\d+)", ev)
        if m:
            gb = val * 1024 * 1024 / 1e9 / interval if unit.upper().startswith("MI") \
                 else val / 1e9 / interval
            key = (die, int(m.group(1)), m.group(2))       # (die,stack,dir), 포트 합산
            iio[key] = iio.get(key, 0.0) + gb
        elif re.search(r"uncore_imc_\d+/cas_count_read", ev):
            imc_r += val * 1024 * 1024 if unit.upper().startswith("MI") else val * IMC_BYTES_PER_CAS
        elif re.search(r"uncore_imc_\d+/cas_count_write", ev):
            imc_w += val * 1024 * 1024 if unit.upper().startswith("MI") else val * IMC_BYTES_PER_CAS
        elif re.search(r"(uncore_upi_\d+|upi\d+_data)", ev):
            upi += val * UPI_BYTES_PER_FLIT
    # PCIe iio: die-collision 회피 — (die,stack,port) 로 조회, 폴백 순서대로
    for p in paths:
        for d, dev_ev in (("in", "bw_in"), ("out", "bw_out")):
            gb = iio.get((p.get("die"), p["stack"], dev_ev))
            if gb is None:
                gb = iio.get((None, p["stack"], dev_ev))
            if gb is None:
                for (dd, ss, dr), v in iio.items():
                    if ss == p["stack"] and dr == dev_ev:
                        gb = v; break
            row[f"pcie.{p['label']}.{p['bdf']}.{d}"] = round(gb or 0.0, 3)
    row["mem.read"] = round(imc_r / 1e9 / interval, 3)
    row["mem.write"] = round(imc_w / 1e9 / interval, 3)
    row["upi.tx"] = round(upi / 1e9 / interval, 3)
    # 경계/패브릭 delta
    for c in set(a_m) | set(b_m):
        row[f"mlx.{c}"] = b_m.get(c, 0) - a_m.get(c, 0)
    for c in set(a_e) | set(b_e):
        row[f"pfc.{c}"] = b_e.get(c, 0) - a_e.get(c, 0)
    row["_perf_denied"] = int(denied)
    return row

def main():
    ap = argparse.ArgumentParser(description="통합 시간정렬 진단 수집기(spine)")
    ap.add_argument("--dev", default=os.environ.get("EXP_IB_DEV", ""))
    ap.add_argument("--netdev", default=os.environ.get("EXP_NETDEV", ""))
    ap.add_argument("-i", "--interval", type=float,
                    default=float(os.environ.get("EXP_INTERVAL", "0.2")))
    ap.add_argument("--duration", type=float, default=0.0, help="초; 0이면 무한(Ctrl-C까지)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--csv")
    ap.add_argument("--tag", default="")
    args = ap.parse_args()

    paths = discover_paths()
    if not paths:
        print("경로 발견 실패 — Intel IIO uncore 없는 서버?", file=sys.stderr)
        sys.exit(2)

    cols = None; f = None; newfile = False
    if args.csv:
        newfile = (not os.path.exists(args.csv)) or os.stat(args.csv).st_size == 0
        f = open(args.csv, "a")
    warned = False; start = time.time()
    try:
        while True:
            row = collect_row(paths, args.dev, args.netdev, args.interval, args.tag)
            if row.get("_perf_denied") and not warned:
                print("⚠️ perf uncore 접근 거부 → PCIe/UPI/mem=0. "
                      "sudo sysctl kernel.perf_event_paranoid=-1", file=sys.stderr)
                warned = True
            if f:
                if cols is None:
                    cols = [k for k in row.keys() if not k.startswith("_")]
                    if newfile:
                        f.write(",".join(cols) + "\n")
                f.write(",".join(str(row.get(c, "")) for c in cols) + "\n"); f.flush()
            else:
                print("  ".join(f"{k}={row[k]}" for k in row if not k.startswith("_")))
            if args.once:
                break
            if args.duration and (time.time() - start) >= args.duration:
                break
    except KeyboardInterrupt:
        pass
    finally:
        if f:
            f.close()

if __name__ == "__main__":
    main()
