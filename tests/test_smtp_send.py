"""SMTP 「发送邮件」操作测试（Fake SMTP，不联网、不真实投递）。

运行：.venv/bin/python tests/test_smtp_send.py
"""
import importlib.util
import smtplib
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PLUGIN_DIR = ROOT / "plugins" / "mail"
sys.path.insert(0, str(PLUGIN_DIR))
PLUGIN_PATH = PLUGIN_DIR / "smtp" / "plugin.py"

spec = importlib.util.spec_from_file_location("smtp_send_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {
    "host": "smtp.example.com", "port": 465, "username": "sender@example.com",
    "password": "authcode", "ssl": True,
}


class FakeSMTP:
    def __init__(self, responses=None, send_error=None, refused=None):
        self.esmtp_features = {"auth": "LOGIN"}
        self._responses = list(responses or [(334, b"VXNlcm5hbWU6"),
                                             (334, b"UGFzc3dvcmQ6"),
                                             (235, b"Authentication succeeded")])
        self.send_error = send_error
        self.refused = refused
        self.sent = []
        self.starttls_calls = 0

    def ehlo_or_helo_if_needed(self):
        return 250, b"ok"

    def ehlo(self):
        return 250, b"ok"

    def starttls(self, context=None):
        self.starttls_calls += 1
        return 220, b"ready to start TLS"

    def docmd(self, cmd, arg=None):
        reply = self._responses.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def login(self, username, password):
        raise AssertionError("不应走 smtplib.login 回退")

    def send_message(self, message, from_addr=None, to_addrs=None):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((message, from_addr, list(to_addrs or [])))
        return dict(self.refused or {})

    def quit(self):
        return 221, b"bye"


def test_actions_declare_write_send():
    assert plugin.actions({}) == []
    actions = plugin.actions(DATA)
    ids = [item["id"] for item in actions]
    assert ids == ["inbox", "read_mail", "send_mail"]
    send = actions[-1]
    assert send["kind"] == "form"
    assert send["write"] is True
    assert "真实投递" in send["confirm"]
    assert [f["key"] for f in send["fields"]] == ["to", "cc", "subject", "body"]


def test_send_mail_builds_message_with_from_username():
    server = FakeSMTP()
    params = {
        "to": "a@example.com, b@example.com",
        "cc": "c@example.com",
        "subject": "测试主题",
        "body": "第一行\n第二行",
    }
    with patch.object(plugin, "_connect_smtp_ssl", lambda host, port: server):
        result = plugin.run_action("send_mail", params, DATA)
    assert result["ok"] is True, result
    assert "a@example.com" in result["output"]
    assert "抄送" in result["output"]
    message, from_addr, recipients = server.sent[0]
    assert from_addr == "sender@example.com"
    assert message["From"] == "sender@example.com"
    assert message["To"] == "a@example.com, b@example.com"
    assert message["Cc"] == "c@example.com"
    assert message["Subject"] == "测试主题"
    assert "第一行" in message.get_content()
    assert recipients == ["a@example.com", "b@example.com", "c@example.com"]


def test_send_mail_starttls_branch():
    """ssl=False 走 STARTTLS：用凭据端口建连、升级 TLS 后再登录发送。"""
    server = FakeSMTP()
    data = dict(DATA, ssl=False, port=587)
    captured = {}

    def fake_smtp(host, port, timeout=None):
        captured.update(host=host, port=port, timeout=timeout)
        return server

    with patch.object(plugin, "TunneledSMTP", fake_smtp), \
            patch.object(plugin, "ssl_context", lambda **kwargs: object()):
        result = plugin.run_action(
            "send_mail", {"to": "a@example.com", "body": "x"}, data)

    assert result["ok"] is True, result
    assert captured["host"] == "smtp.example.com"
    assert captured["port"] == 587
    assert server.starttls_calls == 1
    assert server.sent[0][2] == ["a@example.com"]


def test_send_mail_partial_refusal_lists_addresses_and_reasons():
    server = FakeSMTP(refused={"b@example.com": (550, b"no such user")})
    with patch.object(plugin, "_connect_smtp_ssl", lambda host, port: server):
        result = plugin.run_action(
            "send_mail",
            {"to": "a@example.com, b@example.com", "body": "x"}, DATA)
    assert result["ok"] is False
    assert "部分收件人被服务器拒绝" in result["error"]
    assert "b@example.com" in result["error"]
    assert "550" in result["error"]
    assert "no such user" in result["error"]
    assert "authcode" not in result["error"]


def test_send_mail_rejects_bad_input():
    assert "收件人不能为空" in plugin.run_action("send_mail", {"body": "x"}, DATA)["error"]
    assert "不合法" in plugin.run_action(
        "send_mail", {"to": "not-an-email", "body": "x"}, DATA)["error"]
    assert "正文不能为空" in plugin.run_action(
        "send_mail", {"to": "a@example.com", "body": "  "}, DATA)["error"]
    assert "非法字符" in plugin.run_action(
        "send_mail", {"to": "a@example.com", "subject": "x\r\nBcc: evil@example.com",
                      "body": "x"}, DATA)["error"]


def test_send_mail_auth_failure_is_reported_without_secret():
    server = FakeSMTP(responses=[(334, b"VXNlcm5hbWU6"), (334, b"UGFzc3dvcmQ6"),
                                 (535, b"Login fail")])
    with patch.object(plugin, "_connect_smtp_ssl", lambda host, port: server):
        result = plugin.run_action(
            "send_mail", {"to": "a@example.com", "body": "x"}, DATA)
    assert result["ok"] is False
    assert "认证失败" in result["error"]
    assert "authcode" not in result["error"]
    assert server.sent == []


def test_send_mail_server_rejection_is_reported():
    server = FakeSMTP(send_error=smtplib.SMTPDataError(554, b"Message rejected"))
    with patch.object(plugin, "_connect_smtp_ssl", lambda host, port: server):
        result = plugin.run_action(
            "send_mail", {"to": "a@example.com", "body": "x"}, DATA)
    assert result["ok"] is False
    assert "拒绝邮件内容" in result["error"]
    assert "authcode" not in result["error"]


def test_unknown_action():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {exc}")
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
