"""Windows 打包脚本：PyInstaller --onefile 生成 dist/GithubFaster.exe。

供本地与 GitHub Actions（windows-latest）共用，保证构建方式唯一：
    python scripts/build_windows.py
产物：dist/GithubFaster.exe（单文件），并把 data/ 复制到 dist/data/ 一起分发。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = "GithubFaster"


def main() -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("PyInstaller 未安装，正在安装…")
        subprocess.run([sys.executable, "-m", "pip", "install", "pyinstaller>=6"], check=True)

    dist = ROOT / "dist"
    build = ROOT / "build"
    for stale in (dist / f"{APP}.exe",):
        if stale.exists():
            stale.unlink()

    from PyInstaller.__main__ import run as pyi_run

    args = [
        str(ROOT / "src" / "ghaccel" / "gui.py"),
        "--onefile",
        "--noconsole",
        "--name", APP,
        "--paths", str(ROOT / "src"),
        "--distpath", str(dist),
        "--workpath", str(build),
        "--specpath", str(build),
        "--clean",
        "--noconfirm",
    ]
    print("PyInstaller:", " ".join(args))
    pyi_run(args)

    exe = dist / f"{APP}.exe"
    if not exe.exists():
        print(f"构建失败：未找到 {exe}", file=sys.stderr)
        return 1

    # 随包分发数据目录（含 sources.json 与 generated 基线）
    bundled_data = dist / "data"
    if bundled_data.exists():
        shutil.rmtree(bundled_data)
    shutil.copytree(ROOT / "data", bundled_data)
    size_mb = exe.stat().st_size / 1024 / 1024
    print(f"OK: {exe} ({size_mb:.1f} MB) + {bundled_data}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
