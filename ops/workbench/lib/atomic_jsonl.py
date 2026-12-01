# -*- coding: utf-8 -*-
"""单文件 JSONL 记忆库：原子追加 + 排他锁。

抄自 MCP 官方 memory server（src/memory/index.ts）：整个记忆图存成一个
JSONL，写入走 `tmp + rename`，进程间用 O_EXCL 锁文件互斥，读时容忍半行。

与 Hermes 的对应：memory-hub 的价值在"每条都有原文坐标"，但它的写入分散在
daily / publish / 手动命令三处，锁文件也有四个。这层薄封装让任何新工具
（promote / timeline / fts）都能用同一套原子写。

约束（与官方实现一致）：
* 只追加，不原地改行；更正 = 新行 + supersedes 字段。
* 每行必须是完整 JSON；半行在读取时丢弃并计数。
* 锁文件 O_EXCL 创建，超时抛 BusyError（不删锁、不强制抢）。
"""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path


class BusyError(RuntimeError):
    """另一个写入者仍持有锁。"""


@contextmanager
def file_lock(lock_path: Path, timeout: float = 10.0, poll: float = 0.05):
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, str(os.getpid()).encode())
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise BusyError(f"lock held: {lock_path}")
            time.sleep(poll)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def append(path: Path, record: dict, *, lock: bool = True, timeout: float = 10.0) -> None:
    """原子追加一行：内容先写 tmp，再 rename 覆盖正式文件。"""
    path = Path(path)
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True)
    if "\n" in payload:
        raise ValueError("record must serialize to a single line")

    def _do() -> None:
        existing = path.read_bytes() if path.exists() else b""
        if existing and not existing.endswith(b"\n"):
            existing += b"\n"
        tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
        tmp.write_bytes(existing + payload.encode("utf-8") + b"\n")
        os.replace(tmp, path)

    if lock:
        with file_lock(path.with_suffix(path.suffix + ".lock"), timeout=timeout):
            _do()
    else:
        _do()


def read(path: Path) -> tuple[list[dict], int]:
    """返回 (完整记录, 丢弃的半行数)。坏行不抛异常——记忆库要能自愈。"""
    path = Path(path)
    if not path.exists():
        return [], 0
    rows, bad = [], 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            bad += 1
    return rows, bad


def supersede(path: Path, old_id: str, new_record: dict, *, key: str = "id") -> None:
    """更正 = 追加新记录并注明取代谁；旧行保持原样（可查"当时是什么"）。"""
    new_record = dict(new_record)
    new_record.setdefault("supersedes", old_id)
    append(path, new_record)
