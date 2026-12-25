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
    # 真实 /coding/v1/usages 形态：额度在 usages 下，同时带 limits/usage；
    # 5h 以 usages.limit_5h 的 used_ratio 为准，不被 limits 的整数计数覆盖。
    usage = {
        'usage': {'limit': '100', 'remaining': '100', 'resetTime': '2026-12-26T09:09:53Z'},
        'limits': [{'detail': {'limit': '100', 'used': '0', 'remaining': '100'}}],
        'usages': {
            'limit_5h': {'used_ratio': 0.0001, 'reset_time': '2026-12-25T21:09:53Z'},
            'limit_month_total': {'used_ratio': 0.0826},
            'limit_month_code': {'used_ratio': 0.0694},
        },
    }
    me = {'user_level_name': 'Allegro', 'user_level': 27, 'nickname': 'private'}
    info, urls = verify(httpx.Response(200, json=usage), httpx.Response(200, json=me))
    assert urls == [URL + '/usages', URL + '/me']
    assert list(info.items()) == [('套餐/等级', 'Allegro（Lv.27）'), ('五小时剩余', '99.99%'),
                                  ('月度总剩余', '91.74%'), ('月度代码剩余', '93.06%')]


def test_flat_and_legacy_shapes():
    # 早期顶层扁平结构继续兼容
    flat = {'limit_5h': {'used_ratio': 0}, 'limit_month_total': {'used_ratio': 0.5},
            'limit_month_code': {'used_ratio': 1}}
    info, _ = verify(httpx.Response(200, json=flat), httpx.Response(200, json={}))
    assert list(info.items()) == [('五小时剩余', '100%'), ('月度总剩余', '50%'),
                                  ('月度代码剩余', '0%')]
    # 旧套餐只有 limits[].detail 时兜底；无效条目被跳过
    legacy = {'limits': [{'detail': {'limit': '0', 'remaining': '0'}},
                         {'detail': {'limit': '200', 'remaining': '150'}}]}
    info, _ = verify(httpx.Response(200, json=legacy), httpx.Response(200, json={}))
    assert info == {'五小时剩余': '75%'}


def test_coding_verify_reuses_one_client():
    probe = moon.VerifyResult(status='valid', message='mock')
    usage = {'usages': {'limit_5h': {'used_ratio': 0}}}
    with patch.object(moon, 'probe_openai_models', return_value=probe), patch.object(moon, 'make_client') as make:
        client = make.return_value.__enter__.return_value
        client.get.side_effect = [httpx.Response(200, json=usage), httpx.Response(200, json={})]
        result = moon.verify(DATA)
        assert result.status == 'valid'
        assert make.call_count == 1
        assert make.return_value.__exit__.call_count == 1
        assert [c.args[0] for c in client.get.call_args_list] == [URL + '/usages', URL + '/me']


def test_partial_empty_and_invalid_ratios():
    assert not verify(httpx.Response(200, json={}), httpx.Response(200, json={}))[0]
    assert verify(TimeoutError(), httpx.Response(200, json={'user_level': 0}))[0] == {'套餐/等级': 'Lv.0'}
    bad = {'usages': {
        'limit_5h': {'used_ratio': True},
        'limit_month_total': {'used_ratio': 'NaN'},
        'limit_month_code': {'used_ratio': 65},
    }}
    assert not verify(httpx.Response(200, json=bad), httpx.Response(403))[0]
    valid = {'usages': {'limit_5h': {'used_ratio': 0}, 'limit_month_code': {'used_ratio': 1}},
             'limits': [{'detail': {'limit': '100', 'remaining': '50'}}]}
    assert verify(httpx.Response(200, json=valid), httpx.Response(200, json={}))[0] == {
        '五小时剩余': '100%', '月度代码剩余': '0%'}
    assert not verify(status='invalid')[1]


def test_account_action():
    assert [a['name'] for a in moon.actions(DATA)] == ['简单对话', '获取账号信息']
    me = {
        'user_id': 123, 'global_id': 'g-1', 'nickname': 'test',
        'avatar': 'https://example.test/a.png',
        'phone': {'country_code': '86', 'number': '13800000000'},
        'status': 'USER_STATUS_NORMAL', 'region': 'CN', 'user_level': 27,
        'user_level_name': 'Allegro', 'goods_version': 1,
        'created_time': 1700000000, 'last_login_time': 1700000001,
        'extra_field': 'visible', 'leaked': 'prefix fake-key suffix',
    }
    with patch.object(moon, 'make_client') as make:
        get = make.return_value.__enter__.return_value.get
        get.side_effect = [httpx.Response(200, json=me), httpx.Response(401, text='fake-key')]
        result = moon.run_action('account_info', {}, DATA)
        get.assert_called_once_with(URL + '/me', headers={'Authorization': 'Bearer fake-key'})
        assert result['ok'] and result['total'] == len(result['rows'])
        rows = {row['field']: row['value'] for row in result['rows']}
        assert rows['昵称'] == 'test'
        assert rows['套餐'] == 'Allegro' and rows['等级'] == '27'
        assert rows['手机号'] == '{"country_code":"86","number":"13800000000"}'
        assert rows['地区'] == 'CN' and rows['用户 ID'] == '123'
        assert rows['全局 ID'] == 'g-1' and rows['套餐版本'] == '1'
        assert rows['注册时间'] == '1700000000'
        assert rows['头像'] == 'https://example.test/a.png'
        assert rows['extra_field'] == 'visible'
        assert 'leaked' not in rows
        assert 'fake-key' not in str(result)
        failure = moon.run_action('account_info', {}, DATA)
        assert not failure['ok'] and 'fake-key' not in str(failure)


def test_platform_balance():
    for url in ['', 'https://api.moonshot.ai/v1', 'https://api.kimi.com/v1', 'https://example.org/coding/v1']:
        data = dict(DATA, base_url=url)
        balance = httpx.Response(200, json={'data': {'available_balance': 10}})
        assert verify(balance, data=data) == ({'balance': 10, 'currency': 'CNY'}, [moon.BALANCE_URL])
        assert [a['id'] for a in moon.actions(data)] == ['chat']
        assert not moon.run_action('account_info', {}, data)['ok']
