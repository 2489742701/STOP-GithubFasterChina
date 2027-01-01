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


def _pyinstaller_args(name: str, console: bool) -> list[str]:
    args = [
        str(ROOT / "src" / "ghaccel" / "gui.py"),
        "--onefile",
        "--name", name,
        "--paths", str(ROOT / "src"),
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
        "--clean",
        "--noconfirm",
    ]
    if not console:
        args.append("--noconsole")
    return args


def main() -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("PyInstaller 未安装，正在安装…")
        subprocess.run([sys.executable, "-m", "pip", "install", "pyinstaller>=6"], check=True)

    from PyInstaller.__main__ import run as pyi_run

    dist = ROOT / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    products = []
    for name, console in ((APP, False), (f"{APP}-Debug", True)):
        target = dist / f"{name}.exe"
        if target.exists():
            target.unlink()
        args = _pyinstaller_args(name, console)
        print(f"PyInstaller[{name}]:", " ".join(args))
        pyi_run(args)
        if not target.exists():
            print(f"构建失败：未找到 {target}", file=sys.stderr)
            return 1
        products.append(target)

    # 随包分发数据目录（含 sources.json 与 generated 基线）
    bundled_data = dist / "data"
    if bundled_data.exists():
        shutil.rmtree(bundled_data)
    shutil.copytree(ROOT / "data", bundled_data)
    for p in products:
        print(f"OK: {p} ({p.stat().st_size / 1024 / 1024:.1f} MB)")
    print(f"OK: {bundled_data}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
