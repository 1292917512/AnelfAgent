"""微信频道单元测试 — 协议层纯函数 + 状态持久化 + 策略过滤（不触网）。"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.channel.dedup import MessageDedup
from channels.weixin import ilink_client as ilink
from channels.weixin.state import (
    ContextTokenStore,
    TypingTicketCache,
)
from core.config import ConfigManager


async def test_api_and_media_share_hot_network_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    values: dict[str, Any] = {"http_proxy": "http://proxy.test:7890", "proxy_rules": "DOMAIN-SUFFIX,weixin.qq.com,PROXY"}
    monkeypatch.setattr(ConfigManager, "get", staticmethod(lambda key, default=None: values.get(key, default)))
    monkeypatch.setenv("HTTPS_PROXY", "http://environment.invalid:9999")
    monkeypatch.setenv("ALL_PROXY", "http://environment.invalid:9999")
    routes: list[str | None] = []

    def transport(*, proxy: str | None = None, **kwargs: Any) -> httpx.MockTransport:
        def respond(request: httpx.Request) -> httpx.Response:
            routes.append(proxy)
            if request.url.path == "/api":
                body = json.loads(request.content)
                assert body["text"] == "你好" and body["base_info"]
                assert request.headers["authorization"] == "Bearer test-token"
                assert int(request.headers["content-length"]) == len(request.content)
            if request.url.path == "/upload":
                assert request.content == b"ciphertext"
                return httpx.Response(200, headers={"x-encrypted-param": "uploaded"})
            if request.url.path == "/download":
                return httpx.Response(200, content=b"downloaded")
            return httpx.Response(200, json={"ok": True})
        return httpx.MockTransport(respond)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)
    async with ilink.create_http_client() as client:
        for enabled, mode, expected in [(False, "system", None), (True, "system", values["http_proxy"]), (True, "direct", None)]:
            values.update(proxy_enabled=enabled, weixin_proxy_mode=mode)
            assert await ilink._api_post(client, base_url=ilink.ILINK_BASE_URL, endpoint="api",
                                         payload={"text": "你好"}, token="test-token", timeout_ms=1000) == {"ok": True}
            assert await ilink._api_get(client, base_url=ilink.ILINK_BASE_URL, endpoint="qr", timeout_ms=1000) == {"ok": True}
            assert await ilink.upload_ciphertext(client, ciphertext=b"ciphertext", upload_url=ilink.ILINK_BASE_URL + "/upload") == "uploaded"
            assert await ilink._download_bytes(client, url=ilink.ILINK_BASE_URL + "/download") == b"downloaded"
            assert routes[-4:] == [expected] * 4
    assert client.is_closed


async def test_api_failure_does_not_replay_and_poll_deadline_cancels() -> None:
    import asyncio

    calls = 0
    cancelled = False

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls, cancelled
        calls += 1
        if request.url.path == "/failure":
            return httpx.Response(403, text="forbidden")
        try:
            await asyncio.Event().wait()
        finally:
            cancelled = True
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), timeout=None) as client:
        with pytest.raises(httpx.HTTPStatusError, match="HTTP 403: forbidden"):
            await ilink._api_post(client, base_url=ilink.ILINK_BASE_URL, endpoint="failure", payload={}, token=None, timeout_ms=1000)
        with pytest.raises(TimeoutError):
            await ilink._api_get(client, base_url=ilink.ILINK_BASE_URL, endpoint="poll", timeout_ms=20)
    assert calls == 2 and cancelled


def test_setup_loads_shared_config_before_login_and_preserves_other_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import weixin_setup

    steps: list[str] = []
    saved: dict[str, Any] = {}
    monkeypatch.setattr(ConfigManager, "initialize", lambda: steps.append("config") or True)
    monkeypatch.setattr(weixin_setup, "register_channel_schema", lambda channel: steps.append(channel) or True)
    monkeypatch.setattr(ConfigManager, "get", staticmethod(lambda key, default=None: default))

    async def login() -> dict[str, str]:
        assert steps == ["config", "weixin"]
        return {"account_id": "bot@im.bot", "token": "test-token", "base_url": ilink.ILINK_BASE_URL}

    answers = iter(["allowlist", "disabled", "yes"])
    monkeypatch.setattr(weixin_setup, "qr_login", login)
    monkeypatch.setattr(weixin_setup, "_ask", lambda *args: next(answers))
    monkeypatch.setattr("builtins.input", lambda prompt: "user-1")
    monkeypatch.setattr(weixin_setup, "set_channel_config", lambda channel, **fields: saved.update(channel=channel, **fields))
    weixin_setup.main()
    assert saved == {"channel": "weixin", "account_id": "bot@im.bot", "token": "test-token",
                     "base_url": ilink.ILINK_BASE_URL, "dm_policy": "allowlist", "allow_from": "user-1",
                     "group_policy": "disabled", "enabled": True}

# ======================================================================
# AES 加解密
# ======================================================================

class TestAes:
    def test_roundtrip(self):
        key = bytes(range(16))
        plaintext = b"hello weixin media \xe4\xbd\xa0\xe5\xa5\xbd" * 7
        ciphertext = ilink._aes128_ecb_encrypt(plaintext, key)
        assert len(ciphertext) == ilink._aes_padded_size(len(plaintext))
        assert len(ciphertext) % 16 == 0
        assert ilink._aes128_ecb_decrypt(ciphertext, key) == plaintext

    def test_roundtrip_block_aligned(self):
        key = b"k" * 16
        plaintext = b"x" * 32  # 整块对齐也要补一个完整 padding 块
        ciphertext = ilink._aes128_ecb_encrypt(plaintext, key)
        assert len(ciphertext) == 48
        assert ilink._aes128_ecb_decrypt(ciphertext, key) == plaintext

    def test_padded_size(self):
        assert ilink._aes_padded_size(0) == 16
        assert ilink._aes_padded_size(15) == 16
        assert ilink._aes_padded_size(16) == 32
        assert ilink._aes_padded_size(17) == 32

    def test_parse_aes_key_raw16(self):
        raw = bytes(range(16))
        assert ilink._parse_aes_key(base64.b64encode(raw).decode()) == raw

    def test_parse_aes_key_hex32(self):
        raw = bytes(range(16))
        hex_str = raw.hex().encode("ascii")  # 32 字符 hex
        assert ilink._parse_aes_key(base64.b64encode(hex_str).decode()) == raw

    def test_parse_aes_key_invalid(self):
        with pytest.raises(ValueError):
            ilink._parse_aes_key(base64.b64encode(b"too-short").decode())


# ======================================================================
# 会话过期 / 限频判定
# ======================================================================

class TestStaleSession:
    def test_minus14(self):
        assert -14 == ilink.SESSION_EXPIRED_ERRCODE

    def test_unknown_error_is_stale(self):
        assert ilink._is_stale_session_ret(-2, None, "unknown error")
        assert ilink._is_stale_session_ret(None, -2, "Unknown Error")

    def test_real_rate_limit_not_stale(self):
        assert not ilink._is_stale_session_ret(-2, None, "freq limited")
        assert not ilink._is_stale_session_ret(0, 0, "unknown error")


# ======================================================================
# 文本提取（引用 / 语音转写）
# ======================================================================

class TestExtractText:
    def test_plain_text(self):
        items = [{"type": ilink.ITEM_TEXT, "text_item": {"text": "你好"}}]
        assert ilink.extract_text(items) == "你好"

    def test_ref_media_prefix(self):
        items = [{
            "type": ilink.ITEM_TEXT,
            "text_item": {"text": "看这个"},
            "ref_msg": {"title": "照片", "message_item": {"type": ilink.ITEM_IMAGE}},
        }]
        assert ilink.extract_text(items) == "[引用媒体: 照片]\n看这个"

    def test_ref_text_prefix(self):
        items = [{
            "type": ilink.ITEM_TEXT,
            "text_item": {"text": "同意"},
            "ref_msg": {
                "title": "张三",
                "message_item": {"type": ilink.ITEM_TEXT, "text_item": {"text": "原消息"}},
            },
        }]
        assert ilink.extract_text(items) == "[引用: 张三 | 原消息]\n同意"

    def test_voice_transcript_fallback(self):
        items = [{"type": ilink.ITEM_VOICE, "voice_item": {"text": "语音转写内容"}}]
        assert ilink.extract_text(items) == "语音转写内容"

    def test_empty(self):
        assert ilink.extract_text([]) == ""
        assert ilink.extract_text([{"type": ilink.ITEM_IMAGE}]) == ""


# ======================================================================
# 文本分块
# ======================================================================

class TestSplitText:
    def test_short_single_message(self):
        assert ilink.split_text_for_weixin_delivery("你好", 2000) == ["你好"]

    def test_compact_keeps_multiline_together(self):
        # 每行 >48 字符且非列表/标题，不像闲聊 → compact 模式整条发送
        content = "第一行" + "内" * 60 + "\n第二行" + "容" * 60
        assert ilink.split_text_for_weixin_delivery(content, 2000) == [content]

    def test_compact_splits_chatty_short_lines(self):
        content = "在吗\n看到了吗\n回复我一下"
        chunks = ilink.split_text_for_weixin_delivery(content, 2000)
        assert chunks == ["在吗", "看到了吗", "回复我一下"]

    def test_per_line_mode(self):
        content = "标题：总结\n- 要点一\n- 要点二"
        chunks = ilink.split_text_for_weixin_delivery(content, 2000, split_per_line=True)
        assert chunks == ["标题：总结", "- 要点一", "- 要点二"]

    def test_long_content_packed_by_blocks(self):
        blocks = [f"段落{i} " + "字" * 900 for i in range(5)]
        content = "\n\n".join(blocks)
        chunks = ilink.split_text_for_weixin_delivery(content, 2000)
        assert len(chunks) >= 3
        assert all(len(c) <= 2000 for c in chunks)
        # 内容完整性：拼接后包含所有段落
        joined = "\n".join(chunks)
        for i in range(5):
            assert f"段落{i}" in joined

    def test_code_fence_preserved_in_truncation(self):
        code = "```python\n" + ("print('x')\n" * 200) + "```"
        chunks = ilink.truncate_message(code, 500)
        assert len(chunks) > 1
        for chunk in chunks:
            assert chunk.count("```") % 2 == 0  # 每段栅栏配对

    def test_empty(self):
        assert ilink.split_text_for_weixin_delivery("", 2000) == []


class TestFormatMessage:
    def test_blank_run_compressed(self):
        assert ilink.format_message("a\n\n\n\nb") == "a\n\nb"

    def test_code_block_untouched(self):
        content = "```\na\n\n\n\nb\n```"
        assert ilink.format_message(content) == content

    def test_long_line_soft_wrapped(self):
        # 含空格的长行按 120 列软换行
        line = "word " * 50
        out = ilink.format_message(line)
        assert all(len(l) <= 120 for l in out.splitlines())
        # 无空格的 CJK 长行保持原样（break_long_words=False）
        cjk = "字" * 200
        assert ilink.format_message(cjk) == cjk


# ======================================================================
# 去重 / typing ticket
# ======================================================================

class TestDedup:
    def test_duplicate_within_ttl(self):
        dedup = MessageDedup(ttl_seconds=300)
        assert not dedup.is_duplicate("m1")
        assert dedup.is_duplicate("m1")
        assert not dedup.is_duplicate("m2")

    def test_expire(self):
        dedup = MessageDedup(ttl_seconds=-1)  # 立即过期
        assert not dedup.is_duplicate("m1")
        assert not dedup.is_duplicate("m1")


class TestTypingTicketCache:
    def test_get_set(self):
        cache = TypingTicketCache(ttl_seconds=600)
        assert cache.get("u1") is None
        cache.set("u1", "ticket-1")
        assert cache.get("u1") == "ticket-1"

    def test_expire(self):
        cache = TypingTicketCache(ttl_seconds=-1)
        cache.set("u1", "ticket-1")
        assert cache.get("u1") is None


# ======================================================================
# ContextTokenStore 持久化
# ======================================================================

class TestContextTokenStore:
    def test_persist_and_restore(self, tmp_path, monkeypatch):
        monkeypatch.setattr("channels.weixin.state._PROJECT_ROOT", tmp_path)
        store = ContextTokenStore()
        store.set("acc1", "user-a", "token-a")
        store.set("acc1", "user-b", "token-b")
        store.set("acc2", "user-a", "token-c")

        # 文件已落盘
        data = json.loads((tmp_path / "workspace/weixin/accounts/acc1.context-tokens.json").read_text())
        assert data == {"user-a": "token-a", "user-b": "token-b"}

        # 新实例恢复
        store2 = ContextTokenStore()
        store2.restore("acc1")
        assert store2.get("acc1", "user-a") == "token-a"
        assert store2.get("acc1", "user-b") == "token-b"
        assert store2.get("acc2", "user-a") is None  # 未 restore acc2

    def test_pop(self, tmp_path, monkeypatch):
        monkeypatch.setattr("channels.weixin.state._PROJECT_ROOT", tmp_path)
        store = ContextTokenStore()
        store.set("acc1", "user-a", "token-a")
        store.pop("acc1", "user-a")
        assert store.get("acc1", "user-a") is None
        data = json.loads((tmp_path / "workspace/weixin/accounts/acc1.context-tokens.json").read_text())
        assert data == {}


# ======================================================================
# 账号凭据 / 游标
# ======================================================================

class TestAccountAndSyncBuf:
    def test_account_roundtrip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("channels.weixin.state._PROJECT_ROOT", tmp_path)
        from channels.weixin.state import load_weixin_account, save_weixin_account

        save_weixin_account(account_id="bot@im.bot", token="tok", base_url="https://x", user_id="u")
        loaded = load_weixin_account("bot@im.bot")
        assert loaded["token"] == "tok"
        assert loaded["base_url"] == "https://x"
        assert load_weixin_account("nonexist") is None

    def test_sync_buf_roundtrip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("channels.weixin.state._PROJECT_ROOT", tmp_path)
        from channels.weixin.state import load_sync_buf, save_sync_buf

        assert load_sync_buf("acc") == ""
        save_sync_buf("acc", "cursor-123")
        assert load_sync_buf("acc") == "cursor-123"


# ======================================================================
# SSRF 防护 / 聊天类型判断
# ======================================================================

class TestSsrf:
    def test_allowlist_host(self):
        ilink.assert_weixin_cdn_url("https://novac2c.cdn.weixin.qq.com/c2c/download?x=1")
        ilink.assert_weixin_cdn_url("http://mmbiz.qpic.cn/xx")

    def test_reject_unknown_host(self):
        with pytest.raises(ValueError):
            ilink.assert_weixin_cdn_url("https://evil.example.com/x")
        with pytest.raises(ValueError):
            ilink.assert_weixin_cdn_url("ftp://novac2c.cdn.weixin.qq.com/x")


class TestGuessChatType:
    def test_dm(self):
        msg = {"from_user_id": "user1", "to_user_id": "bot@im.bot", "msg_type": 1}
        assert ilink.guess_chat_type(msg, "bot@im.bot") == ("dm", "user1")

    def test_group_by_room_id(self):
        msg = {"from_user_id": "user1", "room_id": "room@chatroom"}
        assert ilink.guess_chat_type(msg, "bot@im.bot") == ("group", "room@chatroom")


# ======================================================================
# 频道策略过滤（不启动网络）
# ======================================================================

class TestChannelPolicy:
    def _make_channel(self, **cfg_overrides):
        from channels.weixin.adapter import WeixinChannel

        ch = WeixinChannel()
        for key, value in cfg_overrides.items():
            setattr(ch._config, key, value)
        return ch

    def test_dm_open(self):
        ch = self._make_channel(dm_policy="open")
        assert ch._is_dm_allowed("anyone")

    def test_dm_disabled(self):
        ch = self._make_channel(dm_policy="disabled")
        assert not ch._is_dm_allowed("anyone")

    def test_dm_allowlist(self):
        ch = self._make_channel(dm_policy="allowlist", allow_from="u1, u2")
        assert ch._is_dm_allowed("u1")
        assert ch._is_dm_allowed("u2")
        assert not ch._is_dm_allowed("u3")

    def test_group_default_disabled(self):
        ch = self._make_channel()
        assert not ch._is_group_allowed("room@chatroom")

    def test_group_allowlist(self):
        ch = self._make_channel(group_policy="allowlist", group_allow_from="r1,r2")
        assert ch._is_group_allowed("r2")
        assert not ch._is_group_allowed("r3")

    def test_known_group(self):
        ch = self._make_channel(group_allow_from="")
        assert ch.is_known_group("xxx@chatroom")
        assert not ch.is_known_group("some-user")
        ch._known_groups.add("room1")
        assert ch.is_known_group("room1")


# ======================================================================
# 出站媒体 item 构造
# ======================================================================

class TestOutboundMediaBuilder:
    def test_image(self):
        from channels.weixin.adapter import WeixinChannel

        media_type, builder = WeixinChannel._outbound_media_builder("a.jpg")
        item = builder(
            encrypt_query_param="eqp", aes_key_for_api="key",
            ciphertext_size=100, plaintext_size=90, filename="a.jpg", rawfilemd5="md5",
        )
        assert media_type == ilink.MEDIA_IMAGE
        assert item["type"] == ilink.ITEM_IMAGE
        assert item["image_item"]["media"]["aes_key"] == "key"
        assert item["image_item"]["media"]["encrypt_type"] == 1

    def test_silk_voice(self):
        from channels.weixin.adapter import WeixinChannel

        media_type, builder = WeixinChannel._outbound_media_builder("v.silk")
        item = builder(
            encrypt_query_param="eqp", aes_key_for_api="key",
            ciphertext_size=100, plaintext_size=90, filename="v.silk",
            rawfilemd5="md5", encode_type=6, sample_rate=24000, bits_per_sample=16,
        )
        assert media_type == ilink.MEDIA_VOICE
        assert item["type"] == ilink.ITEM_VOICE
        assert item["voice_item"]["encode_type"] == 6

    def test_silk_forced_file_attachment(self):
        from channels.weixin.adapter import WeixinChannel

        media_type, builder = WeixinChannel._outbound_media_builder("v.silk", force_file_attachment=True)
        assert media_type == ilink.MEDIA_FILE

    def test_generic_file(self):
        from channels.weixin.adapter import WeixinChannel

        media_type, builder = WeixinChannel._outbound_media_builder("doc.pdf")
        item = builder(
            encrypt_query_param="eqp", aes_key_for_api="key",
            ciphertext_size=100, plaintext_size=90, filename="doc.pdf", rawfilemd5="md5",
        )
        assert media_type == ilink.MEDIA_FILE
        assert item["file_item"]["file_name"] == "doc.pdf"
        assert item["file_item"]["len"] == "90"


# ======================================================================
# 出站发送管线（mock iLink API，验证 -14 降级 / 限频熔断 / 分块）
# ======================================================================

def _make_started_channel(**cfg_overrides):
    """构造一个绕过网络、可直接调用发送路径的频道实例。"""
    from channels.weixin.adapter import WeixinChannel

    ch = WeixinChannel()
    for key, value in cfg_overrides.items():
        setattr(ch._config, key, value)
    ch._account_id = "bot@im.bot"
    ch._token = "tok"
    ch._send_session = object()  # 仅占位，网络调用已被 mock
    ch._running = True
    return ch


@pytest.mark.parametrize(("body", "outcome"), [
    ({"ret": 0, "errcode": "18"}, "failed"), ({"ret": -1, "errcode": 0}, "failed"),
    ({}, "unknown"), ({"ret": False}, "unknown"), ({"ret": None}, "unknown"), ([], "unknown"),
])
async def test_uncertain_or_rejected_send_is_not_replayed(monkeypatch, body: object, outcome: str) -> None:
    from agent.channel.schemas import AdapterChannel, SendRequest, SendSegment

    post = AsyncMock(return_value=body)
    monkeypatch.setattr(ilink, "_api_post", post)
    ch = _make_started_channel(send_chunk_retry_delay_seconds=0)
    result = await ch.forward_message(SendRequest(
        adapter_key="weixin", channel=AdapterChannel(channel_id="u"), segments=[SendSegment(content="一条")],
    ))
    assert result.outcome == outcome and not result.success and not result.message_ids
    assert result.retryable is False and post.await_count == 1


@pytest.mark.parametrize("mode", ["denied", "timeout", "bad_json", "server_error", "upload_denied", "stale"])
async def test_file_and_caption_use_final_receipts(tmp_path, mode: str) -> None:
    from agent.channel.schemas import AdapterChannel, SendRequest, SendSegment

    path = tmp_path / "sample.txt"
    path.write_text("data", encoding="utf-8")
    posts: list[dict[str, Any]] = []
    uploads = 0

    def respond(req: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if req.url.path.endswith("getuploadurl"):
            return httpx.Response(200, json={
                "ret": -1 if mode == "upload_denied" else 0, "upload_full_url": "https://test.invalid/upload",
            })
        if req.url.path == "/upload":
            uploads += 1
            return httpx.Response(200, headers={"x-encrypted-param": "uploaded"})
        msg = json.loads(req.content)["msg"]
        posts.append(msg)
        if msg["item_list"][0]["type"] == ilink.ITEM_TEXT:
            return httpx.Response(200, json={"ret": "0"})
        if mode == "stale":
            return httpx.Response(200, json={"errcode": -14 if msg.get("context_token") else 0})
        if mode == "timeout":
            raise httpx.ReadTimeout("late", request=req)
        if mode == "bad_json":
            return httpx.Response(200, text="invalid")
        if mode == "server_error":
            return httpx.Response(503)
        return httpx.Response(200, json={"ret": -18, "errcode": 1001})

    ch = _make_started_channel(send_chunk_retries=0)
    ch._token_store.set(ch._account_id, "u", "context")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ch._send_session = client
        result = await ch.forward_message(SendRequest(
            adapter_key="weixin", channel=AdapterChannel(channel_id="u"),
            segments=[SendSegment(type="file", file_path=str(path), caption="说明")],
        ))
    if mode == "upload_denied":
        assert not result.success and result.outcome == "failed" and not posts and not uploads
    elif mode == "stale":
        assert result.success and uploads == 1 and len(posts) == 3
        assert posts[1]["client_id"] == posts[2]["client_id"]
        assert result.message_ids == [posts[0]["client_id"], posts[1]["client_id"]]
    else:
        assert not result.success and uploads == 1 and len(posts) == 2
        assert result.outcome == "partial" and result.retryable is False
        assert result.part_outcome == ("failed" if mode == "denied" else "unknown")
        assert result.confirmed_content == "说明" and result.message_ids == [posts[0]["client_id"]]
        assert (result.parts_completed, result.parts_total) == (1, 2)


class TestSendTextPipeline:
    async def test_late_text_chunk_failure_keeps_first_client_id(self, monkeypatch) -> None:
        from agent.channel.schemas import AdapterChannel, SendRequest, SendSegment

        ch = _make_started_channel(send_chunk_delay_seconds=0)
        monkeypatch.setattr(ch, "MAX_MESSAGE_LENGTH", 12)
        monkeypatch.setattr(ch, "stop_typing", AsyncMock())
        send = AsyncMock(side_effect=[{"ret": 0}, RuntimeError("busy")])
        monkeypatch.setattr(ilink, "send_message", send)
        result = await ch.forward_message(SendRequest(adapter_key="weixin", channel=AdapterChannel(channel_id="user1"),
                                                      segments=[SendSegment(content="sentence " * 8)]))
        assert not result.success and result.message_ids == [send.await_args_list[0].kwargs["client_id"]]

    async def test_unsupported_segment_reports_partial_delivery(self, monkeypatch):
        from agent.channel.schemas import AdapterChannel, SendRequest, SendSegment

        ch = _make_started_channel()

        monkeypatch.setattr(ch, "_send_item", AsyncMock(return_value="mid-text"))
        resp = await ch.forward_message(SendRequest(
            adapter_key="weixin",
            channel=AdapterChannel(channel_id="user1"),
            segments=[
                SendSegment(type="text", content="你好"),
                SendSegment(type="location", content="坐标"),
            ],
        ))
        assert resp.success is False
        assert "location" in (resp.error or "")
        assert resp.message_ids == ["mid-text"]
        assert resp.outcome == "partial" and resp.confirmed_content == "你好"

    async def test_missing_media_path_is_not_delivered(self):
        from agent.channel.schemas import AdapterChannel, SendRequest, SendSegment

        ch = _make_started_channel()
        resp = await ch.forward_message(SendRequest(
            adapter_key="weixin",
            channel=AdapterChannel(channel_id="user1"),
            segments=[SendSegment(type="image")],
        ))
        assert resp.success is False
        assert "image" in (resp.error or "")

    async def test_send_message_fields(self, monkeypatch):
        from agent.channel.schemas import AdapterChannel, ChannelType, SendRequest, SendSegment

        sent = []

        async def fake_send_message(session, **kwargs):
            sent.append(kwargs)
            return {"ret": 0}

        monkeypatch.setattr(ilink, "send_message", fake_send_message)
        ch = _make_started_channel(send_chunk_delay_seconds=0)
        ch._token_store.set("bot@im.bot", "user1", "ctx-1")

        resp = await ch.forward_message(SendRequest(
            adapter_key="weixin",
            channel=AdapterChannel(channel_id="user1", channel_type=ChannelType.PRIVATE),
            segments=[SendSegment(type="text", content="你好")],
        ))
        assert resp.success and resp.message_id
        assert sent[0]["to"] == "user1"
        assert sent[0]["content"] == "你好"
        assert sent[0]["context_token"] == "ctx-1"  # 回显最新 context_token

    async def test_session_expired_retries_without_token(self, monkeypatch):
        from agent.channel.schemas import AdapterChannel, ChannelType, SendRequest, SendSegment

        calls = []

        async def fake_send_message(session, **kwargs):
            calls.append(kwargs.get("context_token"))
            # 第一次带 token → -14 会话过期；去掉 token 后成功
            return {"errcode": -14} if kwargs.get("context_token") else {"ret": 0}

        monkeypatch.setattr(ilink, "send_message", fake_send_message)
        ch = _make_started_channel(send_chunk_delay_seconds=0)
        ch._token_store.set("bot@im.bot", "user1", "ctx-stale")

        resp = await ch.forward_message(SendRequest(
            adapter_key="weixin",
            channel=AdapterChannel(channel_id="user1", channel_type=ChannelType.PRIVATE),
            segments=[SendSegment(type="text", content="测试")],
        ))
        assert resp.success
        assert calls == ["ctx-stale", None]
        # token 已从 store 清除
        assert ch._token_store.get("bot@im.bot", "user1") is None

    async def test_rate_limit_circuit_breaker(self, monkeypatch):
        ch = _make_started_channel(
            send_chunk_retries=0,
            rate_limit_circuit_threshold=1,
            rate_limit_circuit_open_seconds=30.0,
        )

        async def fake_send_message(session, **kwargs):
            return {"errcode": -2, "errmsg": "freq limited"}

        monkeypatch.setattr(ilink, "send_message", fake_send_message)
        # 第一次：限频 → 熔断断开
        with pytest.raises(RuntimeError, match="限频"):
            await ch._send_item("u", "x")
        assert ch._rate_limit_cooldown_remaining() > 0
        # 熔断期间直接抛错，不再请求
        with pytest.raises(RuntimeError, match="熔断冷却"):
            await ch._send_item("u", "x")

    async def test_long_text_chunked_in_order(self, monkeypatch):
        from agent.channel.schemas import AdapterChannel, ChannelType, SendRequest, SendSegment

        sent = []

        async def fake_send_message(session, **kwargs):
            sent.append(kwargs["content"])
            return {"ret": 0}

        monkeypatch.setattr(ilink, "send_message", fake_send_message)
        ch = _make_started_channel(send_chunk_delay_seconds=0)
        long_text = "\n\n".join(f"段落{i} " + "字" * 900 for i in range(5))
        resp = await ch.forward_message(SendRequest(
            adapter_key="weixin",
            channel=AdapterChannel(channel_id="user1", channel_type=ChannelType.PRIVATE),
            segments=[SendSegment(type="text", content=long_text)],
        ))
        assert resp.success
        assert len(sent) >= 3  # 超 2000 字符被分块
        joined = "\n".join(sent)
        for i in range(5):
            assert f"段落{i}" in joined


# ======================================================================
# 入站消息处理（mock 网络，验证去重 / 策略 / context_token / 合批）
# ======================================================================

def _inbound_msg(**overrides):
    msg = {
        "from_user_id": "user1",
        "message_id": "mid-1",
        "context_token": "ctx-new",
        "item_list": [{"type": ilink.ITEM_TEXT, "text_item": {"text": "在吗"}}],
    }
    msg.update(overrides)
    return msg


class TestInboundPipeline:
    def _prepare(self, monkeypatch, **cfg):
        ch = _make_started_channel(**cfg)
        ch._poll_session = object()
        ch.config.text_batch_delay_seconds = 0.01

        dispatched = []

        async def fake_on_message(message):
            dispatched.append(message)

        async def collect(messages):
            for message in messages:
                await ch.on_message(message)

        monkeypatch.setattr(ch, "on_message", fake_on_message)
        monkeypatch.setattr(ch, "on_messages", collect)
        return ch, dispatched

    async def test_dm_text_dispatched_with_context_token(self, monkeypatch):
        ch, dispatched = self._prepare(monkeypatch)
        await ch._process_message(_inbound_msg())
        import asyncio as _aio
        await _aio.sleep(0.05)  # 等合批静默期
        assert len(dispatched) == 1
        msg = dispatched[0]
        assert msg.content == "在吗"
        assert msg.sender.user_id == "user1"
        assert msg.channel.channel_id == "user1"
        assert msg.is_to_me is True
        # 入站 context_token 已存
        assert ch._token_store.get("bot@im.bot", "user1") == "ctx-new"

    async def test_official_group_id_and_distinct_same_text(self, monkeypatch):
        ch, dispatched = self._prepare(monkeypatch, group_policy="open")
        first = _inbound_msg(group_id="group-x")
        next_message = {**first, "message_id": "mid-2"}
        receipts = await ch._stage_page([first, next_message, first])
        await asyncio.gather(*receipts)
        msg, other = dispatched
        assert [msg.message_id, other.message_id] == ["mid-1", "mid-2"]
        assert msg.channel.channel_id == "group-x" and msg.channel.channel_type.value == "group"
        assert msg.content == other.content == "在吗"
        assert ch._token_store.get("bot@im.bot", "group-x") == "ctx-new"

    async def test_group_speaker_and_quote_are_batch_boundaries(self, monkeypatch):
        ch, dispatched = self._prepare(monkeypatch, group_policy="open")
        ch.config.text_batch_delay_seconds = 10
        messages = [_inbound_msg(group_id="room", from_user_id=uid, message_id=str(i))
                    for i, uid in enumerate(("a", "b", "a", "a"))]
        messages[-1]["item_list"][0]["ref_msg"] = {"message_id": "1"}
        receipts = await ch._stage_page(messages)
        await asyncio.wait_for(asyncio.gather(*receipts), timeout=2)
        assert [msg.message_id for msg in dispatched] == ["0", "1", "2", "3"]
        assert dispatched[-1].reply_to_id == "1"

    async def test_cursor_waits_for_acceptance_and_failed_page_can_replay(self, monkeypatch):
        ch, _ = self._prepare(monkeypatch)
        saved = []
        monkeypatch.setattr("channels.weixin.adapter.save_sync_buf", lambda _, cursor: saved.append(cursor))
        sink = AsyncMock(side_effect=[RuntimeError("busy"), None])
        monkeypatch.setattr(ch, "on_message", sink)
        queue = asyncio.Queue()
        message = _inbound_msg()
        await queue.put(("next", await ch._stage_page([message])))
        with pytest.raises(RuntimeError, match="busy"):
            await ch._commit_pages(queue)
        assert not saved
        receipts = await ch._stage_page([message])
        await queue.put(("next", receipts))
        writer = asyncio.create_task(ch._commit_pages(queue))
        await asyncio.wait_for(asyncio.gather(*receipts), timeout=2)
        for _ in range(3):
            await asyncio.sleep(0)
        assert saved == ["next"] and sink.await_count == 2
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)

    async def test_self_message_skipped(self, monkeypatch):
        ch, dispatched = self._prepare(monkeypatch)
        await ch._process_message(_inbound_msg(from_user_id="bot@im.bot"))
        assert not dispatched

    async def test_dedup_by_message_id(self, monkeypatch):
        ch, dispatched = self._prepare(monkeypatch)
        await ch._process_message(_inbound_msg())
        await ch._process_message(_inbound_msg())  # 相同 message_id
        import asyncio as _aio
        await _aio.sleep(0.05)
        assert len(dispatched) == 1

    async def test_dm_policy_blocks(self, monkeypatch):
        ch, dispatched = self._prepare(monkeypatch, dm_policy="allowlist", allow_from="u9")
        await ch._process_message(_inbound_msg())
        import asyncio as _aio
        await _aio.sleep(0.05)
        assert not dispatched

    async def test_group_default_blocked(self, monkeypatch):
        ch, dispatched = self._prepare(monkeypatch)
        await ch._process_message(_inbound_msg(room_id="room@chatroom"))
        import asyncio as _aio
        await _aio.sleep(0.05)
        assert not dispatched

    async def test_text_batch_keeps_original_ids(self, monkeypatch):
        ch, dispatched = self._prepare(monkeypatch)
        await ch._process_message(_inbound_msg(message_id="m1"))
        await ch._process_message(_inbound_msg(
            message_id="m2",
            item_list=[{"type": ilink.ITEM_TEXT, "text_item": {"text": "看到了吗"}}],
        ))
        import asyncio as _aio
        await _aio.sleep(0.05)
        assert [(m.message_id, m.content) for m in dispatched] == [("m1", "在吗"), ("m2", "看到了吗")]


# ======================================================================
# WebUI 扫码登录（QrLoginManager 状态机，mock iLink API）
# ======================================================================

class TestQrLoginManager:
    async def test_close_releases_sessions_and_retains_failed_client_for_retry(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from channels.weixin.qr_login import QrLoginManager

        manager = QrLoginManager()
        closed = SimpleNamespace(is_closed=False, aclose=AsyncMock())
        failed = SimpleNamespace(is_closed=False, aclose=AsyncMock(side_effect=RuntimeError("busy")))
        manager._store.add("closed", SimpleNamespace(http_session=closed))
        manager._store.add("failed", SimpleNamespace(http_session=failed))
        with pytest.raises(RuntimeError, match="busy"):
            await manager.close()
        closed.aclose.assert_awaited_once()
        assert manager._store.get("closed") is None
        assert manager._store.get("failed") is not None
        failed.aclose.side_effect = None
        await manager.close()
        assert manager._store.items() == []

    def _make_manager(self, monkeypatch, qr_responses, status_responses):
        """qr_responses/status_responses: 依次返回的响应队列。"""
        from channels.weixin import qr_login as qr_mod

        qr_queue = list(qr_responses)
        status_queue = list(status_responses)

        async def fake_api_get(session, *, base_url, endpoint, timeout_ms):
            if "get_bot_qrcode" in endpoint:
                assert qr_queue, "get_bot_qrcode 被过多调用"
                return qr_queue.pop(0)
            assert "get_qrcode_status" in endpoint
            assert status_queue, "get_qrcode_status 被过多调用"
            return status_queue.pop(0)

        monkeypatch.setattr(qr_mod, "_api_get", fake_api_get)
        monkeypatch.setattr(qr_mod, "_qr_png_data_url", lambda data: f"data:png,{data[:8]}")
        saved = []
        monkeypatch.setattr(qr_mod, "save_weixin_account", lambda **kw: saved.append(kw))
        return qr_mod.QrLoginManager(), saved

    _QR_RESP = {"qrcode": "hex-token", "qrcode_img_content": "https://liteapp/qr"}

    async def test_full_flow(self, monkeypatch):
        mgr, saved = self._make_manager(
            monkeypatch,
            [self._QR_RESP],
            [{"status": "wait"}, {"status": "scaned"}, {
                "status": "confirmed",
                "ilink_bot_id": "bot@im.bot",
                "bot_token": "tok-1",
                "baseurl": "https://ilinkai.weixin.qq.com",
                "ilink_user_id": "user-x",
            }],
        )
        start = await mgr.start()
        assert start["session_id"]
        assert start["qr_png"].startswith("data:png,")
        assert start["qr_url"] == "https://liteapp/qr"

        sid = start["session_id"]
        assert (await mgr.poll(sid))["status"] == "wait"
        assert (await mgr.poll(sid))["status"] == "scaned"
        result = await mgr.poll(sid)
        assert result["status"] == "confirmed"
        assert result["account_id"] == "bot@im.bot"
        assert result["credential"]["token"] == "tok-1"
        # 凭据已落盘
        assert saved and saved[0]["token"] == "tok-1"
        # 重复轮询保持 confirmed
        assert (await mgr.poll(sid))["status"] == "confirmed"

    async def test_expired_auto_refresh(self, monkeypatch):
        mgr, _ = self._make_manager(
            monkeypatch,
            [self._QR_RESP, {"qrcode": "hex-2", "qrcode_img_content": "https://liteapp/qr2"}],
            [{"status": "expired"}],
        )
        start = await mgr.start()
        result = await mgr.poll(start["session_id"])
        assert result["status"] == "wait"
        assert result["refreshed"] is True
        assert result["qr_url"] == "https://liteapp/qr2"

    async def test_refresh_limit_exceeded(self, monkeypatch):
        mgr, _ = self._make_manager(
            monkeypatch,
            [self._QR_RESP] * 4,
            [{"status": "expired"}] * 4,
        )
        start = await mgr.start()
        sid = start["session_id"]
        for _ in range(3):
            assert (await mgr.poll(sid))["status"] == "wait"
        assert (await mgr.poll(sid))["status"] == "error"

    async def test_redirect_host(self, monkeypatch):
        mgr, _ = self._make_manager(
            monkeypatch,
            [self._QR_RESP],
            [{"status": "scaned_but_redirect", "redirect_host": "sz.weixin.qq.com"}],
        )
        start = await mgr.start()
        session = mgr._store.get(start["session_id"])
        await mgr.poll(start["session_id"])
        assert session.current_base_url == "https://sz.weixin.qq.com"

    async def test_unknown_session(self):
        from channels.weixin.qr_login import QrLoginManager

        mgr = QrLoginManager()
        result = await mgr.poll("nonexistent")
        assert result["status"] == "error"

    async def test_confirmed_incomplete_credential(self, monkeypatch):
        mgr, _ = self._make_manager(
            monkeypatch,
            [self._QR_RESP],
            [{"status": "confirmed", "ilink_bot_id": "", "bot_token": ""}],
        )
        start = await mgr.start()
        result = await mgr.poll(start["session_id"])
        assert result["status"] == "error"


# ======================================================================
# WebUI 路由挂载
# ======================================================================

class TestChannelRouterMount:
    def test_weixin_build_router(self):
        from channels.weixin.adapter import build_router

        router = build_router()
        paths = {r.path for r in router.routes}
        assert "/qr/start" in paths
        assert "/qr/{session_id}/status" in paths

    def test_channel_get_router_hook(self):
        from channels.weixin.adapter import WeixinChannel

        ch = WeixinChannel()
        assert ch.get_router() is not None
