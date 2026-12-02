# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcie_pathmon: sysfs 토폴로지 발견, 링크 용량, perf 출력 파싱."""
import pytest

from observability import pcie_pathmon as pm

MIB = 1024 * 1024


def _dual_socket(fs):
    """같은 IIO stack 번호(3)가 두 소켓에 있는 듀얼소켓 노드.
    소켓0: GPU(31:00.0) ← root port 30:02.0, 소켓1: GPU(ca:00.0) ← root port c9:02.0."""
    fs.iio_stack(3, die=0, root_bus="30")
    fs.iio_stack(3, die=1, root_bus="c9")
    fs.endpoint("0000:31:00.0", "0000:30:02.0", cls="0x030200", numa=0)
    fs.endpoint("0000:ca:00.0", "0000:c9:02.0", cls="0x030000", numa=1,
                max_speed="32.0 GT/s PCIe")


# --------------------------------------------------------------------------- perf 파싱

def test_parse_perf_csv_reads_socket_prefix():
    out = ("S0,32,100.00,MiB,uncore_iio_free_running_3/bw_in_port0/,1000,100.00,,\n"
           "S1,32,7.5,MiB,uncore_iio_free_running_3/bw_in_port2/,1000,100.00,,\n")
    assert list(pm._parse_perf_csv(out)) == [
        (0, 100.0, "MiB", "uncore_iio_free_running_3/bw_in_port0/"),
        (1, 7.5, "MiB", "uncore_iio_free_running_3/bw_in_port2/"),
    ]


def test_parse_perf_csv_without_socket_prefix_and_skips_uncounted():
    out = ("1234,,uncore_upi_0/event=0x02,umask=0x0f/,1000,100.00,,\n"
           "<not counted>,,uncore_upi_1/event=0x02,umask=0x0f/,0,100.00,,\n"
           "\n"
           "S0,32,<not supported>,,uncore_iio_free_running_0/bw_in_port0/,0,100.00,,\n")
    # 이벤트 이름 안의 콤마에서 잘린다. UPI 는 접두어(uncore_upi_N)로 판정하므로 충분하다.
    assert list(pm._parse_perf_csv(out)) == [(None, 1234.0, "", "uncore_upi_0/event=0x02")]


def test_iio_gbps_converts_mib_and_bytes():
    assert pm.iio_gbps(1000, "MiB", 1.0) == pytest.approx(1000 * MIB / 1e9)
    assert pm.iio_gbps(2e9, "", 0.5) == pytest.approx(4.0)


def test_iio_sample_separates_sockets_and_sums_ports(perf_out):
    """듀얼소켓 die 충돌 수정: stack 번호가 같아도 소켓(die)별로 따로 집계하고,
    루트포트 번호와 free-running 포트 인덱스가 달라 스택의 모든 포트를 합산한다."""
    ev = "uncore_iio_free_running_3/{}_port{}/"
    out = perf_out((0, 100, "MiB", ev.format("bw_in", 0)),
                   (0, 50, "MiB", ev.format("bw_in", 2)),
                   (1, 10, "MiB", ev.format("bw_in", 2)),
                   (1, 4, "MiB", ev.format("bw_out", 1)))
    s = pm.parse_iio_sample(out, interval=0.5)
    assert set(s) == {(0, 3), (1, 3)}
    assert s[(0, 3)]["in"] == pytest.approx(150 * MIB / 1e9 / 0.5)
    assert s[(1, 3)]["in"] == pytest.approx(10 * MIB / 1e9 / 0.5)
    assert s[(1, 3)]["out"] == pytest.approx(4 * MIB / 1e9 / 0.5)
    assert s[(0, 3)]["out"] == 0.0


def test_sample_get_looks_up_die_then_falls_back():
    sample = {(0, 3): {"in": 1.0, "out": 0.0}, (1, 3): {"in": 2.0, "out": 0.0},
              (None, 5): {"in": 3.0, "out": 0.0}}
    assert pm.sample_get(sample, {"die": 1, "stack": 3})["in"] == 2.0
    assert pm.sample_get(sample, {"die": 0, "stack": 5})["in"] == 3.0   # die 없는 출력
    assert pm.sample_get(sample, {"die": 0, "stack": 9}) == {"in": 0.0, "out": 0.0}
    assert pm.sample_get({}, {"die": 0, "stack": 3}) == {"in": 0.0, "out": 0.0}


def test_sample_once_raises_when_perf_is_denied(monkeypatch):
    monkeypatch.setattr(pm, "_perf_stat", lambda events, interval, per_socket=True:
                        "Error:\nAccess to performance monitoring and observability operations "
                        "is limited.\nperf_event_paranoid setting is 4\n")
    with pytest.raises(RuntimeError, match="perf_event_paranoid") as e:
        pm.sample_once([], 0.1)
    hint = str(e.value)
    # 필요한 권한만 안내한다: cap_sys_ptrace 는 다른 프로세스의 메모리까지 읽게 한다
    assert "cap_perfmon+ep" in hint and "ptrace" not in hint
    assert hint.index("cap_perfmon") < hint.index("perf_event_paranoid=-1")    # 범위가 좁은 쪽을 먼저


def test_parse_upi_multiplies_flits_by_bytes_per_flit():
    out = ("1000,,uncore_upi_0/event=0x02,umask=0x0f/,1000,100.00,,\n"
           "3000,,uncore_upi_1/event=0x02,umask=0x0f/,1000,100.00,,\n"
           "5,,cycles,1000,100.00,,\n")
    assert pm.parse_upi(out, mult=8.0, interval=2.0) == pytest.approx(4000 * 8.0 / 1e9 / 2.0)


def test_upi_bytes_per_flit_can_be_set_from_the_environment(sysfs, monkeypatch):
    sysfs.uncore("uncore_upi_0")
    monkeypatch.setattr(pm, "_perf_stat", lambda events, interval, per_socket=True:
                        "1000,,uncore_upi_0/event=0x02,umask=0x0f/,1000,100.00,,\n")
    monkeypatch.setenv("GPUBASE_FABRIC_UPI_MULT", "8")
    assert pm._upi_sample(1.0) == pytest.approx(1000 * 8 / 1e9)


# --------------------------------------------------------------------------- perf 실행

class _Done:
    def __init__(self, returncode, stderr):
        self.returncode, self.stderr, self.stdout = returncode, stderr, ""


def test_perf_stat_gives_up_instead_of_blocking(monkeypatch):
    """perf 가 멈추면 수집 루프가 무한히 기다리지 않는다."""
    seen = {}

    def stuck(cmd, **kw):
        seen.update(kw)
        raise pm.subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(pm.subprocess, "run", stuck)
    with pytest.raises(RuntimeError, match="끝나지 않아"):
        pm._perf_stat(["cycles"], 0.5)
    assert seen["timeout"] == 0.5 + pm.PERF_TIMEOUT_MARGIN


def test_perf_stat_raises_when_perf_fails_for_another_reason(monkeypatch):
    """종료 코드를 보지 않으면 실패한 실행의 빈 출력이 0 으로 읽힌다(실측: 없는 이벤트는 129)."""
    monkeypatch.setattr(pm.subprocess, "run",
                        lambda cmd, **kw: _Done(129, "event syntax error: 'x'\n"))
    with pytest.raises(RuntimeError, match="종료 코드 129"):
        pm._perf_stat(["x"], 0.1)


def test_perf_stat_leaves_permission_errors_to_the_caller(monkeypatch):
    denied = "Error:\nAccess to performance monitoring is limited.\nperf_event_paranoid setting is 4\n"
    monkeypatch.setattr(pm.subprocess, "run", lambda cmd, **kw: _Done(255, denied))
    assert pm._perf_stat(["x"], 0.1) == denied


def test_main_stops_with_a_message_when_perf_fails(monkeypatch, capsys):
    path = {"label": "GPU", "bdf": "0000:31:00.0", "numa": 0, "die": 0, "stack": 3,
            "port": 2, "cap_gbps": 31.5, "name": ""}
    monkeypatch.setattr(pm, "discover_paths", lambda: [path])

    def stuck(paths, interval):
        raise RuntimeError("perf stat 이 11초 안에 끝나지 않아 중단한다")

    monkeypatch.setattr(pm, "sample_once", stuck)
    monkeypatch.setattr("sys.argv", ["pcie_pathmon", "--once"])
    with pytest.raises(SystemExit) as e:
        pm.main()
    assert e.value.code == 2
    assert "끝나지 않아" in capsys.readouterr().err


# --------------------------------------------------------------------------- IIO scale 보정

ICE_LAKE, SAPPHIRE_RAPIDS, SKYLAKE = 0x6A, 0x8F, 0x55
SCALE_4B, SCALE_32B = "3.814697266e-6", "3.0517578125e-5"
NIC_IN = "uncore_iio_free_running_0/bw_in_port2/"


def test_stale_iio_scale_is_corrected_on_ice_lake(sysfs, perf_out):
    """Ice Lake 의 bw_in 은 32바이트마다 오르는데 수정 전 커널은 4바이트 scale 을 알려 준다.
    실측: RDMA 로 22.5 GB/s 를 받는 동안 perf 값은 2.83 GB/s(2699 MiB/s)였다."""
    sysfs.cpu(ICE_LAKE)
    sysfs.iio_stack(0, die=0, root_bus="16", scale=SCALE_4B)
    s = pm.parse_iio_sample(perf_out((0, 2699, "MiB", NIC_IN)), 1.0)
    assert s[(0, 0)]["in"] == pytest.approx(8 * 2699 * MIB / 1e9)
    assert s[(0, 0)]["in"] == pytest.approx(22.5, rel=0.01)


def test_fixed_kernel_scale_is_left_alone(sysfs, perf_out):
    """수정된 커널은 32바이트 scale 을 알려 주고 perf 가 이미 맞는 값을 준다. 또 곱하면 8배가 된다."""
    sysfs.cpu(ICE_LAKE)
    sysfs.iio_stack(0, die=0, root_bus="16", scale=SCALE_32B)
    s = pm.parse_iio_sample(perf_out((0, 21592, "MiB", NIC_IN)), 1.0)
    assert s[(0, 0)]["in"] == pytest.approx(21592 * MIB / 1e9)


@pytest.mark.parametrize("cpu", [
    dict(model=SKYLAKE),                              # Skylake-SP 계열은 4바이트가 맞는 값이다
    dict(model=ICE_LAKE, vendor="AuthenticAMD"),
    dict(model=ICE_LAKE, family=19),
    None,                                             # /proc/cpuinfo 를 읽지 못함
])
def test_four_byte_scale_is_not_corrected_on_other_cpus(sysfs, perf_out, cpu):
    if cpu:
        sysfs.cpu(**cpu)
    sysfs.iio_stack(0, die=0, root_bus="16", scale=SCALE_4B)
    s = pm.parse_iio_sample(perf_out((0, 1000, "MiB", NIC_IN)), 1.0)
    assert s[(0, 0)]["in"] == pytest.approx(1000 * MIB / 1e9)


def test_only_inbound_counters_are_corrected(sysfs, perf_out):
    """수정 전 커널의 Sapphire Rapids 에는 bw_out 도 있지만, 단위가 정해진 것은 bw_in 뿐이다."""
    sysfs.cpu(SAPPHIRE_RAPIDS)
    sysfs.iio_stack(0, die=0, root_bus="16", directions=("bw_in", "bw_out"), scale=SCALE_4B)
    s = pm.parse_iio_sample(perf_out((0, 100, "MiB", NIC_IN),
                                     (0, 100, "MiB", "uncore_iio_free_running_0/bw_out_port2/")), 1.0)
    assert s[(0, 0)]["in"] == pytest.approx(8 * 100 * MIB / 1e9)
    assert s[(0, 0)]["out"] == pytest.approx(100 * MIB / 1e9)


@pytest.mark.parametrize("env, factor, note", [
    (None, 8.0, "IIO scale 보정 ×8"),
    ("7.84", 7.84, "IIO scale 보정 ×7.84"),
    ("1", 1.0, "IIO scale 보정 끔 (in 값이 실제의 1/8)"),
])
def test_correction_factor_can_be_changed_or_turned_off(sysfs, perf_out, monkeypatch, env, factor, note):
    if env:
        monkeypatch.setenv("GPUBASE_FABRIC_IIO_SCALE_FIX", env)
    sysfs.cpu(ICE_LAKE)
    sysfs.iio_stack(0, die=0, root_bus="16", scale=SCALE_4B)
    sysfs.endpoint("0000:17:00.0", "0000:16:02.0", cls="0x020000")
    s = pm.parse_iio_sample(perf_out((0, 1000, "MiB", NIC_IN)), 1.0)
    assert s[(0, 0)]["in"] == pytest.approx(factor * 1000 * MIB / 1e9)
    assert pm.iio_scale_note(pm.discover_paths()) == note


def test_no_note_when_nothing_is_corrected(sysfs):
    sysfs.cpu(SKYLAKE)
    sysfs.iio_stack(0, die=0, root_bus="16", scale=SCALE_4B)
    sysfs.endpoint("0000:17:00.0", "0000:16:02.0", cls="0x020000")
    assert pm.iio_scale_note(pm.discover_paths()) == ""


# --------------------------------------------------------------------------- 링크 용량

@pytest.mark.parametrize("card, slot, width, expected", [
    ("32.0 GT/s PCIe", "16.0 GT/s PCIe", 16, 31.5),   # Gen5 카드 + Gen4 슬롯 → 슬롯 천장
    ("16.0 GT/s PCIe", "16.0 GT/s PCIe", 16, 31.5),   # Gen4 x16
    ("8.0 GT/s PCIe", "16.0 GT/s PCIe", 4, 3.94),     # Gen3 x4 NVMe
    ("5.0 GT/s PCIe", "8.0 GT/s PCIe", 1, 0.5),       # Gen2 x1 (8b/10b)
])
def test_link_capacity_is_min_of_card_and_slot(sysfs, card, slot, width, expected):
    sysfs.endpoint("0000:01:00.0", "0000:00:01.0", max_speed=card, max_width=width,
                   slot_speed=slot)
    assert pm._link_cap_gbps("0000:01:00.0") == pytest.approx(expected, abs=0.01)


def test_link_capacity_ignores_idle_downtrained_speed(sysfs):
    """유휴 GPU 는 Gen1(2.5 GT/s)로 내려가 있다. current 가 아니라 max 로 계산해야 한다."""
    sysfs.endpoint("0000:01:00.0", "0000:00:01.0", max_speed="16.0 GT/s PCIe",
                   cur_speed="2.5 GT/s PCIe")
    assert pm._link_cap_gbps("0000:01:00.0") == pytest.approx(31.5, abs=0.01)


# --------------------------------------------------------------------------- 토폴로지 발견

def test_rootport_of_reads_sysfs_hierarchy(sysfs):
    sysfs.endpoint("0000:e3:00.0", "0000:e2:02.0")
    assert pm._rootport_of("0000:e3:00.0") == "0000:e2:02.0"


def test_iio_stack_map_maps_root_bus_to_stack_and_die(sysfs):
    _dual_socket(sysfs)
    assert pm._iio_stack_map() == {"30": (3, 0), "c9": (3, 1)}


def test_iio_stacks_numbered_ten_and_above_are_mapped(sysfs):
    """IIO stack 이 10개를 넘는 CPU 가 있다. 한 자리 번호만 찾으면 그 뒤의 장치가 통째로 빠진다."""
    sysfs.iio_stack(1, die=0, root_bus="15")
    sysfs.iio_stack(10, die=0, root_bus="80")
    sysfs.iio_stack(11, die=1, root_bus="f0")
    sysfs.endpoint("0000:81:00.0", "0000:80:01.0", cls="0x030200")
    sysfs.endpoint("0000:f1:00.0", "0000:f0:02.0", cls="0x020000", numa=1)
    assert pm._iio_stack_map() == {"15": (1, 0), "80": (10, 0), "f0": (11, 1)}
    paths = {p["bdf"]: (p["stack"], p["die"], p["port"]) for p in pm.discover_paths()}
    assert paths == {"0000:81:00.0": (10, 0, 1), "0000:f1:00.0": (11, 1, 2)}
    assert pm._perf_events(pm.discover_paths()) == (
        [f"uncore_iio_free_running_10/bw_in_port{p}/" for p in range(4)]
        + [f"uncore_iio_free_running_11/bw_in_port{p}/" for p in range(4)])


def test_discover_paths_on_dual_socket_node(sysfs):
    _dual_socket(sysfs)
    sysfs.iio_stack(5, die=1, root_bus="e2")
    sysfs.endpoint("0000:e3:00.0", "0000:e2:01.0", cls="0x010802", max_speed="8.0 GT/s PCIe",
                   max_width=4, numa=1)
    sysfs.endpoint("0000:05:00.0", "0000:04:01.0", cls="0x020000")   # IIO 매핑 없는 root bus
    sysfs.endpoint("0000:06:00.0", "0000:30:03.0", cls="0x058000")   # 관심 밖 클래스

    paths = {p["bdf"]: p for p in pm.discover_paths()}
    assert set(paths) == {"0000:31:00.0", "0000:ca:00.0", "0000:e3:00.0"}
    a, b, nvme = paths["0000:31:00.0"], paths["0000:ca:00.0"], paths["0000:e3:00.0"]
    assert (a["stack"], a["die"], a["port"], a["numa"]) == (3, 0, 2, "0")
    assert (b["stack"], b["die"], b["port"], b["numa"]) == (3, 1, 2, "1")
    assert (nvme["label"], nvme["stack"], nvme["die"], nvme["port"]) == ("NVMe", 5, 1, 1)
    assert b["cap_gbps"] == pytest.approx(31.5, abs=0.01)     # Gen5 카드, Gen4 슬롯
    assert nvme["cap_gbps"] == pytest.approx(3.94, abs=0.01)
    assert a["name"] == "Device 0000:31:00.0"


def test_lspci_name_is_kept_in_full(monkeypatch):
    """38자에서 자르면 모델 표기("[ConnectX-6]")가 잘린다. 줄이는 것은 표시하는 쪽이 한다."""
    seen = {}

    class Result:
        stdout = "17:00.0 Ethernet controller: Mellanox Technologies MT28908 Family [ConnectX-6]\n"

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return Result()

    monkeypatch.setattr(pm.subprocess, "run", fake_run)
    assert pm._lspci_name("0000:17:00.0") == "Mellanox Technologies MT28908 Family [ConnectX-6]"
    assert seen["cmd"] == ["lspci", "-s", "17:00.0"]


def test_perf_events_cover_every_existing_port_of_each_stack(sysfs):
    """존재하는 이벤트만 요청한다(bw_out 이 없는 플랫폼). .scale/.unit 파일은 이벤트가 아니다."""
    _dual_socket(sysfs)
    paths = pm.discover_paths()
    assert pm._perf_events(paths) == [
        f"uncore_iio_free_running_3/bw_in_port{p}/" for p in range(4)]


def test_topology_view_groups_paths_by_socket(sysfs, capsys):
    _dual_socket(sysfs)
    paths = pm.discover_paths()
    sample = {(0, 3): {"in": 15.75, "out": 0.0}, (1, 3): {"in": 0.0, "out": 0.0}}
    pm.render_topo(paths, sample, upi=1.5)
    out = capsys.readouterr().out
    assert out.index("Socket / NUMA 0") < out.index("UPI (") < out.index("Socket / NUMA 1")
    assert "IIO 3.2/die0" in out and "IIO 3.2/die1" in out
    assert "in 15.8(50%)" in out
    assert "tx≈1.5 GB/s" in out


@pytest.mark.parametrize("rnic_numa, mgmt_numa, crosses", [
    (0, 0, False),    # GPU 와 RDMA NIC 이 같은 소켓: 건너지 않는다
    (1, 0, True),     # RDMA NIC 이 다른 소켓
    (0, 1, False),    # 다른 소켓에 있는 것이 RDMA 를 하지 않는 NIC 뿐이면 해당 없음
])
def test_cross_socket_note_only_when_gpu_and_rdma_nic_are_on_different_sockets(
        sysfs, capsys, rnic_numa, mgmt_numa, crosses):
    root = {0: ("16", "0000:16:02.0", "0000:16:03.0"), 1: ("97", "0000:97:02.0", "0000:97:03.0")}
    sysfs.iio_stack(3, die=0, root_bus="30")
    sysfs.iio_stack(0, die=0, root_bus="16")
    sysfs.iio_stack(0, die=1, root_bus="97")
    sysfs.endpoint("0000:31:00.0", "0000:30:02.0", cls="0x030200", numa=0)             # GPU
    rnic = sysfs.endpoint("0000:aa:00.0", root[rnic_numa][1], cls="0x020000", numa=rnic_numa)
    (rnic / "infiniband" / "mlx5_0").mkdir(parents=True)
    sysfs.endpoint("0000:bb:00.0", root[mgmt_numa][2], cls="0x020000", numa=mgmt_numa)  # 관리용 NIC
    sysfs.endpoint("0000:98:00.0", "0000:97:04.0", cls="0x010802", numa=1)              # NVMe
    pm.render_topo(pm.discover_paths())
    out = capsys.readouterr().out
    assert "UPI (" in out
    assert ("GPUDirect RDMA" in out) is crosses


def test_topology_view_prints_the_whole_device_name(sysfs, capsys):
    _dual_socket(sysfs)
    paths = pm.discover_paths()
    paths[0]["name"] = "Mellanox Technologies MT28908 Family [ConnectX-6]"
    pm.render_topo(paths)
    assert "└ Mellanox Technologies MT28908 Family [ConnectX-6]\n" in capsys.readouterr().out


# --------------------------------------------------------------------------- Prometheus

def _paths_for_exporter(monkeypatch):
    monkeypatch.setattr(pm, "discover_paths", lambda: [dict(label="NVMe", bdf="0000:98:00.0", numa="1",
                                                            stack=0, die=1, port=4, cap_gbps=3.94, name="")])


def test_prometheus_exporter_listens_on_localhost_unless_asked(monkeypatch):
    """인증이 없는 exporter 라 기본은 이 노드 안에서만 연다. 밖으로 열려면 주소를 준다."""
    _paths_for_exporter(monkeypatch)
    got = []
    monkeypatch.setattr(pm, "_serve_prometheus", lambda paths, port, interval, addr: got.append((port, addr)))
    monkeypatch.setattr("sys.argv", ["pcie_pathmon", "--prometheus", "9105"])
    pm.main()
    monkeypatch.setattr("sys.argv", ["pcie_pathmon", "--prometheus", "9105", "--prometheus-addr", "0.0.0.0"])
    pm.main()
    assert got == [(9105, "127.0.0.1"), (9105, "0.0.0.0")]


def test_prometheus_exporter_binds_the_given_address(monkeypatch, capsys):
    """주소는 prometheus_client 의 start_http_server 까지 그대로 간다."""
    import sys
    import types

    class Stop(Exception):
        pass

    bound = []
    fake = types.ModuleType("prometheus_client")
    fake.start_http_server = lambda port, addr="0.0.0.0": bound.append((port, addr))

    class Gauge:
        def __init__(self, *a, **k):
            pass

    fake.Gauge = Gauge
    monkeypatch.setitem(sys.modules, "prometheus_client", fake)

    def stop(paths, interval):
        raise Stop

    monkeypatch.setattr(pm, "sample_once", stop)
    with pytest.raises(Stop):
        pm._serve_prometheus([], 9105, 1.0)
    assert bound == [(9105, "127.0.0.1")]
    assert "127.0.0.1:9105" in capsys.readouterr().out
