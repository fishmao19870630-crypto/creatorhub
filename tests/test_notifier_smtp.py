"""SMTP 离线测试，不连接真实邮件服务。"""
import asyncio
import smtplib
import ssl
from unittest.mock import MagicMock

import pytest

from app.notifier import CHANNEL_TYPES, send_one
from app.notifier import smtp as module


@pytest.fixture
def config():
    return {"host": "smtp.example.test", "port": 465, "security": "ssl",
            "username": "sender@example.test", "password": "test-secret",
            "from": "sender@example.test", "to": "receiver@example.test"}


@pytest.fixture(autouse=True)
def transports(monkeypatch):
    client = MagicMock()
    client.__enter__.return_value = client
    client.send_message.return_value = {}
    implicit = MagicMock(return_value=client)
    explicit = MagicMock(return_value=client)
    monkeypatch.setattr(module.smtplib, "SMTP_SSL", implicit)
    monkeypatch.setattr(module.smtplib, "SMTP", explicit)
    return client, implicit, explicit


def test_smtp_credentials_remain_write_only(config):
    from app.notification_config import MASK, merge_config, redact_config

    config.update(event_human=True, event_publish=True, event_interactions=False,
                  interaction_comments=False)
    public = redact_config("smtp", config)
    assert public["password"] == MASK
    assert public["username"] == MASK
    assert public["from"] == MASK
    assert public["event_human"] is True
    assert public["event_interactions"] is False
    assert public["interaction_comments"] is False
    merged = merge_config(config, {"event_interactions": True, "password": MASK})
    assert merged["password"] == config["password"]
    assert merged["event_interactions"] is True
    assert merge_config(config, {"password": ""})["password"] == ""


def test_ssl_sender_registered_and_uses_checked_tls(config, transports):
    client, implicit, explicit = transports
    ok, detail = asyncio.run(send_one("smtp", config, "测试标题", "测试正文"))
    assert "smtp" in CHANNEL_TYPES and ok
    assert "不代表最终投递成功" in detail
    assert implicit.call_args.kwargs["timeout"] == 20
    context = implicit.call_args.kwargs["context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    explicit.assert_not_called()
    client.starttls.assert_not_called()
    client.login.assert_called_once_with(config["username"], config["password"])
    message = client.send_message.call_args.args[0]
    assert message["Subject"] == "测试标题"
    assert "测试正文" in message.get_content()


def test_starttls_precedes_authentication(config, transports):
    client, implicit, explicit = transports
    config.update(security="starttls", port=587, timeout=11)
    assert asyncio.run(module.send_smtp(config, "标题", "正文"))[0]
    implicit.assert_not_called()
    assert explicit.call_args.kwargs["timeout"] == 11
    calls = [call[0] for call in client.method_calls]
    assert calls.index("starttls") < calls.index("login") < calls.index("send_message")
    assert calls.count("ehlo") == 2


@pytest.mark.parametrize("value", ["", "not-email", "bad@example.test\r\nBcc: x@example.test",
                                   ["good@example.test", "bad"], None])
def test_invalid_recipients_never_connect(config, transports, value):
    config["to"] = value
    assert not asyncio.run(module.send_smtp(config, "标题", "正文"))[0]
    transports[1].assert_not_called()
    transports[2].assert_not_called()


def test_multiple_recipients_and_explicit_envelope(config, transports):
    config["to"] = "one@example.test, two@example.test,one@example.test"
    assert asyncio.run(module.send_smtp(config, "标题", "正文"))[0]
    assert transports[0].send_message.call_args.kwargs["to_addrs"] == [
        "one@example.test", "two@example.test"]


@pytest.mark.parametrize("exception", [
    smtplib.SMTPAuthenticationError(535, b"secret-from-external-file"),
    smtplib.SMTPRecipientsRefused({"private@example.test": (550, b"secret-from-external-file")}),
    smtplib.SMTPNotSupportedError("secret-from-external-file"),
    RuntimeError("secret-from-external-file private@example.test"),
    ssl.SSLError("secret-from-external-file"),
])
def test_failures_never_echo_external_credentials(config, transports, exception):
    transports[0].login.side_effect = exception
    ok, detail = asyncio.run(send_one("smtp", config, "标题", "正文"))
    assert not ok
    assert "secret-from-external-file" not in detail
    assert "private@example.test" not in detail


def test_reference_file_and_password_env(tmp_path, monkeypatch, transports):
    path = tmp_path / "source.env"
    path.write_text("SMTP_HOST=smtp.example.test\nSMTP_PORT=465\nSMTP_SECURE=true\n"
                    "SMTP_USER=sender@example.test\nSMTP_FROM=sender@example.test\n"
                    "SMTP_PASSWORD='file-secret' # 注释\nUNRELATED_KEY=ignored\n",
                    encoding="utf-8")
    config = {"source_env_file": str(path), "to": ["receiver@example.test"]}
    assert asyncio.run(module.send_smtp(config, "标题", "正文"))[0]
    transports[0].login.assert_called_with("sender@example.test", "file-secret")
    assert "password" not in config
    monkeypatch.setenv("TEST_SMTP_PASSWORD", "environment-secret")
    config["password_env"] = "TEST_SMTP_PASSWORD"
    assert asyncio.run(module.send_smtp(config, "标题", "正文"))[0]
    transports[0].login.assert_called_with("sender@example.test", "environment-secret")
    monkeypatch.delenv("TEST_SMTP_PASSWORD")
    assert not asyncio.run(module.send_smtp(config, "标题", "正文"))[0]


def test_missing_reference_file_is_redacted(config):
    config["source_env_file"] = "missing-private-file.env"
    ok, detail = asyncio.run(module.send_smtp(config, "标题", "正文"))
    assert not ok and "missing-private-file" not in detail


@pytest.mark.parametrize("change", [{"security": "plain"}, {"timeout": float("nan")},
                                     {"timeout": 0}, {"port": 70000},
                                     {"password": ""}, {"from": "bad\n@example.test"}])
def test_invalid_config_does_not_connect(config, transports, change):
    config.update(change)
    assert not asyncio.run(module.send_smtp(config, "标题", "正文"))[0]
    transports[1].assert_not_called()
    transports[2].assert_not_called()


def test_partial_recipient_rejection_is_failure(config, transports):
    transports[0].send_message.return_value = {"private@example.test": (550, b"secret")}
    ok, detail = asyncio.run(module.send_smtp(config, "标题", "正文"))
    assert not ok and "private@example.test" not in detail and "secret" not in detail


@pytest.mark.parametrize("use_username", [False, True])
def test_self_recipient_resolves_only_at_send_time(config, transports, use_username):
    config["to"] = "self"
    if use_username:
        config.pop("from")
    assert asyncio.run(module.send_smtp(config, "标题", "正文"))[0]
    call = transports[0].send_message.call_args
    assert call.kwargs["to_addrs"] == ["sender@example.test"]
    assert call.kwargs["from_addr"] == "sender@example.test"
    assert config["to"] == "self"


def test_sender_runs_outside_event_loop_thread(config, monkeypatch):
    import threading
    loop_thread = threading.get_ident()
    threads = []

    def send(*args):
        threads.append(threading.get_ident())
        return True, "完成"

    monkeypatch.setattr(module, "_send_sync", send)
    assert asyncio.run(module.send_smtp(config, "标题", "正文"))[0]
    assert threads and threads[0] != loop_thread
