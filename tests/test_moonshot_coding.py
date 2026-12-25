"""Moonshot 与 Kimi Coding：只使用模拟 HTTP 响应。"""
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'plugins' / 'llm'))
from moonshot import plugin as moon

URL = 'https://api.kimi.com/coding/v1'
DATA = {'api_key': 'fake-key', 'base_url': URL + '/'}


def verify(*responses, data=DATA, status='valid'):
    probe = moon.VerifyResult(status=status, message='mock')
    with patch.object(moon, 'probe_openai_models', return_value=probe), patch.object(moon, 'make_client') as make:
        get = make.return_value.__enter__.return_value.get
        get.side_effect = responses
        result = moon.verify(data)
        assert result.status == status
        assert all(c.kwargs['headers']['Authorization'] == 'Bearer fake-key' for c in get.call_args_list)
        return result.account_info, [c.args[0] for c in get.call_args_list]


def test_coding_summary_order():
    usage = {'limit_month_code': {'used_ratio': .0694}, 'limit_month_total': {'used_ratio': .0826},
             'limit_5h': {'used_ratio': .0001, 'reset_time': '12:00'}}
    me = {'user_level_name': 'Allegro', 'user_level': 27, 'nickname': 'private'}
    info, urls = verify(httpx.Response(200, json=usage), httpx.Response(200, json=me))
    assert urls == [URL + '/usages', URL + '/me']
    assert list(info.items()) == [('套餐/等级', 'Allegro（Lv.27）'), ('五小时剩余', '99.99%'),
                                  ('月度总剩余', '91.74%'), ('月度代码剩余', '93.06%')]


def test_partial_and_empty():
    assert not verify(httpx.Response(200, json={}), httpx.Response(200, json={}))[0]
    assert verify(TimeoutError(), httpx.Response(200, json={'user_level': 0}))[0] == {'套餐/等级': 'Lv.0'}
    usage = {'limit_month_code': {'used_ratio': 1}, 'limit_5h': {'used_ratio': 0},
             'limit_month_total': {'used_ratio': 'NaN'}}
    assert verify(httpx.Response(200, json=usage), httpx.Response(403))[0] == {
        '五小时剩余': '100%', '月度代码剩余': '0%'}
    assert not verify(status='invalid')[1]


def test_account_action():
    assert [a['name'] for a in moon.actions(DATA)] == ['简单对话', '获取账号信息']
    me = {'nickname': 'test', 'status': 'normal', 'region': 'fake-key', 'token': 'secret',
          'created_time': {'api_key': 'secret'}}
    with patch.object(moon, 'make_client') as make:
        get = make.return_value.__enter__.return_value.get
        get.side_effect = [httpx.Response(200, json=me), httpx.Response(401, text='fake-key')]
        result = moon.run_action('account_info', {}, DATA)
        get.assert_called_once_with(URL + '/me', headers={'Authorization': 'Bearer fake-key'})
        assert result == {'ok': True, 'total': 2, 'rows': [{'field': '昵称', 'value': 'test'},
                                                         {'field': '状态', 'value': 'normal'}]}
        failure = moon.run_action('account_info', {}, DATA)
        assert not failure['ok'] and 'fake-key' not in str(failure)


def test_platform_balance():
    for url in ['', 'https://api.moonshot.ai/v1', 'https://api.kimi.com/v1', 'https://example.org/coding/v1']:
        data = dict(DATA, base_url=url)
        balance = httpx.Response(200, json={'data': {'available_balance': 10}})
        assert verify(balance, data=data) == ({'balance': 10, 'currency': 'CNY'}, [moon.BALANCE_URL])
        assert [a['id'] for a in moon.actions(data)] == ['chat']
        assert not moon.run_action('account_info', {}, data)['ok']
