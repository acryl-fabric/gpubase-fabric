# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""설정 값. 사람이 정하는 값이며 엔진이 스스로 고치지 않는다."""
import json

from .inputs import InputError

DEFAULTS = {
    "gpu_use_sm": 0.05,          # GPU SM 활동 p50 이 이 값 이상이면 그 GPU 를 쓴다(수요)
    "mem_policy": "preferred",   # 후보의 메모리 정책: preferred(넘치면 다른 노드) / bind
    "max_candidates": 20000,     # 조합이 이보다 많으면 수요 큰 작업부터 하나씩 놓는다
    "mem_capacity_share": 0.9,   # 제약: 새 작업의 메모리를 받는 NUMA 노드의 상주 합 / 노드 메모리
}


def load_config(path=None, base=None):
    cfg = dict(base or DEFAULTS)
    if not path:
        return cfg
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise InputError(f"설정 {path}: {e}") from e
    if not isinstance(doc, dict):
        raise InputError(f"설정 {path}: 객체가 아니다")
    for k, v in doc.items():
        if k not in DEFAULTS:
            raise InputError(f"설정 {path}: 모르는 키 {k}")
        if k == "mem_policy":
            if v not in ("preferred", "bind"):
                raise InputError(f"설정 {path}: mem_policy 는 preferred 또는 bind")
        elif not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
            raise InputError(f"설정 {path}: {k} 는 0 이상의 수")
        cfg[k] = v
    return cfg
