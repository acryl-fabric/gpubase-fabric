# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
merge_timeseries — 이종 수집 CSV를 공통 벽시계 버킷으로 병합(2단계 정렬의 GPU 병합).

  lib_spine spine.csv (perf+sysfs+ethtool, ~0.2s)  ─┐
  gpu_pcie  gp.csv     (nvidia-smi, ~1s)           ─┴→ 공통 ts 버킷 기준 outer-join

정렬 원리(핵심):
  두 스트림 모두 time.strftime('%Y-%m-%dT%H:%M:%S') 초해상도 wall-clock ts 를 찍는다.
  → 버킷(기본 1s)으로 floor 한 ts 가 공통 키. nvidia-smi 가 ~1s 샘플이라 1s 버킷이 자연스럽다.
  버킷별 집계:  spine = 버킷 내 여러 행을 p50(기본)/mean 으로,  gpu = 버스별 pivot 평균.
  단위 통일: gpu rx/tx 는 MB/s → GB/s(÷1000) 로 변환해 spine 의 GB/s 와 같은 축.

⚠️ 계측 특성(실측 2026-08-05, *2):
  1) nvidia-smi dmon 은 콜드스타트 ~10s — 첫 샘플이 늦게 나온다. 측정 창 전에 예열
     (`nvidia-smi dmon -s t -c 3 >/dev/null`)하지 않으면 GPU 창이 spine 창과 안 겹칠 수 있다.
  2) 두 샘플러가 독립이라 1s 버킷이 경계에서 어긋날 수 있다. 겹침이 적으면 --bucket 2 로 완화.

용법:
  python -m observability.merge_timeseries --spine spine.csv --gpu gp.csv --out merged.csv [--bucket 1] [--agg p50|mean]
  (한쪽만 줘도 됨 — 그 스트림만 버킷 집계)
"""
import argparse, csv, statistics, sys, time

from .timestamps import FMT, to_epoch

def bucket_key(ts, bucket):
    """소수초 버킷 지원(0.01/0.1/0.5/1 ...). 정수 ms 로 floor 한 뒤 ms-ISO 키로 환원.
    부동소수 나머지(e % 0.1)로 내리면 버킷 경계에 정확히 놓인 샘플이 앞 버킷으로 넘어간다."""
    ms = round(to_epoch(ts) * 1000)
    step = round(bucket * 1000)
    if step < 1:
        raise ValueError("버킷은 1 ms 이상이어야 한다")
    ms -= ms % step
    return time.strftime(FMT, time.localtime(ms // 1000)) + f".{ms % 1000:03d}"

def agg(vals, how):
    vals = [v for v in vals if v is not None]
    if not vals:
        return ""
    if how == "mean":
        return round(statistics.mean(vals), 3)
    return round(statistics.median(vals), 3)  # p50(정상상태 중앙값)

def load_spine(path, bucket, how):
    """→ ({bucketkey: {col: agg}}, [numeric col 순서])."""
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return {}, []
    cols = [c for c in rows[0] if c != "ts"]
    buckets = {}
    for r in rows:
        k = bucket_key(r["ts"], bucket)
        d = buckets.setdefault(k, {})
        for c in cols:
            try:
                fv = float(r[c])
            except (ValueError, TypeError):
                continue  # tag 등 비수치는 스킵
            d.setdefault(c, []).append(fv)
    num_cols = [c for c in cols if any(c in d for d in buckets.values())]
    out = {k: {c: agg(d.get(c, []), how) for c in num_cols} for k, d in buckets.items()}
    return out, num_cols

def load_gpu(path, bucket, how):
    """→ ({bucketkey: {col: val}}, [col 순서]). 버스별로 rx/tx pivot, MB/s→GB/s."""
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return {}, []
    buses = []
    buckets = {}
    for r in rows:
        k = bucket_key(r["ts"], bucket)
        bus = r.get("bus", "?")
        if bus not in buses:
            buses.append(bus)
        d = buckets.setdefault(k, {}).setdefault(bus, {"rx": [], "tx": []})
        try:
            d["rx"].append(float(r["rxpci_MBps"]) / 1000.0)  # MB/s → GB/s
            d["tx"].append(float(r["txpci_MBps"]) / 1000.0)
        except (ValueError, TypeError, KeyError):
            pass
    buses.sort()
    cols = []
    for b in buses:
        cols += [f"gpu.{b}.rx_GBps", f"gpu.{b}.tx_GBps"]
    out = {}
    for k, perbus in buckets.items():
        row = {}
        for b in buses:
            d = perbus.get(b)
            row[f"gpu.{b}.rx_GBps"] = agg(d["rx"], how) if d else ""
            row[f"gpu.{b}.tx_GBps"] = agg(d["tx"], how) if d else ""
        out[k] = row
    return out, cols

def main():
    ap = argparse.ArgumentParser(prog="python -m observability.merge_timeseries",
                                 description="이종 수집 CSV 공통 벽시계 버킷 병합")
    ap.add_argument("--spine", help="lib_spine spine.csv")
    ap.add_argument("--gpu", help="gpu_pcie gp.csv")
    ap.add_argument("--out", required=True)
    ap.add_argument("--bucket", type=float, default=1.0,
                    help="버킷 크기(초, 소수 가능: 0.01/0.1/0.5). 기본 1.0")
    ap.add_argument("--agg", choices=["p50", "mean"], default="p50")
    args = ap.parse_args()

    if not args.spine and not args.gpu:
        print("--spine 또는 --gpu 중 최소 하나 필요", file=sys.stderr); sys.exit(2)
    if args.bucket < 0.001:
        print("--bucket 은 0.001(1 ms) 이상이어야 한다", file=sys.stderr); sys.exit(2)

    spine, scols = load_spine(args.spine, args.bucket, args.agg) if args.spine else ({}, [])
    gpu, gcols = load_gpu(args.gpu, args.bucket, args.agg) if args.gpu else ({}, [])

    keys = sorted(set(spine) | set(gpu))
    cols = ["ts"] + scols + gcols
    n_both = sum(1 for k in keys if k in spine and k in gpu)
    with open(args.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for k in keys:
            row = [k]
            row += [spine.get(k, {}).get(c, "") for c in scols]
            row += [gpu.get(k, {}).get(c, "") for c in gcols]
            w.writerow(row)
    print(f"병합 완료 → {args.out}")
    print(f"  버킷 {len(keys)}개 (spine {len(spine)} · gpu {len(gpu)} · 양쪽겹침 {n_both})")
    print(f"  열 {len(cols)}개, 버킷={args.bucket}s, 집계={args.agg}")

if __name__ == "__main__":
    main()
