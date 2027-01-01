"""系统 hosts 读写：备份、原子写、段落化更新（不覆盖用户自定义内容）。

早期版本直接整文件覆写，容易把用户手写条目冲掉。现在统一采用标记段策略：
本工具只替换 ``# ghaccel:start`` 与 ``# ghaccel:end`` 之间的内容。
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from .config import BLOCK_END, BLOCK_START, CONFIG_FILE_NAME, ORIGINAL_BACKUP_NAME


def runtime_base() -> Path:
    """运行时数据目录（backup/config）：打包后用 exe 同目录，源码运行用仓库根。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def backup_dir(base: Path | None = None) -> Path:
    return (base or runtime_base()) / "backup"


def is_admin() -> bool:
    try:
        if os.name == "nt":
            return ctypes.windll.shell32.IsUserAnAdmin() != 0
        return os.geteuid() == 0
    except Exception:  # noqa: BLE001
        return False


def system_hosts_path() -> str:
    from .config import system_hosts_path as p
    return p()


def read_system_hosts(path: str | None = None) -> str:
    p = path or system_hosts_path()
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def backup(hosts_path: str | None = None, bdir: Path | None = None) -> Path | None:
    """把当前系统 hosts 备份为带时间戳的副本；返回备份路径或 None。"""
    src = hosts_path or system_hosts_path()
    target_dir = bdir or backup_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    if not os.path.exists(src):
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = target_dir / f"hosts.backup_{stamp}"
    shutil.copy2(src, dst)
    return dst


def save_original_once(hosts_path: str | None = None, original_path: Path | None = None) -> Path | None:
    """首次运行时保存"从未被本工具修改过"的原始 hosts 副本。"""
    src = hosts_path or system_hosts_path()
    dst = original_path or (backup_dir() / ORIGINAL_BACKUP_NAME)
    if dst.exists():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not os.path.exists(src):
        return None
    shutil.copy2(src, dst)
    return dst


def atomic_write(path: str | Path, content: str) -> None:
    """写临时文件后 replace，避免写入中途失败留下半个 hosts。"""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def strip_block(content: str, start: str = BLOCK_START, end: str = BLOCK_END) -> str:
    """删除已有的 ghaccel 标记段（连同标记行），保留其余内容。"""
    lines = content.splitlines()
    out, inside = [], False
    for line in lines:
        if line.strip().startswith(start):
            inside = True
            continue
        if inside and line.strip().startswith(end):
            inside = False
            continue
        if not inside:
            out.append(line)
    text = "\n".join(out).rstrip("\n")
    return text + "\n" if text else ""


def insert_block(content: str, block: str, start: str = BLOCK_START, end: str = BLOCK_END) -> str:
    """在去掉旧段之后追加新段。"""
    body = strip_block(content, start, end).rstrip("\n")
    return f"{body}\n\n{start}\n{block.rstrip()}\n{end}\n" if body else f"{start}\n{block.rstrip()}\n{end}\n"


def build_block(*sections: tuple[str, str]) -> str:
    """把若干 (标题, hosts文本) 拼成标记段内容。"""
    parts = []
    for title, text in sections:
        if text.strip():
            parts.append(f"# --- {title} ---")
            parts.append(text.rstrip())
    return "\n\n".join(parts) + "\n"


def analyze(content: str) -> dict:
    """统计 hosts 内容与 ghaccel 段状态。"""
    lines = [l for l in content.splitlines() if l.strip() and not l.strip().startswith("#")]
    start_idx = next((i for i, l in enumerate(content.splitlines())
                      if l.strip().startswith(BLOCK_START)), -1)
    end_idx = next((i for i, l in enumerate(content.splitlines())
                    if l.strip().startswith(BLOCK_END)), -1)
    block_lines = []
    if 0 <= start_idx < end_idx:
        block_lines = content.splitlines()[start_idx + 1:end_idx]
    block_entries = [l for l in block_lines if l.strip() and not l.strip().startswith("#")]
    return {"total_lines": len(lines), "has_block": 0 <= start_idx < end_idx,
            "block_entries": len(block_entries)}


def load_history(path: Path | None = None) -> list:
    p = path or (runtime_base() / CONFIG_FILE_NAME)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8")).get("update_history", [])
        except Exception:  # noqa: BLE001
            return []
    return []


def append_history(entry: dict, path: Path | None = None, keep: int = 20) -> None:
    p = path or (runtime_base() / CONFIG_FILE_NAME)
    history = load_history(p)
    history.append(entry)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"update_history": history[-keep:]}, ensure_ascii=False, indent=2),
                 encoding="utf-8")


def restore(hosts_path: str | None, backup_file: str | Path) -> None:
    src = Path(backup_file)
    if not src.exists():
        raise FileNotFoundError(f"备份不存在: {src}")
    backup(hosts_path)  # 恢复前先给现状留一份
    shutil.copy2(src, hosts_path or system_hosts_path())
