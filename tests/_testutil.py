"""集成测试共用的小工具（不参与 pytest 收集）。"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
MAIN = ROOT / "main.py"
PYTHON = sys.executable


def repo_default(value, fallback):
    """测试沙箱内的全局路径复原为仓库默认值，否则原样返回。

    同一进程里 pytest 会先导入同批全部测试模块，后导入的模块快照到的
    ``_ORIGINAL_PATHS`` 可能指向前一个模块的沙箱；沙箱既可能在系统临时目录
    下，也可能在仓库 ``ROOT/tmp/<name>`` 下。teardown 复原时若把全局路径重新
    指回已删除的沙箱，就会让后续断言/其它模块拿到失效路径并报出伪 ERROR。
    因此两类沙箱位置都视为「测试遗留值」，统一退化为 ``fallback``。
    """
    if value is None:
        return fallback
    try:
        resolved = Path(value).resolve()
    except (OSError, TypeError):
        return fallback
    sandbox_roots = (Path(tempfile.gettempdir()), ROOT / "tmp")
    for root in sandbox_roots:
        try:
            resolved.relative_to(root.resolve())
        except (OSError, ValueError):
            continue
        return fallback
    return value


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_port(host: str, port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(host, port):
            return True
        time.sleep(0.1)
    return False


def wait_http(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            httpx.get(url, timeout=0.5)
            return True
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    return False


def cli_env(password: str | None = "TestPass!123") -> dict:
    env = os.environ.copy()
    env.pop("KEYREALM_MASTER_PASSWORD", None)
    env.pop("VAULT_PROXY", None)
    env.pop("VAULT_TLS", None)
    for key in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        env.pop(key, None)
    if password is not None:
        env["KEYREALM_MASTER_PASSWORD"] = password
    return env


def run_cli(data_dir: str | Path, *args: str, password: str | None = "TestPass!123",
            timeout: float = 90, with_data_dir: bool = True,
            state_file: str | Path | None = None,
            plugins_dir: str | Path | None = None) -> subprocess.CompletedProcess:
    """以子进程跑 CLI。``state_file``（或环境变量 ``KEYREALM_TEST_STATE_FILE``）非空时，
    通过本文件的 runner 启动：先按 ``--data-dir`` 配置数据目录，再把
    ``plugin_manager.STATE_FILE`` 指到隔离路径，最后才执行 main.py，避免测试写仓库级
    ``plugins/.state.json``。``plugins_dir`` 非空时，runner 会把 ``PLUGINS_DIR`` 指到
    该临时目录（供测试用临时 fake 插件，不触碰仓库 ``plugins/``）。
    """
    isolated_state = (str(state_file) if state_file is not None
                      else os.environ.get("KEYREALM_TEST_STATE_FILE", "").strip())
    if isolated_state:
        cmd = [PYTHON, str(Path(__file__).resolve()), "--run-main", str(ROOT), isolated_state]
    else:
        cmd = [PYTHON, str(MAIN)]
    cmd += ["--cli"]
    if with_data_dir:
        cmd += ["--data-dir", str(data_dir)]
    cmd += list(args)
    env = cli_env(password)
    if plugins_dir is not None:
        env["KEYREALM_TEST_PLUGINS_DIR"] = str(plugins_dir)
    return subprocess.run(
        cmd, cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


def stop_process(proc: subprocess.Popen, timeout: float = 15.0) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.terminate()
        else:
            proc.send_signal(signal.SIGINT)
    except OSError:
        pass
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _run_main_with_isolated_state(root: str, state_file: str, argv: list[str]) -> None:
    """子进程 runner：在导入 main.py 之前隔离插件状态文件。

    源码模式下 ``paths.app_dir()`` 固定为项目根、不读取 ``KEYREALM_APP_DIR``（该变量只在
    冻结布局生效），所以不能只靠环境变量隔离 app dir，改为直接替换 ``STATE_FILE``。

    顺序很重要：先配置数据目录，再导入 ``plugin_manager``（它在模块级把 ``database.DATA_DIR``
    等常量按当前数据目录固化），然后把 ``STATE_FILE`` 指到临时路径；最后才以 ``__main__``
    执行 main.py。这样备份导入触发的 ``set_disabled`` 只写临时文件，仓库级
    ``plugins/.state.json`` 保持不动。
    """
    import runpy

    sys.path.insert(0, root)
    from backend import paths

    paths.configure_data_dir(argv)

    import backend.plugin_manager as plugin_manager

    plugins_override = os.environ.get("KEYREALM_TEST_PLUGINS_DIR", "").strip()
    if plugins_override:
        plugin_manager.PLUGINS_DIR = Path(plugins_override)

    state_path = Path(state_file)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    plugin_manager.STATE_FILE = state_path
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None

    sys.argv = [str(Path(root) / "main.py"), *argv]
    runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--run-main":
        _run_main_with_isolated_state(sys.argv[2], sys.argv[3], sys.argv[4:])
    else:
        raise SystemExit(
            "用法：_testutil.py --run-main <root> <state_file> [main.py 参数...]"
        )
