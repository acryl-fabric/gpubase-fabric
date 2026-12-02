# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""가짜 sysfs 트리와 고정 시간대. CI 러너에는 GPU·RDMA NIC·uncore PMU 가 없다."""
import os
import time

import pytest

from observability import hostenv, lib_spine, pcie_pathmon


class FakeSysfs:
    """tmp_path 아래에 /sys 의 필요한 부분만 만든다.

    - <root>/devices/pci0000:BB/<root port>/<endpoint>   (실제 장치 계층)
    - <root>/bus/pci/devices/<bdf> → 위 디렉터리로 가는 심볼릭 링크
    - <root>/devices/uncore_iio_N/dieM, uncore_iio_free_running_N/events/...
    - <root>/proc/cpuinfo   (cpu() 를 부를 때만 생긴다)
    - <root>/class/infiniband/<dev>/ports/<port>/{state,hw_counters/...}, device/net/<netdev>
    """

    def __init__(self, root):
        self.root = root
        self.pci = root / "bus" / "pci" / "devices"
        self.devices = root / "devices"
        self.ib = root / "class" / "infiniband"
        for d in (self.pci, self.devices, self.ib):
            d.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _write(d, **attrs):
        for k, v in attrs.items():
            (d / k).write_text(f"{v}\n")

    def root_port(self, bdf, max_speed="16.0 GT/s PCIe", max_width=16):
        d = self.devices / f"pci0000:{bdf.split(':')[1]}" / bdf
        d.mkdir(parents=True, exist_ok=True)
        self._write(d, **{"class": "0x060400", "max_link_speed": max_speed,
                          "max_link_width": max_width})
        link = self.pci / bdf
        if not link.exists():
            link.symlink_to(d)
        return d

    def endpoint(self, bdf, root_port, cls="0x030200", max_speed="16.0 GT/s PCIe",
                 max_width=16, cur_speed="2.5 GT/s PCIe", cur_width=16, numa=0,
                 slot_speed="16.0 GT/s PCIe"):
        rp = self.root_port(root_port, max_speed=slot_speed)
        d = rp / bdf
        d.mkdir()
        self._write(d, **{"class": cls, "max_link_speed": max_speed, "max_link_width": max_width,
                          "current_link_speed": cur_speed, "current_link_width": cur_width,
                          "numa_node": numa})
        (self.pci / bdf).symlink_to(d)
        return d

    def cpu(self, model, vendor="GenuineIntel", family=6):
        """/proc/cpuinfo 의 첫 프로세서 항목(실제 파일과 같은 탭 구분 형식)."""
        f = self.root / "proc" / "cpuinfo"
        f.parent.mkdir(exist_ok=True)
        f.write_text(f"processor\t: 0\nvendor_id\t: {vendor}\ncpu family\t: {family}\n"
                     f"model\t\t: {model}\nmodel name\t: Test CPU\nstepping\t: 6\n")

    def iio_stack(self, n, die, root_bus, ports=(0, 1, 2, 3), directions=("bw_in",),
                  scale="3.814697266e-6"):
        """uncore_iio_<n>/die<die> = 0000:<root_bus>, free-running 이벤트 파일 생성.
        scale 기본값은 4바이트 단위(2025-04 수정 전 커널이 알려 주는 값)."""
        d = self.devices / f"uncore_iio_{n}"
        d.mkdir(exist_ok=True)
        (d / f"die{die}").write_text(f"0000:{root_bus}\n")
        ev = self.devices / f"uncore_iio_free_running_{n}" / "events"
        ev.mkdir(parents=True, exist_ok=True)
        for direction in directions:
            for p in ports:
                (ev / f"{direction}_port{p}").write_text(f"event=0xff,umask=0x{0x20 + p:x}\n")
                (ev / f"{direction}_port{p}.scale").write_text(f"{scale}\n")
                (ev / f"{direction}_port{p}.unit").write_text("MiB\n")

    def uncore(self, name):
        (self.devices / name).mkdir(exist_ok=True)

    def rdma(self, dev, counters, port=1, state="4: ACTIVE", netdev=None):
        p = self.ib / dev / "ports" / str(port)
        d = p / "hw_counters"
        d.mkdir(parents=True, exist_ok=True)
        (p / "state").write_text(f"{state}\n")
        for k, v in counters.items():
            (d / k).write_text(f"{v}\n")
        if netdev:
            (self.ib / dev / "device" / "net" / netdev).mkdir(parents=True, exist_ok=True)
        return d


@pytest.fixture(autouse=True)
def no_host_sysfs(tmp_path, monkeypatch):
    """모든 테스트를 실행 노드의 /sys, /proc 와 분리한다. 개발 서버에는 실제 IIO PMU 와 RDMA 장치가
    있어서, 분리하지 않으면 노드에 따라 결과가 달라진다."""
    none = tmp_path / "no-such-node"
    monkeypatch.setattr(pcie_pathmon, "SYS_PCI", str(none / "pci"))
    monkeypatch.setattr(pcie_pathmon, "SYS_UNC", str(none / "devices"))
    monkeypatch.setattr(pcie_pathmon, "PROC_CPUINFO", str(none / "cpuinfo"))
    monkeypatch.setattr(lib_spine, "SYS_IB", str(none / "infiniband"))
    monkeypatch.delenv(pcie_pathmon.IIO_SCALE_FIX_ENV, raising=False)


@pytest.fixture
def sysfs(tmp_path, monkeypatch):
    fs = FakeSysfs(tmp_path / "sys")
    monkeypatch.setattr(pcie_pathmon, "SYS_PCI", str(fs.pci))
    monkeypatch.setattr(pcie_pathmon, "SYS_UNC", str(fs.devices))
    monkeypatch.setattr(pcie_pathmon, "PROC_CPUINFO", str(fs.root / "proc" / "cpuinfo"))
    monkeypatch.setattr(lib_spine, "SYS_IB", str(fs.ib))
    monkeypatch.setattr(pcie_pathmon, "_lspci_name", lambda bdf: f"Device {bdf}")
    return fs


@pytest.fixture
def utc():
    """타임스탬프는 로컬 시간대 기준이라 테스트는 UTC 로 고정한다."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def perf_lines(*rows):
    """perf stat -x, --per-socket 출력 줄 (S<die>,<ncpus>,<val>,<unit>,<event>,...)."""
    return "\n".join(f"S{die},32,{val},{unit},{ev},1000000,100.00,," for die, val, unit, ev in rows) + "\n"


@pytest.fixture
def perf_out():
    return perf_lines


@pytest.fixture(autouse=True)
def forbid_real_host():
    """새 구조의 모듈은 HostEnv 를 거쳐 호스트에 닿는다. 테스트 중에는 실제 /sys·/proc 와
    실제 명령 실행을 막아, 가짜 트리를 빠뜨린 테스트가 개발 서버에서만 통과하지 않게 한다."""
    hostenv.forbid_real_host(True)
    yield
    hostenv.forbid_real_host(False)
