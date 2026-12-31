# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""소스는 pyproject 의 requires-python(3.10)에서 읽혀야 한다.

f-string 안에 바깥과 같은 따옴표의 문자열을 두는 것은 3.12 문법(PEP 701)이라 3.10·3.11 에서는 모듈을 읽지
못한다. 테스트는 3.12 에서 돌므로 컴파일로는 못 잡고, 토큰을 보고 찾는다."""
import io
import pathlib
import re
import sys
import tokenize

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def _quote(tok):
    s = re.sub(r"^[A-Za-z]*", "", tok)
    return s[:3] if s[:3] in ('"""', "'''") else s[:1]


def _closes(inner, outer):
    """3.12 전에는 안쪽 따옴표가 바깥 f-string 을 닫는다: 바깥이 한 글자면 같은 글자, 세 글자면 같은 세 글자."""
    return inner[0] == outer[0] and (len(outer) == 1 or inner == outer)


def same_quote_inside_fstrings(text):
    """바깥 f-string 을 3.12 전에는 닫았을 따옴표로 연 안쪽 문자열·f-string 의 줄 번호."""
    bad, stack = [], []
    for t in tokenize.generate_tokens(io.StringIO(text).readline):
        if t.type == tokenize.FSTRING_START:
            q = _quote(t.string)
            if any(_closes(q, o) for o in stack):
                bad.append(t.start[0])
            stack.append(q)
        elif t.type == tokenize.FSTRING_END:
            stack.pop()
        elif t.type == tokenize.STRING and any(_closes(_quote(t.string), o) for o in stack):
            bad.append(t.start[0])
    return bad


@pytest.mark.skipif(sys.version_info < (3, 12), reason="f-string 토큰은 3.12 부터 나온다(그 아래는 import 가 곧 검사)")
def test_finds_a_same_quote_string_inside_an_fstring():
    assert same_quote_inside_fstrings('x = f"{d["k"]}"\n') == [1]
    assert same_quote_inside_fstrings("x = f'{d['k']:.0f}'\n") == [1]
    assert same_quote_inside_fstrings('x = f"{d[\'k\']}"\ny = f"{f\'{1}\'}"\n') == []
    assert same_quote_inside_fstrings('x = f"""{d["k"]}"""\n') == []          # 3.10 에서도 된다


@pytest.mark.skipif(sys.version_info < (3, 12), reason="f-string 토큰은 3.12 부터 나온다(그 아래는 import 가 곧 검사)")
def test_sources_keep_to_python_3_10_fstrings():
    bad = [f"{p.relative_to(SRC)}:{n}" for p in sorted(SRC.rglob("*.py"))
           for n in same_quote_inside_fstrings(p.read_text(encoding="utf-8"))]
    assert bad == []
