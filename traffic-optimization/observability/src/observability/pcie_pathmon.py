# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
pcie_pathmon — 노드 내 PCIe 경로별 사용량 모니터 (v0, 경로별 현황 전용)

무엇을 하나:
  각 PCIe 엔드포인트(GPU/NIC/NVMe/...)를 그 장치가 매달린 Intel IIO uncore PMU
  stack + port 에 매핑하고, free-running 대역폭 카운터로 경로별 in/out 대역폭을
  읽어 링크 용량 대비 사용률(%)로 보여준다.

무엇을 안 하나 (v0 scope):
  job 귀속(어느 프로세스가 썼나)은 하지 않는다. IIO-stack/port 단위라 "어느 경로가
  얼마나"까지만. job 귀속은 이후 DCGM/NCCL 상관 단계.

구조:
  코어 = discover_paths() + sample_once()  (라이브러리로 재사용)
  어댑터 = --once / --watch (CLI),  --csv,  --prometheus PORT (exporter)

IIO scale 보정:
  Ice Lake·Sapphire Rapids 계열의 bw_in 카운터는 32바이트마다 1씩 오르는데, 2025-04 이전 커널은
  sysfs .scale 을 4바이트로 알려 줘서 perf 값이 실제의 1/8 로 나온다. 그런 노드에서만 값에 8 을
  곱한다(아래 iio_scale_fix). 계수는 GPUBASE_FABRIC_IIO_SCALE_FIX 로 바꾸고, 1 이면 원시값이다.

전제:
  - Intel 서버 CPU (Ice Lake+ 확인됨). /sys/devices/uncore_iio_free_running_* 존재.
  - 대역폭 읽기에는 perf uncore 접근 권한 필요:
        sudo sysctl kernel.perf_event_paranoid=-1   (또는 perf 에 CAP_PERFMON)
    권한이 없으면 --discover(매핑 확인)까지는 root 없이 된다.
"""
import argparse, functools, glob, os, re, subprocess, sys, time

SYS_PCI = "/sys/bus/pci/devices"
SYS_UNC = "/sys/devices"
PROC_CPUINFO = "/proc/cpuinfo"

# IIO free-running bw_in 카운터의 단위. 아래 모델은 32바이트마다 1씩 오른다. 리눅스는 2025-04 의
# "perf/x86/intel/uncore: Fix the scale of IIO free running counters on SNR/ICX/SPR" 전까지 이 모델에도
# sysfs .scale 을 4바이트(3.814697266e-6 MiB)로 알려 줬고, 그 커널에서는 perf 값이 실제의 1/8 이다.
# 수정된 커널은 3.0517578125e-5 를 알려 준다. Skylake-SP 계열은 4바이트가 맞는 값이므로
# scale 만 보고 보정하면 안 되고 CPU 모델도 함께 본다.
IIO_SCALE_4B = 3.814697266e-6
IIO_32B_MODELS = {        # 커널이 32바이트 표를 쓰는 Intel family 6 모델
    0x86,                 # Snow Ridge
    0x6A, 0x6C,           # Ice Lake-SP, Ice Lake-D
    0x8F, 0xCF,           # Sapphire Rapids, Emerald Rapids
    0xAD, 0xAE,           # Granite Rapids, Granite Rapids-D
    0xAF, 0xB6, 0xDD,     # Sierra Forest, Grand Ridge, Clearwater Forest
}
IIO_SCALE_FIX_DEFAULT = 8.0   # 32 B / 4 B. 실측 7.84~7.97 (참값을 아는 GPU 복사·RDMA 수신과 비교)
IIO_SCALE_FIX_ENV = "GPUBASE_FABRIC_IIO_SCALE_FIX"

# 관심 장치 클래스 (PCI class code 상위 바이트)
CLASS_HINT = {
    "0x030": "GPU/VGA", "0x0302": "GPU", "0x0300": "VGA",
    "0x0207": "NIC-IB", "0x0200": "NIC", "0x0208": "NIC",
    "0x0108": "NVMe",
}

def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None

def _dev_class_label(bdf):
    cls = _read(f"{SYS_PCI}/{bdf}/class") or ""
    for pfx, lab in CLASS_HINT.items():
        if cls.startswith(pfx):
            return lab
    return None

def _rootport_of(bdf):
    """엔드포인트 bdf 의 상위 root port bdf (busXX:DD.F) 를 sysfs 경로에서 추출."""
    real = os.path.realpath(f"{SYS_PCI}/{bdf}")
    # 경로 예: .../pci0000:e2/0000:e2:02.0/0000:e3:00.0
    hits = re.findall(r"0000:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]", real)
    # 마지막이 자기 자신, 그 앞이 root port
    return hits[-2] if len(hits) >= 2 else None

def _iio_stack_map():
    """{rootbus(hex2): (stack_index, die)} 를 uncore_iio_free_running_*/dieX 에서 구성.
    die 파일은 uncore_iio_<N> 에 있으므로 그쪽을 읽고 free_running_<N> 과 같은 N을 쓴다."""
    m = {}
    for d in sorted(glob.glob(f"{SYS_UNC}/uncore_iio_*")):
        mm = re.search(r"/uncore_iio_(\d+)$", d)      # uncore_iio_free_running_N 은 제외, 두 자리 번호 포함
        if not mm:
            continue
        n = int(mm.group(1))
        for diefile in glob.glob(f"{d}/die*"):
            md = re.search(r"/die(\d+)$", diefile)
            if not md:
                continue
            die = int(md.group(1))
            val = _read(diefile)  # 예: "0000:16"
            if val:
                bus = val.split(":")[-1].lower()
                m[bus] = (n, die)
    return m

def _gts(s):
    m = re.search(r"([\d.]+)\s*GT/s", s or "")
    return float(m.group(1)) if m else None

def _link_cap_gbps(bdf):
    """단방향 이론 천장(GB/s). root 불필요.
    - idle 다운트레인 회피: current 가 아닌 max_link_speed.
    - 슬롯 천장 반영: 카드가 Gen5라도 루트포트(슬롯)가 Gen4면 Gen4가 상한.
      (*2 RTX PRO 4000: 카드 32GT/s(Gen5) but 루트포트 16GT/s(Gen4) → Gen4×16=31.5)"""
    dev_sp = _read(f"{SYS_PCI}/{bdf}/max_link_speed") or _read(f"{SYS_PCI}/{bdf}/current_link_speed")
    w = _read(f"{SYS_PCI}/{bdf}/max_link_width") or _read(f"{SYS_PCI}/{bdf}/current_link_width") or "0"
    rp = _rootport_of(bdf)
    rp_sp = _read(f"{SYS_PCI}/{rp}/max_link_speed") if rp else None
    speeds = [g for g in (_gts(dev_sp), _gts(rp_sp)) if g]
    if not speeds:
        return None
    gts = min(speeds)          # 카드 vs 슬롯 중 낮은 쪽
    width = int(w)
    # per-lane 유효 바이트/s: Gen1/2 = 8b/10b (×0.8/10), Gen3+ = 128b/130b (×~0.985/8)
    if gts <= 5.0:      # Gen1(2.5) / Gen2(5)
        byte_per_lane = gts * 1e9 * 0.8 / 8
    else:               # Gen3(8)/Gen4(16)/Gen5(32)
        byte_per_lane = gts * 1e9 * (128/130) / 8
    return byte_per_lane * width / 1e9  # GB/s

def _lspci_name(bdf):
    """lspci 장치 이름(클래스 접두어 제외). 없으면 빈 문자열.
    자르지 않고 전체를 돌려준다. 줄여서 보여 주는 것은 표시하는 쪽이 한다."""
    out = subprocess.run(["lspci", "-s", bdf.split(":", 1)[1]],
                         capture_output=True, text=True).stdout.strip()
    return out.split(": ", 1)[-1] if out else ""

def discover_paths():
    """경로 목록 반환: 각 항목 = dict(label,bdf,numa,stack,port,cap_gbps,name)."""
    stackmap = _iio_stack_map()
    paths = []
    for bdf in sorted(os.listdir(SYS_PCI)):
        lab = _dev_class_label(bdf)
        if not lab:
            continue
        rp = _rootport_of(bdf)
        if not rp:
            continue
        rp_bus, rp_dev = rp.split(":")[1], int(rp.split(":")[2].split(".")[0], 16)
        stack = stackmap.get(rp_bus.lower())
        if not stack:
            continue
        n, die = stack
        numa = _read(f"{SYS_PCI}/{bdf}/numa_node")
        name = _lspci_name(bdf) or lab
        paths.append(dict(label=lab, bdf=bdf, numa=numa, stack=n, die=die,
                          port=rp_dev, cap_gbps=_link_cap_gbps(bdf), name=name))
    # 같은 stack/port 를 공유하는 장치(예: NIC 2포트)는 하나로 접힘 — 그대로 둔다(경로=물리링크)
    return paths

def _free_running_events(stack):
    """해당 stack 의 free-running 이 실제 제공하는 (direction, port) 집합.
    플랫폼에 따라 bw_out 이 없을 수 있고(예: *2 는 bw_in 만), mgmt NIC 는 범위 밖 포트라
    존재하는 이벤트 파일만 내보내지 않으면 perf 가 syntax error 로 호출 전체를 죽인다."""
    found = set()
    for e in glob.glob(f"{SYS_UNC}/uncore_iio_free_running_{stack}/events/bw_*_port*"):
        m = re.search(r"(bw_in|bw_out)_port(\d+)$", e)  # .scale/.unit 은 $ 앵커로 배제
        if m:
            found.add((m.group(1), int(m.group(2))))
    return found

def _perf_events(paths):
    """스택의 존재하는 전 포트를 이벤트로. (루트포트 장치번호≠free-running 포트인덱스라
    특정 포트만 읽으면 빗나감 → 스택 단위 합산이 옳다. 같은 스택 다장치는 분리 불가 = 물리 공유.)"""
    ev = []
    for st in sorted({p["stack"] for p in paths}):
        for direction, port in sorted(_free_running_events(st)):
            ev.append(f"uncore_iio_free_running_{st}/{direction}_port{port}/")
    return ev

def _parse_perf_csv(out):
    """perf stat -x, 출력 파싱. --per-socket 이면 'S0,<ncpus>,val,unit,ev' 라
    앞의 소켓/ncpus 를 흡수하고 die 를 채운다. 일반 출력이면 die=None.
    yields (die, value, unit, event)."""
    for line in out.splitlines():
        f = line.split(",")
        if not f or not f[0].strip():
            continue
        die, idx = None, 0
        if re.match(r"S\d+$", f[0].strip()):        # --per-socket: S#,ncpus,val,unit,ev
            die, idx = int(f[0].strip()[1:]), 2
        if len(f) < idx + 3:
            continue
        try:
            val = float(f[idx])
        except ValueError:
            continue
        yield die, val, f[idx + 1].strip(), f[idx + 2].strip()

def sample_get(sample, p):
    """(die,stack) 단위 조회 + 폴백((die,stack)→(None,stack)→die무시)."""
    if not sample:
        return {"in": 0.0, "out": 0.0}
    for key in ((p.get("die"), p["stack"]), (None, p["stack"])):
        if key in sample:
            return sample[key]
    for (d, s), v in sample.items():
        if s == p["stack"]:
            return v
    return {"in": 0.0, "out": 0.0}

@functools.lru_cache(maxsize=None)
def _cpu_model(cpuinfo):
    """/proc/cpuinfo 의 (vendor_id, cpu family, model). 읽지 못하면 None."""
    text = _read(cpuinfo) or ""

    def field(name):
        m = re.search(rf"^{name}\s*:\s*(.+)$", text, re.M)
        return m.group(1).strip() if m else None

    try:
        return field("vendor_id"), int(field("cpu family")), int(field("model"))
    except (TypeError, ValueError):
        return None

@functools.lru_cache(maxsize=None)
def _iio_scale_is_stale(sys_unc, cpuinfo, stack, direction, port):
    """이 이벤트의 perf 값이 실제의 1/8 인가: 32바이트 단위 CPU 인데 커널이 4바이트 scale 을 알려 준다.
    커널 수정이 단위를 정한 것은 bw_in 뿐이라 bw_out 은 건드리지 않는다."""
    if direction != "bw_in":
        return False
    cpu = _cpu_model(cpuinfo)
    if not cpu or cpu[0] != "GenuineIntel" or cpu[1] != 6 or cpu[2] not in IIO_32B_MODELS:
        return False
    scale = _read(f"{sys_unc}/uncore_iio_free_running_{stack}/events/{direction}_port{port}.scale")
    try:
        return abs(float(scale) / IIO_SCALE_4B - 1) < 1e-3
    except (TypeError, ValueError):
        return False

def iio_scale_fix(stack, direction, port):
    """perf 가 준 IIO free-running 값에 곱할 계수. 보정 대상이 아니면 1.0."""
    if not _iio_scale_is_stale(SYS_UNC, PROC_CPUINFO, stack, direction, port):
        return 1.0
    return float(os.environ.get(IIO_SCALE_FIX_ENV, IIO_SCALE_FIX_DEFAULT))

def iio_scale_note(paths):
    """보정 대상 노드면 화면·로그에 붙일 한 줄, 아니면 빈 문자열."""
    for st in sorted({p["stack"] for p in paths}):
        for direction, port in sorted(_free_running_events(st)):
            if _iio_scale_is_stale(SYS_UNC, PROC_CPUINFO, st, direction, port):
                fix = iio_scale_fix(st, direction, port)
                if fix == 1.0:
                    return "IIO scale 보정 끔 (in 값이 실제의 1/8)"
                return f"IIO scale 보정 ×{fix:g}"
    return ""

def iio_gbps(val, unit, interval):
    """perf 가 준 IIO free-running 값 → GB/s. perf 는 sysfs .scale/.unit 을 적용해
    보통 MiB 로 준다(단위가 MiB 가 아니면 바이트로 본다)."""
    if unit.upper().startswith("MI"):
        return val * 1024 * 1024 / 1e9 / interval
    return val / 1e9 / interval

PERF_TIMEOUT_MARGIN = 10.0   # perf stat 이 interval 보다 이만큼 더 걸리면 멈춘 것으로 본다

def _perf_stat(events, interval, per_socket=True):
    """perf stat -a -x, 를 interval 초 실행하고 출력 텍스트(stderr)를 반환.
    권한 거부는 출력 그대로 돌려준다(호출한 쪽이 안내한다). perf 가 멈추거나 다른 이유로
    실패하면 RuntimeError: 수집 루프가 무한히 기다리거나 빈 출력을 0 으로 읽지 않게."""
    cmd = ["perf", "stat", "-a"] + (["--per-socket"] if per_socket else []) + ["-x", ","]
    # 콤마 조인 금지: 이벤트마다 -e 따로. (UPI 등 이벤트 내부 콤마와 구분자 충돌 회피)
    for e in events:
        cmd += ["-e", e]
    cmd += ["sleep", str(interval)]
    limit = interval + PERF_TIMEOUT_MARGIN
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=limit)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"perf stat 이 {limit:g}초 안에 끝나지 않아 중단한다") from None
    out = r.stderr  # perf stat -x 는 stderr
    if r.returncode != 0 and not _perf_denied(out):
        last = (out.strip().splitlines() or ["(출력 없음)"])[-1]
        raise RuntimeError(f"perf stat 실패(종료 코드 {r.returncode}): {last}")
    return out

def _perf_denied(out):
    return "perf_event_paranoid" in out or "Permission" in out or "Access" in out

def iio_sample(rows, interval):
    """_parse_perf_csv 가 낸 행들 → {(die,stack): {'in':GBps,'out':GBps}}. 스택의 포트는 합산한다.
    IIO free-running 이 아닌 행은 건너뛴다(lib_spine 은 IMC·UPI 와 한 번에 받는다)."""
    res = {}
    for die, val, unit, ev in rows:
        m = re.search(r"free_running_(\d+)/(bw_in|bw_out)_port(\d+)", ev)
        if not m:
            continue
        n, direction = int(m.group(1)), m.group(2)
        d = res.setdefault((die, n), {"in": 0.0, "out": 0.0})   # (die,stack) 단위로 포트 합산
        d["in" if direction == "bw_in" else "out"] += (
            iio_gbps(val, unit, interval) * iio_scale_fix(n, direction, int(m.group(3))))
    return res

def parse_iio_sample(out, interval):
    """perf stat 출력 → {(die,stack): {'in':GBps,'out':GBps}}."""
    return iio_sample(_parse_perf_csv(out), interval)

def sample_once(paths, interval=1.0):
    """perf 로 interval 초 동안 경로별 bw_in/bw_out 을 읽어 GB/s dict 반환.
    반환: {(die,stack,port): {'in':GBps,'out':GBps}}  / 권한 없으면 RuntimeError.

    ⚠️ dual-socket die-collision 수정(2026-08, *2): stack 번호가 소켓마다 중복되므로
       (예: A100=stack3/die0, RTX=stack3/die1, 둘 다 port2) --per-socket 으로 die 를
       분리하지 않으면 서로 다른 소켓의 동일 (stack,port) 장치 대역폭이 하나로 합쳐진다."""
    out = _perf_stat(sorted(set(_perf_events(paths))), interval)
    if _perf_denied(out):
        raise RuntimeError(
            "perf uncore 접근 거부. 다음 중 하나 필요:\n"
            "  sudo setcap cap_perfmon+ep <perf 실행 파일>   (Ubuntu: /usr/lib/linux-tools/$(uname -r)/perf.\n"
            "      PATH 의 perf 가 셸 스크립트이면 거기에 주는 권한은 효과가 없다)\n"
            "  또는  sudo sysctl kernel.perf_event_paranoid=-1   (노드의 모든 사용자에게 적용된다)")
    return parse_iio_sample(out, interval)

def _fmt_table(paths, sample):
    hdr = f"{'경로':<10}{'BDF':<14}{'NUMA':<5}{'stack.port':<11}" \
          f"{'in GB/s':>9}{'out GB/s':>10}{'cap':>8}{'in%':>6}{'out%':>6}"
    print(hdr); print("-" * len(hdr))
    for p in paths:
        s = sample_get(sample, p) if sample else {}
        cap = p["cap_gbps"] or 0
        bi, bo = s.get("in", 0), s.get("out", 0)
        ip = f"{100*bi/cap:5.1f}" if cap else "  n/a"
        op = f"{100*bo/cap:5.1f}" if cap else "  n/a"
        print(f"{p['label']:<10}{p['bdf']:<14}{str(p['numa']):<5}"
              f"{str(p['stack'])+'.'+str(p['port']):<11}"
              f"{bi:9.2f}{bo:10.2f}{(str(round(cap,1)) if cap else '?'):>8}{ip:>6}{op:>6}")

def _upi_sample(interval=1.0):
    """UPI(크로스소켓) 집계 대역폭 GB/s. perf 권한 없으면 None. root 없으면 구조뷰만."""
    ns = []
    for d in glob.glob(f"{SYS_UNC}/uncore_upi_*"):
        m = re.search(r"uncore_upi_(\d+)$", d)
        if m:
            ns.append(int(m.group(1)))
    if not ns:
        return None
    mult = float(os.environ.get("GPUBASE_FABRIC_UPI_MULT", "7.111"))  # B/flit, 보정하지 않은 계수
    events = [f"uncore_upi_{n}/event=0x02,umask=0x0f/" for n in sorted(set(ns))]
    out = _perf_stat(events, interval, per_socket=False)
    if _perf_denied(out):
        return None
    return parse_upi(out, mult, interval)

def parse_upi(out, mult, interval):
    """perf stat -x, (노드 합산) 출력의 UPI flit 수 × mult(B/flit) → GB/s."""
    tot = 0.0
    for line in out.splitlines():
        f = line.split(",")
        if len(f) < 3:
            continue
        try:
            v = float(f[0])
        except ValueError:
            continue
        if "upi" in f[2].lower():
            tot += v * mult
    return tot / 1e9 / interval

def _is_rdma(bdf):
    """이 PCI 기능에 RDMA 장치가 등록돼 있는가 (<bdf>/infiniband/<장치>)."""
    return os.path.isdir(f"{SYS_PCI}/{bdf}/infiniband")

def _gpu_rnic_cross_socket(paths):
    """GPU 와 RDMA NIC 이 서로 다른 NUMA 노드에 있는 조합이 하나라도 있는가."""
    gpus = {p["numa"] for p in paths if p["label"] in ("GPU/VGA", "GPU", "VGA")}
    rnics = {p["numa"] for p in paths if p["label"].startswith("NIC") and _is_rdma(p["bdf"])}
    return any(g != n for g in gpus for n in rnics)

def render_topo(paths, sample=None, upi=None):
    """소켓(NUMA)→IIO stack.port→엔드포인트 트리에 사용률을 오버레이."""
    from collections import defaultdict
    g = defaultdict(list)
    for p in paths:
        g[p["numa"]].append(p)
    numas = sorted(g.keys(), key=lambda x: (x is None, x))
    # GPU 와 RDMA NIC 이 같은 소켓에 있으면 GPUDirect RDMA 는 UPI 를 건너지 않는다
    note = "   ← GPUDirect RDMA GPU↔NIC 이 여기를 건넌다" if _gpu_rnic_cross_socket(paths) else ""
    tail = "" if sample else "   (구조만 — 대역폭은 --topo --once, perf 권한 필요)"
    if sample and iio_scale_note(paths):
        tail = f"   ({iio_scale_note(paths)})"
    print("# PCIe / UPI 토폴로지 + 사용률 오버레이" + tail + "\n")
    for i, nn in enumerate(numas):
        print(f"┌─ Socket / NUMA {nn}")
        for p in sorted(g[nn], key=lambda x: (x["stack"], x["port"])):
            cap = p["cap_gbps"] or 0
            head = f"│  IIO {p['stack']}.{p['port']}/die{p['die']} ── {p['label']:<8} {p['bdf']}"
            head += f"  cap={cap:.1f}" if cap else "  cap=?"
            if sample:
                s = sample_get(sample, p)
                ip = 100 * s["in"] / cap if cap else 0
                op = 100 * s["out"] / cap if cap else 0
                head += f"  in {s['in']:.1f}({ip:.0f}%) out {s['out']:.1f}({op:.0f}%)"
            print(head)
            print(f"│       └ {p['name']}")
        if i < len(numas) - 1:
            if upi is not None:
                u = f"tx≈{upi:.1f} GB/s"
            elif sample is not None:
                u = "n/a (uncore_upi 없음?)"
            else:
                u = "측정: --once"
            print(f"╞══ UPI (크로스소켓) ══  {u}{note}")
    print("└─")

def main():
    ap = argparse.ArgumentParser(prog="python -m observability.pcie_pathmon",
                                 description="노드 내 PCIe 경로별 사용량 (v0)")
    ap.add_argument("--discover", action="store_true", help="매핑만 출력 (root 불필요)")
    ap.add_argument("--topo", action="store_true",
                    help="토폴로지 트리로 렌더 (구조는 root 불필요, +--once 로 대역폭 오버레이)")
    ap.add_argument("--once", action="store_true", help="1회 샘플")
    ap.add_argument("--watch", action="store_true", help="주기 반복")
    ap.add_argument("-i", "--interval", type=float, default=1.0)
    ap.add_argument("--csv", metavar="FILE", help="CSV append 로그")
    ap.add_argument("--prometheus", type=int, metavar="PORT",
                    help="Prometheus exporter 로 노출 (경량 어댑터)")
    ap.add_argument("--prometheus-addr", default="127.0.0.1", metavar="ADDR",
                    help="exporter 를 열 주소 (기본 127.0.0.1: 이 노드 안에서만. 밖에서 가져가려면 0.0.0.0)")
    args = ap.parse_args()

    paths = discover_paths()
    if not paths:
        print("경로를 못 찾음. Intel IIO uncore PMU 가 있는 서버인지 확인.", file=sys.stderr)
        sys.exit(2)

    if args.topo:
        sample = upi = None
        if args.once or args.watch:
            try:
                sample = sample_once(paths, args.interval)
                upi = _upi_sample(args.interval)
            except RuntimeError as e:
                print(e, file=sys.stderr)
        render_topo(paths, sample, upi)
        return

    if args.discover or (not args.once and not args.watch and not args.prometheus):
        print(f"# 발견된 PCIe 경로 {len(paths)}개 (root 불필요)\n")
        _fmt_table(paths, sample=None)
        print("\n# 대역폭 읽기: --once / --watch  (perf uncore 권한 필요)")
        if iio_scale_note(paths):
            print(f"# {iio_scale_note(paths)}")
        return

    if args.prometheus:
        try:
            _serve_prometheus(paths, args.prometheus, args.interval, args.prometheus_addr)
        except RuntimeError as e:
            print(e, file=sys.stderr)
            sys.exit(2)
        return

    csv_f = open(args.csv, "a") if args.csv else None
    if csv_f and os.stat(args.csv).st_size == 0:
        csv_f.write("ts,label,bdf,stack,port,in_gbps,out_gbps,cap_gbps\n")
    try:
        while True:
            sample = sample_once(paths, args.interval)
            os.system("clear") if args.watch else None
            note = iio_scale_note(paths)
            print(f"# {time.strftime('%H:%M:%S')}  interval={args.interval}s" + (f"  {note}" if note else ""))
            _fmt_table(paths, sample)
            if csv_f:
                ts = time.strftime("%Y-%m-%dT%H:%M:%S")
                for p in paths:
                    s = sample_get(sample, p)
                    csv_f.write(f"{ts},{p['label']},{p['bdf']},{p['stack']},"
                                f"{p['port']},{s['in']:.4f},{s['out']:.4f},"
                                f"{p['cap_gbps'] or 0:.2f}\n")
                csv_f.flush()
            if not args.watch:
                break
    except KeyboardInterrupt:
        pass
    except RuntimeError as e:
        print(e, file=sys.stderr)
        sys.exit(2)
    finally:
        if csv_f:
            csv_f.close()

def _serve_prometheus(paths, port, interval, addr="127.0.0.1"):
    """exporter 는 인증이 없으므로 기본은 이 노드 안(127.0.0.1)에서만 연다."""
    try:
        from prometheus_client import start_http_server, Gauge
    except ImportError:
        print("prometheus_client 필요: pip install prometheus_client", file=sys.stderr)
        sys.exit(2)
    g_in = Gauge("gpubase_fabric_pcie_path_bw_in_gbps", "PCIe path inbound GB/s", ["label", "bdf"])
    g_out = Gauge("gpubase_fabric_pcie_path_bw_out_gbps", "PCIe path outbound GB/s", ["label", "bdf"])
    g_ut = Gauge("gpubase_fabric_pcie_path_util_pct", "PCIe path utilization %", ["label", "bdf", "dir"])
    start_http_server(port, addr=addr)
    print(f"# exporter on {addr}:{port}/metrics  interval={interval}s")
    while True:
        sample = sample_once(paths, interval)
        for p in paths:
            s = sample_get(sample, p)
            cap = p["cap_gbps"] or 0
            g_in.labels(p["label"], p["bdf"]).set(s["in"])
            g_out.labels(p["label"], p["bdf"]).set(s["out"])
            if cap:
                g_ut.labels(p["label"], p["bdf"], "in").set(100*s["in"]/cap)
                g_ut.labels(p["label"], p["bdf"], "out").set(100*s["out"]/cap)

if __name__ == "__main__":
    main()
