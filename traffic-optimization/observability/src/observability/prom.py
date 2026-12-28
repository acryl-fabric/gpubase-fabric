# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""collect --prometheus PORT: 최신 행을 Prometheus 게이지로 내보낸다(표준 라이브러리 http.server, 텍스트 형식 0.0.4).

오래 보관하고 여러 노드를 모으는 일은 Prometheus 가 하고, 이 도구는 최신 값만 낸다.
- 게이지 이름 `gpubase_fabric_<채널>_<지표>_<단위>`(허용되지 않는 글자는 `_`). 값 열(role=value)마다 계열 하나.
- 라벨: `target` + 그 열의 차원 가운데 DIM_LABELS 에 있는 것(우선순위·방향 등). 설명용 차원(meaning, limit,
  cache_ms …)은 라벨로 쓰지 않는다. 게이지마다 라벨 키를 시작 때 고정하고(그 게이지의 열들이 가진 차원 키의
  합집합, 없는 차원은 빈 문자열), 이름·라벨 조합이 겹치면 시작을 거부한다.
- 최신 행의 값이 비고 그 묶음이 skip 이 아니면(읽기 실패·대상 사라짐) 그 값 계열을 지운다. skip(느린 묶음이 이번
  틱에 읽지 않음)이면 그대로 둔다.
- `gpubase_fabric_last_observed_timestamp_seconds{channel,metric,target,dims}`: 값이 있을 때만 그 관측 창의 끝
  시각(UTC 초)으로 갱신한다. 값 계열이 지워져도 남아 마지막 관측 시각을 말한다.
- 기본 주소 127.0.0.1(인증 없음). 다른 주소에 열 때는 망 접근 통제를 따로 둔다.
"""
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PREFIX = "gpubase_fabric_"
DIM_LABELS = ("priority", "direction", "measure", "xon_xoff", "op", "domain", "numa")
LAST = PREFIX + "last_observed_timestamp_seconds"


class PromError(ValueError):
    pass


def _name(text):
    s = re.sub(r"[^a-zA-Z0-9_]", "_", str(text))
    return s if re.match(r"^[a-zA-Z_]", s) else "_" + s


def _esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float("inf"), float("-inf")) else None


class Exporter:
    """columns: run.json 의 열 사전. 값 열만 쓴다."""

    def __init__(self, columns=None):
        self.lock = threading.Lock()
        self.cols, self.families, self.last = [], {}, {}
        if columns:
            self.configure(columns)

    def configure(self, columns):
        """열 사전으로 게이지와 라벨 키를 정한다(수집 시작 때 한 번). 계열이 겹치면 PromError."""
        cols, fams = [], {}
        for c in columns:
            if c.get("role") != "value":
                continue
            name = PREFIX + _name(f"{c['channel']}_{c['metric']}_{c.get('unit') or ''}").rstrip("_")
            dims = {k: v for k, v in (c.get("dims") or {}).items() if k in DIM_LABELS}
            fams.setdefault(name, {"keys": set(), "help": c.get("source") or c["metric"], "cols": []})
            fams[name]["keys"] |= set(dims)
            fams[name]["cols"].append((c, dims))
        families = {}
        for name, f in sorted(fams.items()):
            keys = ["target"] + sorted(f["keys"])
            seen = set()
            for c, dims in f["cols"]:
                labels = tuple([c["target"]] + [str(dims.get(k, "")) for k in keys[1:]])
                if labels in seen:
                    raise PromError(f"Prometheus 계열이 겹친다: {name}{dict(zip(keys, labels))}")
                seen.add(labels)
                dimtext = ",".join(f"{k}={v}" for k, v in sorted((c.get("dims") or {}).items()) if k in DIM_LABELS)
                cols.append({"col": c["col"], "family": name, "labels": labels, "group": c.get("group"),
                             "last": (c["channel"], c["metric"], c["target"], dimtext)})
            families[name] = {"keys": keys, "help": f["help"], "values": {}}
        with self.lock:
            self.cols, self.families, self.last = cols, families, {}

    def update(self, row):
        """수집기의 줄 dict(값은 수 또는 None, status.<묶음>, win.<묶음>.end_ms) → 게이지 갱신."""
        with self.lock:
            for c in self.cols:
                fam = self.families[c["family"]]["values"]
                v = _num(row.get(c["col"]))
                if v is None:
                    if row.get(f"status.{c['group']}") != "skip":
                        fam.pop(c["labels"], None)
                    continue
                fam[c["labels"]] = v
                end = _num(row.get(f"win.{c['group']}.end_ms"))
                if end is not None:
                    self.last[c["last"]] = end / 1000

    def render(self):
        out = []
        with self.lock:
            for name, f in self.families.items():
                if not f["values"]:
                    continue
                out.append(f"# HELP {name} {_esc(f['help'])}")
                out.append(f"# TYPE {name} gauge")
                for labels, v in sorted(f["values"].items()):
                    lab = ",".join(f'{k}="{_esc(x)}"' for k, x in zip(f["keys"], labels))
                    out.append(f"{name}{{{lab}}} {v!r}")
            if self.last:
                out.append(f"# HELP {LAST} 그 계열의 마지막 유효 관측 창의 끝 시각(UTC 초)")
                out.append(f"# TYPE {LAST} gauge")
                for (ch, m, t, d), ts in sorted(self.last.items()):
                    out.append(f'{LAST}{{channel="{_esc(ch)}",metric="{_esc(m)}",target="{_esc(t)}",dims="{_esc(d)}"}} {ts!r}')
        return "\n".join(out) + "\n"


def serve(exporter, port, addr="127.0.0.1"):
    """데몬 스레드에서 /metrics 를 연다 → 서버(shutdown() 으로 닫는다). 열 수 없으면 OSError."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] not in ("/metrics", "/"):
                self.send_error(404)
                return
            body = exporter.render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):        # 요청마다 표준 오류에 쓰지 않는다
            pass

    srv = ThreadingHTTPServer((addr, port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="prometheus", daemon=True).start()
    return srv
