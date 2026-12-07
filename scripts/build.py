#!/usr/bin/env python3
"""构建 Keyrealm 可执行程序（**启动器 + onedir 运行时**）。

**默认输出到仓库根（`.git` 同级）**；用 `--output DIR` 可指定别处（`--output release`
即旧行为）。跨平台：Windows 上产出 `Keyrealm.exe`，Linux/macOS 上产出 `Keyrealm`。
**要生成 Windows exe，必须在 Windows 上运行本脚本**（PyInstaller 不能跨平台交叉编译）。

发行布局
--------
    Keyrealm(.exe)          启动器（onefile，只依赖标准库）
    runtime/
      Keyrealm(.exe)        应用（onedir）
      _internal/            全部第三方依赖与前端产物
    plugins/                外部可改插件源码
    data/                   运行时自动创建

macOS 桌面版额外生成原生 ``Keyrealm.app``（双击启动，Dock / 菜单栏 / 激活都是原生身份）：

    Keyrealm.app/Contents/MacOS/Keyrealm      极薄 shell 包装，exec 下面的 runtime
    Keyrealm.app/Contents/Resources/runtime/  应用 onedir
    Keyrealm.app/Contents/Info.plist          名称 / bundle id / 版本 / 图标
    Keyrealm                                  外部启动器（CLI / 更新安装）

启动器每次启动只需解压自身（几 MB），应用本体直接从磁盘加载，不再把整包解压到临时目录。

打包边界
--------
- 进 runtime：后端代码 + frontend/dist（只读资源）。
- 不进 runtime、以外部目录放在**输出目录**下：
    · plugins/  —— 插件**唯一事实来源**，用户可直接编辑（改完重启即生效）；打包源码，
                   但**不带 `.state.json`（启用/禁用）与 `.model_cache.json`（模型清单缓存）**
                   ——都是本机运行时状态，不入分发包
    · data/     —— 运行时自动创建（数据库、主密码校验、日志）
  release/ 因此是一个自包含、可便携分发的目录，且不被 git 追踪。

用法
----
    python scripts/build.py               # 需要已存在 frontend/dist
    python scripts/build.py --frontend    # 先执行 npm run build 再打包
    python scripts/build.py --console     # 保留控制台窗口（调试用）
    python scripts/build.py --smoke       # 构建后跑 --print-paths 校验路径（自动开控制台）
    python scripts/build.py --cli         # CLI 版（无桌面窗口/托盘；命令行操作，可选 --web）

构建前置检查
------------
开始打包前按 requirements.txt（**含 extras 展开**）核对当前 Python 环境，缺包就打印清单
并中止，提示 pip install -r requirements.txt；确实要忽略可加 --allow-missing-deps。
extras 必须查：httpx 是在函数体内 import socksio 的，构建机没装时 PyInstaller 既不报错
也不打包，问题要到 exe 里真的用 socks5 代理才暴露。
同一条检查在 `Keyrealm.spec` 里也有一份（那四个隐式依赖），**默认缺一个即中止构建**；
`--allow-missing-deps` 会以 CV_ALLOW_MISSING_DEPS=1 透传给 spec，两边口径一致。
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

# 中文 Windows 控制台默认 cp1252/GBK，打印中文与 ✓/✅ 会 UnicodeEncodeError（CI 的 Windows runner 上真踩到过：
# 「目标平台 : …」这行直接抛异常、构建整步失败）。与其它脚本（check_schema / migrate_* / 更新脚本）同一套处理：
# 把 stdout / stderr 钉成 UTF-8（errors="replace" 兜底，宁可显示成问号也别崩）。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 无 stdout（windowed）等场景忽略
        pass

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "Keyrealm.spec"
LAUNCHER_SPEC = ROOT / "Launcher.spec"
REQUIREMENTS = ROOT / "requirements.txt"
FRONTEND = ROOT / "frontend"
FRONTEND_DIST = FRONTEND / "dist"
DIST = ROOT / "dist"                  # 应用 onedir 产物（gitignored）
WORK = ROOT / "build"                 # 应用 PyInstaller 中间文件（gitignored）
LAUNCHER_DIST = ROOT / "dist-launcher"
LAUNCHER_WORK = ROOT / "build-launcher"
RUNTIME_DIR = "runtime"

IS_WINDOWS = platform.system() == "Windows"
IS_MACOS = platform.system() == "Darwin"
EXE_NAME = "Keyrealm.exe" if IS_WINDOWS else "Keyrealm"
BUNDLE_DIR = "Keyrealm.app"

# 构建由**窗口化**的 exe（或应用内「准备阶段」）拉起时，进程本身没有控制台——
# 此时 spawn 控制台子进程（npm / PyInstaller / git）Windows 会**新开一个黑框**。
# 统一加 CREATE_NO_WINDOW 压掉；子进程再套子进程时它也一并继承（不再有新控制台）。
_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0   # CREATE_NO_WINDOW


def _run(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> None:
    """执行子进程，实时透传输出，失败即退出。"""
    print(f"\n$ {' '.join(str(c) for c in cmd)}\n", flush=True)
    result = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env,
                            creationflags=_NO_WINDOW)
    if result.returncode != 0:
        sys.exit(f"命令失败（退出码 {result.returncode}）：{' '.join(map(str, cmd))}")


def _extra_deps(dist: str, extra: str) -> list[str]:
    """取某发行包在指定 extra 下声明的依赖名（如 ``httpx[socks]`` → ``socksio``）。

    为什么必须展开 extras：httpx 是在**函数体内** ``import socksio`` 的，构建机没装时
    PyInstaller 既不报错也不打包，问题要到 exe 里真的用 socks5 代理才暴露（表现为
    ``the 'socksio' package is not installed``）。这类「隐性依赖」只能顺着 requirements
    的 extras 找出来提前检查。
    """
    from importlib.metadata import PackageNotFoundError, metadata

    try:
        meta = metadata(dist)
    except PackageNotFoundError:
        return []
    names = []
    for line in meta.get_all("Requires-Dist") or []:
        if not re.search(rf"""extra\s*==\s*['"]{re.escape(extra)}['"]""", line):
            continue
        m = re.match(r"\s*([A-Za-z0-9._-]+)", line)
        if m:
            names.append(m.group(1))
    return names


def required_distributions(for_cli: bool = False) -> list[str]:
    """requirements.txt 声明的发行包名（extras 展开），按出现顺序去重。

    ``for_cli=True`` 时剔除只在桌面图像层用到的包（pywebview / pystray / Pillow）——
    CLI 版不打包它们，构建机也就不必安装。
    """
    out: list[str] = []
    if not REQUIREMENTS.exists():
        return out
    gui_only = {"pywebview", "pystray", "pillow"} if for_cli else set()
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):   # 跳过 -r / -e / --index-url 等指令行
            continue
        m = re.match(r"^([A-Za-z0-9._-]+)\s*(?:\[([^\]]*)\])?", line)
        if not m:
            continue
        base, extras = m.group(1), m.group(2) or ""
        if base.lower().replace("_", "-") in gui_only:
            continue
        out.append(base)
        for extra in (e.strip() for e in extras.split(",")):
            if extra:
                out += _extra_deps(base, extra)

    seen, uniq = set(), []
    for name in out:
        key = name.lower().replace("_", "-")
        if key not in seen:
            seen.add(key)
            uniq.append(name)
    return uniq


def missing_distributions(for_cli: bool = False) -> list[str]:
    """当前 Python 环境里没装的依赖。

    用 importlib.metadata 判定「发行包是否已安装」，而不是 import 探测——发行名与
    顶层模块名常常不同（pywebview 的模块叫 webview），按发行名才准。
    """
    from importlib.metadata import PackageNotFoundError, version

    missing = []
    for name in required_distributions(for_cli):
        try:
            version(name)
        except PackageNotFoundError:
            missing.append(name)
    return missing


def fail_missing_deps(missing: list[str], allow_missing: bool) -> None:
    """打缺依赖清单与安装命令；默认中止，``--allow-missing-deps`` 可继续。

    只报「缺什么、怎么装」——它跑在哪个解释器由构建头部的 `解释器 : …` 一行给出。
    """
    print()
    print("!" * 62)
    print(f"依赖检查未通过：缺少 {len(missing)} 个依赖")
    for name in missing:
        print(f"  · {name}")
    print()
    print("  pip install -r requirements.txt")
    if allow_missing:
        print()
        print("  --allow-missing-deps：忽略缺失继续构建（产物可能不完整）。")
    print("!" * 62)
    print()
    if not allow_missing:
        sys.exit(1)


def run_capture(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """跑子进程并捕获输出，**两边都按 UTF-8**。

    Windows 上 ``subprocess.run(text=True)`` 默认用本地编码解码子进程输出（简体中文环境是
    GBK），而 Python 子进程写出来的是 UTF-8 —— 子进程只要输出一个 ``✓`` 或中文，父进程就会在
    读取线程里抛 ``UnicodeDecodeError``（表现为一段看不懂的 traceback，构建看起来"莫名失败"）。
    这里显式指定 ``encoding``，并用 ``PYTHONIOENCODING``/``PYTHONUTF8`` 把子进程也钉成 UTF-8，
    再加 ``errors="replace"`` 兜底：宁可显示成问号，也不能因为一个字符把整个构建搞崩。
    """
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    env.update(kwargs.pop("env", None) or {})
    kwargs.setdefault("creationflags", _NO_WINDOW)
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, **kwargs)


def check_schema() -> None:
    """构建前置检查：在临时库上真跑一遍建表 + 各表 CRUD。

    建表语句写在 backend/database.py 里，只有**真连上 SQLite** 才会被解析；而单元测试
    通常把 database 模块整个打桩，于是「SQL 写错」这类问题一路测试全绿、打包后运行才崩
    （如把 SQLite 保留字 `values` 当列名 → 建表 syntax error）。
    所以放在打包前跑。
    """
    script = ROOT / "scripts" / "check_schema.py"
    result = run_capture([sys.executable, str(script)])
    if result.returncode != 0:
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        sys.exit("建表自检未通过：上面是具体错误（数据库 SQL 有问题，修好再打包）")
    print("建表自检   : 通过 ✅")


def check_environment(allow_missing: bool, for_cli: bool = False) -> None:
    """构建前置检查：打包工具 + 依赖齐全。缺依赖默认中止（可被 flag 放行）。

    放在最前：缺包时先停下来，别白跑一遍前端构建 + PyInstaller 打包。
    """
    if importlib.util.find_spec("PyInstaller") is None:
        sys.exit("当前 Python 环境未安装 PyInstaller：pip install pyinstaller")

    total = required_distributions(for_cli)
    missing = missing_distributions(for_cli)
    if missing:
        print(f"依赖检查   : {len(total) - len(missing)}/{len(total)} 已安装，"
              f"缺少 {len(missing)} 个（见下）")
    else:
        print(f"依赖检查   : {len(total)}/{len(total)} 已安装 ✅")
    print("=" * 60)

    if missing:
        fail_missing_deps(missing, allow_missing)


def build_frontend() -> None:
    """执行 npm run build 生成 frontend/dist。"""
    if not (FRONTEND / "package.json").exists():
        sys.exit("未找到 frontend/package.json，无法构建前端")
    npm = "npm.cmd" if IS_WINDOWS else "npm"
    if shutil.which(npm) is None:
        sys.exit("未找到 npm，请先安装 Node.js，或去掉 --frontend 手动构建")

    node_modules = FRONTEND / "node_modules"
    # node_modules **存在**不等于能用，故不能只看目录在不在：
    #   1) 从 Linux/macOS 直接拷过来的 node_modules，`.bin/vite` 是 POSIX 脚本，
    #      Windows 找的是 `.bin/vite.cmd` —— 于是 `npm run build` 报
    #      「'vite' is not recognized as an internal or external command」；
    #   2) 装的时候用了 `--omit=dev` / `--production`，而 vite 在 devDependencies 里，被跳过。
    # 两种都不是代码问题，但 npm 那句英文报错看着很像代码问题。这里先自己判一次并给出修法。
    vite_bin = node_modules / ".bin" / ("vite.cmd" if IS_WINDOWS else "vite")
    if node_modules.exists() and not vite_bin.exists():
        sys.exit(
            "frontend/node_modules 里没有可用的 vite（多半是跨平台拷贝过来的 node_modules，"
            "或安装时用了 --omit=dev）。\n"
            "请删掉该目录后重装：\n"
            f"    {'rmdir /s /q' if IS_WINDOWS else 'rm -rf'} \"{node_modules}\"\n"
            f"    cd \"{FRONTEND}\" && npm install"
        )
    if not node_modules.exists():
        # 用 `npm ci` 而不是 `npm install`：ci **严格按 lockfile 装、绝不改写它**。
        # `npm install` 会在 lockfile 与 npm 版本/平台有漂移时顺手重写 `package-lock.json`，
        # 把**部署目录的工作区弄脏**——而测试版更新要 `git fetch`，脏树会被拦下（或被迫丢弃改动）。
        # 没有 lockfile 时才退回 `npm install`（此时没有可被改写的锁文件）。
        if (FRONTEND / "package-lock.json").is_file():
            _run([npm, "ci"], cwd=FRONTEND)
        else:
            _run([npm, "install"], cwd=FRONTEND)
    _run([npm, "run", "build"], cwd=FRONTEND)


def _distro_id() -> str:
    """构建机的发行版标识（``ID`` + ``VERSION_ID``，小写、去空格），如 ``ubuntu22.04``。

    用于拼 GTK 专项档的包名（与 CI 产物一致）。取不到就退回 ``linux``。
    """
    try:
        kv: dict[str, str] = {}
        for line in Path("/etc/os-release").read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip().strip('"')
        return f"{kv.get('ID', 'linux')}{kv.get('VERSION_ID', '')}".replace(" ", "").lower()
    except OSError:
        return "linux"


def _linux_flavor(gui: str, *, cli: bool = False) -> str:
    """Linux 上本次构建对应的**发布包 flavor**，与 CI 产物命名一致：
    CLI → ``linux-<arch>``（无界面层）；Qt 通用版 → ``linux-general-<arch>``；
    GTK 专项档 → ``linux-gtk-<系统>-<arch>``。非 Linux 返回空串。
    """
    if platform.system() != "Linux":
        return ""
    arch = "arm64" if (platform.machine() or "").lower() in ("arm64", "aarch64") else "x86_64"
    if cli:
        return f"linux-{arch}"
    if gui == "gtk":
        return f"linux-gtk-{_distro_id()}-{arch}"
    return f"linux-general-{arch}"


def write_build_info(gui: str = "", cli: bool = False) -> None:
    """把当前 commit 短 hash 写进 `backend/_build_info.py`，供 exe 内显示「构建版本」。

    冻结的 exe 里**没有 git**，所以必须在打包**之前**落盘；该文件由本脚本生成、不入库
    （见 .gitignore）。源码运行时它不存在 → `backend/version.build_id()` 会现查 git。
    工作区有未提交改动时追加 `-dirty`，避免拿一个「改了东西却没提交」的 exe 当发布版。

    顺带记下**构建时选定的界面后端**（``--gui``）与**发布包 flavor**（``LINUX_FLAVOR``）：
    Linux 上这两个选择都要跟着包走，运行时才不必再设环境变量、更新时也能认出自己是哪个档。
    """
    commit = "unknown"
    try:
        out = run_capture(["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT))
        if out.returncode == 0 and out.stdout.strip():
            commit = out.stdout.strip()
            dirty = run_capture(["git", "status", "--porcelain"], cwd=str(ROOT))
            if dirty.stdout.strip():
                commit += "-dirty"
    except Exception as e:  # noqa: BLE001 - 万一没装 git：标 unknown，不拦构建
        print(f"警告：无法获取 git 版本，构建版本将标为 unknown（{e}）", file=sys.stderr)

    flavor = _linux_flavor(gui, cli=cli)
    (ROOT / "backend" / "_build_info.py").write_text(
        '"""由 scripts/build.py 生成 —— **勿手工编辑、不入库**。"""\n'
        f'COMMIT = "{commit}"\n'
        f'GUI = "{gui}"      # 空 = 平台默认（Linux 上默认偏好 Qt）\n'
        f'LINUX_FLAVOR = "{flavor}"   # Linux 发布包 flavor（与 CI 产物名一致）；非 Linux 为空\n'
        f"CLI = {bool(cli)}   # CLI 版（无桌面图像显示，发布资产带 -cli 后缀）\n",
        encoding="utf-8",
    )
    print(f"构建版本   : {commit}")
    if gui:
        print(f"界面后端   : {gui}")
    if flavor:
        print(f"发布包档   : {flavor}")


def run_pyinstaller(console: bool, allow_missing: bool = False, cli: bool = False) -> Path:
    """按 spec 打包应用 onedir 到 ``dist/<名称>/``，返回运行时目录。"""
    if not FRONTEND_DIST.exists():
        sys.exit(
            "未找到 frontend/dist —— 前端尚未构建。\n"
            "请先执行： cd frontend && npm install && npm run build\n"
            "或直接用： python scripts/build.py --frontend"
        )

    env = dict(os.environ)
    # PyInstaller 进程里会 exec Keyrealm.spec（有中文 print）——Windows 上默认 cp1252 会 UnicodeEncodeError，
    # 故给子进程钉 UTF-8（与 run_capture 同一套；spec 自己也 reconfigure 了一道，双保险）。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if console:
        env["CV_CONSOLE"] = "1"
    else:
        env.pop("CV_CONSOLE", None)
    # CLI 版：spec 据此跳过 pywebview / pystray / Pillow，并改用 Keyrealm-CLI 产物名
    if cli:
        env["KEYREALM_CLI"] = "1"
    else:
        env.pop("KEYREALM_CLI", None)
    # 与 --allow-missing-deps 打通：spec 里对那四个隐式依赖默认「缺了即中止」，
    # 这里显式跑一次 PyInstaller（而非经本脚本）时，逃生口就是这个环境变量。
    if allow_missing:
        env["CV_ALLOW_MISSING_DEPS"] = "1"
    else:
        env.pop("CV_ALLOW_MISSING_DEPS", None)

    _run(
        [
            sys.executable, "-m", "PyInstaller",
            "--clean", "--noconfirm",
            "--distpath", str(DIST),
            "--workpath", str(WORK),
            str(SPEC),
        ],
        cwd=ROOT,
        env=env,
    )

    # COLLECT 的目录名是**不带扩展名**的 _APP_NAME（Windows: dist/Keyrealm/Keyrealm.exe），
    # 而 EXE_NAME 带 .exe；用 stem 取目录名，避免 Windows 上找成 dist/Keyrealm.exe/。
    built = DIST / Path(EXE_NAME).stem
    if not built.is_dir() or not (built / EXE_NAME).is_file():
        sys.exit(f"PyInstaller 结束但未找到 onedir 产物：{built}")
    return built


def run_launcher_build(cli: bool = False) -> Path:
    """打包启动器（onefile）到 ``dist-launcher/``，返回可执行文件路径。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    if cli:
        env["KEYREALM_CLI"] = "1"
    else:
        env.pop("KEYREALM_CLI", None)
    env.pop("CV_CONSOLE", None)

    _run(
        [
            sys.executable, "-m", "PyInstaller",
            "--clean", "--noconfirm",
            "--distpath", str(LAUNCHER_DIST),
            "--workpath", str(LAUNCHER_WORK),
            str(LAUNCHER_SPEC),
        ],
        cwd=ROOT,
        env=env,
    )

    built = LAUNCHER_DIST / EXE_NAME
    if not built.is_file():
        sys.exit(f"PyInstaller 结束但未找到启动器：{built}")
    return built


def _copy_plugins(out_dir: Path) -> None:
    """复制源码形式的 plugins/（排除本机运行态文件）。"""
    src_plugins = (ROOT / "plugins").resolve()
    dest_plugins = (out_dir / "plugins").resolve()
    at_repo_root = dest_plugins == src_plugins
    # **关键守卫**：输出就在仓库根时，plugins/ 本就是活的源码目录——若照旧 rmtree 再 copytree，
    # 等于先把源码删了再从自己复制（灾难）。这种情况直接跳过（源码即产物）。
    if at_repo_root:
        return
    if src_plugins.exists():
        if dest_plugins.exists():
            shutil.rmtree(dest_plugins)
        shutil.copytree(
            src_plugins,
            dest_plugins,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc",
                                          ".state.json*", ".model_cache.json*"),
        )
    else:
        print("警告：未找到 plugins/，产物将不含内置插件", file=sys.stderr)
    # data/installed_plugins/ 是旧版本（zip 安装时代）遗留的运行期缓存。
    stale_cache = out_dir / "data" / "installed_plugins"
    if stale_cache.exists():
        shutil.rmtree(stale_cache)


def _make_icns(dest: Path) -> bool:
    """从 assets/icon.png 生成 macOS .icns（需要 iconutil；失败只警告）。"""
    source = ROOT / "assets" / "icon.png"
    iconset = dest.with_suffix(".iconset")
    try:
        from PIL import Image
        image = Image.open(source).convert("RGBA")
        shutil.rmtree(iconset, ignore_errors=True)
        iconset.mkdir(parents=True)
        for base in (16, 32, 128, 256, 512):
            for scale, suffix in ((1, ""), (2, "@2x")):
                size = base * scale
                icon = image.resize((size, size), Image.LANCZOS)
                icon.save(iconset / f"icon_{base}x{base}{suffix}.png")
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(dest)],
                       check=True, capture_output=True)
        return dest.is_file()
    except Exception as exc:  # noqa: BLE001 - 图标不是启动必需
        print(f"警告：生成 macOS 图标失败（将使用默认图标）：{exc}", file=sys.stderr)
        return False
    finally:
        shutil.rmtree(iconset, ignore_errors=True)


def _write_bundle_info(bundle: Path) -> None:
    """写 Info.plist / PkgInfo：让 Finder、Dock、菜单栏与关于面板认出 Keyrealm。"""
    sys.path.insert(0, str(ROOT))
    from backend import version as appver  # noqa: PLC0415 - 构建时读取唯一版本源

    contents = bundle / "Contents"
    info = {
        "CFBundleName": "Keyrealm",
        "CFBundleDisplayName": "Keyrealm",
        "CFBundleIdentifier": "com.keyrealm.app",
        "CFBundleExecutable": EXE_NAME,
        "CFBundleIconFile": "Keyrealm.icns",
        "CFBundlePackageType": "APPL",
        "CFBundleSignature": "????",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleShortVersionString": appver.APP_VERSION,
        "CFBundleVersion": appver.APP_VERSION,
        "CFBundleDevelopmentRegion": "zh_CN",
        "NSHighResolutionCapable": True,
        "NSRequiresAquaSystemAppearance": False,
        "LSMinimumSystemVersion": "11.0",
        "LSApplicationCategoryType": "public.app-category.utilities",
        "NSHumanReadableCopyright": "Copyright © 2026 Keyrealm",
        "NSAppTransportSecurity": {"NSAllowsArbitraryLoads": True},
    }
    info_path = contents / "Info.plist"
    with open(info_path, "wb") as fh:
        plistlib.dump(info, fh)
    (contents / "PkgInfo").write_text("APPL????", encoding="ascii")


def _assemble_macos_app(out_dir: Path, runtime_src: Path, launcher_src: Path) -> Path:
    """组装原生 ``Keyrealm.app``：启动器在 Contents/MacOS，应用本体在 Contents/Resources/runtime。

    用户内容（plugins/、data/、配置）仍在 .app 外面的入口目录——双击 .app 时，
    运行时按自身路径找到 .app 的父目录作为 ``app_dir``（见 backend/paths.py）。
    """
    stage = out_dir / ".app-new"
    shutil.rmtree(stage, ignore_errors=True)
    contents = stage / "Contents"
    macos = contents / "MacOS"
    resources = contents / "Resources"
    runtime = resources / "runtime"
    macos.mkdir(parents=True)
    resources.mkdir(parents=True)
    shutil.copytree(runtime_src, runtime, symlinks=True)
    # 原生 app 的主可执行文件是一个**极薄的 shell 包装**：它 exec 掉 runtime，进程
    # 保持 LaunchServices 为 .app 注册的身份（Dock 图标 / 菜单栏名称 / 激活都正常）。
    # 若直接把 PyInstaller 启动器放进来、再由它 spawn 子进程，GUI 子进程拿不到 bundle identity。
    wrapper = macos / EXE_NAME
    wrapper.write_text(
        "#!/bin/sh\n"
        "DIR=$(CDPATH= cd -- \"$(dirname -- \"$0\")\" && pwd)\n"
        f"exec \"$DIR/../Resources/runtime/{EXE_NAME}\" \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    _write_bundle_info(stage)
    _make_icns(resources / "Keyrealm.icns")

    live = out_dir / BUNDLE_DIR
    old = out_dir / (BUNDLE_DIR + ".old")
    shutil.rmtree(old, ignore_errors=True)
    if live.exists():
        os.replace(live, old)
    os.replace(stage, live)
    shutil.rmtree(old, ignore_errors=True)

    # 外部启动器保留在入口目录：CLI / 更新安装 / 回滚都还走它；.app 只负责原生启动。
    exe = out_dir / EXE_NAME
    if exe.exists():
        try:
            exe.unlink()
        except OSError:
            pass
    shutil.copy2(launcher_src, exe)
    exe.chmod(exe.stat().st_mode | 0o111)
    # 旧的「启动器 + runtime/」布局运行目录清掉，避免用户点到旧入口。
    for stale in (out_dir / (EXE_NAME + ".old"), out_dir / RUNTIME_DIR,
                  out_dir / (RUNTIME_DIR + ".old")):
        try:
            if stale.is_dir():
                shutil.rmtree(stale, ignore_errors=True)
            else:
                stale.unlink(missing_ok=True)
        except OSError:
            pass
    return exe


def assemble_release(out_dir: Path, runtime_src: Path, launcher_src: Path,
                     *, cli: bool = False) -> Path:
    """把 onedir 运行时、启动器与外部 plugins/ 组装进 ``out_dir``。

    ``out_dir`` 默认是**仓库根**（``.git`` 同级）；``--output release`` 即旧行为。
    布局：Windows/Linux/CLI 为 ``<out>/Keyrealm``（启动器）+ ``<out>/runtime/``；
    macOS 桌面版为 ``<out>/Keyrealm.app``（原生 bundle）+ ``<out>/plugins/``。
    """
    if not (runtime_src / EXE_NAME).is_file():
        sys.exit(f"未找到运行时产物：{runtime_src / EXE_NAME}")
    if not launcher_src.is_file():
        sys.exit(f"未找到启动器产物：{launcher_src}")

    if IS_MACOS and not cli:
        exe_dest = _assemble_macos_app(out_dir, runtime_src, launcher_src)
        # 外部可改插件目录：与旧布局共用同一段复制逻辑。
        _copy_plugins(out_dir)
        if not exe_dest.is_file():
            sys.exit(f"装配后 .app 不完整：{exe_dest}")
        return exe_dest

    # 不整体清空 out_dir：保留其中已存在的 data/（运行时数据，备份在 data/backup/）等无关文件，
    # 只替换本脚本负责的启动器、runtime/ 与 plugins/。
    out_dir.mkdir(parents=True, exist_ok=True)

    # 先装 runtime/（整目录替换，避免旧版本残留）；随后再换启动器。
    # 先复制到临时目录再整体换名：中途失败不会把正在使用的 runtime/ 删成半截。
    runtime_dest = out_dir / RUNTIME_DIR
    runtime_new = out_dir / ".runtime-new"
    shutil.rmtree(runtime_new, ignore_errors=True)
    shutil.copytree(runtime_src, runtime_new, symlinks=True)
    # 先把旧运行时改名让位（而不是直接删除）：万一应用还在运行，Windows 上 rename 能成功、
    # 删除会失败；失败时也保留旧目录，不会得到半截运行时。
    runtime_old = out_dir / (RUNTIME_DIR + ".old")
    shutil.rmtree(runtime_old, ignore_errors=True)
    if runtime_dest.exists():
        os.replace(runtime_dest, runtime_old)
    os.replace(runtime_new, runtime_dest)
    shutil.rmtree(runtime_old, ignore_errors=True)

    exe_dest = out_dir / EXE_NAME
    if exe_dest.exists():
        # 覆盖前先留一份 .old：更新流程万一在后续步骤（迁移/重启）失败可据此回滚。
        # Keyrealm* 已在 .gitignore 中，不会污染工作区。
        old = out_dir / (EXE_NAME + ".old")
        try:
            old.unlink()
        except OSError:
            pass
        exe_dest.replace(old)
    shutil.copy2(launcher_src, exe_dest)
    if not IS_WINDOWS:
        exe_dest.chmod(exe_dest.stat().st_mode | 0o111)

    _copy_plugins(out_dir)

    # data/ 其余内容不预建，应用首次运行时自动创建
    if not exe_dest.is_file() or not (runtime_dest / EXE_NAME).is_file():
        sys.exit(f"装配后产物不完整：{exe_dest} / {runtime_dest / EXE_NAME}")
    return exe_dest


def smoke_test(exe: Path, out_dir: Path) -> bool:
    """运行启动器 --print-paths 校验冻结后的路径解析（需控制台构建）。"""
    print("\n=== 冒烟校验：--print-paths ===", flush=True)
    result = run_capture([str(exe), "--print-paths"], timeout=120)
    print(result.stdout, end="")
    if result.stderr:
        print("[stderr]", result.stderr, end="")
    ok = result.returncode == 0
    out = result.stdout
    if str(out_dir) not in out:
        print(f"✗ app_dir / db / plugins 未指向输出目录（{out_dir}）")
        ok = False
    # onedir：前端资源来自 runtime/_internal
    frontend_line = next((ln for ln in out.splitlines() if ln.startswith("frontend_index")), "")
    if frontend_line and RUNTIME_DIR not in frontend_line:
        print("✗ frontend_index 未指向 runtime/_internal 内的包资源")
        ok = False
    print("冒烟校验：", "通过 ✓" if ok else "存在问题 ✗")
    return ok


def clean_intermediates() -> None:
    for d in (DIST, WORK, LAUNCHER_DIST, LAUNCHER_WORK):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def main() -> None:
    ap = argparse.ArgumentParser(description="构建 Keyrealm（启动器 + onedir 运行时；默认输出到仓库根）")
    ap.add_argument("--frontend", action="store_true", help="构建前先执行 npm run build")
    ap.add_argument("--output", "-o", default=str(ROOT),
                    help="产物落点目录（默认：仓库根，即 .git 同级；传 release 即旧行为）")
    ap.add_argument("--console", action="store_true", help="保留控制台窗口（调试）")
    ap.add_argument("--smoke", action="store_true", help="构建后运行 --print-paths 校验（隐含 --console）")
    ap.add_argument("--keep-intermediates", action="store_true", help="保留 dist/ 与 build/ 中间产物")
    ap.add_argument("--allow-missing-deps", action="store_true",
                    help="依赖缺失时仍继续构建（产物可能缺功能，默认中止）")
    ap.add_argument("--gui", choices=("qt", "gtk"), default=None,
                    help="仅 Linux 有效：界面后端 qt（默认，自包含）/ gtk（用系统 GTK）。"
                         "选中的那个会烘进包里，运行时不必再设环境变量")
    ap.add_argument("--cli", action="store_true",
                    help="构建 CLI 版（无桌面窗口/托盘；默认命令行操作，--web 可选启动浏览器界面）")
    args = ap.parse_args()

    console = args.console or args.smoke or args.cli
    out_dir = Path(args.output).expanduser().resolve()

    global EXE_NAME
    if args.cli:
        EXE_NAME = "Keyrealm-CLI.exe" if IS_WINDOWS else "Keyrealm-CLI"

    gui = (args.gui or "").strip().lower()
    if args.cli and gui:
        sys.exit("--cli 与 --gui 不能同时使用：CLI 版不包含桌面图像层。")
    if gui and platform.system() != "Linux":
        print(f"注意：--gui {gui} 只对 Linux 有意义，本机是 {platform.system()}，本次忽略",
              file=sys.stderr)
        gui = ""
    if gui:
        # 透传给 PyInstaller 子进程：spec 据此决定收集 Qt 还是 gi（见 Keyrealm.spec）
        os.environ["KEYREALM_GUI"] = gui

    if args.cli:
        gui_note = "不适用（CLI 版无桌面窗口）"
    elif platform.system() == "Linux":
        gui_note = gui or "（未指定 → 默认 Qt；没装 Qt 则退回 GTK）"
    else:
        gui_note = "（用系统自带的 WebView，无需选择）"

    print("=" * 60)
    print(f"目标平台   : {platform.system()} {platform.machine()}")
    print(f"Python     : {sys.version.split()[0]}")
    print(f"解释器     : {sys.executable}")
    if IS_MACOS and not args.cli:
        print(f"产物名     : {BUNDLE_DIR}（原生 .app）+ {EXE_NAME}（外部启动器/CLI）")
    else:
        print(f"产物名     : {EXE_NAME}（启动器）+ {RUNTIME_DIR}/（onedir 运行时）")
    print(f"输出目录   : {out_dir}")
    print(f"控制台模式 : {console}")
    print(f"构建形态   : {'CLI（无桌面窗口）' if args.cli else '桌面版（含窗口与托盘）'}")
    print(f"界面后端   : {gui_note}")
    print("=" * 60)

    check_environment(args.allow_missing_deps, args.cli)
    check_schema()
    # 打包前落盘 commit hash（exe 里没有 git）——必须在 run_pyinstaller 之前
    write_build_info(gui, args.cli)

    if args.frontend:
        build_frontend()
    runtime_src = run_pyinstaller(console, args.allow_missing_deps, args.cli)
    launcher_src = run_launcher_build(args.cli)
    exe = assemble_release(out_dir, runtime_src, launcher_src, cli=args.cli)

    if not args.keep_intermediates:
        clean_intermediates()

    if args.smoke:
        try:
            ok = smoke_test(exe, out_dir)
        except Exception as e:
            print(f"冒烟校验执行失败：{e}", file=sys.stderr)
            ok = False
        if not ok:
            sys.exit(1)

    # 汇总产物
    at_root = out_dir == ROOT
    print("\n" + "=" * 60)
    print(f"构建完成 → {out_dir}")
    print("=" * 60)
    if exe.is_file():
        print(f"  {EXE_NAME:<20s} {human_size(exe.stat().st_size)}（启动器）")
    else:
        # 走到这里说明装配之后产物又被删了（例如把 output 指到了会被清理的目录）。
        # 明确报出来而不是在 stat() 上抛 FileNotFoundError。
        sys.exit(f"✗ 产物不见了：{exe}")
    bundle_dir = out_dir / BUNDLE_DIR
    if IS_MACOS and not args.cli and bundle_dir.is_dir():
        bundle_size = 0
        for item in bundle_dir.rglob("*"):
            try:
                if item.is_symlink() or item.is_file():
                    bundle_size += item.lstat().st_size
            except OSError:
                pass
        print(f"  {BUNDLE_DIR:<20s} {human_size(bundle_size)}（原生 .app）")
        print(f"  {'runtime/':<20s} 位于 {BUNDLE_DIR}/Contents/Resources/runtime（应用本体）")
    else:
        runtime_dir = out_dir / RUNTIME_DIR
        if runtime_dir.is_dir():
            runtime_size = 0
            for item in runtime_dir.rglob("*"):
                try:
                    if item.is_symlink() or item.is_file():
                        runtime_size += item.lstat().st_size   # 链接算链接本身，别把目标文件重复算一遍
                except OSError:
                    pass
            print(f"  {'runtime/':<20s} {human_size(runtime_size)}（应用 onedir）")
    if at_root:
        print("  落点即仓库根：plugins/ 就是源码目录本身（未另存副本），data/ 为运行时数据目录。")
    else:
        plugins_dir = out_dir / "plugins"
        if plugins_dir.exists():
            # 两层结构：类别目录（llm/、api/…）下挂服务子插件，根级也可能有平铺插件
            flat, categories = [], []
            for entry in sorted(plugins_dir.iterdir()):
                if not entry.is_dir():
                    continue
                if (entry / "manifest.json").exists():
                    flat.append(entry.name)
                else:
                    subs = [d.name for d in sorted(entry.iterdir())
                            if d.is_dir() and (d / "manifest.json").exists()]
                    categories.append(f"{entry.name}/（{len(subs)} 个服务）")
            parts = categories + flat
            print(f"  {'plugins/':<20s} 外部可改插件：{', '.join(parts)}")
        total = sum(p.stat().st_size for p in out_dir.rglob("*") if p.is_file())
        print(f"  {'合计':<18s} {human_size(total)}")
    if IS_WINDOWS:
        print("\n运行前提：Windows 需已安装 WebView2 Runtime（Win10/11 通常已内置）。")
    print(f"data/ 将在首次运行时自动创建于 {out_dir} 下。")


if __name__ == "__main__":
    main()
