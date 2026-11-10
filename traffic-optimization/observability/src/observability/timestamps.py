# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""수집기 공통 타임스탬프 형식 — 수집기(lib_spine, gpu_pcie*)와 merge_timeseries 사이의 정렬 계약.

로컬 벽시계 ISO8601. 초 해상도(``%Y-%m-%dT%H:%M:%S``) 또는 ms 해상도(``…:SS.mmm``).
"""
import time

FMT = "%Y-%m-%dT%H:%M:%S"


def ts_ms(t=None):
    """ms 해상도 ISO8601 (…:SS.mmm). t 가 없으면 현재 시각."""
    if t is None:
        t = time.time()
    return time.strftime(FMT, time.localtime(t)) + f".{int((t % 1) * 1000):03d}"


def to_epoch(ts):
    """ms 해상도 ISO(...:SS.mmm) 또는 초 해상도 ISO 모두 파싱 → epoch float."""
    if "." in ts:
        base, frac = ts.split(".", 1)
        return time.mktime(time.strptime(base, FMT)) + float("0." + frac)
    return time.mktime(time.strptime(ts, FMT))
