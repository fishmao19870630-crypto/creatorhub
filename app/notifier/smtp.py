"""SMTP 通知；凭证仅在后端解析，发送失败不回显服务端原文。"""
from __future__ import annotations

import asyncio
import math
import os
from pathlib import Path
import re
import smtplib
import ssl
from email.message import EmailMessage


_ENV_FIELDS = {
    "SMTP_HOST": "host", "SMTP_PORT": "port", "SMTP_USER": "username",
    "SMTP_PASSWORD": "password", "SMTP_FROM": "from", "SMTP_TO": "to",
    "SMTP_SECURE": "secure",
}
_ADDRESS = re.compile(r"^[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+$")


def _load_config(config: dict) -> dict:
    resolved = {}
    path = config.get("source_env_file") or config.get("env_file")
    if path:
        # 不执行 shell、不展开变量，仅读取白名单字段；避免引用文件中的其它秘钥。
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, sep, value = line.partition("=")
            target = _ENV_FIELDS.get(key.strip())
            if not sep or not target:
                continue
            value = value.strip()
            if value[:1] in {"'", '"'}:
                quote = value[0]
                end = value.find(quote, 1)
                if end < 0 or (value[end + 1:].strip() and
                               not value[end + 1:].lstrip().startswith("#")):
                    raise ValueError("无效的引用配置")
                value = value[1:end]
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
            resolved[target] = value
    resolved.update(config)
    if config.get("password_env"):
        resolved["password"] = os.environ.get(str(config["password_env"]), "")
        if not resolved["password"]:
            raise ValueError("缺少密码环境变量")
    return resolved


def _addresses(value) -> list[str]:
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = value
    else:
        raise ValueError("无效邮箱")
    result = []
    for item in parts:
        if not isinstance(item, str) or "\r" in item or "\n" in item:
            raise ValueError("无效邮箱")
        address = item.strip()
        if not _ADDRESS.fullmatch(address):
            raise ValueError("无效邮箱")
        if address not in result:
            result.append(address)
    if not result:
        raise ValueError("缺少邮箱")
    return result


def _send_sync(config: dict, title: str, text: str) -> tuple[bool, str]:
    try:
        cfg = _load_config(config)
        host = str(cfg.get("host") or "").strip()
        if not host or any(c.isspace() for c in host) or "://" in host:
            raise ValueError("无效服务器")
        mode = str(cfg.get("security") or "").lower().strip()
        if not mode:
            secure = cfg.get("secure", True)
            if isinstance(secure, bool):
                mode = "ssl" if secure else "starttls"
            elif str(secure).lower() in {"true", "false"}:
                mode = "ssl" if str(secure).lower() == "true" else "starttls"
            else:
                raise ValueError("无效传输模式")
        if mode not in {"ssl", "starttls"}:
            raise ValueError("不支持明文传输")
        port = int(cfg.get("port") or (465 if mode == "ssl" else 587))
        timeout = float(cfg.get("timeout", 20))
        if not 1 <= port <= 65535 or not math.isfinite(timeout) or not 1 <= timeout <= 120:
            raise ValueError("无效端口或超时")
        sender = _addresses(cfg.get("from") or cfg.get("username"))
        recipient_value = cfg.get("to")
        if isinstance(recipient_value, str) and recipient_value.strip().lower() == "self":
            recipient_value = sender[0]
        recipients = _addresses(recipient_value)
        if len(sender) != 1:
            raise ValueError("发件人必须唯一")
        username = str(cfg.get("username") or "")
        password = str(cfg.get("password") or "")
        if bool(username) != bool(password):
            raise ValueError("认证配置不完整")
        message = EmailMessage()
        message["From"] = sender[0]
        message["To"] = ", ".join(recipients)
        message["Subject"] = title
        message.set_content(text)
        context = ssl.create_default_context()
        if mode == "ssl":
            client = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
        else:
            client = smtplib.SMTP(host, port, timeout=timeout)
        with client as smtp:
            if mode == "starttls":
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
            if username:
                smtp.login(username, password)
            refused = smtp.send_message(message, from_addr=sender[0], to_addrs=recipients)
            if refused:
                return False, "SMTP 部分收件人未被接受，请核对通知配置"
        return True, "SMTP 服务器已接受邮件（不代表最终投递成功）"
    except smtplib.SMTPAuthenticationError:
        return False, "SMTP 认证失败，请检查认证配置"
    except smtplib.SMTPRecipientsRefused:
        return False, "SMTP 收件人被拒绝，请检查收件配置"
    except ssl.SSLError:
        return False, "SMTP TLS 安全连接失败"
    except (TimeoutError, OSError):
        return False, "SMTP 连接或引用配置读取失败，请检查服务和配置"
    except (ValueError, TypeError, OverflowError):
        return False, "SMTP 配置无效，请检查地址、端口、传输模式和认证配置"
    except Exception:
        # 认证响应及异常中可能包含源文件内的秘密，不能传给通用 repr(e) 分支。
        return False, "SMTP 发送失败，请检查服务和通知配置"


async def send_smtp(config: dict, title: str, text: str) -> tuple[bool, str]:
    try:
        return await asyncio.to_thread(_send_sync, config, title, text)
    except Exception:
        return False, "SMTP 发送失败，请检查服务和通知配置"
