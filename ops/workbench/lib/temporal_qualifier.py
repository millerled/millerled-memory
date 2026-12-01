# -*- coding: utf-8 -*-
"""时态限定符：把「事实何时有效」写进人类可读的正文。

抄自 basic-memory 的设计（src/basic_memory/markdown/temporal_qualifier.py）：
条目末尾带 `@effective[YYYY-MM-DD,YYYY-MM-DD)`，右开区间；`..` 表示至今。
它解决的是「这条事实现在还算不算数」——人眼能读、程序能解析、迁移不丢。

与 Hermes 的对应：memory-hub 的 occurred_at / observed_at 在数据库里，
但 MEMORY.md / Vault 笔记里没有。给常驻条目加这个后缀，等于把 TTL
写进了文件本身，巡检脚本据此判断是否过期。

>>> render("服务器改用 led 登录", "2026-10-24")
'服务器改用 led 登录 @effective[2026-10-24,..)'
>>> parse("x @effective[2026-10-24,2026-11-01)")[1].from_date
'2026-10-24'
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

_TAIL = re.compile(r"\s*@effective\[(?P<a>[^,\]]+),(?P<b>[^)\]]+)\)\s*$")


@dataclass(frozen=True)
class Window:
    from_date: str
    to_date: str  # ".." = 至今

    def contains(self, day: date) -> bool:
        start = date.fromisoformat(self.from_date)
        if day < start:
            return False
        if self.to_date == "..":
            return True
        return day < date.fromisoformat(self.to_date)  # 右开区间


def parse(text: str) -> tuple[str, Window | None]:
    """拆成 (正文, 时间窗)；没有限定符时窗口为 None。"""
    m = _TAIL.search(text)
    if not m:
        return text.rstrip(), None
    return text[: m.start()].rstrip(), Window(m.group("a"), m.group("b"))


def render(text: str, from_date: str, to_date: str = "..") -> str:
    body, _ = parse(text)
    return f"{body} @effective[{from_date},{to_date})"


def is_current(text: str, today: date | None = None) -> bool:
    """无窗口视为当前有效；有窗口按右开区间判断。"""
    _, w = parse(text)
    if w is None:
        return True
    return w.contains(today or date.today())


def expire(text: str, end_date: str) -> str:
    """把窗口右端闭合到 end_date（保留历史，不删除）。"""
    body, w = parse(text)
    start = w.from_date if w else "1970-01-01"
    return render(body, start, end_date)
