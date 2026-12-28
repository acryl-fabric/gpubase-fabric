# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""예제 실행 폴더 세 벌을 합성 데이터로 다시 만든다(가짜 호스트, 가짜 시계, 고정 run_id). 실제 장비 값이 아니다.

- normal: NVMe 를 초당 1.024 GB 읽고 NIC 가 받는 정상 실행
- partial: 4초째부터 한 NIC 의 통계 파일이 사라져 그 묶음이 partial(빈 칸 + fail 이유)
- idle: 아무 일도 없는 노드(값이 0. 빈 칸이 아니다)

usage(컴포넌트 폴더에서): .venv/bin/python tests/examples/make_examples.py
"""
import os
import shutil
import sys
import tempfile
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from fakehost import FakePerf, dev_node  # noqa: E402
from test_channel_pause import MLX5  # noqa: E402

from observability import hostenv  # noqa: E402
from observability.clock import Clock  # noqa: E402
from observability.collect import Collector  # noqa: E402
from observability.hostenv import HostEnv, Result  # noqa: E402

WALL0 = 1_800_000_000.0


class FakeTime:
    def __init__(self, on_sleep):
        self.mono, self.on_sleep = 1000.0, on_sleep

    def monotonic(self):
        return self.mono

    def time(self):
        return WALL0 + (self.mono - 1000.0)

    def sleep(self, d):
        self.mono += d
        self.on_sleep(self.mono)


def make(name, traffic):
    root = tempfile.mkdtemp()
    try:
        h = dev_node(os.path.join(root, "host"))
        h.block_stat("nvme0n1")
        for n in ("ens9f0np0", "ens9f1np1"):
            h.netdev_stats(n)
        for res in ("cpu", "memory", "io"):
            h.psi(res, 0, 0)
        h.vmstat(numa_hit=0, numa_miss=0)
        stats = {"ens9f0np0": dict(MLX5), "ens9f1np1": dict(MLX5)}
        env = HostEnv(root=h.root, ethtool=lambda i: ("ok", dict(stats[i])) if i in stats else ("missing", {}),
                      runner=lambda cmd, timeout: Result("missing", None, "", ""), perf=FakePerf())
        out = os.path.join(HERE, name)
        shutil.rmtree(out, ignore_errors=True)
        ft = FakeTime(lambda mono: traffic(h, mono))
        c = Collector(env, out, clock=Clock(ft.monotonic, ft.time), sleep=ft.sleep, tools=False, node=f"example-{name}",
                      channels=["link", "kernel"], duration_s=8, argv=["collect", "--out", name])
        c.run()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def normal(h, mono):
    t = mono - 1000.0
    h.block_stat("nvme0n1", read_sectors=int(t * 2_000_000), reads=int(t * 1000), read_ms=int(t * 500))
    h.netdev_stats("ens9f0np0", rx=int(t * 2.5e9), tx=int(t * 0.5e9))


def partial(h, mono):
    normal(h, mono)
    p = h.sys / "class" / "net" / "ens9f1np1" / "statistics" / "rx_bytes"
    if mono - 1000.0 >= 4 and p.exists():
        p.unlink()


def idle(h, mono):
    pass


if __name__ == "__main__":
    ids = iter(uuid.UUID(int=i) for i in range(1, 100))
    uuid.uuid4 = lambda: next(ids)
    hostenv.forbid_real_host(True)
    for name, fn in (("normal", normal), ("partial", partial), ("idle", idle)):
        make(name, fn)
        print(name, "->", os.path.join(HERE, name))
