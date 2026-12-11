"""统一日志管理。

- 输出：滚动文件（始终）+ 控制台（开发/非冻结时）。文件位于 <data_dir>/logs/，
  与数据库同属可写数据目录（默认 <入口目录>/data，可经 keyrealm.conf.json 或 CLI
  --data-dir 改到别处）。
- 级别：DEBUG/INFO/WARNING/ERROR/CRITICAL，可运行时调整，并持久化到 settings 表
  （key="log_level"），下次启动自动恢复。
- 第三方噪声：httpx/httpcore 的 INFO（每次请求一行）默认压到 WARNING，避免刷屏。

其余模块统一用 `logger.get_logger(__name__)` 取 logger，不要直接 print。
"""
from __future__ import annotations

import hashlib
import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .paths import data_dir

# ── 常量 ──────────────────────────────────────────────────
LOG_DIR = data_dir() / "logs"
LOG_FILE = LOG_DIR / "keyrealm.log"
LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
DEFAULT_LEVEL = "INFO"

_MAX_BYTES = 1_000_000   # 单个日志文件上限 ~1MB
_BACKUP_COUNT = 5        # 保留 5 个轮转备份（.log.1 ~ .log.5）

# read_logs 的解析缓存：key=(文件路径, mtime_ns, size)，value=[(原始行列表, 小写整条文本)]
_records_cache_key = None
_records_cache: list[tuple[list[str], str]] = []
# 增量解析状态：已消费到的字节偏移、末尾未完整行（无换行结尾）的偏移与文本、
# 以及文件头前 N 字节的摘要（用于确认旧前缀未被替换）。
_records_state: dict | None = None

_HEAD_PROBE = 4096  # 前缀校验读取的字节数

_FMT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"
# 匹配一条日志记录的起始行（用于把 traceback 等多行归并到同一条）
_LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[(\w+)\]\s")

_configured = False


def _norm(level) -> int:
    """把级别名/整数规整为 logging 级别整数，非法值回退 INFO。"""
    if isinstance(level, int):
        return level
    return getattr(logging, str(level).strip().upper(), logging.INFO)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def get_level() -> str:
    return logging.getLevelName(logging.getLogger().level)


def set_level(level: str) -> None:
    """运行时调整根 logger 级别（不持久化，持久化由调用方写 settings）。"""
    logging.getLogger().setLevel(_norm(level))


def setup_logging(level: str = DEFAULT_LEVEL, console: bool | None = None) -> None:
    """初始化根 logger。幂等：重复调用只调整级别，不重复加 handler。

    console 为 None 时：冻结（GUI 打包）默认不接控制台，开发模式接 stdout。
    """
    global _configured
    if _configured:
        set_level(level)
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(_norm(level))
    fmt = logging.Formatter(_FMT, _DATEFMT)

    fh = RotatingFileHandler(
        LOG_FILE, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    if console is None:
        console = not getattr(sys, "frozen", False)
    if console:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    # 压制第三方 chatty logger（其 INFO/DEBUG 对用户无意义）。
    # PIL.PngImagePlugin 在每次 Image.open() 时会刷 STREAM b'IHDR' / b'IDAT' 一类的
    # 分块调试行，标识图处理（backend/icon_ink.py）每次启动都会触发，须一并压掉。
    for noisy in ("httpx", "httpcore", "PIL.PngImagePlugin"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _configured = True


def log_file_path() -> str:
    return str(LOG_FILE)


def _head_digest(data: bytes) -> bytes:
    """文件头摘要，用于增量解析前确认旧前缀（最多 4KB）未被替换。"""
    return hashlib.blake2b(data, digest_size=16).digest()


def _parse_lines_into(lines, records: list[tuple[list[str], str]]) -> None:
    """把若干行按「时间戳起始行」归并进已有记录列表。

    续行（traceback 等）追加到上一条记录；每条记录的搜索用小写文本只在记录
    结束时重算一次，避免逐行重复 join。
    """
    dirty = False
    for ln in lines:
        if _LINE_RE.match(ln) or not records:
            if dirty:
                rec = records[-1][0]
                records[-1] = (rec, "\n".join(rec).lower())
                dirty = False
            records.append(([ln], ln.lower()))
        else:
            records[-1][0].append(ln)
            dirty = True
    if dirty:
        rec = records[-1][0]
        records[-1] = (rec, "\n".join(rec).lower())


def _drop_incomplete_tail(records: list[tuple[list[str], str]],
                          state: dict) -> None:
    """增量解析前，先撤掉上次把「末尾无换行行」当成完整行解析出的结果。

    该行接下来会与新写入的字节拼成一行重新解析，避免重复或截断。
    """
    tail_text = state.get("tail_text")
    if not tail_text or not records:
        return
    rec = records[-1][0]
    if rec and rec[-1] == tail_text:
        rec.pop()
    if rec:
        records[-1] = (rec, "\n".join(rec).lower())
    else:
        records.pop()


def _make_state(raw: bytes, offset: int, head_len: int,
                head_hash: bytes) -> dict:
    """根据已消费的原始字节计算增量状态（偏移、末尾未完整行、头部摘要）。"""
    if raw.endswith(b"\n"):
        tail_offset = offset
        tail_bytes = b""
    else:
        nl = raw.rfind(b"\n")
        tail_offset = offset - (len(raw) - (nl + 1))
        tail_bytes = raw[nl + 1:]
    return {
        "offset": offset,
        "tail_offset": tail_offset,
        "tail_text": tail_bytes.decode("utf-8", errors="replace") if tail_bytes else "",
        "head_len": head_len,
        "head_hash": head_hash,
    }


def _full_parse() -> list[tuple[list[str], str]]:
    """全量读取并解析当前日志文件，同时重建增量状态。"""
    global _records_state
    raw = LOG_FILE.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    records: list[tuple[list[str], str]] = []
    _parse_lines_into(text.splitlines(), records)
    head_len = min(_HEAD_PROBE, len(raw))
    _records_state = _make_state(
        raw, len(raw), head_len, _head_digest(raw[:head_len])
    )
    return records


def _incremental_parse(prev_key, stat) -> list[tuple[list[str], str]] | None:
    """文件仅增长且旧前缀未变时，只解析新增字节；不满足条件返回 None。"""
    global _records_state
    state = _records_state
    if state is None or prev_key is None:
        return None
    if prev_key[0] != str(LOG_FILE):
        return None
    # 只增长（size 严格变大）且 mtime 未回退；否则可能是截断/轮转替换。
    if stat.st_size <= prev_key[2] or stat.st_mtime_ns < prev_key[1]:
        return None
    if state["offset"] > stat.st_size:
        return None

    try:
        with LOG_FILE.open("rb") as fh:
            head_len = state["head_len"]
            head = fh.read(head_len)
            if len(head) != head_len or _head_digest(head) != state["head_hash"]:
                return None  # 前缀被改，疑似同大小替换，回退全量
            fh.seek(state["tail_offset"])
            raw = fh.read()
    except OSError:
        return None
    if not raw:
        return None

    # 先浅拷贝记录列表，并复制最后一条的行列表：解析中途出错也不污染旧缓存。
    records = list(_records_cache)
    if records:
        rec = list(records[-1][0])
        records[-1] = (rec, records[-1][1])
    _drop_incomplete_tail(records, state)
    _parse_lines_into(raw.decode("utf-8", errors="replace").splitlines(), records)

    _records_state = _make_state(
        raw, state["tail_offset"] + len(raw), state["head_len"], state["head_hash"]
    )
    return records


def _load_records() -> list[tuple[list[str], str]]:
    """读取并缓存日志记录；文件只增长时做增量解析。

    - 文件未变化（路径/mtime/size 相同）：直接复用解析结果；
    - 文件变大且 mtime 未回退、前 4KB 摘要一致：从上次偏移继续解析新增行，
      跨块的行（续行/traceback、末尾未写完的行）会正确拼接到上一条；
    - 文件缩小、mtime 回退、前缀不符或轮转替换：回退全量解析。

    自动刷新每 5–60 秒就会读一次；日志文件通常几秒才变一次，缓存能省掉重复的
    整文件读取、splitlines 与逐条正则解析，增量路径则把「追加几行」的成本从
    整文件重解析降到只解析新增部分。
    """
    global _records_cache_key, _records_cache, _records_state
    try:
        stat = LOG_FILE.stat()
        key = (str(LOG_FILE), stat.st_mtime_ns, stat.st_size)
    except OSError:
        _records_cache_key = None
        _records_cache = []
        _records_state = None
        return []
    if key == _records_cache_key:
        return _records_cache

    incremental = _incremental_parse(_records_cache_key, stat)
    if incremental is not None:
        _records_cache = incremental
        _records_cache_key = key
        return _records_cache

    try:
        _records_cache = _full_parse()
    except OSError:
        return _records_cache if _records_cache else []
    _records_cache_key = key
    return _records_cache


def read_logs(limit: int = 200, level: str | None = None,
              search: str | None = None) -> list[str]:
    """读取当前日志文件末尾若干条记录。

    - 以「时间戳起始行」为一条记录，后续无时间戳的行（如 traceback）并入同一条；
    - level 给定时只保留级别 >= 该阈值的记录；
    - search 给定时只保留**整条记录**（含 traceback 等续行）包含该子串的记录，
      大小写不敏感；多个空白分隔的关键词需全部命中（AND）。
    - 返回字符串列表，每项是一条完整记录（可能含换行）。
    """
    records = _load_records()
    if not records:
        return []

    if level:
        threshold = _norm(level)
        records = [item for item in records
                   if (m := _LINE_RE.match(item[0][0]))
                   and getattr(logging, m.group(1).upper(), 0) >= threshold]

    terms = [t for t in (search or "").lower().split() if t]
    if terms:
        records = [item for item in records if all(t in item[1] for t in terms)]

    limit = max(1, min(int(limit or 200), 2000))
    return ["\n".join(rec) for rec, _ in records[-limit:]]


def clear_logs() -> None:
    """清空当前日志文件与全部轮转备份（显式枚举，不用通配符）。"""
    global _records_cache_key, _records_cache, _records_state
    root = logging.getLogger()
    # 先摘掉并关闭文件 handler，避免 Windows 下句柄占用导致清空后写入错位
    file_handlers = [
        h for h in root.handlers
        if isinstance(h, RotatingFileHandler)
        and Path(h.baseFilename).resolve() == LOG_FILE.resolve()
    ]
    for h in file_handlers:
        h.close()
        root.removeHandler(h)

    try:
        LOG_FILE.write_text("", encoding="utf-8")
        for i in range(1, _BACKUP_COUNT + 1):
            backup = LOG_FILE.with_name(f"{LOG_FILE.name}.{i}")
            if backup.exists():
                backup.unlink()
    finally:
        # 无论清空是否完全成功，都让解析缓存失效，避免继续展示旧内容
        _records_cache_key = None
        _records_cache = []
        _records_state = None
        # 重新挂回文件 handler，保持后续日志继续写入
        if file_handlers or _configured:
            fmt = logging.Formatter(_FMT, _DATEFMT)
            fh = RotatingFileHandler(
                LOG_FILE, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8"
            )
            fh.setFormatter(fmt)
            root.addHandler(fh)
