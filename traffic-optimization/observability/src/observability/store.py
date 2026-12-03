# Copyright 2026 ACRYL Inc. and the JONATHAN GPUBASE Fabric contributors
# SPDX-License-Identifier: MPL-2.0
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""series.csv 쓰기와 보관 한도.

- 줄 하나를 한 번에 쓰고 flush 한다(읽는 쪽은 줄바꿈 없는 마지막 조각을 버린다).
- 보관 한도 keep_ms(상시): 최근 keep_ms 만 남긴다. 파일의 가장 오래된 줄이 keep_ms + TRIM_SLACK_MS 보다 오래되면
  keep_ms 안의 줄만 임시 파일로 옮겨 같은 이름으로 바꿔친다(os.replace). 읽는 쪽은 옛 파일이나 새 파일 하나를
  통째로 본다. 그래서 파일은 keep_ms ~ keep_ms + 5분 사이를 오간다.
- 구간 모드(작업이 표시 파일에 start 를 처음 남기면 켠다): 그때까지 쓴 줄 가운데 기준 구간(작업을 시작하기
  전, base_end_ms 까지)만 남기고 나머지를 지운 뒤 start 앞 pre_ms 부터 다시 쓴다. 그 뒤로는 열린 구간이 있거나,
  닫힌 구간의 끝 + post_ms 안인 줄만 쓴다. 구간 밖 줄은 쓰지 않고 최근 pre_ms(+ 여유)만 들고 있다가 다음 start 가
  오면 그 앞 여유분부터 쓴다. 표시가 하나도 없으면 다 쓴다.
"""
import os
import shutil
from collections import deque

TRIM_SLACK_MS = 300_000     # 보관 한도를 넘은 만큼이 이만큼 쌓이면 잘라 낸다(파일 바꿔치기를 드물게)
RECENT_SLACK_MS = 5_000     # 구간 앞 여유분 + 표시 파일을 읽는 늦음


class RowStore:
    def __init__(self, path, header_line, interval_ms, keep_ms=None, pre_ms=2000, post_ms=2000):
        self.path, self.interval_ms, self.keep_ms = path, interval_ms, keep_ms
        self.pre_ms, self.post_ms = pre_ms, post_ms
        self.f = open(path, "wb")
        self.header = header_line.encode("utf-8")
        self.f.write(self.header)
        self.f.flush()
        self.recent = deque()       # (tick_ms, 줄 bytes): 구간 앞 여유분
        self.index = deque()        # (tick_ms, 파일 위치): 파일에 있는 줄(보관 한도 자르기용)
        self.segments_only = False
        self.open = {}              # 열린 구간 이름 → start_ms
        self.until = None           # 닫힌 구간의 끝 + post_ms 중 가장 늦은 것
        self.base_end_ms = None     # 기준 구간의 마지막 줄(작업 시작 직전 틱). 구간 모드로 바뀌어도 남긴다
        self.last_written = None
        self.total = 0              # 만든 줄 수
        self.rows = 0               # 지금 파일에 있는 줄 수
        self.trims = 0

    # ------------------------------------------------------------------ 줄
    def add(self, tick_ms, line):
        b = line.encode("utf-8")
        self.total += 1
        self.recent.append((tick_ms, b))
        while self.recent and self.recent[0][0] < tick_ms - self.pre_ms - RECENT_SLACK_MS:
            self.recent.popleft()
        if self._inside(tick_ms):
            self._write(tick_ms, b)
        if self.keep_ms and self.index and tick_ms - self.index[0][0] > self.keep_ms + TRIM_SLACK_MS:
            self._trim(tick_ms - self.keep_ms)

    def _inside(self, tick_ms):
        if not self.segments_only or self.open:
            return True
        return self.until is not None and tick_ms - self.interval_ms < self.until

    def _write(self, tick_ms, b):
        if self.last_written is not None and tick_ms <= self.last_written:
            return
        self.index.append((tick_ms, self.f.tell()))
        self.f.write(b)
        self.f.flush()
        self.rows += 1
        self.last_written = tick_ms

    # ------------------------------------------------------------------ 표시
    def on_marks(self, entries):
        """새 표시들(시각 순) → 구간 상태. start 가 처음이면 구간 모드로 바꾸고 그때까지 쓴 줄을 지운다."""
        for t, kind, name, *_ in entries:
            if kind == "start" and name not in self.open:
                if not self.segments_only:
                    self.segments_only = True
                    self._drop_after(self.base_end_ms)
                self.open[name] = t
                for tick, b in list(self.recent):       # start 앞 여유분과, 표시를 읽기까지 늦은 만큼
                    if tick > t - self.pre_ms:
                        self._write(tick, b)
            elif kind == "end" and name in self.open:
                self.open.pop(name)
                self.until = max(self.until or 0, t + self.post_ms)

    def _drop_after(self, keep_until_ms):
        """keep_until_ms 이하 틱의 줄만 남기고 그 뒤를 지운다(None 이면 다 지운다)."""
        kept = deque(x for x in self.index if keep_until_ms is not None and x[0] <= keep_until_ms)
        cut = self.index[len(kept)][1] if len(kept) < len(self.index) else self.f.tell()
        self.f.truncate(cut)
        self.f.seek(cut)
        self.index = kept
        self.rows = len(kept)
        self.last_written = kept[-1][0] if kept else None

    # ------------------------------------------------------------------ 보관 한도
    def _trim(self, cutoff_ms):
        while self.index and self.index[0][0] <= cutoff_ms:
            self.index.popleft()
            self.rows -= 1
        start = self.index[0][1] if self.index else self.f.tell()
        self.f.flush()
        tmp = self.path + ".trim"
        with open(self.path, "rb") as src, open(tmp, "wb") as dst:
            dst.write(self.header)
            src.seek(start)
            shutil.copyfileobj(src, dst, 1 << 20)
        os.replace(tmp, self.path)
        self.f.close()
        self.f = open(self.path, "ab")
        shift = start - len(self.header)
        self.index = deque((t, off - shift) for t, off in self.index)
        self.trims += 1

    def close(self):
        self.f.close()

    def as_dict(self):
        return {"rows_total": self.total, "rows_kept": self.rows, "keep_s": self.keep_ms / 1000 if self.keep_ms else None,
                "segments_only": self.segments_only, "trims": self.trims}
