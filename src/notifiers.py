from __future__ import annotations

import base64
from dataclasses import dataclass
from email.message import EmailMessage
import hashlib
import hmac
import json
import os
import re
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


@dataclass(frozen=True)
class NotificationPayload:
    title: str
    plain_text: str
    markdown_text: str
    url: str = ""
    is_test: bool = False
    is_alert: bool = False
    is_high_priority: bool = False


@dataclass(frozen=True)
class DeliveryResult:
    channel: str
    success: bool
    detail: str


class NotifierError(RuntimeError):
    """Raised when a notification channel returns an error."""


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: int = 15) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return {"http_status": resp.status}
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {"raw": parsed}
            except json.JSONDecodeError:
                return {"http_status": resp.status, "raw": raw[:300]}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise NotifierError(f"HTTP {exc.code}: {err_body}") from exc
    except urllib.error.URLError as exc:
        raise NotifierError(f"网络错误: {exc}") from exc


def compute_feishu_sign(secret: str, timestamp: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def compute_dingtalk_sign(secret: str, timestamp_ms: str) -> str:
    string_to_sign = f"{timestamp_ms}\n{secret}"
    digest = hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    return urllib.parse.quote_plus(base64.b64encode(digest).decode("utf-8"))


class BaseNotifier:
    name: str = "base"

    def send(self, payload: NotificationPayload) -> str:
        raise NotImplementedError


def normalize_bark_url(raw_url: str) -> str:
    """Normalize Bark URL so copied example URLs like .../KEY/title/body?... work cleanly."""
    cleaned = raw_url.strip()
    match = re.search(r"https?://[^\s'\"<>]+", cleaned)
    if match:
        cleaned = match.group(0)

    parsed = urllib.parse.urlparse(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return cleaned.rstrip("/")

    segments = [seg for seg in parsed.path.split("/") if seg]
    if parsed.netloc.lower() == "api.day.app" and segments:
        segments = segments[:1]
    elif len(segments) >= 3 and segments[-2:] == ["title", "body"]:
        segments = segments[:-2]
    elif len(segments) >= 2 and segments[-1] in ("body", "这里改成你自己的推送内容"):
        segments = segments[:-1]

    path = "/" + "/".join(segments) if segments else ""
    return f"{parsed.scheme}://{parsed.netloc}{path}"


class BarkNotifier(BaseNotifier):
    name = "Bark"

    def __init__(
        self,
        bark_url: str,
        sound: str = "alarm",
        level: str = "timeSensitive",
        group: str = "电影排片监控",
        icon: str = "",
        call: bool = False,
    ) -> None:
        self.bark_url = normalize_bark_url(bark_url)
        self.sound = sound.strip()
        self.level = level.strip()
        self.group = group.strip()
        self.icon = icon.strip()
        self.call = call

    def send(self, payload: NotificationPayload) -> str:
        body: dict[str, Any] = {
            "title": payload.title,
            "body": payload.plain_text,
            "group": self.group,
        }
        if self.sound:
            body["sound"] = self.sound
        if self.level:
            body["level"] = self.level
        if self.call and not payload.is_test:
            body["call"] = "1"
        if payload.url:
            body["url"] = payload.url
        if self.icon:
            body["icon"] = self.icon

        resp = _post_json(self.bark_url, body)
        code = resp.get("code")
        if code not in (None, 200):
            raise NotifierError(f"Bark 返回异常: {resp}")
        return f"code={code or 200}"


class FeishuNotifier(BaseNotifier):
    name = "飞书机器人"

    def __init__(self, webhook_url: str, secret: str = "") -> None:
        self.webhook_url = webhook_url.strip()
        self.secret = secret.strip()

    def send(self, payload: NotificationPayload) -> str:
        template = (
            "blue"
            if payload.is_test
            else ("red" if (payload.is_alert or payload.is_high_priority) else "green")
        )
        elements: list[dict[str, Any]] = [
            {
                "tag": "markdown",
                "content": payload.markdown_text,
            }
        ]
        if payload.url:
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "🎟️ 立即前往猫眼购票"},
                            "type": "primary",
                            "url": payload.url,
                        }
                    ],
                }
            )

        body: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": payload.title},
                    "template": template,
                },
                "elements": elements,
            },
        }
        if self.secret:
            ts = str(int(time.time()))
            body["timestamp"] = ts
            body["sign"] = compute_feishu_sign(self.secret, ts)

        resp = _post_json(self.webhook_url, body)
        code = resp.get("code", resp.get("StatusCode", 0))
        if code != 0:
            raise NotifierError(f"飞书返回异常: {resp}")
        return "ok"


class WeComNotifier(BaseNotifier):
    name = "企业微信机器人"

    def __init__(self, webhook_url: str) -> None:
        self.webhook_url = webhook_url.strip()

    def send(self, payload: NotificationPayload) -> str:
        content = f"### {payload.title}\n{payload.markdown_text}"
        if payload.url and payload.url not in content:
            content += f"\n\n[🎟️ 点击前往猫眼购票]({payload.url})"
        body = {
            "msgtype": "markdown",
            "markdown": {"content": content},
        }
        resp = _post_json(self.webhook_url, body)
        if resp.get("errcode", 0) != 0:
            raise NotifierError(f"企业微信返回异常: {resp}")
        return "ok"


class DingTalkNotifier(BaseNotifier):
    name = "钉钉机器人"

    def __init__(self, webhook_url: str, secret: str = "") -> None:
        self.webhook_url = webhook_url.strip()
        self.secret = secret.strip()

    def send(self, payload: NotificationPayload) -> str:
        url = self.webhook_url
        if self.secret:
            ts_ms = str(int(time.time() * 1000))
            sign = compute_dingtalk_sign(self.secret, ts_ms)
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}timestamp={ts_ms}&sign={sign}"

        text = f"### {payload.title}\n\n{payload.markdown_text}"
        body = {
            "msgtype": "markdown",
            "markdown": {
                "title": payload.title,
                "text": text,
            },
        }
        resp = _post_json(url, body)
        if resp.get("errcode", 0) != 0:
            raise NotifierError(f"钉钉返回异常: {resp}")
        return "ok"


class ServerChanNotifier(BaseNotifier):
    name = "Server酱"

    def __init__(self, send_key: str) -> None:
        self.send_key = send_key.strip()

    def _endpoint(self) -> str:
        match = re.match(r"^sctp(\d+)t", self.send_key)
        if match:
            uid = match.group(1)
            return f"https://{uid}.push.ft07.com/send/{self.send_key}.send"
        return f"https://sctapi.ftqq.com/{self.send_key}.send"

    def send(self, payload: NotificationPayload) -> str:
        body = {
            "title": payload.title[:100],
            "desp": payload.markdown_text,
        }
        resp = _post_json(self._endpoint(), body)
        code = resp.get("code", 0)
        if code != 0:
            raise NotifierError(f"Server酱返回异常: {resp}")
        return "ok"


class PushPlusNotifier(BaseNotifier):
    name = "PushPlus"

    def __init__(self, token: str) -> None:
        self.token = token.strip()

    def send(self, payload: NotificationPayload) -> str:
        body = {
            "token": self.token,
            "title": payload.title,
            "content": payload.markdown_text,
            "template": "markdown",
        }
        resp = _post_json("https://www.pushplus.plus/send", body)
        if resp.get("code") != 200:
            raise NotifierError(f"PushPlus 返回异常: {resp}")
        return "ok"


class NtfyNotifier(BaseNotifier):
    name = "Ntfy"

    def __init__(self, topic_url: str, token: str = "") -> None:
        self.topic_url = topic_url.strip().rstrip("/")
        self.token = token.strip()

    def send(self, payload: NotificationPayload) -> str:
        parsed = urllib.parse.urlparse(self.topic_url)
        topic = parsed.path.lstrip("/")
        if not parsed.scheme or not parsed.netloc or not topic:
            raise NotifierError(f"无效的 NTFY_TOPIC_URL: {self.topic_url}")
        server_root = f"{parsed.scheme}://{parsed.netloc}/"
        body: dict[str, Any] = {
            "topic": topic,
            "title": payload.title,
            "message": payload.plain_text,
            "priority": 3 if payload.is_test else (5 if payload.is_high_priority else 4),
            "tags": ["dart", "clapper"] if payload.is_high_priority else ["clapper"],
        }
        if payload.url:
            body["click"] = payload.url

        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        _post_json(server_root, body, headers=headers)
        return "ok"


class SmtpEmailNotifier(BaseNotifier):
    name = "SMTP邮件"

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        to_addrs: list[str],
        from_addr: str = "",
    ) -> None:
        self.host = host.strip()
        self.port = port
        self.user = user.strip()
        self.password = password
        self.to_addrs = [addr.strip() for addr in to_addrs if addr.strip()]
        self.from_addr = (from_addr or user).strip()

    def send(self, payload: NotificationPayload) -> str:
        msg = EmailMessage()
        msg["Subject"] = payload.title
        msg["From"] = self.from_addr
        msg["To"] = ", ".join(self.to_addrs)
        msg.set_content(payload.plain_text)

        if self.port == 465:
            with smtplib.SMTP_SSL(self.host, self.port, timeout=15) as server:
                server.login(self.user, self.password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(self.host, self.port, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.login(self.user, self.password)
                server.send_message(msg)
        return f"sent to {len(self.to_addrs)} recipient(s)"


def build_notifiers_from_env(env: dict[str, str] | None = None) -> list[BaseNotifier]:
    source = os.environ if env is None else env
    notifiers: list[BaseNotifier] = []

    bark_url = source.get("BARK_URL", "").strip()
    if bark_url:
        bark_call = source.get("BARK_CALL", "").strip().lower() in ("1", "true", "yes", "on")
        notifiers.append(
            BarkNotifier(
                bark_url=bark_url,
                sound=source.get("BARK_SOUND", "alarm"),
                level=source.get("BARK_LEVEL", "timeSensitive"),
                group=source.get("BARK_GROUP", "电影排片监控"),
                icon=source.get("BARK_ICON", ""),
                call=bark_call,
            )
        )

    feishu_webhook = source.get("FEISHU_WEBHOOK", "").strip()
    if feishu_webhook:
        notifiers.append(
            FeishuNotifier(
                webhook_url=feishu_webhook,
                secret=source.get("FEISHU_SECRET", ""),
            )
        )

    wecom_webhook = source.get("WECOM_WEBHOOK", "").strip()
    if wecom_webhook:
        notifiers.append(WeComNotifier(webhook_url=wecom_webhook))

    dingtalk_webhook = source.get("DINGTALK_WEBHOOK", "").strip()
    if dingtalk_webhook:
        notifiers.append(
            DingTalkNotifier(
                webhook_url=dingtalk_webhook,
                secret=source.get("DINGTALK_SECRET", ""),
            )
        )

    serverchan_key = source.get("SERVERCHAN_KEY", "").strip()
    if serverchan_key:
        notifiers.append(ServerChanNotifier(send_key=serverchan_key))

    pushplus_token = source.get("PUSHPLUS_TOKEN", "").strip()
    if pushplus_token:
        notifiers.append(PushPlusNotifier(token=pushplus_token))

    ntfy_url = source.get("NTFY_TOPIC_URL", "").strip()
    if ntfy_url:
        notifiers.append(
            NtfyNotifier(
                topic_url=ntfy_url,
                token=source.get("NTFY_TOKEN", ""),
            )
        )

    smtp_host = source.get("SMTP_HOST", "").strip()
    smtp_user = source.get("SMTP_USER", "").strip()
    smtp_pass = source.get("SMTP_PASS", "").strip()
    email_to = source.get("EMAIL_TO", "").strip()
    if smtp_host and smtp_user and smtp_pass and email_to:
        notifiers.append(
            SmtpEmailNotifier(
                host=smtp_host,
                port=int(source.get("SMTP_PORT", "465") or "465"),
                user=smtp_user,
                password=smtp_pass,
                to_addrs=[x for x in re.split(r"[,;\s]+", email_to) if x],
                from_addr=source.get("SMTP_FROM", ""),
            )
        )

    return notifiers


def dispatch_notifications(
    notifiers: list[BaseNotifier],
    payload: NotificationPayload,
) -> list[DeliveryResult]:
    results: list[DeliveryResult] = []
    for notifier in notifiers:
        try:
            detail = notifier.send(payload)
            results.append(DeliveryResult(channel=notifier.name, success=True, detail=detail))
        except Exception as exc:
            results.append(DeliveryResult(channel=notifier.name, success=False, detail=str(exc)))
    return results
