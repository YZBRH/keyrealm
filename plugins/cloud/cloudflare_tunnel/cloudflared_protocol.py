"""cloudflared 边缘注册握手的最小 Python 复现（仅供 cloudflare_tunnel 插件使用）。

复现的是 cloudflared **http2 协议**（TCP 7844 + TLS SNI ``h2.cftunnel.com``）的注册路径，
对应 cloudflared 源码（cloudflare/cloudflared）：

- 边缘地址：SRV ``_v2-origintunneld._tcp.argotunnel.com`` → ``region1/2.argotunnel.com:7844``
  （``edgediscovery/allregions/discovery.go``；这里直接内置两个 region 主机名，省去 SRV 解析）；
- TLS SNI：``h2.cftunnel.com``（``connection/protocol.go`` 的 ``edgeH2TLSServerName``）；
- **角色反转**：cloudflared 是该连接上的 HTTP/2 **服务端**，边缘是客户端
  （``connection/http2.go``）。边缘先打开一条请求头为
  ``Cf-Cloudflared-Proxy-Connection-Upgrade: control-stream`` 的流（控制流），
  cloudflared 以 200 应答后在同一条流的读写上跑 Cap'n Proto two-party RPC；
- 本端作为 **RPC 客户端**（与 cloudflared 同角色，``tunnelrpc/registration_client.go``）：
  发送 ``Bootstrap`` + pipelined ``Call registerConnection``
  （schema 见 ``tunnelrpc/proto/tunnelrpc.capnp`` 的 ``RegistrationServer``），
  参数 ``auth: TunnelAuth{accountTag, tunnelSecret}`` / ``tunnelId: Data(UUID 字节)`` /
  ``connIndex`` / ``options: ConnectionOptions``；
- 读 ``Return``：``results`` 里是 ``ConnectionResponse{error | connectionDetails}`` ——
  注册成功即 cloudflared 日志里的 ``Registered tunnel connection``；``Return.exception``
  是边缘侧 RPC 异常（如凭据无效）。

只实现这条探测路径所需的消息子集，**不是**完整的 Cap'n Proto RPC：不实现 capability
传递 / promise resolve / Disembargo / third-party handoff；所有消息都没有 capability。
消息采用**完整 schema 布局**（非紧凑布局），字段槽位与判别值经过 pycapnp 真实
schema（rpc.capnp / tunnelrpc.capnp）交叉验证（tests/test_cloudflare_tunnel_plugin.py
内置黄金字节 fixture）。
"""
from __future__ import annotations

import base64
import binascii
import socket
import ssl
import struct
import time
import uuid
from urllib.parse import unquote, urlsplit

from backend.plugin_sdk import ssl_context as sdk_ssl_context

try:
    import h2.config as _h2_config
    import h2.connection as _h2_connection
    import h2.events as _h2_events
except Exception:  # noqa: BLE001 - 缺 h2 时显式报错，不静默
    _h2_config = None
    _h2_connection = None
    _h2_events = None

try:
    import socks as _socks  # PySocks
except Exception:  # noqa: BLE001
    _socks = None

NAME = "cloudflared_protocol"

# ── 边缘连接常量（与 cloudflared 对齐） ──────────────────
EDGE_HOSTS = ("region1.argotunnel.com", "region2.argotunnel.com")
EDGE_PORT = 7844
TLS_SERVER_NAME = "h2.cftunnel.com"
CONTROL_STREAM_HEADER = "cf-cloudflared-proxy-connection-upgrade"
CONTROL_STREAM_VALUE = "control-stream"

# ── Cap'n Proto RPC 协议常量（rpc.capnp / tunnelrpc.capnp） ──
INTERFACE_REGISTRATION_SERVER = 0xF71695EC7FE85497
METHOD_REGISTER_CONNECTION = 0

# Message union 的判别值 = 字段的 @N 序号（已用 pycapnp 验证 call=2）
MSG_BOOTSTRAP = 8
MSG_CALL = 2
MSG_RETURN = 3
MSG_FINISH = 4

# Return 的 result union 判别值（声明顺序）
RETURN_RESULTS = 0
RETURN_EXCEPTION = 1

# ConnectionResponse.result union 判别值
RESP_ERROR = 0
RESP_CONNECTION_DETAILS = 1

# 空 List(Op)（transform）：capnp 语义里 null 列表 = 空列表（对任何规范阅读器都安全）
_EMPTY_LIST_NULL = 0

_SEG_MASK = 0x3FFFFFFF
_MAX_EDGE_BYTES = 262144  # 边缘回包上限：注册应答远小于此，防失控读取

_DIAL_TIMEOUT = 8.0


class EdgeProtocolError(Exception):
    """协议层失败（无法完成握手 / 应答不可解析）。detail 不含密钥。"""


# ── Cap'n Proto 指针编码 ─────────────────────────────────

def _ptr_struct(offset_words: int, data_words: int, ptr_words: int) -> int:
    """struct 指针：offset 相对指针所在字。"""
    return ((offset_words & _SEG_MASK) << 2) | ((data_words & 0xFFFF) << 32) | (
        (ptr_words & 0xFFFF) << 48)


def _ptr_list_inline(offset_words: int, element_size: int, count: int) -> int:
    """非 composite 列表指针。element_size 按 capnp ElementSize 枚举：
    0=void、1=bit、2=byte（Text/Data）、6=pointer（List(Text) 等）。"""
    return 1 | ((offset_words & _SEG_MASK) << 2) | ((element_size & 7) << 32) | (
        (count & 0x1FFFFFFF) << 35)


# ElementSize 常量
_ES_VOID = 0
_ES_BYTE = 2       # Text / Data
_ES_POINTER = 6    # List(Text) 等指针元素列表


def _layout_struct(builder: "SegmentBuilder", data_words: int, ptr_words: int):
    """在 builder 里分配一个结构体，返回 (struct 起始字, 指针表基字)。"""
    return builder.alloc_struct(data_words, ptr_words)


class SegmentBuilder:
    """单段消息构造器：字 0 保留给根指针，最后补齐并加段表帧。"""

    def __init__(self):
        # 字 0 = 根指针（capnp 规定首段首字是指向根结构的指针）
        self.words: list[bytes] = [b"\x00" * 8]
        self._root: tuple[int, int, int] | None = None

    def set_root(self, start: int, data_words: int, ptr_words: int) -> None:
        self._root = (start, data_words, ptr_words)

    def alloc(self, n: int) -> int:
        start = len(self.words)
        self.words.extend([b"\x00" * 8] * n)
        return start

    def alloc_struct(self, data_words: int, ptr_words: int):
        start = self.alloc(data_words + ptr_words)
        return start, start + data_words

    def put_u64(self, word_index: int, value: int) -> None:
        self.words[word_index] = struct.pack("<Q", value & 0xFFFFFFFFFFFFFFFF)

    def put_bytes(self, word_index: int, payload: bytes) -> None:
        """把 ≤8 字节小端整数/字节串写进一个字（右补零）。"""
        if len(payload) > 8:
            raise EdgeProtocolError("put_bytes 超过一个字")
        self.words[word_index] = payload.ljust(8, b"\x00")

    def put_text(self, word_index: int, text: str) -> int:
        """写 Text 并在该字放 list 指针，返回数据起始字。"""
        raw = text.encode("utf-8") + b"\x00"
        start = self._alloc_padded(raw)
        self.put_u64(word_index, _ptr_list_inline(start - word_index - 1, _ES_BYTE, len(raw)))
        return start

    def put_data(self, word_index: int, payload: bytes) -> int:
        start = self._alloc_padded(payload)
        self.put_u64(word_index, _ptr_list_inline(start - word_index - 1, _ES_BYTE, len(payload)))
        return start

    def put_ptr(self, word_index: int, value: int) -> None:
        self.put_u64(word_index, value & 0xFFFFFFFFFFFFFFFF)

    def _alloc_padded(self, payload: bytes) -> int:
        n = (len(payload) + 7) // 8
        start = self.alloc(n)
        padded = payload.ljust(8 * n, b"\x00")
        for k in range(n):
            self.words[start + k] = padded[k * 8:(k + 1) * 8]
        return start

    def to_wire(self) -> bytes:
        if self._root is None:
            raise EdgeProtocolError("根结构未设置")
        start, data_words, ptr_words = self._root
        self.words[0] = struct.pack(
            "<Q", _ptr_struct(start - 0 - 1, data_words, ptr_words))
        body = b"".join(self.words)
        # 段表首字段 = 段数 - 1（capnp 流序列化约定，pycapnp to_bytes 同款）
        return struct.pack("<I", 0) + struct.pack("<I", len(self.words)) + body


# ── 消息构造（布局已用 pycapnp schema 描述符与字节差分双重验证） ──────────
#
# 关键布局事实（来自 rpc.capnp / tunnelrpc.capnp 的 schema 描述符）：
# - Message：1 数据字（判别值 u16 在字节 0-1）+ 1 指针槽；全部 union 臂共享该指针槽；
#   判别值 = 字段的 @N 序号（bootstrap=8 / call=2 / return=3 / finish=4）。
# - Call：3 数据字 + 3 指针（target=ptr0、params=ptr1、thirdParty=ptr2）；
#   数据字 0 = questionId u32（字节 0-3）+ sendResultsTo 判别值（字节 6-7，caller=0）；
#   数据字 1 = interfaceId u64；数据字 2 = methodId u16（字节 0-1）+ 三个 bool。
# - Return：2 数据字 + 1 指针（results / exception 共享 ptr0）；数据字 0 =
#   answerId u32（字节 0-3）+ releaseParamCaps（字节 4）+ noFinishNeeded（字节 5）+
#   result 判别值（字节 6-7：results=0 / exception=1）。
# - Finish：1 数据字：questionId u32（字节 0-3）+ releaseResultCaps / requireEarly-
#   CancellationWorkaround 两个 bool。**capnp 对 default=true 的 bool 按位取反存储**
#   （0=值 true），两字段默认均为 true 且我们都要 true → 字节 4-7 写 0 即可
#   （位序与取反规则均经 pycapnp 逐位扫描实证）。
# - Bootstrap（cloudflared 使用的 zombiezen capnproto2 形状）：1 数据字 = questionId u32
#   （恒 0，Bootstrap 应答的 answerId 即它）+ 1 个空指针槽（deprecatedObjectId，已废弃）。

def _message_root(b: SegmentBuilder, discr: int):
    """写 Message 根结构，返回指针槽所在字（所有臂共用 ptr 槽 0）。"""
    start, ptr_base = _layout_struct(b, 1, 1)
    b.put_bytes(start, struct.pack("<H4x", discr))  # 判别值在字节 0-1
    b.set_root(start, 1, 1)
    return ptr_base


def build_bootstrap_message() -> bytes:
    b = SegmentBuilder()
    slot = _message_root(b, MSG_BOOTSTRAP)          # 根 = Message（判别值 bootstrap）
    boot_start, _ = _layout_struct(b, 1, 1)         # questionId + 空 deprecatedObjectId
    b.put_u64(boot_start, 0)                        # questionId = 0（应答 answerId 与之对应）
    b.put_ptr(slot, _ptr_struct(boot_start - slot - 1, 1, 1))
    return b.to_wire()


def build_finish_message(question_id: int) -> bytes:
    b = SegmentBuilder()
    slot = _message_root(b, MSG_FINISH)
    start, _ = _layout_struct(b, 1, 0)
    # releaseResultCaps / requireEarlyCancellationWorkaround 默认 true 且按位取反存储
    # → 两个值都要 true 时位全 0
    b.put_bytes(start, struct.pack("<I", question_id) + b"\x00\x00\x00\x00")
    b.put_ptr(slot, _ptr_struct(start - slot - 1, 1, 0))
    return b.to_wire()


def build_register_connection_call(
    account_tag: str,
    tunnel_secret: bytes,
    tunnel_id: str,
    conn_index: int = 0,
    client_id: bytes | None = None,
    version: str = "keyrealm-probe",
) -> bytes:
    """Bootstrap + pipelined Call registerConnection（两条独立消息，一次发出）。

    Call.target = receiverAnswer{questionId: 0（Bootstrap 的 answerId），transform: []}
    —— 与 cloudflared（zombiezen rpc 客户端）的流水线语义一致。

    ``client_id`` 对应 ``ClientInfo.clientId``：cloudflared 传 16 字节原始 UUID
    （``ConnectorID[:]``），边缘会拒绝空值；未显式传入时默认每次生成随机 UUID。
    """
    if not client_id:
        client_id = uuid.uuid4().bytes
    elif len(client_id) != 16:
        raise EdgeProtocolError("Client ID 必须为 16 字节 UUID 原始字节")

    b = SegmentBuilder()
    slot = _message_root(b, MSG_CALL)

    call_start, call_ptr_base = _layout_struct(b, 3, 3)
    b.put_bytes(call_start, struct.pack("<IHH", 1, 0, 0))  # qid=1；discr(caller)=0 在字节6-7
    b.put_u64(call_start + 1, INTERFACE_REGISTRATION_SERVER)
    b.put_bytes(call_start + 2, struct.pack("<HBBB3x", 0, 0, 0, 0))  # methodId + bools

    # target = MessageTarget(1 数据字 + 1 指针)：importedCap u32 + 判别值（字节4-5）
    target_start, target_ptr = _layout_struct(b, 1, 1)
    b.put_bytes(target_start, struct.pack("<IHH", 0, 1, 0))  # importedCap=0；判别值(字节4-5)=1 promisedAnswer
    pa_start, pa_ptr = _layout_struct(b, 1, 1)
    b.put_bytes(pa_start, struct.pack("<I4x", 0))  # questionId=0
    b.put_ptr(pa_ptr, _EMPTY_LIST_NULL)            # transform = 空列表（null = empty）
    b.put_ptr(target_ptr, _ptr_struct(pa_start - target_ptr - 1, 1, 1))

    # params = Payload(0 数据字 + 2 指针) → registerConnection.Params(1 数据字 + 3 指针)
    payload_start, payload_ptr = _layout_struct(b, 0, 2)
    params_start, params_ptr = _layout_struct(b, 1, 3)
    b.put_bytes(params_start, struct.pack("<B7x", conn_index & 0xFF))

    # auth = TunnelAuth(0 数据字 + 2 指针)
    auth_start, auth_ptr = _layout_struct(b, 0, 2)
    b.put_text(auth_ptr, account_tag)
    b.put_data(auth_ptr + 1, tunnel_secret)
    b.put_ptr(params_ptr, _ptr_struct(auth_start - params_ptr - 1, 0, 2))

    # tunnelId :Data（16 字节 UUID）
    tid = _uuid_bytes(tunnel_id)
    b.put_data(params_ptr + 1, tid)

    # options = ConnectionOptions(1 数据字 + 2 指针) → client = ClientInfo(0 数据字 + 4 指针)
    opts_start, opts_ptr = _layout_struct(b, 1, 2)
    b.put_bytes(opts_start, b"\x00" * 8)  # replaceExisting=0, compressionQuality=0, attempts=0
    client_start, client_ptr = _layout_struct(b, 0, 4)
    b.put_data(client_ptr, client_id)
    # features: List(Text) 1 项空串（list 指针 + 元素指针字 + 文本字）
    feats_ptr_word = client_ptr + 1
    list_word = b.alloc(2)
    b.put_ptr(feats_ptr_word, _ptr_list_inline(list_word - feats_ptr_word - 1, _ES_POINTER, 1))
    empty_text = b.alloc(1)
    b.words[empty_text] = b"\x00".ljust(8, b"\x00")
    b.put_ptr(list_word, _ptr_list_inline(empty_text - list_word - 1, _ES_BYTE, 1))
    b.put_text(client_ptr + 2, version)
    b.put_text(client_ptr + 3, "python")
    b.put_ptr(opts_ptr, _ptr_struct(client_start - opts_ptr - 1, 0, 4))
    b.put_ptr(params_ptr + 2, _ptr_struct(opts_start - params_ptr - 3, 1, 2))
    b.put_ptr(payload_ptr, _ptr_struct(params_start - payload_ptr - 1, 1, 3))
    # capTable 空列表（List(CapDescriptor) 空 → 0 元素 void 列表）
    b.put_ptr(payload_ptr + 1, _ptr_list_inline(0, 0, 0))

    b.put_ptr(call_ptr_base, _ptr_struct(target_start - call_ptr_base - 1, 1, 1))
    b.put_ptr(call_ptr_base + 1, _ptr_struct(payload_start - call_ptr_base - 2, 0, 2))
    b.put_ptr(slot, _ptr_struct(call_start - slot - 1, 3, 3))
    return b.to_wire()


def _uuid_bytes(tunnel_id: str) -> bytes:
    try:
        return bytes.fromhex(tunnel_id.replace("-", ""))
    except ValueError as exc:
        raise EdgeProtocolError(f"Tunnel ID 不是合法 UUID：{exc}") from exc


# ── 消息解码 ────────────────────────────────────────────

class _MessageView:
    """一条 capnp 消息的多段视图（只支持同段遍历，遇 far 指针即拒绝）。"""

    def __init__(self, raw: bytes):
        if len(raw) < 4:
            raise EdgeProtocolError("消息过短")
        (count_m1,) = struct.unpack_from("<I", raw, 0)  # 段数 - 1
        count = count_m1 + 1
        if count > 512:
            raise EdgeProtocolError(f"段数异常：{count}")
        sizes_off = 4
        total = 4 + 4 * count
        sizes = []
        for i in range(count):
            (n,) = struct.unpack_from("<I", raw, sizes_off + 4 * i)
            sizes.append(n)
        words_total = sum(sizes)
        body_off = sizes_off + 4 * count
        body_len = words_total * 8
        if len(raw) < body_off + body_len:
            raise EdgeProtocolError("消息体被截断")
        self.segments: list[bytes] = []
        off = body_off
        for n in sizes:
            self.segments.append(raw[off:off + n * 8])
            off += n * 8
        self.raw = raw

    def word(self, seg: int, idx: int) -> bytes:
        if seg >= len(self.segments):
            raise EdgeProtocolError("段越界")
        seg_bytes = self.segments[seg]
        if idx * 8 + 8 > len(seg_bytes):
            raise EdgeProtocolError("字越界")
        return seg_bytes[idx * 8:(idx + 1) * 8]

    def u64(self, seg: int, idx: int) -> int:
        return struct.unpack("<Q", self.word(seg, idx))[0]

    # ── 指针遍历 ──
    def deref_struct(self, seg: int, word_idx: int) -> tuple[int, int, int, int]:
        """解 struct 指针，返回 (段, 数据起始字, 数据字数, 指针字数)。"""
        ptr = self.u64(seg, word_idx)
        kind = ptr & 3
        if ptr == 0:
            raise EdgeProtocolError("空指针")
        if kind != 0:
            raise EdgeProtocolError(f"不支持的指针类型 {kind}（far/capability）")
        offset = (ptr >> 2) & _SEG_MASK
        data_words = (ptr >> 32) & 0xFFFF
        ptr_words = (ptr >> 48) & 0xFFFF
        target = word_idx + 1 + offset
        return seg, target, data_words, ptr_words

    def deref_list(self, seg: int, word_idx: int) -> tuple[int, int, int, int]:
        """解 list 指针，返回 (段, 元素起始字, 元素大小, 元素个数)。

        composite 列表返回元素大小 7 与去 tag 后的信息（起始字跳过 tag）。
        """
        ptr = self.u64(seg, word_idx)
        kind = ptr & 3
        if kind == 0:
            raise EdgeProtocolError("期待 list 指针，实际是 struct")
        if kind != 1:
            raise EdgeProtocolError(f"不支持的指针类型 {kind}")
        offset = (ptr >> 2) & _SEG_MASK
        elem = (ptr >> 32) & 7
        count = (ptr >> 35) & 0x1FFFFFFF
        target = word_idx + 1 + offset
        if elem == 7:
            if count == 0:
                return seg, target, 7, 0
            tag = struct.unpack("<IQHH", self.word(seg, target))
            return seg, target + 1, tag[2], tag[3]
        return seg, target, elem, count

    def read_text(self, seg: int, word_idx: int) -> str:
        lseg, lstart, elem, count = self.deref_list(seg, word_idx)
        if elem != _ES_BYTE:
            raise EdgeProtocolError("Text 列表元素大小异常")
        raw = self.segments[lseg][lstart * 8:lstart * 8 + count]
        return raw.rstrip(b"\x00").decode("utf-8", errors="replace")

    def read_data(self, seg: int, word_idx: int) -> bytes:
        lseg, lstart, elem, count = self.deref_list(seg, word_idx)
        if elem != _ES_BYTE:
            raise EdgeProtocolError("Data 列表元素大小异常")
        return self.segments[lseg][lstart * 8:lstart * 8 + count]


def _find_struct_ptr(view, base_word: int, count: int):
    """在 ptr 槽区里找第一个 struct 指针并解引用，返回 (seg, start, data, ptrs)。"""
    for idx in range(count):
        word = view.u64(0, base_word + idx)
        if word and (word & 3) == 0:
            return view.deref_struct(0, base_word + idx)
    raise EdgeProtocolError("ptr 槽区里没有 struct 指针")


def _byte_list_slots(view, base_word: int, count: int) -> list[int]:
    """返回 ptr 槽区里 BYTE 列表指针（Text/Data）的槽位下标。"""
    out = []
    for idx in range(count):
        word = view.u64(0, base_word + idx)
        if word and (word & 3) == 1 and ((word >> 32) & 7) == _ES_BYTE:
            out.append(idx)
    return out


def _read_connection_response(view, start: int, data: int, ptrs: int,
                              depth: int = 0) -> dict:
    """解析 ConnectionResponse（对边缘的紧凑/嵌套布局容错）。

    边缘（Go zombiezen）会把零/默认字段省略成紧凑布局，还会多包一层结构，所以
    这里**按内容识别**而非精确槽位：

    - 某结构体的 ptr 槽里有 2 个 BYTE 列表（Text/Data）→ ConnectionDetails
      （uuid / location），其数据字 bit0 = tunnel_is_remotely_managed；
    - 有 1 个 BYTE 列表 → ConnectionError 的 cause 文本 → error；
    - 只有 struct 槽 → 继续下探（限深 4 层）。
    """
    if depth > 4:
        raise EdgeProtocolError("ConnectionResponse 嵌套过深")
    base = start + data
    slots = _byte_list_slots(view, base, ptrs)
    if len(slots) >= 2:
        uuid_bytes = view.read_data(0, base + slots[0])
        location = view.read_text(0, base + slots[1])
        flags = view.word(0, start) if data >= 1 else b"\x00" * 8
        return {"kind": "registered",
                "uuid": uuid_bytes.hex(),
                "location": location,
                "tunnel_is_remotely_managed": bool(flags[0] & 1)}
    if len(slots) == 1:
        return {"kind": "error", "cause": view.read_text(0, base + slots[0])}
    for idx in range(ptrs):
        word = view.u64(0, base + idx)
        if not word or (word & 3) != 0:
            continue
        _s_seg, s_start, s_data, s_ptrs = view.deref_struct(0, base + idx)
        inner = _read_connection_response(view, s_start, s_data, s_ptrs, depth + 1)
        if inner.get("kind") in ("error", "registered"):
            return inner
    return {"kind": "unknown"}


def parse_edge_message(view: _MessageView) -> dict:
    """解析边缘发来的 RPC 消息：只关心 Return（answerId + results/exception）。"""
    _, m_start, m_data, m_ptrs = view.deref_struct(0, 0)
    if m_data != 1 or m_ptrs != 1:
        raise EdgeProtocolError("Message 结构布局不符（1 数据字 + 1 指针槽）")
    data_word = view.word(0, m_start)
    discr = struct.unpack_from("<H", data_word, 0)[0]  # 判别值在字节 0-1
    if discr != MSG_RETURN:
        return {"kind": "other", "discr": discr}
    ptr_slot = m_start + m_data  # results / exception 共享 ptr 槽 0
    _, r_start, r_data, r_ptrs = view.deref_struct(0, ptr_slot)
    if r_data != 2 or r_ptrs != 1:
        raise EdgeProtocolError("Return 结构布局不符（2 数据字 + 1 指针槽）")
    ret_word = view.word(0, r_start)
    answer_id = struct.unpack_from("<I", ret_word, 0)[0]
    result_discr = struct.unpack_from("<H", ret_word, 6)[0]  # result 判别值在字节 6-7
    if result_discr == RETURN_RESULTS:
        if answer_id != 1:
            # Bootstrap 应答（answerId=0）：content 是 capability 指针，探测不需要它
            return {"kind": "return", "answer_id": answer_id, "results": None}
        results_ptr = view.u64(0, r_start + r_data)
        if results_ptr == 0:
            return {"kind": "return", "answer_id": answer_id, "results": None}
        _, payload_start, p_data, p_ptrs = view.deref_struct(0, r_start + r_data)
        if p_data != 0 or p_ptrs not in (1, 2):
            raise EdgeProtocolError("Payload 布局不符")
        # content：payload 槽区里的第一个 struct 指针（另一槽可能是空 capTable 列表）
        _cr_seg, cr_start, cr_data, cr_ptrs = _find_struct_ptr(view, payload_start, p_ptrs)
        results = _read_connection_response(view, cr_start, cr_data, cr_ptrs)
        return {"kind": "return", "answer_id": answer_id, "results": results}
    if result_discr == RETURN_EXCEPTION:
        _, exc_start, exc_data, exc_ptrs = view.deref_struct(0, r_start + r_data)
        reason = view.read_text(0, exc_start + exc_data) if exc_ptrs else ""
        return {"kind": "return", "answer_id": answer_id,
                "exception": reason}
    return {"kind": "return", "answer_id": answer_id, "results": None}


# ── 传输层 ────────────────────────────────────────────────

_PROXY_SCHEMES = {"socks5": "SOCKS5", "socks5h": "SOCKS5", "socks4": "SOCKS4",
                  "socks4a": "SOCKS4", "http": "HTTP", "https": "HTTP"}
_PROXY_PORTS = {"socks5": 1080, "socks5h": 1080, "socks4": 1080, "socks4a": 1080,
                "http": 8080, "https": 8080}


def _open_tcp(host: str, port: int, timeout_s: float, proxy_url: str | None) -> socket.socket:
    if not proxy_url:
        return socket.create_connection((host, port), timeout=timeout_s)
    if _socks is None:
        raise EdgeProtocolError("经代理连接需要 PySocks（socks 模块），当前环境未安装")
    parts = urlsplit(proxy_url)
    scheme = (parts.scheme or "").lower()
    proxy_type_name = _PROXY_SCHEMES.get(scheme)
    if not proxy_type_name:
        raise EdgeProtocolError(f"不支持的代理协议：{scheme or '?'}")
    return _socks.create_connection(
        (host, port),
        timeout=timeout_s,
        proxy_type=getattr(_socks, proxy_type_name),
        proxy_addr=parts.hostname or "",
        proxy_port=parts.port or _PROXY_PORTS.get(scheme, 1080),
        proxy_rdns=scheme in ("socks5h", "socks4a"),
        proxy_username=unquote(parts.username) if parts.username else None,
        proxy_password=unquote(parts.password) if parts.password else None,
    )


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise EdgeProtocolError("探测超时")
    return left


# ── 对外入口 ────────────────────────────────────────────

def probe_registration(
    account_tag: str,
    tunnel_id: str,
    tunnel_secret: str,
    timeout_s: float = 15.0,
    proxy_url: str | None = None,
    verify_tls: bool = True,
) -> dict:
    """对边缘执行一次注册握手探测，返回结果字典：

    - ``{"kind": "registered", "location": ..., "uuid": ...}`` → 凭据有效；
    - ``{"kind": "rejected", "detail": ...}`` → 边缘明确拒绝（凭据无效）；
    - ``{"kind": "error", "detail": ...}`` → 无法确认（网络 / 协议 / 超时）。
    """
    if _h2_connection is None:
        return {"kind": "error", "detail": "缺少 HTTP/2 库（h2），无法执行边缘注册探测"}
    try:
        secret_bytes = base64.b64decode(tunnel_secret, validate=True)
    except (binascii.Error, ValueError) as exc:
        return {"kind": "error", "detail": f"Tunnel Secret 不是合法 Base64：{exc}"}
    try:
        tid_hex = tunnel_id.replace("-", "")
        bytes.fromhex(tid_hex)
    except ValueError as exc:
        return {"kind": "error", "detail": f"Tunnel ID 不是合法 UUID：{exc}"}

    deadline = time.monotonic() + max(2.0, float(timeout_s))
    sock = None
    tls = None
    h2conn = None
    try:
        last_err: Exception | None = None
        for host in EDGE_HOSTS:
            try:
                sock = _open_tcp(host, EDGE_PORT, min(_DIAL_TIMEOUT, _remaining(deadline)),
                                 proxy_url)
                break
            except (OSError, EdgeProtocolError) as exc:
                last_err = exc
                sock = None
                continue
        if sock is None:
            detail = f"无法连接 Cloudflare 边缘（{EDGE_HOSTS[0]}:{EDGE_PORT}）"
            if last_err is not None:
                detail += f"：{type(last_err).__name__}"
            return {"kind": "error", "detail": detail}

        ctx = sdk_ssl_context() if verify_tls else ssl._create_unverified_context()
        tls = ctx.wrap_socket(sock, server_hostname=TLS_SERVER_NAME)
        tls.settimeout(max(0.1, min(5.0, _remaining(deadline))))

        config = _h2_config.H2Configuration(client_side=False, header_encoding="utf-8")
        h2conn = _h2_connection.H2Connection(config=config)
        h2conn.initiate_connection()
        _send(tls, h2conn)

        return _run_probe(tls, h2conn, account_tag, secret_bytes, tid_hex, deadline)
    except EdgeProtocolError as exc:
        return {"kind": "error", "detail": str(exc)}
    except ssl.SSLError as exc:
        return {"kind": "error", "detail": f"TLS 握手失败：{exc.reason}"}
    except (OSError, socket.timeout) as exc:
        return {"kind": "error", "detail": f"网络错误：{type(exc).__name__}"}
    finally:
        for closer in (tls, sock):
            if closer is not None:
                try:
                    closer.close()
                except Exception:  # noqa: BLE001
                    pass


def _send(tls: ssl.SSLSocket, h2conn) -> None:
    out = h2conn.data_to_send()
    if out:
        tls.sendall(out)


def _run_probe(tls, h2conn, account_tag: str, secret_bytes: bytes,
               tunnel_id_hex: str, deadline: float) -> dict:
    control_stream = None
    bootstrap_sent = False
    pending = b""
    received = 0
    while True:
        remaining = _remaining(deadline)
        tls.settimeout(min(remaining, 3.0))
        try:
            chunk = tls.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            raise EdgeProtocolError("边缘关闭了连接（注册应答前）")
        received += len(chunk)
        if received > _MAX_EDGE_BYTES:
            raise EdgeProtocolError("边缘回包超过体积上限")
        for ev in h2conn.receive_data(chunk):
            if isinstance(ev, _h2_events.RequestReceived):
                headers = {str(k, "ascii").lower() if isinstance(k, bytes) else str(k).lower():
                           str(v, "utf-8") if isinstance(v, bytes) else str(v)
                           for k, v in ev.headers}
                if (control_stream is None
                        and headers.get(CONTROL_STREAM_HEADER) == CONTROL_STREAM_VALUE):
                    control_stream = ev.stream_id
                    h2conn.send_headers(control_stream, [
                        (b":status", b"200"),
                        (b"cf-cloudflared-response-meta", b'{"src":"origin"}'),
                    ], end_stream=False)
                    wire = (build_bootstrap_message()
                            + build_register_connection_call(account_tag, secret_bytes,
                                                             tunnel_id_hex))
                    h2conn.send_data(control_stream, wire, end_stream=False)
                    bootstrap_sent = True
                    _send(tls, h2conn)
                else:
                    # 非控制流请求（探测场景不该出现）：应答 200 空体后关流
                    h2conn.send_headers(ev.stream_id, [(b":status", b"200")], end_stream=True)
                    _send(tls, h2conn)
            elif isinstance(ev, _h2_events.DataReceived):
                if getattr(ev, "stream_id", None) == control_stream:
                    pending += bytes(ev.data)
                    # 及时补窗口，避免边缘侧被流控卡住
                    h2conn.acknowledge_received_data(len(ev.data), ev.stream_id)
                    result, pending = _consume_returns(h2conn, tls, pending, control_stream)
                    _send(tls, h2conn)
                    if result is not None:
                        return result
            elif isinstance(ev, _h2_events.StreamReset):
                if getattr(ev, "stream_id", None) == control_stream:
                    raise EdgeProtocolError("边缘重置了控制流（握手被拒绝）")
            elif isinstance(ev, _h2_events.ConnectionTerminated):
                raise EdgeProtocolError(
                    f"边缘终止了 HTTP/2 连接（{getattr(ev, 'error_code', '?')}）")
        _send(tls, h2conn)
        if not bootstrap_sent and _remaining(deadline) <= 0:
            raise EdgeProtocolError("等待控制流超时（边缘未发起注册握手）")


def _consume_returns(h2conn, tls, pending: bytes, control_stream: int):
    """从缓冲里解析完整 capnp 消息，返回 (结果或 None, 剩余未消费字节)。"""
    offset = 0
    while True:
        frame = _try_take_message(pending, offset)
        if frame is None:
            return None, pending[offset:]
        raw, used = frame
        offset += used
        view = _MessageView(raw)
        parsed = parse_edge_message(view)
        kind = parsed.get("kind")
        if kind == "return" and parsed.get("answer_id") == 1:
            # 礼貌收尾：两个 question 各发一条 Finish，然后 GOAWAY
            tail = build_finish_message(0) + build_finish_message(1)
            try:
                h2conn.send_data(control_stream, tail, end_stream=True)
                h2conn.close_connection()
                out = h2conn.data_to_send()
                if out:
                    tls.sendall(out)
            except Exception:  # noqa: BLE001 - 收尾失败不影响结论
                pass
            results = parsed.get("results") or {}
            if results.get("kind") == "registered":
                return {"kind": "registered",
                        "location": results.get("location") or "",
                        "uuid": results.get("uuid") or "",
                        "remotely_managed": bool(results.get("tunnel_is_remotely_managed")),
                        }, b""
            if results.get("kind") == "error":
                return {"kind": "rejected", "detail": results.get("cause") or "边缘拒绝注册"}, b""
            if parsed.get("exception") is not None:
                return {"kind": "rejected",
                        "detail": parsed.get("exception") or "边缘 RPC 异常"}, b""
            return {"kind": "error", "detail": "注册应答格式无法识别"}, b""
        if kind == "return":
            # Bootstrap 的 Return（answerId=0）：忽略，继续等 registerConnection 的应答
            continue
        if kind == "other":
            discr = parsed.get("discr")
            if discr == 0:  # unimplemented：对方不认识我们的消息
                raise EdgeProtocolError("边缘不认识注册请求（unimplemented）")
            continue


def _try_take_message(buf: bytes, offset: int):
    """从 buf[offset:] 取一条完整 capnp 消息；不完整返回 None。"""
    data = buf[offset:]
    if len(data) < 4:
        return None
    (count_m1,) = struct.unpack_from("<I", data, 0)  # 段数 - 1
    count = count_m1 + 1
    if count > 512:
        raise EdgeProtocolError(f"段数异常：{count}")
    sizes_off = 4
    if len(data) < sizes_off + 4 * count:
        return None
    sizes = [struct.unpack_from("<I", data, sizes_off + 4 * i)[0] for i in range(count)]
    body = sizes_off + 4 * count + sum(sizes) * 8
    if len(data) < body:
        return None
    return data[:body], body
