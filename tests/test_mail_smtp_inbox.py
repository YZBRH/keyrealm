"""SMTP 邮箱「查看收件箱」测试（Fake IMAP，不联网、不发送真实请求）。

覆盖：字段声明、ALL / 主题或正文搜索、引号与反斜杠转义、UTF-8 与 GBK 回退、
offset 分页与非法值、单封 fetch 失败跳过后 offset 推进、read_mail 下钻兼容。
运行：.venv/bin/python tests/test_mail_smtp_inbox.py
"""
import imaplib
import importlib.util
import sys
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PLUGIN_DIR = ROOT / "plugins" / "mail"
sys.path.insert(0, str(PLUGIN_DIR))
PLUGIN_PATH = PLUGIN_DIR / "smtp" / "plugin.py"

spec = importlib.util.spec_from_file_location("smtp_inbox_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {
    "host": "smtp.example.com", "port": 465, "username": "sender@example.com",
    "password": "authcode", "ssl": True,
}


def _default_messages(total):
    return [
        {
            "subject": f"邮件 {seq}",
            "body": f"正文内容 {seq}",
            "from": f"user{seq}@example.com",
            "date": f"Mon, 05 Oct 2026 09:{seq % 60:02d}:00 +0800",
        }
        for seq in range(1, total + 1)
    ]


def _build_raw(seq, mail):
    msg = EmailMessage()
    msg["Date"] = mail.get("date", f"Mon, 05 Oct 2026 09:{seq % 60:02d}:00 +0800")
    msg["From"] = mail.get("from", "sender@example.com")
    msg["To"] = "sender@example.com"
    msg["Subject"] = mail.get("subject", "")
    msg.set_content(mail.get("body", ""))
    return msg.as_bytes()


def _raw_header(raw):
    if b"\r\n\r\n" in raw:
        return raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
    return raw.split(b"\n\n", 1)[0] + b"\n\n"


def _decode_quoted(arg, charset):
    if isinstance(arg, (bytes, bytearray)):
        text = bytes(arg).decode(charset or "utf-8", "replace")
    else:
        text = str(arg)
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        inner = text[1:-1]
        out = []
        index = 0
        while index < len(inner):
            if inner[index] == "\\" and index + 1 < len(inner):
                out.append(inner[index + 1])
                index += 2
            else:
                out.append(inner[index])
                index += 1
        return "".join(out)
    return text


class WireIMAP(imaplib.IMAP4):
    """走真实 imaplib._command 的最小对象：只记录发到线上的字节并回 OK。"""

    def __init__(self):
        self.debug = 0
        self.state = "SELECTED"
        self.literal = None
        self.tagged_commands = {}
        self.untagged_responses = {}
        self.continuation_response = ""
        self.is_readonly = True
        self.tagnum = 0
        self._mode_ascii()
        self.tagpre = b"K001"
        self.sent = []

    def _log(self, *args):
        return None

    def send(self, data):
        self.sent.append(data)
        tag = data.split(b" ", 1)[0]
        self.tagged_commands[tag] = ("OK", [b"SEARCH completed"])
        self.untagged_responses["SEARCH"] = [b"1 2"]

    def shutdown(self):
        return None

    def logout(self):
        return "BYE", [b"bye"]


class FakeIMAP:
    def __init__(self, total=25, messages=None, *, reject_charsets=(),
                 search_exception=None, search_result=None, fetch_fail=(),
                 fetch_raise=()):
        self.messages = messages if messages is not None else _default_messages(total)
        self.reject_charsets = set(reject_charsets)
        self.search_exception = search_exception
        self.search_result = search_result
        self.fetch_fail = {str(item) for item in fetch_fail}
        self.fetch_raise = {str(item) for item in fetch_raise}
        self.capabilities = ()
        self.search_calls = []
        self.fetch_calls = []
        self.login_calls = []
        self.select_calls = []
        self.logged_out = False

    def login(self, username, password):
        self.login_calls.append((username, password))
        return "OK", [b"logged in"]

    def select(self, mailbox, readonly=False):
        self.select_calls.append((mailbox, readonly))
        return "OK", [str(len(self.messages)).encode()]

    def search(self, charset, *criteria):
        self.search_calls.append((charset, criteria))
        if self.search_exception is not None:
            raise self.search_exception
        if self.search_result is not None:
            return self.search_result
        if charset and charset in self.reject_charsets:
            return "NO", [b"Unsupported charset"]
        if criteria == ("ALL",):
            matched = list(range(1, len(self.messages) + 1))
        elif (len(criteria) == 5 and criteria[0] == "OR"
              and criteria[1] == "SUBJECT" and criteria[3] == "BODY"):
            keyword = _decode_quoted(criteria[2], charset)
            haystack = _decode_quoted(criteria[4], charset)
            assert keyword == haystack, "SUBJECT 与 BODY 应使用同一个关键词"
            needle = keyword.casefold()
            matched = [
                seq for seq, mail in enumerate(self.messages, 1)
                if needle in str(mail.get("subject", "")).casefold()
                or needle in str(mail.get("body", "")).casefold()
            ]
        else:
            return "BAD", [b"unexpected criteria"]
        return "OK", [b" ".join(str(seq).encode() for seq in matched)]

    def fetch(self, seq, query):
        key = seq.decode("ascii") if isinstance(seq, (bytes, bytearray)) else str(seq)
        self.fetch_calls.append((key, query))
        if key in self.fetch_raise:
            raise imaplib.IMAP4.error(f"fetch failed for {key}")
        if key in self.fetch_fail:
            return "NO", [b"fetch failed"]
        index = int(key) - 1
        mail = self.messages[index]
        raw = _build_raw(int(key), mail)
        if "BODY.PEEK[]" in query:
            meta = f"{key} (BODY[] {{{len(raw)}}}".encode()
            return "OK", [(meta, raw), b")"]
        header = _raw_header(raw)
        items = [(f"{key} (BODY[HEADER] {{{len(header)}}}".encode(), header)]
        if mail.get("attach"):
            items.append(b' BODYSTRUCTURE ("TEXT" "PLAIN" ("NAME" "a.txt") "ATTACHMENT")')
        items.append(b")")
        return "OK", items

    def logout(self):
        self.logged_out = True
        return "BYE", [b"bye"]

    def shutdown(self):
        return None


def _run(fake, action="inbox", params=None, data=None):
    with patch.object(plugin, "_connect_imap", lambda host, port, password, wait: (fake, [])):
        return plugin.run_action(action, params or {}, data or DATA)


def test_actions_remove_count_and_add_search_field():
    actions = plugin.actions(DATA)
    assert [item["id"] for item in actions] == ["inbox", "read_mail", "send_mail"]
    inbox = actions[0]
    keys = [field["key"] for field in inbox["fields"]]
    assert keys == ["search", "folder", "imap_host", "imap_port"]
    assert "count" not in keys
    search = inbox["fields"][0]
    assert search["label"] == "搜索关键词"
    assert "主题" in search["placeholder"] and "正文" in search["placeholder"]
    assert inbox["kind"] == "list"
    assert inbox["row_actions"][0]["id"] == "read_mail"


def test_inbox_without_keyword_uses_all_and_returns_newest_first():
    fake = FakeIMAP(total=25)
    result = _run(fake)
    assert result["ok"] is True, result
    assert fake.search_calls == [(None, ("ALL",))]
    assert result["total"] == 25
    assert len(result["rows"]) == 20
    assert [row["uid"] for row in result["rows"]] == [str(seq) for seq in range(25, 5, -1)]
    assert result["has_more"] is True
    assert result["next_params"] == {"offset": 20}
    assert all(row["folder"] == "INBOX" for row in result["rows"])
    assert all(row["imap_host"] == "imap.example.com" for row in result["rows"])
    assert all(row["imap_port"] == "993" for row in result["rows"])


def test_inbox_pagination_first_next_last_pages():
    fake = FakeIMAP(total=45)
    first = _run(fake, params={"offset": 0})
    assert first["ok"] is True
    assert len(first["rows"]) == 20
    assert [row["uid"] for row in first["rows"]] == [str(seq) for seq in range(45, 25, -1)]
    assert first["total"] == 45 and first["has_more"] is True
    assert first["next_params"] == {"offset": 20}

    second = _run(fake, params={"offset": first["next_params"]["offset"]})
    assert second["ok"] is True
    assert len(second["rows"]) == 20
    assert [row["uid"] for row in second["rows"]] == [str(seq) for seq in range(25, 5, -1)]
    assert second["has_more"] is True
    assert second["next_params"] == {"offset": 40}

    last = _run(fake, params={"offset": second["next_params"]["offset"]})
    assert last["ok"] is True
    assert len(last["rows"]) == 5
    assert [row["uid"] for row in last["rows"]] == [str(seq) for seq in range(5, 0, -1)]
    assert last["total"] == 45
    assert last["has_more"] is False
    assert "next_params" not in last

    seen = [row["uid"] for page in (first, second, last) for row in page["rows"]]
    assert len(seen) == len(set(seen)) == 45


def test_inbox_ignores_legacy_count_and_invalid_offsets():
    fake = FakeIMAP(total=25)
    legacy = _run(fake, params={"count": "1"})
    assert len(legacy["rows"]) == 20
    assert legacy["next_params"] == {"offset": 20}

    for bad in (-5, "abc", "", None, "1.5", [], {}):
        result = _run(fake, params={"offset": bad, "count": 3})
        assert result["ok"] is True, (bad, result)
        assert len(result["rows"]) == 20, bad
        assert result["next_params"] == {"offset": 20}, bad

    beyond = _run(fake, params={"offset": 999})
    assert beyond["ok"] is True
    assert beyond["rows"] == []
    assert beyond["total"] == 25 and beyond["has_more"] is False
    assert "next_params" not in beyond


def test_inbox_search_matches_subject_and_body_case_insensitively():
    fake = FakeIMAP(messages=[
        {"subject": "Welcome ALERT", "body": "hello"},
        {"subject": "Other", "body": "this body has alert"},
        {"subject": "Unrelated", "body": "nothing"},
    ])
    result = _run(fake, params={"search": "alert"})
    assert result["ok"] is True, result
    assert [row["uid"] for row in result["rows"]] == ["2", "1"]
    assert result["total"] == 2
    assert result["has_more"] is False
    charset, criteria = fake.search_calls[0]
    assert charset is None
    assert criteria == ("OR", "SUBJECT", '"alert"', "BODY", '"alert"')

    only_body = _run(fake, params={"search": "THIS BODY"})
    assert [row["uid"] for row in only_body["rows"]] == ["2"]


def test_inbox_search_escapes_quotes_and_backslashes():
    assert plugin._imap_quote_search('a"b\\c') == '"a\\"b\\\\c"'
    assert plugin._imap_quote_search("line1\r\nline2\x00") == '"line1  line2"'
    fake = FakeIMAP(messages=[
        {"subject": 'say "hi" \\ bye', "body": "x"},
        {"subject": "plain", "body": "x"},
    ])
    result = _run(fake, params={"search": 'say "hi" \\ bye'})
    assert result["ok"] is True, result
    assert [row["uid"] for row in result["rows"]] == ["1"]
    assert fake.search_calls[0][1][2] == '"say \\"hi\\" \\\\ bye"'


def test_inbox_search_non_ascii_uses_utf8_charset():
    fake = FakeIMAP(messages=[
        {"subject": "系统告警通知", "body": "普通内容"},
        {"subject": "普通邮件", "body": "正文包含告警关键词"},
        {"subject": "其他", "body": "无关"},
    ])
    result = _run(fake, params={"search": "告警"})
    assert result["ok"] is True, result
    assert [row["uid"] for row in result["rows"]] == ["2", "1"]
    charset, criteria = fake.search_calls[0]
    assert charset == "UTF-8"
    assert criteria[2] == '"告警"'.encode("utf-8")
    assert criteria[4] == criteria[2]
    assert isinstance(criteria[2], bytes)


def test_search_inbox_wire_format_uses_real_imaplib_command():
    """真实 imaplib.search 不能对中文 str 做 ASCII 编码：验证我们传 bytes 能直接上线。"""
    wire = WireIMAP()
    typ, found = plugin._search_inbox(wire, "告警")
    assert typ == "OK" and found == [b"1 2"]
    command = wire.sent[0]
    expected = 'SEARCH CHARSET UTF-8 OR SUBJECT "告警" BODY "告警"'.encode("utf-8")
    assert command.endswith(expected + b"\r\n")

    wire_ascii = WireIMAP()
    typ, found = plugin._search_inbox(wire_ascii, 'a"b')
    assert typ == "OK" and found == [b"1 2"]
    command = wire_ascii.sent[0]
    assert command.endswith(b'SEARCH OR SUBJECT "a\\"b" BODY "a\\"b"\r\n')
    assert b"CHARSET" not in command


def test_inbox_search_falls_back_to_gbk_when_utf8_unsupported():
    fake = FakeIMAP(
        messages=[
            {"subject": "通知", "body": "含有关键词告警"},
            {"subject": "告警", "body": "正文"},
        ],
        reject_charsets=("UTF-8",),
    )
    result = _run(fake, params={"search": "告警"})
    assert result["ok"] is True, result
    assert len(result["rows"]) == 2
    charsets = [call[0] for call in fake.search_calls]
    assert charsets == ["UTF-8", "GBK"]
    gbk_criteria = fake.search_calls[1][1]
    assert gbk_criteria[2] == '"告警"'.encode("gbk")


def test_inbox_search_failure_keeps_message_and_redacts_password():
    fake = FakeIMAP(search_exception=imaplib.IMAP4.error("bad authcode"))
    failed = _run(fake, params={"search": "x"})
    assert failed["ok"] is False
    assert failed["error"] == "搜索邮件失败：bad ***"

    fake_no = FakeIMAP(search_result=("NO", [b"rejected authcode"]))
    failed_no = _run(fake_no, params={"search": "x"})
    assert failed_no["ok"] is False
    assert failed_no["error"] == "搜索邮件失败：rejected ***"


def test_inbox_fetch_failures_skipped_and_offset_advances_by_page_slice():
    fake = FakeIMAP(total=25, fetch_fail=("25", "24"), fetch_raise=("23",))
    first = _run(fake, params={"offset": 0})
    assert first["ok"] is True, first
    assert len(first["rows"]) == 17
    assert [row["uid"] for row in first["rows"]] == [str(seq) for seq in range(22, 5, -1)]
    assert first["total"] == 25 and first["has_more"] is True
    # offset 按本页切片长度 20 推进，而不是按成功解析的 17 条
    assert first["next_params"] == {"offset": 20}

    second = _run(fake, params={"offset": first["next_params"]["offset"]})
    assert second["ok"] is True, second
    assert [row["uid"] for row in second["rows"]] == [str(seq) for seq in range(5, 0, -1)]
    assert second["has_more"] is False
    seen = [row["uid"] for row in first["rows"]] + [row["uid"] for row in second["rows"]]
    assert len(seen) == len(set(seen))


def test_inbox_fully_failed_page_still_advances_offset():
    fake = FakeIMAP(total=25, fetch_fail=[str(seq) for seq in range(6, 26)])
    first = _run(fake)
    assert first["ok"] is True
    assert first["rows"] == []
    assert first["total"] == 25 and first["has_more"] is True
    assert first["next_params"] == {"offset": 20}

    second = _run(fake, params=first["next_params"])
    assert second["ok"] is True
    assert [row["uid"] for row in second["rows"]] == [str(seq) for seq in range(5, 0, -1)]
    assert second["has_more"] is False


def test_read_mail_accepts_row_uid_from_inbox():
    fake = FakeIMAP(messages=[
        {"subject": "Report", "body": "first body"},
        {"subject": "Hello", "body": "第二封正文内容"},
    ])
    inbox = _run(fake)
    assert inbox["ok"] is True
    row = inbox["rows"][0]
    assert row["uid"] == "2"
    detail = _run(fake, action="read_mail", params={
        "uid": row["uid"], "folder": row["folder"],
        "imap_host": row["imap_host"], "imap_port": row["imap_port"],
    })
    assert detail["ok"] is True, detail
    fields = {item["field"]: item["value"] for item in detail["rows"]}
    assert fields["主题"] == "Hello"
    assert fields["正文"] == "第二封正文内容"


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
