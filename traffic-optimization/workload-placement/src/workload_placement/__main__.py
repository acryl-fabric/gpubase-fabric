# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""python -m workload_placement <명령>.

  plan      사전 배치: 혼자 프로파일과 토폴로지로 가장 붐비는 자원이 가장 덜 붐비는 배치(또는 배치 불가)와 실행 힌트
  fairness  관측 실행 폴더로 함께 돈 데이터 이동 응용들의 대역 유지 공정성(WMMR)
"""
import argparse
import json
import os
import sys
import tempfile

from . import VERSION
from .config import load_config
from .inputs import InputError, load

PROG = "python -m workload_placement"


def _strict_dumps(doc):
    return json.dumps(doc, ensure_ascii=False, indent=1, allow_nan=False, default=_default) + "\n"


def _default(x):
    if isinstance(x, (set, frozenset, tuple)):
        return sorted(x) if not isinstance(x, tuple) else list(x)
    raise TypeError(f"JSON 으로 못 씀: {type(x).__name__}")


def _umask():
    m = os.umask(0)
    os.umask(m)
    return m


def _write(out, text, inputs, cmd):
    """같은 폴더의 임시 파일(.<명령>-*.tmp)에 쓰고 바꿔 끼운다. 권한은 새로 만든 파일처럼 umask 를 따른다."""
    real = os.path.realpath(out)
    if any(p and os.path.realpath(p) == real for p in inputs):
        raise InputError(f"출력 {out} 이 입력 파일과 같다")
    d = os.path.dirname(real) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{cmd}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o666 & ~_umask())
            f.write(text)
        os.replace(tmp, real)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _jobs_cfg(path):
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise InputError(f"jobs {path}: {e}") from e
    if not isinstance(doc, dict) or not all(isinstance(v, dict) for v in doc.values()):
        raise InputError(f"jobs {path}: 작업 이름 → 객체 형식이 아니다")
    return doc


def cmd_plan(args):
    from .plan import plan, table
    try:
        cfg = load_config(args.config)
        topo = load(args.topology, "topology")
        pred = load(args.prediction, "prediction")
        state = load(args.running, "state") if args.running else None
        jobs_cfg = _jobs_cfg(args.jobs)
        names = [n.strip() for n in args.job.split(",") if n.strip()] if args.job else None
        paths = {"topology": args.topology, "prediction": args.prediction, "running": args.running,
                 "jobs": args.jobs, "config": args.config}
        p = plan(topo, pred, names, state, jobs_cfg, cfg, args.top, paths)
        text = _strict_dumps(p)
        if args.out == "-":
            sys.stdout.write(text)
            return 0
        _write(args.out, text, [args.topology, args.prediction, args.running, args.jobs, args.config], "plan")
    except InputError as e:
        print(f"plan: {e}", file=sys.stderr)
        return 2
    sys.stdout.write(table(p))
    print(f"→ {args.out}")
    return 0 if p["result"] == "선택" else 3


def cmd_fairness(args):
    from .fairness import fairness, table
    try:
        try:
            with open(args.apps, encoding="utf-8") as f:
                apps = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            raise InputError(f"apps {args.apps}: {e}") from e
        doc = fairness(args.run, apps, args.mark, args.from_ms, args.to_ms, args.skip_start, args.skip_end,
                       {"apps": args.apps})
        text = _strict_dumps(doc)
        if args.out == "-":
            sys.stdout.write(text)
            return 0
        _write(args.out, text, [args.apps], "fairness")
    except InputError as e:
        print(f"fairness: {e}", file=sys.stderr)
        return 2
    sys.stdout.write(table(doc))
    print(f"→ {args.out}")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(prog=PROG, description="토폴로지 인지 워크로드 배치·재배치 정책 엔진(1차)")
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="사전 배치(가장 붐비는 자원이 가장 덜 붐비는 배치 또는 배치 불가)")
    p.add_argument("--topology", required=True, help="observability topo --json 출력(topology.json)")
    p.add_argument("--prediction", required=True, help="observability predict 출력(prediction.json, 혼자 프로파일)")
    p.add_argument("--job", help="놓을 작업 이름(쉼표). 없으면 prediction 의 작업 중 --running 에 없는 것 전부")
    p.add_argument("--running", help="이미 돌고 있는 작업의 적용된 배치(state.json, plan 출력의 target 형식)")
    p.add_argument("--jobs", help="작업별 입력(jobs.json: gpus 등)")
    p.add_argument("--config", help="문턱·정책 JSON(기본값 위에 덮어씀)")
    p.add_argument("--top", type=int, default=3, help="선택·차선 다음에 보일 후보 수")
    p.add_argument("--out", default="plan.json", help="출력 JSON(- 면 표준 출력, 표 없음)")
    p.set_defaults(func=cmd_plan)
    f = sub.add_parser("fairness", help="데이터 이동 응용 간 대역 유지 공정성(WMMR)")
    f.add_argument("run", help="관측 실행 폴더(observability collect 출력)")
    f.add_argument("--apps", required=True, help="apps.json: 응용마다 주 경로(path)와 혼자 구간 또는 혼자 대역(alone)")
    f.add_argument("--mark", help="함께 구간 이름(marks.csv 의 start·end)")
    f.add_argument("--from", dest="from_ms", type=int, help="함께 구간 시작(행 시각 ms, --mark 대신)")
    f.add_argument("--to", dest="to_ms", type=int, help="함께 구간 끝(행 시각 ms)")
    f.add_argument("--skip-start", type=float, default=5.0, help="구간 앞에서 뺄 초(기본 5, 혼자 구간에도)")
    f.add_argument("--skip-end", type=float, default=2.0, help="구간 뒤에서 뺄 초(기본 2, 혼자 구간에도)")
    f.add_argument("--out", default="fairness.json", help="출력 JSON(- 면 표준 출력, 표 없음)")
    f.set_defaults(func=cmd_fairness)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
