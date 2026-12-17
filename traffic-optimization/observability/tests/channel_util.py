# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""채널 테스트 도우미: 가짜 단조 시계와 '두 번 읽고 계산'."""
from observability.channels.base import compute


class StepClock:
    """now() 를 부를 때마다 step 초씩 간다."""

    def __init__(self, start=100.0, step=0.0):
        self.t, self.step = start, step

    def now(self):
        t = self.t
        self.t += self.step
        return t

    def jump(self, seconds):
        self.t += seconds


def two_reads(channel, fields, env, group, clock, between, seconds=1.0):
    """첫 스냅샷 → between() 으로 카운터를 바꾼다 → seconds 뒤 두 번째 스냅샷 → {"대상|지표": 값}, fail."""
    fields = [f for f in fields if f.group == group]
    for f in fields:
        f.col = f.col or f"{f.target}|{f.metric}"
    a = channel.read(env, group, clock)
    between()
    clock.jump(seconds)
    b = channel.read(env, group, clock)
    out, fail, _ = compute(fields, a, b)
    return {f"{f.target}|{f.metric}": out[f.col] for f in fields}, fail
