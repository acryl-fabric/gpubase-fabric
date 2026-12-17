# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""출력 파일 쓰기와 열 사전.

파일은 임시 이름에 쓰고 이름을 바꿔, 읽는 쪽이 반쯤 쓴 파일을 보지 않게 한다.
열 이름은 사람용이다. 기계는 열 사전(run.json 의 columns)으로 대상·지표·단위·창을 찾는다.
"""
import json
import os
import re
import tempfile


def prepare_out_file(path):
    """출력 파일의 폴더를 미리 만든다(collect --out 처럼 없으면 만든다). 못 만들거나 쓸 수 없으면 사람이 읽을
    이유를, 괜찮으면 None 을 돌려준다. '-'(표준 출력)와 None 은 건너뛴다. 일을 시작하기 전에 부른다."""
    if path in (None, "-"):
        return None
    d = os.path.dirname(os.path.abspath(os.fspath(path)))
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        return f"{path}: 폴더 {d} 를 만들 수 없다({e.strerror})"
    if not os.access(d, os.W_OK | os.X_OK):
        return f"{path}: 폴더 {d} 에 쓸 수 없다"
    return None


def write_atomic(path, text):
    path = os.fspath(path)
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    mask = os.umask(0)
    os.umask(mask)
    os.fchmod(fd, 0o666 & ~mask)        # mkstemp 는 0600 으로 만든다. 다른 출력 파일처럼 umask 를 따른다
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=False) + "\n"


# --------------------------------------------------------------------------- 열 사전

FIXED = (("tick_ms", "int", "예정 격자점(UTC epoch ms). merge 의 키"),
         ("t_end", "str", "사람용 UTC 시각(ISO 8601)"),
         ("skipped_ticks", "int", "이번 패스 전에 건너뛴 격자점 수"),
         ("window_ok", "int", "읽기 시작이 격자점보다 간격의 20% 넘게 늦으면 0"),
         ("read_ms", "float", "이번 패스 전체 읽기 시간"))


def target_key(target):
    return re.sub(r"[:./]", "_", target)


class ColumnSet:
    """필드 → 열 이름(유일), 그리고 series.csv 의 열 순서와 열 사전."""

    def __init__(self, fields, groups):
        self.groups = list(groups)
        order = {g: i for i, g in enumerate(self.groups)}
        self.fields = sorted(fields, key=lambda f: (order[f.group], f.channel, f.target, f.metric))
        seen = {}
        for f in self.fields:
            base = f"{f.channel}__{target_key(f.target)}__{f.metric}_{f.unit}"
            n = seen.get(base, 0) + 1
            seen[base] = n
            f.col = base if n == 1 else f"{base}~{n}"

    def header(self):
        cols = [c for c, _, _ in FIXED]
        for g in self.groups:
            cols += [f"win.{g}.start_ms", f"win.{g}.end_ms", f"status.{g}", f"fail.{g}"]
        cols += [f.col for f in self.fields]
        return cols

    def dictionary(self):
        out = [{"col": c, "role": "time", "type": t, "meaning": m} for c, t, m in FIXED]
        for g in self.groups:
            out += [{"col": f"win.{g}.start_ms", "role": "window", "type": "int", "group": g},
                    {"col": f"win.{g}.end_ms", "role": "window", "type": "int", "group": g},
                    {"col": f"status.{g}", "role": "status", "type": "str", "group": g},
                    {"col": f"fail.{g}", "role": "fail", "type": "str", "group": g}]
        cols = {(f.target, f.metric): f.col for f in self.fields}
        for f in self.fields:
            d = {"col": f.col, "role": f.role, "type": "float", "channel": f.channel, "group": f.group,
                 "window": f.group, "target": f.target, "topo_ref": f.topo_ref, "metric": f.metric, "unit": f.unit,
                 "kind": f.kind, "scope": f.scope, "direction": f.direction, "dims": f.dims, "source": f.source,
                 "verified": f.verified}
            if f.quality_of:
                d["quality_of"] = cols.get((f.target, f.quality_of))
            out.append(d)
        return out
