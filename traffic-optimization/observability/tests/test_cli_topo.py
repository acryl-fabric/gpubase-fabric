# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""python -m observability topo: 텍스트·JSON·HTML. HTML 은 스크립트 없이 이스케이프한다."""
import json
import os
import re

import pytest

from observability import __main__ as cli
from observability import topology as tp
from observability import topology_html as th
from observability.hostenv import HostEnv, Result

from fakehost import FakeHost, dev_node
from test_collect import host        # noqa: F401  (fixture)


def env_with(tmp_path, h=None, lspci=""):
    h = h or dev_node(tmp_path)
    outputs = {"lspci": lspci}

    def runner(cmd, timeout):
        if cmd[0] in outputs:
            return Result("ok", 0, outputs[cmd[0]], "")
        return Result("missing", None, "", "")
    return HostEnv(root=h.root, runner=runner)


def test_json_to_stdout_is_json_only(tmp_path, capsys):
    assert cli.main(["topo", "--json", "-"], env=env_with(tmp_path)) == 0
    t = json.loads(capsys.readouterr().out)
    assert t["schema"] == tp.SCHEMA and len(t["devices"]) == 6
    assert t["sources"]["nvidia_smi"] == "missing"


def test_files_and_text_tree(tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    env = env_with(tmp_path)
    cli.main(["topo", "--json", str(out / "t.json"), "--html", str(out / "t.html"), "--no-tools", "--node", "n1"],
             env=env)
    assert capsys.readouterr().out == ""
    assert json.loads((out / "t.json").read_text())["node"] == "n1"
    assert (out / "t.html").read_text().startswith("<!doctype html>")
    assert sorted(p.name for p in out.iterdir()) == ["t.html", "t.json"]      # 임시 파일이 남지 않는다
    mask = os.umask(0)
    os.umask(mask)
    assert (out / "t.json").stat().st_mode & 0o777 == 0o666 & ~mask
    cli.main(["topo", "--no-tools"], env=env)
    text = capsys.readouterr().out
    assert "소켓 1  NUMA 1 (CPU 32-63,96-127)" in text
    assert "0000:98:00.0  nvme0  [Gen3 x4, 3.9 GB/s]  nvme0n1" in text      # 이름은 bus ID 옆에
    assert "0000:4b:00.0  GPU1  [" in text
    assert "0000:03:00.0  display  [링크 정보 없음]" in text


def test_usage_shows_how_to_run():
    assert cli.parser().format_usage().startswith("usage: python -m observability ")


def html_of(tmp_path, h=None, lspci=""):
    env = env_with(tmp_path, h, lspci)
    t = tp.build(env)
    from observability import topology_enrich
    topology_enrich.enrich(t, env)
    return t, th.render(t)


def test_html_boxes_and_matrix_show_device_names_with_bus_ids(tmp_path):
    _, page = html_of(tmp_path)
    assert ">GPU0<" in page and ">GPU1<" in page and ">nvme0<" in page          # 상자 제목
    assert ">31:00.0" in page                                                    # 상자 아랫줄의 bus ID
    assert "<th>GPU0 31:00.0</th>" in page and "<th>nvme0 98:00.0</th>" in page  # 관계표 머리


def test_html_has_no_script_and_escapes_names(tmp_path):
    lspci = '0000:31:00.0 "3D controller" "Evil <script>" "x</text><script>alert(1)</script>" "" ""\n'
    _, page = html_of(tmp_path, lspci=lspci)
    assert "<script" not in page.lower().replace("&lt;script", "")
    assert "&lt;script&gt;" in page
    assert page.count("<svg") == 1 and "PCIe 토폴로지" in page


def test_html_rows_for_a_switch_server(tmp_path):
    h = FakeHost(tmp_path).numa(0, "0-7", 0)
    hb = h.host_bridge(0, 0x10)
    h.bridge("0000:10:01.0", hb, numa=0)
    h.bridge("0000:11:00.0", "0000:10:01.0", numa=0)
    for i in range(2):
        h.bridge(f"0000:12:0{i}.0", "0000:11:00.0", numa=0)
    h.gpu("0000:13:00.0", "0000:12:00.0")
    h.nic("0000:14:00.0", "0000:12:01.0", rdma=("mlx5_0",))
    _, page = html_of(tmp_path, h)
    assert "스위치·브리지 2단" in page and "스위치 상향 11:00.0" in page
    assert ">RNIC<" in page and ">PIX<" in page


def test_links_show_spec_and_capacity_without_usage(tmp_path):
    _, page = html_of(tmp_path)
    assert ">Gen4 x16<" in page and ">31.5 GB/s<" in page and ">링크 정보 없음<" in page
    assert "type=radio" not in page          # 사용량은 그림에 겹치지 않는다


def test_matrix_marks_cells_that_disagree_with_nvidia_smi(tmp_path):
    env = env_with(tmp_path)
    t = tp.build(env)
    for p in t["pairs"]:
        p["nvidia_smi"] = "PHB" if {p["a"], p["b"]} == {"0000:31:00.0", "0000:4b:00.0"} else None
    page = th.render(t)
    assert re.search(r"<td class='NODE diff' title='nvidia-smi: PHB'>NODE</td>", page)


def test_output_folders_are_made_first_and_an_unwritable_one_is_refused_before_any_work(tmp_path, host, capsys):
    """topo·page·summarize·collect 의 출력 파일 폴더: 없으면 만들고, 못 쓰면 일을 시작하기 전에 거절(종료 코드 2)."""
    h, env, stats = host
    assert cli.main(["topo", "--no-tools", "--html", str(tmp_path / "new" / "deep" / "t.html")], env=env) == 0
    assert (tmp_path / "new" / "deep" / "t.html").exists()
    run = tmp_path / "r"
    assert cli.main(["collect", "--out", str(run), "--duration", "1", "--channels", "link", "--no-tools",
                     "--html", str(tmp_path / "pages" / "live.html")], env=env) == 0
    assert (tmp_path / "pages" / "live.html").exists()
    assert cli.main(["page", str(run), "--html", str(tmp_path / "p2" / "x.html")]) == 0
    assert cli.main(["summarize", str(run), "--out", str(tmp_path / "s" / "x.json")]) == 0
    locked = tmp_path / "ro"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("root 는 권한과 상관없이 쓸 수 있다")
        capsys.readouterr()
        assert cli.main(["topo", "--no-tools", "--json", str(locked / "t.json")], env=env) == 2
        assert cli.main(["collect", "--out", str(tmp_path / "r2"), "--duration", "1", "--channels", "link", "--no-tools",
                         "--html", str(locked / "sub" / "x.html")], env=env) == 2
        assert not (tmp_path / "r2").exists()                       # 수집을 시작하지 않았다
        assert cli.main(["page", str(run), "--html", str(locked / "x.html")]) == 2
        assert cli.main(["summarize", str(run), "--out", str(locked / "x.json")]) == 2
        err = capsys.readouterr().err
        assert "쓸 수 없다" in err and "만들 수 없다" in err and "Traceback" not in err
    finally:
        locked.chmod(0o700)
