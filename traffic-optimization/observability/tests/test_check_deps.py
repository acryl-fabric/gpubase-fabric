# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""scripts/check_deps.sh: 가짜 PATH 와 가짜 /proc·/sys 로 실행한다."""
import os
import pathlib
import re
import shutil
import subprocess
import sys
import unicodedata

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "check_deps.sh"
BASH = shutil.which("bash")
TOOLS = ("perf", "lspci", "nvidia-smi", "dcgmi", "ethtool")


class Node:
    """도구가 모두 있고 perf 가 허용된 Intel 서버를 흉내 낸다. 테스트가 일부를 빼거나 바꾼다."""

    def __init__(self, tmp):
        self.bin = tmp / "bin"
        self.root = tmp / "root"
        self.bin.mkdir()
        for t in TOOLS:
            self.tool(t)
        self.paranoid(-1)
        for d in ("sys/devices/uncore_iio_free_running_0", "sys/devices/uncore_imc_0",
                  "sys/devices/uncore_upi_0", "sys/class/infiniband/mlx5_0/ports/1/hw_counters"):
            (self.root / d).mkdir(parents=True)

    def tool(self, name, body="exit 0"):
        f = self.bin / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)
        return f

    def paranoid(self, value):
        d = self.root / "proc/sys/kernel"
        d.mkdir(parents=True, exist_ok=True)
        (d / "perf_event_paranoid").write_text(f"{value}\n")

    def run(self, python=sys.executable):
        env = {"PATH": str(self.bin), "CHECK_DEPS_ROOT": str(self.root), "PYTHON": str(python)}
        r = subprocess.run([BASH, str(SCRIPT)], env=env, capture_output=True, text=True)
        return r.returncode, r.stdout


@pytest.fixture
def node(tmp_path):
    return Node(tmp_path)


def _line(out, name):
    return next(line for line in out.splitlines() if name in line)


def test_passes_when_everything_required_is_present(node):
    rc, out = node.run()
    assert rc == 0, out
    assert "✗" not in out
    assert "필수 7/7" in out


@pytest.mark.parametrize("tool, name", [
    ("perf", "perf "), ("lspci", "lspci"), ("nvidia-smi", "nvidia-smi"), ("dcgmi", "dcgmi")])
def test_fails_when_a_required_tool_is_missing(node, tool, name):
    (node.bin / tool).unlink()
    rc, out = node.run()
    assert rc == 1
    assert "✗" in _line(out, name)


def test_fails_when_the_dcgm_host_engine_is_unreachable(node):
    """dcgmi 는 있지만 nv-hostengine 에 연결하지 못하는 경우(DCGM 4.2.2 의 실제 출력과 종료 코드)."""
    node.tool("dcgmi", 'echo "Error: unable to establish a connection to the specified host: localhost"\n'
                       'echo "Error: Unable to connect to host engine. Host engine connection '
                       'invalid/disconnected."\nexit 235')
    rc, out = node.run()
    assert rc == 1
    assert "✓" in _line(out, "dcgmi ")
    assert "✗" in _line(out, "DCGM 호스트 엔진")
    assert "nvidia-dcgm" in out


@pytest.mark.skipif(os.geteuid() == 0, reason="root 는 perf_event_paranoid 와 무관하게 허용된다")
def test_perf_permission_follows_paranoid_and_a_trial_run(node):
    node.paranoid(4)
    node.tool("perf", "exit 255")                   # 열지 못한다
    rc, out = node.run()
    assert rc == 1 and "✗" in _line(out, "perf 권한")
    node.tool("perf", "exit 0")                     # CAP_PERFMON 을 받은 perf: 설정값은 4 여도 열린다
    rc, out = node.run()
    assert rc == 0 and "✓" in _line(out, "perf 권한")


def test_fails_on_python_older_than_3_10(node):
    old = node.tool("python3.8", "exit 1")          # 버전 검사에서 1 을 돌려주는 인터프리터
    rc, out = node.run(python=old)
    assert rc == 1
    assert "✗" in _line(out, "Python >= 3.10")


def test_missing_channels_do_not_fail_the_check(node):
    """IIO·IMC·UPI PMU 가 없는 CPU, RDMA 장치와 ethtool 이 없는 노드도 필수 항목만 있으면 통과한다."""
    shutil.rmtree(node.root / "sys")
    (node.bin / "ethtool").unlink()
    rc, out = node.run()
    assert rc == 0, out
    for name in ("IIO PMU", "IMC PMU", "UPI PMU", "RDMA 카운터", "ethtool"):
        assert "-" in _line(out, name).split(name)[0]
    assert "채널 0/" in out or "채널 1/" in out     # prometheus_client 는 설치 여부에 따라 다르다


def _width(text):
    """터미널 화면 폭: 한글처럼 넓은 글자는 2칸."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def test_descriptions_line_up_when_names_are_korean(node):
    """이름 칸은 화면 폭으로 채운다. 바이트로 채우면 한글 이름(1글자 3바이트, 2칸) 줄의 설명이 앞으로 밀린다."""
    rc, out = node.run()
    plain = re.sub(r"\x1b\[[0-9;]*m", "", out)
    starts = {}
    for name, desc in (("perf ", "uncore 카운터"), ("perf 권한", "시스템 전체 이벤트"),
                       ("DCGM 호스트 엔진", "dcgmi 가 nv-hostengine"), ("IIO PMU", "PCIe 경로별"),
                       ("RDMA 카운터", "RNIC 의")):
        line = _line(plain, name)
        starts[name] = _width(line[:line.index(desc)])
    assert len(set(starts.values())) == 1, starts

