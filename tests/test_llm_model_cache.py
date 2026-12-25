"""离线模型缓存回归。"""
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins' / 'llm'))
import llm_protocols as lp  # noqa: E402


@pytest.fixture
def cache(tmp_path, monkeypatch):
    path = tmp_path / 'models.json'
    monkeypatch.setattr(lp, '_MODEL_CACHE_FILE', path)
    return path


def test_invalid_timestamps(cache, monkeypatch):
    key = lp._cache_key('openai', 'https://example.invalid', 'dummy')
    items = [{'id': 'fresh'}]
    monkeypatch.setattr(lp, '_fetch_model_items', lambda *args: items)
    for ts in ('bad', 'NaN', float('nan'), float('inf'), '-Inf', True, 10**400, None):
        data = {key: {'ts': ts, 'items': []}, 'missing': {}, 'old': {'ts': 1}}
        cache.write_text(json.dumps(data), encoding='utf-8')
        assert lp._model_items('openai', 'https://example.invalid', 'dummy') == items
        assert list(json.loads(cache.read_text(encoding='utf-8'))) == [key]
        lp._cache_write(data)
        assert list(json.loads(cache.read_text(encoding='utf-8'))) == ['old']


def test_concurrent_refresh(cache, monkeypatch):
    barrier = threading.Barrier(2, timeout=5)

    def fetch(protocol, url, key, headers):
        barrier.wait()
        return [{'id': key}]

    monkeypatch.setattr(lp, '_fetch_model_items', fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(lp._model_items, 'openai', 'https://example.invalid', k, True)
                for k in ('a', 'b')]
        for job in jobs:
            job.result()
    assert {v['items'][0]['id'] for v in lp._cache_read().values()} == {'a', 'b'}


def test_unique_atomic_files(cache, monkeypatch):
    paths = []
    replace = lp.os.replace

    def record(src, dst):
        paths.append(Path(src))
        replace(src, dst)

    monkeypatch.setattr(lp.os, 'replace', record)
    lp._cache_write({})
    lp._cache_write({})
    assert len(set(paths)) == 2
    assert all(p.parent == cache.parent and not p.exists() for p in paths)
    lp._cache_write({'bad': {'ts': 1, 'items': object()}})
    assert list(cache.parent.iterdir()) == [cache]
    assert lp._cache_read() == {}
