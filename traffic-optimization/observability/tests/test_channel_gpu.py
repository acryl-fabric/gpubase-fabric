# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""gpu 채널: DCGM 대응, 필드 확인, 스트림 창 평균·샘플 수, 첫 샘플 버림, 멎음·재시작·끄기, 프로세스 회수."""
import queue
import subprocess
import time

import pytest

from observability import topology as tp
from observability.channels import gpu as g
from observability.hostenv import HostEnv, Result

from fakehost import dev_node

# `dcgmi discovery -l` 의 알려진 형식(개발 노드 녹화는 X-06 에서 한다. UUID 는 가렸다)
DISCOVERY = """\
2 GPUs found.
+--------+----------------------------------------------------------------------+
| GPU ID | Device Information                                                   |
+--------+----------------------------------------------------------------------+
| 0      | Name: NVIDIA A100-PCIE-40GB                                          |
|        | PCI Bus ID: 00000000:31:00.0                                         |
|        | Device UUID: GPU-00000000-0000-0000-0000-000000000000                |
+--------+----------------------------------------------------------------------+
| 1      | Name: NVIDIA A100-PCIE-40GB                                          |
|        | PCI Bus ID: 00000000:4B:00.0                                         |
|        | Device UUID: GPU-00000000-0000-0000-0000-000000000001                |
+--------+----------------------------------------------------------------------+
"""
# 개발 노드의 실제 `dcgmi dmon -e 1009,1010` 출력 모양(값은 녹화에서)
DMON2 = ("#Entity    PCITX                       PCIRX\nID\n"
         "GPU 0      757413                      602386\nGPU 1      5597994                     4478395\n"
         "GPU 0      113619                      88257\nGPU 1      112806                      86383\n")
DMON5 = ("#Entity    PCITX       PCIRX       DRAMA\nID\n"
         "GPU 0      29696867779 828836      0.017\nGPU 1      N/A         N/A         0.000\n"
         "GPU 0      29699562495 397413      0.017\nGPU 1      N/A         N/A         0.000\n")
UNREACHABLE = ("Error: unable to establish a connection to the specified host: 127.0.0.1:1\n"
               "Error: Unable to connect to host engine. Host engine connection invalid/disconnected.\n")


def test_parse_discovery_maps_dcgm_ids_to_pci_addresses():
    assert g.parse_discovery(DISCOVERY) == {0: "00000000:31:00.0", 1: "00000000:4B:00.0"}


def test_dmon_parser_reads_columns_by_name_and_na_is_none():
    p = g.DmonParser([1009, 1010, 1005])
    rows = [p.feed(l) for l in DMON5.splitlines()]
    rows = [r for r in rows if r]
    assert rows[0] == (0, {1009: 29696867779.0, 1010: 828836.0, 1005: 0.017})
    assert rows[1] == (1, {1009: None, 1010: None, 1005: 0.0})
    assert p.feed("GPU 0 nan 1 0") == (0, {1009: None, 1010: 1.0, 1005: 0.0})     # 비유한 값은 없는 값


def runner(outputs):
    def run(cmd, timeout):
        key = cmd[1] if cmd[0] == "dcgmi" else cmd[0]
        o = outputs.get(key)
        if o is None:
            return Result("missing", None, "", "")
        return o if isinstance(o, Result) else Result("ok", 0, o, "")
    return run


@pytest.fixture
def topo_env(tmp_path):
    h = dev_node(tmp_path)

    def make(outputs, popen=None):
        env = HostEnv(root=h.root, runner=runner(outputs), popen=popen)
        return env, tp.build(env)
    return make


def test_probe_keeps_the_fields_dcgm_returns(topo_env):
    env, topo = topo_env({"discovery": DISCOVERY, "dmon": DMON2})
    ch = g.GpuChannel()
    fields, avail = ch.probe(env, topo, "always")
    assert {(f.target, f.metric) for f in fields} == {
        (t, m) for t in ("0000:31:00.0", "0000:4b:00.0") for m in ("pcie_to_host", "pcie_to_host_n", "pcie_from_host",
                                                                   "pcie_from_host_n")}
    f = next(x for x in fields if x.metric == "pcie_to_host" and x.target == "0000:31:00.0")
    assert (f.scope, f.direction, f.scale, f.topo_ref, f.verified, f.kind) == \
        ("pcie_tlp_with_headers", "to_host", 1e-9, "link:0000:31:00", "measured", "rate")
    assert "limit" not in f.dims
    n = next(x for x in fields if x.metric == "pcie_to_host_n")
    assert (n.role, n.quality_of) == ("quality", "pcie_to_host")
    assert ch._cmd(500) == ["dcgmi", "dmon", "-e", "1009,1010,1001,1002,1003,1004,1005,150,155,100,101,252", "-d", "500"]
    assert ("0000:31:00.0", "unsupported", "sm_active") in {(a.target, a.status, a.metric) for a in avail}


# 두 번째 시험 노드(RTX A6000, 쉬는 중)에서 시작 확인 명령 그대로의 실제 출력(한도 필드 250·164·113·114 포함)
DMON_ALL = ("#Entity   PCITX                       PCIRX                       GRACT        SMACT        SMOCC        "
            "TENSO        DRAMA        TMPTR        POWER             SMCLK        MMCLK        FBUSD             FBTTL"
            "             EPLMT             SMMAX        MMMAX\n"
            "ID                                                                                                        "
            "                          C            W                                                                  "
            "             W\n"
            "GPU 0     72276350                    41098317                    0.000        0.000        0.000        "
            "0.000        0.000        31           18.048            210          405          0                 49140"
            "             300.000           2100         8001\n"
            "GPU 0     3116944                     1773172                     0.000        0.000        0.000        "
            "0.000        0.000        31           18.048            210          405          0                 49140"
            "             300.000           2100         8001\n")


@pytest.mark.parametrize("mode", ["always", "profile"])
def test_both_modes_collect_activity_and_device_state_with_limits(topo_env, mode):
    disc = DISCOVERY.replace("00000000:4B:00.0", "00000000:CA:00.0")
    env, topo = topo_env({"discovery": disc, "dmon": DMON_ALL})
    ch = g.GpuChannel()
    fields, avail = ch.probe(env, topo, mode)
    gpu0 = {f.metric: f for f in fields if f.target == "0000:31:00.0" and f.role == "value"}
    assert set(gpu0) == {"pcie_to_host", "pcie_from_host", "gr_engine_active", "sm_active", "sm_occupancy",
                         "tensor_active", "dram_active", "temperature", "power", "sm_clock", "mem_clock", "mem_used"}
    assert (gpu0["sm_active"].unit, gpu0["sm_active"].kind, gpu0["sm_active"].scale) == ("ratio", "ratio", 1.0)
    assert {gpu0[m].kind for m in ("temperature", "power", "sm_clock", "mem_clock", "mem_used")} == {"gauge"}
    assert gpu0["mem_used"].dims["limit"] == pytest.approx(49140 / 1024) and gpu0["power"].dims["limit"] == 300
    assert (gpu0["sm_clock"].dims["limit"], gpu0["mem_clock"].dims["limit"]) == (2100, 8001)
    assert "limit" not in gpu0["temperature"].dims and gpu0["temperature"].unit == "degC"
    assert not any(f.metric in ("mem_total", "power_limit") for f in fields)       # 한도는 열이 아니다
    p = g.DmonParser(ch.fids)
    rows = [r for r in (p.feed(l) for l in DMON_ALL.splitlines()) if r]
    assert rows[1] == (0, {1009: 3116944.0, 1010: 1773172.0, 1001: 0.0, 1002: 0.0, 1003: 0.0, 1004: 0.0, 1005: 0.0,
                           150: 31.0, 155: 18.048, 100: 210.0, 101: 405.0, 252: 0.0})


def test_na_fields_are_unsupported_and_no_nvlink_without_active_links(topo_env):
    env, topo = topo_env({"discovery": DISCOVERY, "dmon": DMON5})
    fields, avail = g.GpuChannel().probe(env, topo, "profile")
    gpu1 = {f.metric for f in fields if f.target == "0000:4b:00.0" and f.role == "value"}
    assert gpu1 == {"dram_active"}                         # GPU 1 의 PCIe 는 N/A 만 왔다(SM 필드는 출력에 없다)
    assert ("0000:4b:00.0", "unsupported", "pcie_to_host") in {(a.target, a.status, a.metric) for a in avail}
    assert not any(f.metric.startswith("nvlink") for f in fields)     # 활성 NVLink 가 없다


def test_without_a_host_engine_there_are_no_gpu_columns(topo_env):
    env, topo = topo_env({"discovery": Result("error", 235, UNREACHABLE, "")})
    fields, avail = g.GpuChannel().probe(env, topo, "always")
    assert fields == [] and {a.status for a in avail} == {"unsupported"}
    assert "nvidia-dcgm" in avail[0].reason


def test_unmapped_gpu_is_recorded_without_a_topology_reference(topo_env):
    disc = DISCOVERY.replace("00000000:4B:00.0", "00000000:CA:00.0")
    env, topo = topo_env({"discovery": disc, "dmon": DMON2})
    fields, avail = g.GpuChannel().probe(env, topo, "always")
    assert "gpu-dcgm:1" in {f.target for f in fields}
    assert next(f for f in fields if f.target == "gpu-dcgm:1").topo_ref is None
    assert "unmapped" in next(a.reason for a in avail if a.target == "gpu-dcgm:1" and a.metric is None)


# --------------------------------------------------------------------------- 스트림

class Clock:
    def __init__(self):
        self.t = 100.0

    def now(self):
        return self.t


class FakeProc:
    def __init__(self):
        self.q = queue.Queue()
        self.stdout = iter(self.q.get, None)
        self.stderr = iter(())
        self.rc = None

    def feed(self, *lines):
        for l in lines:
            self.q.put(l + "\n")

    def end(self, rc=0):
        if self.rc is None:
            self.rc = rc
            self.q.put(None)

    def poll(self):
        return self.rc

    def terminate(self):
        self.end(-15)

    kill = terminate

    def wait(self, timeout=None):
        return self.rc


def settle(ch, gid=0, fid=1009, n=None):
    for _ in range(200):
        with ch.lock:
            if (n is None and ch.proc.q.empty()) or (n is not None and len(ch.samples.get((gid, fid), ())) >= n):
                time.sleep(0.01)
                return
        time.sleep(0.005)


@pytest.fixture
def stream(topo_env):
    procs = []

    def popen(cmd):
        p = FakeProc()
        procs.append(p)
        return p
    env, topo = topo_env({"discovery": DISCOVERY, "dmon": DMON2}, popen=popen)
    ch = g.GpuChannel(dcgm_ms=500)
    ch.probe(env, topo, "always")
    clock = Clock()
    ch.start(env, clock)
    ch.proc.feed("#Entity PCITX PCIRX", "ID", "GPU 0 9e12 9e12", "GPU 1 9e12 9e12")   # 첫 샘플(누적값)은 버린다
    settle(ch)
    yield ch, clock, procs
    ch.stop()


def test_window_mean_and_count_without_carrying_old_values(stream):
    ch, clock, procs = stream
    clock.t = 100.3
    ch.proc.feed("GPU 0 2e9 1e9", "GPU 1 4e9 0")
    settle(ch)
    clock.t = 100.6
    ch.proc.feed("GPU 0 4e9 3e9")
    settle(ch)
    clock.t = 101.0
    s = ch.read(ch.env, "gpu", clock)
    assert s.values["0:1009:mean"] == pytest.approx(3e9) and s.values["0:1009:n"] == 2
    assert s.values["1:1009:mean"] == pytest.approx(4e9) and s.values["1:1009:n"] == 1
    clock.t = 101.5                                 # 이 창에는 샘플이 없다: 이전 값을 이어 쓰지 않는다
    s = ch.read(ch.env, "gpu", clock)
    assert "0:1009:mean" not in s.values and s.values["0:1009:n"] == 0 and not s.fail


def test_a_stalled_field_is_empty_with_timeout(stream):
    ch, clock, procs = stream
    for k in range(8):                       # PCIRX 만 N/A 로 3.5초
        clock.t = 100.5 + k * 0.5
        ch.proc.feed("GPU 0 1e9 N/A", "GPU 1 1e9 1e9")
        settle(ch)
    s = ch.read(ch.env, "gpu", clock)
    assert "0:1010:mean" not in s.values and s.fail == {"0000:31:00.0": "timeout"}
    assert s.values["0:1009:n"] >= 1 and len(procs) == 1          # 필드 하나가 멎은 것으로는 다시 띄우지 않는다


def test_exited_stream_is_restarted_and_disabled_after_three_failures(stream):
    ch, clock, procs = stream
    ch.proc.end(1)
    clock.t = 101.0
    ch.read(ch.env, "gpu", clock)
    assert len(procs) == 2 and ch.failures == 1
    ch.proc.feed("#Entity PCITX PCIRX", "GPU 0 1 1", "GPU 1 1 1")     # 다시 띄운 뒤의 첫 샘플도 버린다
    settle(ch)
    clock.t = 101.3
    ch.proc.feed("GPU 0 5e9 5e9", "GPU 1 5e9 5e9")
    settle(ch)
    clock.t = 101.5
    s = ch.read(ch.env, "gpu", clock)
    assert s.values["0:1009:mean"] == pytest.approx(5e9) and ch.failures == 0     # 유효 값을 받아 되돌렸다
    for k in range(3):
        ch.proc.end(1)
        clock.t += 1
        ch.read(ch.env, "gpu", clock)
    assert ch.disabled and ("dcgm_disabled", "프로세스가 끝났다") in ch.events
    s = ch.read(ch.env, "gpu", clock)
    assert s.fail == {"0000:31:00.0": "error", "0000:4b:00.0": "error"}


def test_real_process_is_reaped_on_stop(topo_env, tmp_path):
    script = tmp_path / "dmon"
    script.write_text("#!/bin/sh\necho '#Entity PCITX PCIRX'\nwhile true; do echo 'GPU 0 1 1'; echo noise >&2; sleep 0.05; done\n")
    script.chmod(0o755)
    started = []

    def popen(cmd):
        p = subprocess.Popen([str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        started.append(p)
        return p
    env, topo = topo_env({"discovery": DISCOVERY, "dmon": DMON2}, popen=popen)
    ch = g.GpuChannel(dcgm_ms=500)
    ch.probe(env, topo, "always")
    ch.start(env, type("C", (), {"now": staticmethod(time.monotonic)})())
    time.sleep(0.3)
    ch.stop()
    assert started[0].poll() is not None
    assert all(not th.is_alive() for th in ch.threads)


# 두 번째 시험 노드에서 녹화한 실제 출력(UUID 는 가렸다). GPU 가 하나이고 NvSwitch·CPU 표가 뒤에 붙는다.
DISCOVERY_RECORDED = """\
1 GPU found.
+--------+----------------------------------------------------------------------+
| GPU ID | Device Information                                                   |
+--------+----------------------------------------------------------------------+
| 0      | Name: NVIDIA RTX A6000                                               |
|        | PCI Bus ID: 00000000:CA:00.0                                         |
|        | Device UUID: GPU-<UUID>                |
+--------+----------------------------------------------------------------------+
0 NvSwitches found.
+-----------+
| Switch ID |
+-----------+
+-----------+
0 CPUs found.
+--------+----------------------------------------------------------------------+
| CPU ID | Device Information                                                   |
+--------+----------------------------------------------------------------------+
+--------+----------------------------------------------------------------------+
"""


def test_recorded_discovery_output():
    assert g.parse_discovery(DISCOVERY_RECORDED) == {0: "00000000:CA:00.0"}


# `nvidia-smi --query-compute-apps=gpu_bus_id,pid --format=csv,noheader` 모양(개발 노드 출력, pid 는 바꿈)
APPS = "00000000:31:00.0, 1001\n00000000:31:00.0, 1002\n00000000:31:00.0, 1003\n"


class Tick:
    def __init__(self):
        self.t = 100.0

    def now(self):
        return self.t


def test_compute_apps_are_counted_per_gpu():
    assert g.parse_compute_apps(APPS) == {"0000:31:00.0": 3}
    assert g.parse_compute_apps("") == {} and g.parse_compute_apps("No running processes found\n") == {}


def test_process_count_every_5_seconds_with_zero_for_idle_gpus_and_empty_when_stale(topo_env):
    """GPU 를 나눠 쓰는 작업 수: 묶음 gpu_procs(5초), 쉬는 GPU 는 0, 마지막 결과가 15초 넘게 오래되면 빈 칸."""
    out = {"discovery": DISCOVERY, "dmon": DMON2, "nvidia-smi": APPS}
    env, topo = topo_env(out)
    ch = g.GpuChannel()
    fields, avail = ch.probe(env, topo, "always")
    procs = [f for f in fields if f.metric == "processes"]
    assert [(f.target, f.group, f.kind, f.unit) for f in procs] == \
        [("0000:31:00.0", "gpu_procs", "gauge", "count"), ("0000:4b:00.0", "gpu_procs", "gauge", "count")]
    assert ch.groups("profile")["gpu_procs"] == 5000
    ch.env, ch.clock = env, Tick()
    ch.poll_procs()                                       # start() 가 처음 한 번, 그 뒤 스레드가 5초마다
    snap = ch.read(env, "gpu_procs", ch.clock)
    assert snap.values == {"procs:0000:31:00.0": 3, "procs:0000:4b:00.0": 0} and not snap.fail
    ch.clock.t += 16                                      # nvidia-smi 가 멎었다
    snap = ch.read(env, "gpu_procs", ch.clock)
    assert snap.values == {} and snap.fail == {"0000:31:00.0": "timeout", "0000:4b:00.0": "timeout"}


def test_without_nvidia_smi_the_process_count_is_unsupported(topo_env):
    env, topo = topo_env({"discovery": DISCOVERY, "dmon": DMON2})
    fields, avail = g.GpuChannel().probe(env, topo, "always")
    assert not [f for f in fields if f.metric == "processes"]
    assert {(a.target, a.metric, a.status) for a in avail if a.metric == "processes"} == \
        {("0000:31:00.0", "processes", "unsupported"), ("0000:4b:00.0", "processes", "unsupported")}
