# -*- coding: utf-8 -*-
"""打 Windows 便携版（免安装 zip）。

为什么要打包：
  源码版的启动方式是「.venv 里的 pythonw 跑 app/main.py」，别人拿到仓库
  还得装 Python 3.14 + 一堆依赖。打成 exe 后双击就能用。

产物结构（exe 必须在包的根目录）：
  LeigodGuard/
    LeigodGuard.exe      ← 主程序，同时也是看门狗（--watcher）
    _internal/           ← Python 运行库 + frontend/dist + assets
    data/                ← 首次运行自动创建，放配置/日志/令牌密文

  注意 exe 不能塞进 app/ 子目录：runtime 靠「exe 所在目录」找 data/
  和 _internal，挪了位置数据目录就跑到别处去了。

用法：
  python tools/build_exe.py            # 打包 + 压 zip
  python tools/build_exe.py --no-zip   # 只打包
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "app")
DIST_DIR = os.path.join(ROOT, "frontend", "dist")
BUILD_DIR = os.path.join(ROOT, "build")
PACK_DIR = os.path.join(BUILD_DIR, "pack")
NAME = "LeigodGuard"


def version() -> str:
    with open(os.path.join(APP_DIR, "main.py"), encoding="utf-8") as f:
        m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', f.read())
    return m.group(1) if m else "0.0.0"


def ensure_frontend() -> None:
    index = os.path.join(DIST_DIR, "index.html")
    if not os.path.isfile(index):
        print("[build] frontend/dist 不存在，先构建前端：")
        print("        cd frontend && npm install && npm run build")
        raise SystemExit(1)


def run_pyinstaller() -> str:
    pyinstaller = os.path.join(ROOT, ".venv", "Scripts", "pyinstaller.exe")
    if not os.path.isfile(pyinstaller):
        print("[build] 没装 PyInstaller：.venv\\Scripts\\python.exe -m pip install pyinstaller")
        raise SystemExit(1)
    args = [
        pyinstaller,
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",  # 不要黑色控制台窗口
        "--name", NAME,
        "--icon", os.path.join(ROOT, "assets", "icon.ico"),
        "--distpath", PACK_DIR,
        "--workpath", os.path.join(BUILD_DIR, "work"),
        "--specpath", BUILD_DIR,
        # 只读资源；PyInstaller 会把它们放进 _internal，由 runtime.RESOURCE_DIR 找
        "--add-data", f"{DIST_DIR};frontend/dist",
        "--add-data", f"{os.path.join(ROOT, 'assets')};assets",
        # 这些是函数内 import（打包分析有时候抓不到），显式补上
        "--hidden-import", "uiautomation",
        "--hidden-import", "comtypes",
        "--hidden-import", "PIL.ImageGrab",
        "--hidden-import", "websockets",
        os.path.join(APP_DIR, "main.py"),
    ]
    print("[build] PyInstaller 开始打包…")
    proc = subprocess.run(args, cwd=ROOT)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)
    exe = os.path.join(PACK_DIR, NAME, f"{NAME}.exe")
    if not os.path.isfile(exe):
        print(f"[build] 没找到产物：{exe}")
        raise SystemExit(1)
    return exe


def write_readme(target_dir: str) -> None:
    """包里附一份纯文本说明，别人解压后不用翻 GitHub 也知道怎么用。"""
    text = """雷神守护增强版（LeigodGuard Custom）便携版
==========================================

1. 先确保雷神加速器客户端至少运行登录过一次。
2. 双击 LeigodGuard.exe 即可运行，不需要安装 Python，也无需手动弹窗登录：
   程序会自动从雷神本地日志读取最新凭证，通过 RC4 官方客户端接口精准查询暂停状态与剩余时长。
   （若本机尚未产生客户端日志，也可在设置页手动登录网页版令牌作为兜底。）
3. 首次运行会在同目录建 data\\ 文件夹，放配置、日志和加密令牌（纯本地，不上传）。
4. 推荐开启「开机自动启动」（设置页一键开关，优先注册高权限计划任务，开机免 UAC，默认带 --minimized 静默后台启动，不弹窗、不闪烁、不占任务栏；想看界面时再双击一次 LeigodGuard.exe 即可唤醒）
   或开启「雷神启动时自动运行本工具」（二选一即可）。
5. 后台自动续期不再弹隐藏/登录 WebView2 窗口（避免跨线程死锁导致主窗口未响应）；若网页版令牌即将到期，程序只记录提示，可在设置页手动登录/续期。
6. 已同步上游 v1.0.3：支持在「我的游戏」页勾选免时长加速名单（默认仅保留 Steam商店|社区）。
7. 卸载：先在设置页关闭自启，退出程序后直接删除整个文件夹即可。

注意
----
* 不要单独移动 LeigodGuard.exe：它必须和 _internal 文件夹放在一起。
* 需要系统已安装 WebView2 运行时（Windows 10/11 一般自带）。
* 本程序仅调用官方接口暂停加速时长，不修改雷神客户端本身。

许可证与致谢
------------
* 许可证：GPL-3.0-or-later
* 本版仓库：https://github.com/murongjiyun/LeigodGuard-Custom
* 致谢上游底座：https://github.com/2751493424/leigod-guard (FrostStone 及全体贡献者)
* 致谢客户端日志 RC4 协议方案：https://github.com/No-name0719/leigod-autostop (No-name0719 及全体贡献者)
* 其余增强改造代码由 Gemini 编写完成。
"""
    with open(os.path.join(target_dir, "使用说明.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    license_src = os.path.join(ROOT, "LICENSE")
    if os.path.isfile(license_src):
        shutil.copy2(license_src, os.path.join(target_dir, "LICENSE"))


def make_zip(exe: str) -> str:
    ver = version()
    pkg_root = os.path.dirname(exe)
    zip_path = os.path.join(BUILD_DIR, f"{NAME}-v{ver}-win64.zip")
    if os.path.isfile(zip_path):
        os.remove(zip_path)
    print(f"[build] 压缩到 {zip_path}")
    # 只放程序本体：data/ 是本机测试时生成的，绝不能进包（里面有令牌密文和日志）
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for base, dirs, files in os.walk(pkg_root):
            if os.path.basename(base) == "data" and base == os.path.join(pkg_root, "data"):
                dirs[:] = []
                continue
            for fn in files:
                full = os.path.join(base, fn)
                rel = os.path.relpath(full, pkg_root)
                z.write(full, os.path.join(NAME, rel))
    return zip_path


def main() -> int:
    ensure_frontend()
    exe = run_pyinstaller()
    pkg_root = os.path.dirname(exe)
    # 测试残留的数据目录不能带进包里
    shutil.rmtree(os.path.join(pkg_root, "data"), ignore_errors=True)
    write_readme(pkg_root)
    size = sum(
        os.path.getsize(os.path.join(b, f)) for b, _, fs in os.walk(pkg_root) for f in fs
    )
    print(f"[build] 目录版就绪：{pkg_root}（{size / 1024 / 1024:.1f} MB）")
    if "--no-zip" not in sys.argv:
        zip_path = make_zip(exe)
        print(f"[build] 完成：{zip_path}（{os.path.getsize(zip_path) / 1024 / 1024:.1f} MB）")
    print(f"[build] 版本 {version()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
