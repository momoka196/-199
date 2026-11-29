#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_exe.py
============
一键将 DP Coach Studio (工具/dp_coach_app.py + 工具/flex_demand_coach.py)
打包为 Windows 独立可执行文件 (.exe)。

打包特性：
1. 自动收集 customtkinter 主题与资源文件 (--collect-all customtkinter)
2. 正确打入核心引擎 flex_demand_coach.py 与 Pillow tkinter 渲染依赖
3. 运行 .exe 时，数据文件自动读写在 .exe 同级目录（而非临时 _MEIPASS 解压目录）：
   - flex_memory_bank.jsonl (错题与好动作记忆库)
   - private_appearance.json (独立私密外貌词配置)
   - outfit_presets.json / private_outfit_presets.json (独立服装预设库 & _私密区隔离库)
   - character_profiles.json / studio_localstorage.json (可选角色覆盖配置)
   - outputs/ (ComfyUI 下载与回读校验后的 PNG 输出目录)

用法：
    python 工具/build_exe.py              # 默认生成单文件 dist/DPCoachStudio.exe
    python 工具/build_exe.py --onedir     # 生成目录版（启动更快）
    python 工具/build_exe.py --console    # 保留控制台窗口（便于排查日志）
    python 工具/build_exe.py --dry-run    # 仅打印 PyInstaller 命令并检查文件，不执行打包
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
ENTRY_SCRIPT = SCRIPT_DIR / "dp_coach_app.py"
CORE_SCRIPT = SCRIPT_DIR / "flex_demand_coach.py"


def check_dependencies() -> List[str]:
    missing: List[str] = []
    for mod_name, pip_name in [
        ("customtkinter", "customtkinter"),
        ("PIL", "pillow"),
        ("PyInstaller", "pyinstaller"),
    ]:
        if importlib.util.find_spec(mod_name) is None:
            missing.append(pip_name)
    return missing


def build_pyinstaller_command(
    name: str = "DPCoachStudio",
    onedir: bool = False,
    console: bool = False,
    dist_dir: Path = PROJECT_ROOT / "dist",
    work_dir: Path = PROJECT_ROOT / "build",
) -> List[str]:
    cmd: List[str] = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        name,
        "--onefile" if not onedir else "--onedir",
        "--console" if console else "--windowed",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(work_dir),
        "--paths",
        str(SCRIPT_DIR),
        "--hidden-import",
        "flex_demand_coach",
        "--hidden-import",
        "outfit_extractor",
        "--hidden-import",
        "PIL._tkinter_finder",
        "--hidden-import",
        "PIL.ImageTk",
        "--collect-all",
        "customtkinter",
        str(ENTRY_SCRIPT),
    ]
    return cmd


RUNTIME_DATA_FILES = (
    "flex_memory_bank.jsonl",
    "private_appearance.json",
    "outfit_presets.json",
    "private_outfit_presets.json",
    "character_profiles.json",
    "studio_localstorage.json",
)


def backup_existing_runtime_data(exe_dir: Path) -> Optional[Path]:
    """在 PyInstaller --onedir --noconfirm 覆盖输出目录前，先备份已有用户数据与 outputs/。"""
    if not exe_dir.exists():
        return None
    has_any = any((exe_dir / f).exists() for f in RUNTIME_DATA_FILES) or (exe_dir / "outputs").exists()
    if not has_any:
        return None
    backup_dir = Path(tempfile.mkdtemp(prefix="dpcoach_runtime_backup_"))
    for fname in RUNTIME_DATA_FILES:
        src = exe_dir / fname
        if src.exists():
            shutil.copy2(src, backup_dir / fname)
    out_src = exe_dir / "outputs"
    if out_src.exists() and out_src.is_dir():
        shutil.copytree(out_src, backup_dir / "outputs", dirs_exist_ok=True)
    print(f"[INFO] 已暂存旧版外部数据，防止重新打包丢失: {backup_dir}")
    return backup_dir


def restore_runtime_data(backup_dir: Optional[Path], exe_dir: Path) -> None:
    if backup_dir is None or not backup_dir.exists():
        return
    exe_dir.mkdir(parents=True, exist_ok=True)
    for fname in RUNTIME_DATA_FILES:
        src = backup_dir / fname
        if src.exists():
            shutil.copy2(src, exe_dir / fname)
    out_src = backup_dir / "outputs"
    if out_src.exists() and out_src.is_dir():
        shutil.copytree(out_src, exe_dir / "outputs", dirs_exist_ok=True)
    shutil.rmtree(backup_dir, ignore_errors=True)
    print(f"[INFO] 已完整还原用户外部数据与 outputs/ 到: {exe_dir}")


def sync_optional_runtime_files(target_dir: Path) -> None:
    """
    若用户已在 工具/ 下整理好记忆库或私密外貌词且 dist 目录尚未存在对应文件，
    顺手复制一份到 .exe 同级目录（绝不覆盖 dist 目录中已有配置）。
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    for fname in RUNTIME_DATA_FILES:
        src = SCRIPT_DIR / fname
        dst = target_dir / fname
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)
            print(f"[INFO] 已复制初始数据文件到发布目录: {dst}")


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PyInstaller 一键打包 DPCoachStudio.exe")
    parser.add_argument("--name", default="DPCoachStudio", help="输出可执行文件名称（默认 DPCoachStudio）")
    parser.add_argument("--onedir", action="store_true", help="使用 --onedir 模式（目录分发，冷启动更快）")
    parser.add_argument("--console", action="store_true", help="保留黑色控制台窗口（默认隐藏窗口）")
    parser.add_argument("--dist-dir", type=Path, default=PROJECT_ROOT / "dist", help="输出目录（默认项目根 dist/）")
    parser.add_argument("--work-dir", type=Path, default=PROJECT_ROOT / "build", help="PyInstaller 临时构建目录")
    parser.add_argument("--dry-run", action="store_true", help="仅检查源码与打印 PyInstaller 命令")
    args = parser.parse_args(argv)

    if not ENTRY_SCRIPT.exists() or not CORE_SCRIPT.exists():
        print(f"[ERROR] 缺少入口或核心文件: {ENTRY_SCRIPT} / {CORE_SCRIPT}", file=sys.stderr)
        return 1

    cmd = build_pyinstaller_command(
        name=args.name,
        onedir=args.onedir,
        console=args.console,
        dist_dir=args.dist_dir.resolve(),
        work_dir=args.work_dir.resolve(),
    )

    print("=== PyInstaller 打包命令 ===")
    print(" ".join(f'"{c}"' if " " in c else c for c in cmd))

    missing = check_dependencies()
    if missing:
        print(
            f"[WARN] 当前环境缺少依赖包: {', '.join(missing)}\n"
            f"请先执行: {sys.executable} -m pip install {' '.join(missing)}",
            file=sys.stderr,
        )
        if not args.dry_run:
            return 2

    if args.dry_run:
        print("[DRY-RUN] 检查完成，未执行实际打包。")
        return 0

    exe_dir = (args.dist_dir.resolve() / args.name) if args.onedir else args.dist_dir.resolve()
    backup_dir = backup_existing_runtime_data(exe_dir)
    try:
        proc = subprocess.run(cmd, cwd=str(PROJECT_ROOT))
    finally:
        restore_runtime_data(backup_dir, exe_dir)

    if proc.returncode != 0:
        print(f"[ERROR] PyInstaller 打包失败，退出码 {proc.returncode}", file=sys.stderr)
        return proc.returncode

    sync_optional_runtime_files(exe_dir)
    exe_suffix = ".exe" if sys.platform == "win32" else ""
    exe_path = exe_dir / f"{args.name}{exe_suffix}"
    print("\n=== 打包成功 ===")
    print(f"可执行文件: {exe_path}")
    print(f"外部数据目录: {exe_dir} (已保留现有配置，首次启动会自动初始化缺失文件)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
