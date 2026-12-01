# -*- coding: utf-8 -*-
"""写保护：`locked: true` 的笔记，agent 不可改、不可删、不可解锁。

抄自 basic-memory（src/basic_memory/markdown/note_lock.py）的最小约定：
锁定状态只存在文件 frontmatter 里，只有人能手工改；任何自动化路径遇到
locked 必须直接拒绝，而不是"先解锁再改"。

与 Hermes 的对应：自动写手（background_review）每轮都会写 MEMORY.md /
USER.md。给某几条钉死（比如隐私红线、称呼），比关掉自动写手安全得多。

用法：
    from note_lock import is_locked, assert_writable
    assert_writable(path)          # 被锁则抛 LockedError
    lock(path) / unlock(path)      # 只应人工调用；unlock 需要显式 force=True
"""
from __future__ import annotations

import re
from pathlib import Path

_FM = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.S)
_LOCK = re.compile(r"(?m)^locked:\s*(true|yes|1)\s*$", re.I)


class LockedError(RuntimeError):
    """目标文件被人工锁定，自动化写入被拒绝。"""


def _frontmatter(path: Path) -> tuple[str, str]:
    text = Path(path).read_text(encoding="utf-8")
    m = _FM.match(text)
    return (m.group(1), text) if m else ("", text)


def is_locked(path: Path) -> bool:
    try:
        fm, _ = _frontmatter(Path(path))
    except FileNotFoundError:
        return False
    return bool(_LOCK.search(fm))


def assert_writable(path: Path, *, force: bool = False) -> None:
    if is_locked(path) and not force:
        raise LockedError(
            f"{path} 有 locked: true —— 自动化不得修改。"
            "如确需变更，请由人在文件里手工移除该行。"
        )


def _write_fm(path: Path, locked: bool) -> None:
    path = Path(path)
    fm, text = _frontmatter(path)
    body = text[len(fm) + 8:] if fm else text
    fm = re.sub(r"(?m)^locked:.*\n?", "", fm).strip("\n")
    if locked:
        fm = (fm + "\nlocked: true").strip("\n")
    new = f"---\n{fm}\n---\n{body}" if fm else body
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(new, encoding="utf-8")
    tmp.replace(path)


def lock(path: Path) -> None:
    _write_fm(path, True)


def unlock(path: Path, *, force: bool = False) -> None:
    if not force:
        raise LockedError("unlock 需要显式 force=True，且只应人工执行。")
    _write_fm(path, False)
