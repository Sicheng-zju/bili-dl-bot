#!/usr/bin/env python3
"""Bilibili download bot with switchable Telegram / DingTalk / Feishu adapters."""

import argparse
import asyncio
import configparser
import importlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from http.cookiejar import MozillaCookieJar
from pathlib import Path
import platform as py_platform
import re
import shutil
import signal
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Optional, Tuple, cast

import requests
import yt_dlp
from requests.cookies import create_cookie
from yt_dlp.utils import DownloadError


INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]+')
BILI_URL_PATTERN = re.compile(
    r'(https?://(?:www\.)?(?:b23\.tv|bilibili\.com)[^\s<>)\]"\']+)',
    re.IGNORECASE,
)
BV_PATTERN = re.compile(r'(BV[0-9A-Za-z]{10})')
AV_PATTERN = re.compile(r'(av\d+)', re.IGNORECASE)


@dataclass
class PlatformMessage:
    user_id: str
    chat_id: str
    text: str


@dataclass
class DownloadTask:
    url: str
    user_id: str
    chat_id: str
    hinted_video_id: Optional[str] = None


@dataclass
class AppConfig:
    platform: str
    poll_interval: int
    download_path: Path
    queue_maxlen: int
    bilibili_credential_file: Path
    generated_cookie_file: Path
    cookie_file: str
    cookies_from_browser: str
    telegram_token: str
    telegram_allowed_user_id: str
    dingtalk_app_key: str
    dingtalk_app_secret: str
    dingtalk_allowed_user_id: str
    dingtalk_notify_webhook: str
    feishu_app_id: str
    feishu_app_secret: str
    feishu_allowed_open_id: str


def setup_logging(log_path: Path) -> logging.Logger:
    logger = logging.getLogger("bili_dl_bot")
    logger.setLevel(logging.INFO)

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(threadName)s - %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    logger.handlers.clear()
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger


def load_config(config_path: Path, script_dir: Path) -> AppConfig:
    parser = configparser.ConfigParser()
    if not config_path.exists():
        raise FileNotFoundError(
            "config.ini not found. Please copy config.ini.example to config.ini first."
        )

    parser.read(config_path, encoding="utf-8")

    if "common" not in parser:
        raise ValueError("[common] section is required in config.ini")

    common = parser["common"]
    platform_name = common.get("platform", "telegram").strip().lower()
    poll_interval = common.getint("poll_interval", fallback=1800)
    queue_maxlen = common.getint("queue_maxlen", fallback=1000)
    bilibili_credential_file = common.get(
        "bilibili_credential_file", str(script_dir / "bilibili_credentials.json")
    ).strip()
    cookie_file = common.get("cookie_file", "").strip()
    cookies_from_browser = common.get("cookies_from_browser", "").strip()

    default_download = script_dir / "downloads"
    download_path_raw = common.get("download_path", str(default_download)).strip()
    download_path = Path(download_path_raw).expanduser().resolve()

    telegram = parser["telegram"] if "telegram" in parser else {}
    dingtalk = parser["dingtalk"] if "dingtalk" in parser else {}
    feishu = parser["feishu"] if "feishu" in parser else {}

    return AppConfig(
        platform=platform_name,
        poll_interval=max(1, poll_interval),
        download_path=download_path,
        queue_maxlen=max(1, queue_maxlen),
        bilibili_credential_file=Path(bilibili_credential_file).expanduser().resolve(),
        generated_cookie_file=(script_dir / "bilibili_runtime_cookies.txt").resolve(),
        cookie_file=str(Path(cookie_file).expanduser().resolve()) if cookie_file else "",
        cookies_from_browser=cookies_from_browser,
        telegram_token=(telegram.get("token", "") if telegram else "").strip(),
        telegram_allowed_user_id=(
            telegram.get("allowed_user_id", "") if telegram else ""
        ).strip(),
        dingtalk_app_key=(dingtalk.get("app_key", "") if dingtalk else "").strip(),
        dingtalk_app_secret=(
            dingtalk.get("app_secret", "") if dingtalk else ""
        ).strip(),
        dingtalk_allowed_user_id=(
            dingtalk.get("allowed_user_id", "") if dingtalk else ""
        ).strip(),
        dingtalk_notify_webhook=(
            dingtalk.get("notify_webhook", "") if dingtalk else ""
        ).strip(),
        feishu_app_id=(feishu.get("app_id", "") if feishu else "").strip(),
        feishu_app_secret=(
            feishu.get("app_secret", "") if feishu else ""
        ).strip(),
        feishu_allowed_open_id=(
            feishu.get("allowed_open_id", "") if feishu else ""
        ).strip(),
    )


def sanitize_title(raw_title: str, fallback_id: str) -> str:
    title = (raw_title or "").strip()
    title = INVALID_FILENAME_CHARS.sub("_", title)
    title = re.sub(r"\s+", " ", title).strip(" .")
    if not title:
        return fallback_id
    return title


def extract_bili_links(text: str) -> List[str]:
    if not text:
        return []

    links = []
    for match in BILI_URL_PATTERN.findall(text):
        cleaned = match.rstrip(".,;!?)]}\"'，。；！？）】")
        links.append(cleaned)

    # Keep order and remove duplicates
    seen = set()
    ordered = []
    for link in links:
        if link not in seen:
            seen.add(link)
            ordered.append(link)
    return ordered


def extract_video_id_from_text(text: str) -> Optional[str]:
    bv = BV_PATTERN.search(text)
    if bv:
        return bv.group(1)

    av = AV_PATTERN.search(text)
    if av:
        return av.group(1).upper()

    return None


def resolve_video_id(url: str, session: requests.Session) -> Optional[str]:
    direct = extract_video_id_from_text(url)
    if direct:
        return direct

    try:
        resp = session.get(url, allow_redirects=True, timeout=15)
        final_url = resp.url
        return extract_video_id_from_text(final_url)
    except requests.RequestException:
        return None


def sleep_with_stop(stop_event: threading.Event, seconds: int) -> None:
    end_at = time.time() + seconds
    while not stop_event.is_set() and time.time() < end_at:
        time.sleep(1)


def check_dependencies(logger: logging.Logger) -> None:
    os_name = py_platform.system()
    logger.info("Detected OS: %s", os_name)

    if shutil.which("ffmpeg") is None:
        logger.warning("ffmpeg not found in PATH. Downloads may fail when merging streams.")

    if shutil.which("yt-dlp") is None:
        logger.info(
            "yt-dlp executable not found in PATH; using Python package yt-dlp instead."
        )


def parse_cookies_from_browser(raw_value: str) -> Optional[Tuple[str, ...]]:
    if not raw_value:
        return None

    parts = tuple(part.strip() for part in raw_value.split(":") if part.strip())
    return parts or None


def load_bilibili_credentials(credential_path: Path) -> Dict[str, Any]:
    if not credential_path.exists():
        return {}

    try:
        data = json.loads(credential_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    cookies = data.get("cookies")
    if not isinstance(cookies, dict):
        return {}
    return {str(key): str(value) for key, value in cookies.items() if value is not None}


def save_bilibili_credentials(credential_path: Path, cookies: Dict[str, str]) -> None:
    credential_path.write_text(
        json.dumps(
            {
                "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "cookies": cookies,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def write_bilibili_cookiejar(cookie_file: Path, cookies: Dict[str, str]) -> None:
    cookie_file.parent.mkdir(parents=True, exist_ok=True)
    jar = MozillaCookieJar(str(cookie_file))
    expires_at = int(time.time()) + 180 * 24 * 60 * 60
    secure_names = {"SESSDATA"}

    for name, value in cookies.items():
        jar.set_cookie(
            create_cookie(
                domain=".bilibili.com",
                name=name,
                value=value,
                path="/",
                secure=name in secure_names,
                expires=expires_at,
            )
        )

    jar.save(ignore_discard=True, ignore_expires=True)


def sync_generated_cookie_file(config: AppConfig, logger: Optional[logging.Logger] = None) -> str:
    credentials = load_bilibili_credentials(config.bilibili_credential_file)
    if not credentials:
        return ""

    required = {"SESSDATA", "bili_jct", "DedeUserID"}
    if not required.issubset(credentials):
        if logger:
            logger.warning("Bilibili credential file is missing required cookies: %s", required)
        return ""

    write_bilibili_cookiejar(config.generated_cookie_file, credentials)
    return str(config.generated_cookie_file)


async def run_bilibili_qr_login(config: AppConfig, logger: logging.Logger) -> int:
    try:
        login_v2 = importlib.import_module("bilibili_api.login_v2")
    except ImportError as exc:
        logger.error("Missing bilibili-api-python dependency. Run pip install -r requirements.txt")
        raise RuntimeError("缺少 bilibili-api-python 依赖，请先安装 requirements.txt") from exc

    qr_login = login_v2.QrCodeLogin(platform=login_v2.QrCodeLoginChannel.WEB)
    await qr_login.generate_qrcode()

    print("请使用哔哩哔哩 App 扫描下方终端二维码登录：")
    print(qr_login.get_qrcode_terminal())
    print("扫码后请在手机上确认登录，终端会自动轮询状态。")

    while not qr_login.has_done():
        event = await qr_login.check_state()
        if event == login_v2.QrCodeLoginEvents.SCAN:
            logger.info("等待扫码...")
        elif event == login_v2.QrCodeLoginEvents.CONF:
            logger.info("已扫码，等待手机确认...")
        elif event == login_v2.QrCodeLoginEvents.TIMEOUT:
            logger.error("二维码已过期，请重新执行 bilibili-login")
            return 1
        await asyncio.sleep(2)

    credential = qr_login.get_credential()
    cookies = credential.get_cookies()
    normalized = {str(k): str(v) for k, v in cookies.items() if v is not None}
    save_bilibili_credentials(config.bilibili_credential_file, normalized)
    write_bilibili_cookiejar(config.generated_cookie_file, normalized)

    logger.info("Bilibili login succeeded. Credential saved to %s", config.bilibili_credential_file)
    logger.info("Runtime cookie file generated at %s", config.generated_cookie_file)
    print(f"登录成功，凭证已保存到: {config.bilibili_credential_file}")
    print(f"运行时 Cookie 文件已生成: {config.generated_cookie_file}")
    return 0


def build_ydl_base_opts(config: AppConfig) -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "http_headers": {
            "Referer": "https://www.bilibili.com/",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
            ),
        },
    }

    auto_cookie_file = sync_generated_cookie_file(config)
    if config.cookie_file:
        opts["cookiefile"] = config.cookie_file
        return opts

    if auto_cookie_file:
        opts["cookiefile"] = auto_cookie_file
        return opts

    cookies_from_browser = parse_cookies_from_browser(config.cookies_from_browser)
    if cookies_from_browser:
        opts["cookiesfrombrowser"] = cookies_from_browser

    return opts


def normalize_download_error_message(error_text: str) -> str:
    if "Could not copy Chrome cookie database" in error_text:
        return (
            "无法读取 Chromium/Edge/Chrome 的浏览器 Cookie 数据库。"
            "在 Windows 上这是 yt-dlp 已知问题。请改用命令行执行 python main.py bilibili-login "
            "完成二维码登录，脚本会自动保存凭证并生成运行时 Cookie。"
        )

    if "HTTP Error 412" in error_text:
        return (
            "B站返回 HTTP 412，通常是风控导致。请先执行 python main.py bilibili-login "
            "完成二维码登录并保存凭证，然后重试下载。"
        )

    return error_text


class PlatformClient(ABC):
    def __init__(self, session: requests.Session, poll_interval: int, logger: logging.Logger):
        self.session = session
        self.poll_interval = poll_interval
        self.logger = logger

    @abstractmethod
    def allowed_user(self) -> str:
        pass

    @abstractmethod
    def fetch_messages(self) -> List[PlatformMessage]:
        pass

    @abstractmethod
    def send_text(self, chat_id: str, text: str) -> None:
        pass

    def lifecycle_chat_id(self) -> str:
        return self.allowed_user()

    def is_stream_mode(self) -> bool:
        return False

    def start(self) -> None:
        return None

    def close(self) -> None:
        self.session.close()


class TelegramClient(PlatformClient):
    def __init__(
        self,
        session: requests.Session,
        token: str,
        allowed_user_id: str,
        poll_interval: int,
        logger: logging.Logger,
    ):
        super().__init__(session, poll_interval, logger)
        self._token = token
        self._allowed_user_id = allowed_user_id
        self._offset = 0
        self._base_url = f"https://api.telegram.org/bot{self._token}"

    def allowed_user(self) -> str:
        return self._allowed_user_id

    def fetch_messages(self) -> List[PlatformMessage]:
        url = f"{self._base_url}/getUpdates"
        params = {"timeout": 0, "offset": self._offset}

        try:
            resp = self.session.get(url, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                self.logger.error("Telegram getUpdates failed: %s", data)
                return []

            updates = data.get("result", [])
            messages: List[PlatformMessage] = []
            for item in updates:
                update_id = item.get("update_id", 0)
                self._offset = max(self._offset, update_id + 1)
                msg = item.get("message") or item.get("edited_message") or {}

                from_user = msg.get("from") or {}
                chat = msg.get("chat") or {}
                text = msg.get("text") or ""

                user_id = str(from_user.get("id", ""))
                chat_id = str(chat.get("id", ""))
                if not user_id or not chat_id:
                    continue

                messages.append(PlatformMessage(user_id=user_id, chat_id=chat_id, text=text))
            return messages
        except requests.RequestException as exc:
            self.logger.error("Telegram polling error: %s", exc)
            return []

    def send_text(self, chat_id: str, text: str) -> None:
        url = f"{self._base_url}/sendMessage"
        payload = {"chat_id": chat_id, "text": text}
        try:
            resp = self.session.post(url, json=payload, timeout=30)
            resp.raise_for_status()
        except requests.RequestException as exc:
            self.logger.error("Telegram sendMessage failed: %s", exc)


class DingTalkStreamClient(PlatformClient):
    def __init__(
        self,
        session: requests.Session,
        app_key: str,
        app_secret: str,
        allowed_user_id: str,
        notify_webhook: str,
        poll_interval: int,
        logger: logging.Logger,
    ):
        super().__init__(session, poll_interval, logger)
        self._app_key = app_key
        self._app_secret = app_secret
        self._allowed_user_id = allowed_user_id
        self._notify_webhook = notify_webhook
        self._last_session_webhook = ""
        self._queue: Deque[PlatformMessage] = deque()
        self._queue_lock = threading.Lock()
        self._stream_thread: Optional[threading.Thread] = None

    def is_stream_mode(self) -> bool:
        return True

    def allowed_user(self) -> str:
        return self._allowed_user_id

    def lifecycle_chat_id(self) -> str:
        if self._notify_webhook:
            return self._notify_webhook
        if self._last_session_webhook:
            return self._last_session_webhook
        return ""

    def _push_message(self, msg: PlatformMessage) -> None:
        with self._queue_lock:
            self._queue.append(msg)

    def _extract_text(self, data: Dict[str, Any]) -> str:
        text_obj = data.get("text") or data.get("content") or data.get("msgContent") or ""
        if isinstance(text_obj, dict):
            return str(text_obj.get("content") or text_obj.get("text") or "")
        if isinstance(text_obj, str):
            try:
                parsed = json.loads(text_obj)
                if isinstance(parsed, dict):
                    return str(parsed.get("content") or parsed.get("text") or text_obj)
            except json.JSONDecodeError:
                pass
        return str(text_obj)

    def _run_stream(self) -> None:
        try:
            dingtalk_stream = importlib.import_module("dingtalk_stream")
        except ImportError:
            self.logger.error("Missing dingtalk-stream dependency. Run pip install -r requirements.txt")
            return

        outer = self

        class _RobotHandler(dingtalk_stream.ChatbotHandler):
            async def process(self, callback):  # type: ignore[override]
                payload = getattr(callback, "data", {}) or {}
                if not isinstance(payload, dict):
                    payload = {}

                user_id = str(
                    payload.get("senderStaffId")
                    or payload.get("senderId")
                    or payload.get("staffId")
                    or ""
                )
                session_webhook = str(payload.get("sessionWebhook") or "")
                text = outer._extract_text(payload)

                if user_id and text:
                    if session_webhook:
                        outer._last_session_webhook = session_webhook
                    chat_id = session_webhook or user_id
                    outer._push_message(PlatformMessage(user_id=user_id, chat_id=chat_id, text=text))

                return dingtalk_stream.AckMessage.STATUS_OK, "OK"

        try:
            credential = dingtalk_stream.Credential(self._app_key, self._app_secret)
            client_cls = getattr(
                dingtalk_stream,
                "DingTalkStreamClient",
                getattr(dingtalk_stream, "DingtalkStreamClient", None),
            )
            if client_cls is None:
                raise RuntimeError("dingtalk_stream client class not found")

            client = client_cls(credential)
            client.register_callback_handler(
                dingtalk_stream.ChatbotMessage.TOPIC,
                _RobotHandler(),
            )
            client.start_forever()
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.error("DingTalk stream client stopped: %s", exc)

    def start(self) -> None:
        if self._stream_thread and self._stream_thread.is_alive():
            return
        self._stream_thread = threading.Thread(
            target=self._run_stream,
            name="dingtalk-stream",
            daemon=True,
        )
        self._stream_thread.start()

    def fetch_messages(self) -> List[PlatformMessage]:
        with self._queue_lock:
            items = list(self._queue)
            self._queue.clear()
        return items

    def send_text(self, chat_id: str, text: str) -> None:
        if not chat_id:
            self.logger.warning(
                "DingTalk lifecycle notify skipped: no sessionWebhook yet. "
                "Set dingtalk.notify_webhook in config.ini to enable startup/shutdown notices."
            )
            return

        if chat_id.startswith("http"):
            payload = {"msgtype": "text", "text": {"content": text}}
            try:
                resp = self.session.post(chat_id, json=payload, timeout=30)
                resp.raise_for_status()
            except requests.RequestException as exc:
                self.logger.error("DingTalk stream reply failed: %s", exc)
            return

        self.logger.warning("DingTalk chat_id is not a session webhook URL, skip reply: %s", chat_id)


class FeishuLongConnClient(PlatformClient):
    def __init__(
        self,
        session: requests.Session,
        app_id: str,
        app_secret: str,
        allowed_open_id: str,
        poll_interval: int,
        logger: logging.Logger,
    ):
        super().__init__(session, poll_interval, logger)
        self._app_id = app_id
        self._app_secret = app_secret
        self._allowed_open_id = allowed_open_id
        self._queue: Deque[PlatformMessage] = deque()
        self._queue_lock = threading.Lock()
        self._stream_thread: Optional[threading.Thread] = None
        self._tenant_access_token = ""
        self._token_expires_at = 0.0

    def is_stream_mode(self) -> bool:
        return True

    def allowed_user(self) -> str:
        return self._allowed_open_id

    def _push_message(self, msg: PlatformMessage) -> None:
        with self._queue_lock:
            self._queue.append(msg)

    @staticmethod
    def _get(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    def _extract_text(self, content: Any) -> str:
        if isinstance(content, dict):
            return str(content.get("text") or content.get("content") or "")
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict):
                    return str(parsed.get("text") or parsed.get("content") or "")
            except json.JSONDecodeError:
                pass
            return content
        return str(content or "")

    def _run_long_conn(self) -> None:
        try:
            lark = importlib.import_module("lark_oapi")
        except ImportError:
            self.logger.error("Missing lark-oapi dependency. Run pip install -r requirements.txt")
            return

        outer = self

        def _on_message(data: Any) -> None:
            event = outer._get(data, "event", data)
            sender = outer._get(event, "sender", {})
            sender_id = outer._get(sender, "sender_id", {})
            message = outer._get(event, "message", {})

            open_id = str(
                outer._get(sender_id, "open_id", "")
                or outer._get(sender, "open_id", "")
                or ""
            )
            chat_id = str(outer._get(message, "chat_id", "") or open_id)
            text = outer._extract_text(outer._get(message, "content", ""))

            if open_id and text:
                outer._push_message(PlatformMessage(user_id=open_id, chat_id=chat_id, text=text))

        try:
            handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(_on_message)
                .build()
            )
            ws_client = lark.ws.Client(
                self._app_id,
                self._app_secret,
                event_handler=handler,
                log_level=lark.LogLevel.WARNING,
            )
            ws_client.start()
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.error("Feishu long connection stopped: %s", exc)

    def start(self) -> None:
        if self._stream_thread and self._stream_thread.is_alive():
            return
        self._stream_thread = threading.Thread(
            target=self._run_long_conn,
            name="feishu-longconn",
            daemon=True,
        )
        self._stream_thread.start()

    def fetch_messages(self) -> List[PlatformMessage]:
        with self._queue_lock:
            items = list(self._queue)
            self._queue.clear()
        return items

    def _get_tenant_access_token(self) -> str:
        if self._tenant_access_token and time.time() < self._token_expires_at - 120:
            return self._tenant_access_token

        url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
        payload = {"app_id": self._app_id, "app_secret": self._app_secret}
        resp = self.session.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"Feishu get token failed: {data}")

        self._tenant_access_token = str(data.get("tenant_access_token") or "")
        expires_in = int(data.get("expire", 7200))
        self._token_expires_at = time.time() + expires_in
        return self._tenant_access_token

    def send_text(self, chat_id: str, text: str) -> None:
        try:
            token = self._get_tenant_access_token()
            receive_id_type = "chat_id" if chat_id.startswith("oc_") else "open_id"
            url = f"https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type={receive_id_type}"
            headers = {"Authorization": f"Bearer {token}"}
            payload = {
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            }
            resp = self.session.post(url, headers=headers, json=payload, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") != 0:
                self.logger.error("Feishu send failed: %s", data)
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.error("Feishu send_text error: %s", exc)


class DownloadHistory:
    def __init__(self, history_path: Path, logger: logging.Logger):
        self.history_path = history_path
        self.logger = logger
        self.records: Dict[str, Dict[str, Any]] = {}
        self.ids = set()
        self._load()

    def _load(self) -> None:
        if not self.history_path.exists():
            return

        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.records = {}
                for key, value in data.items():
                    if not isinstance(value, dict):
                        continue
                    record = {
                        "video_id": str(value.get("video_id", key)),
                        "title": str(value.get("title", "")),
                        "path": str(value.get("path", "")),
                        "saved_at": str(value.get("saved_at", "")),
                        "uploader": str(value.get("uploader", "")),
                        "uploader_id": str(value.get("uploader_id", "")),
                        "bv_id": str(value.get("bv_id", "")),
                        "av_id": str(value.get("av_id", "")),
                        "publish_date": str(value.get("publish_date", "")),
                        "description": str(value.get("description", "")),
                        "tags": value.get("tags") if isinstance(value.get("tags"), list) else [],
                    }

                    if not record["bv_id"] and str(key).upper().startswith("BV"):
                        record["bv_id"] = str(key)
                    if not record["av_id"] and str(key).upper().startswith("AV"):
                        record["av_id"] = str(key)

                    self.records[str(key)] = record
            self.ids = set(self.records.keys())
            self.logger.info("Loaded %d history entries", len(self.ids))
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.error("Failed to load history file: %s", exc)

    def has(self, video_id: str) -> bool:
        return video_id in self.ids

    def get_path(self, video_id: str) -> str:
        return self.records.get(video_id, {}).get("path", "(unknown)")

    def add(self, video_id: str, title: str, path: str, metadata: Dict[str, Any]) -> None:
        tags_raw = metadata.get("tags")
        tags: List[Any] = tags_raw if isinstance(tags_raw, list) else []
        self.records[video_id] = {
            "video_id": video_id,
            "title": title,
            "path": path,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "uploader": str(metadata.get("uploader", "")),
            "uploader_id": str(metadata.get("uploader_id", "")),
            "bv_id": str(metadata.get("bv_id", "")),
            "av_id": str(metadata.get("av_id", "")),
            "publish_date": str(metadata.get("publish_date", "")),
            "description": str(metadata.get("description", "")),
            "tags": [str(tag) for tag in tags],
        }
        self.ids.add(video_id)
        self._save()

    def _save(self) -> None:
        try:
            self.history_path.write_text(
                json.dumps(self.records, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.error("Failed to save history file: %s", exc)


class DownloadManager:
    def __init__(
        self,
        config: AppConfig,
        platform_client: PlatformClient,
        history: DownloadHistory,
        stop_event: threading.Event,
        logger: logging.Logger,
    ):
        self.config = config
        self.platform_client = platform_client
        self.history = history
        self.stop_event = stop_event
        self.logger = logger
        self.ydl_base_opts = build_ydl_base_opts(config)

        self.queue: Deque[DownloadTask] = deque()
        self._queue_lock = threading.Lock()
        self._queue_cond = threading.Condition(self._queue_lock)
        self._accept_new_tasks = True

        self.worker = threading.Thread(
            target=self._worker_loop,
            name="download-worker",
            daemon=True,
        )

        self.config.download_path.mkdir(parents=True, exist_ok=True)

    def start(self) -> None:
        self.worker.start()

    def stop_accepting(self) -> None:
        with self._queue_cond:
            self._accept_new_tasks = False
            self._queue_cond.notify_all()

    def join(self, timeout: int) -> None:
        self.worker.join(timeout=timeout)

    def enqueue(self, task: DownloadTask) -> Tuple[bool, str]:
        with self._queue_cond:
            if not self._accept_new_tasks:
                return False, "机器人正在退出，不再接收新任务。"

            if len(self.queue) >= self.config.queue_maxlen:
                return False, "下载队列已满，请稍后再试。"

            self.queue.append(task)
            self._queue_cond.notify()
            return True, f"已加入下载队列，当前位置：{len(self.queue)}"

    def _worker_loop(self) -> None:
        while True:
            task: Optional[DownloadTask] = None
            with self._queue_cond:
                while not self.queue and (not self.stop_event.is_set() or self._accept_new_tasks):
                    self._queue_cond.wait(timeout=1)
                if self.queue:
                    task = self.queue.popleft()
                elif self.stop_event.is_set() and not self._accept_new_tasks:
                    break

            if task:
                self._process_task(task)

    def _process_task(self, task: DownloadTask) -> None:
        max_retries = 3
        last_error = ""
        prepared_target: Optional[Tuple[str, str, Path, Dict[str, Any]]] = None

        for attempt in range(1, max_retries + 1):
            try:
                if prepared_target is None:
                    prepared_target = self._prepare_download_target(
                        task.url,
                        task.hinted_video_id,
                    )

                title, video_id, stem_path, history_metadata = prepared_target
                file_path = self._download_once(task.url, stem_path)
                self.history.add(video_id, title, str(file_path), history_metadata)
                self.platform_client.send_text(
                    task.chat_id,
                    f"下载完成：{title}，保存路径 = {file_path}",
                )
                self.logger.info("Downloaded successfully: %s -> %s", video_id, file_path)
                return
            except Exception as exc:  # pylint: disable=broad-except
                last_error = normalize_download_error_message(str(exc))
                self.logger.error(
                    "Download failed (attempt %d/%d) for %s: %s",
                    attempt,
                    max_retries,
                    task.url,
                    last_error,
                )

        self.platform_client.send_text(
            task.chat_id,
            f"下载失败：{task.url}\n原因：{last_error}\n已达到最大重试次数，继续处理下一个任务。",
        )

    def _cleanup_stem_files(self, stem: Path) -> None:
        for p in self.config.download_path.glob(stem.name + "*"):
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass

    def _next_available_stem(self, base_name: str) -> str:
        idx = 0
        while True:
            candidate = base_name if idx == 0 else f"{base_name}_{idx}"
            existing = list(self.config.download_path.glob(candidate + ".*"))
            if not existing:
                return candidate
            idx += 1

    def _prepare_download_target(
        self, url: str, hinted_video_id: Optional[str]
    ) -> Tuple[str, str, Path, Dict[str, Any]]:
        meta_opts: Dict[str, Any] = {
            **self.ydl_base_opts,
            "quiet": True,
            "no_warnings": True,
        }
        with yt_dlp.YoutubeDL(cast(Any, meta_opts)) as ydl_meta:
            info = ydl_meta.extract_info(url, download=False)

        video_id = extract_video_id_from_text(str(info.get("id", "")))
        if not video_id:
            webpage_url = str(info.get("webpage_url") or url)
            video_id = extract_video_id_from_text(webpage_url)
        if not video_id:
            video_id = hinted_video_id or str(info.get("id") or "UNKNOWN_VIDEO")

        raw_title = str(info.get("title") or "").strip()
        safe_title = sanitize_title(raw_title, video_id)
        stem_name = self._next_available_stem(safe_title)
        stem_path = self.config.download_path / stem_name

        info_id = str(info.get("id") or "")
        webpage_url = str(info.get("webpage_url") or url)
        bv_match = BV_PATTERN.search(info_id) or BV_PATTERN.search(webpage_url)
        av_match = AV_PATTERN.search(info_id) or AV_PATTERN.search(webpage_url)

        aid = info.get("aid")
        av_id = f"AV{aid}" if aid is not None and str(aid) else ""
        if not av_id and av_match:
            av_id = av_match.group(1).upper()

        tags_raw = info.get("tags")
        tags = [str(tag) for tag in tags_raw] if isinstance(tags_raw, list) else []

        history_metadata: Dict[str, Any] = {
            "uploader": str(info.get("uploader") or info.get("channel") or ""),
            "uploader_id": str(info.get("uploader_id") or info.get("channel_id") or ""),
            "bv_id": bv_match.group(1) if bv_match else (video_id if str(video_id).upper().startswith("BV") else ""),
            "av_id": av_id,
            "publish_date": str(info.get("upload_date") or info.get("release_date") or ""),
            "description": str(info.get("description") or "").strip(),
            "tags": tags,
        }

        return raw_title or video_id, video_id, stem_path, history_metadata

    def _download_once(self, url: str, stem_path: Path) -> Path:
        self._cleanup_stem_files(stem_path)

        ydl_opts: Dict[str, Any] = {
            **self.ydl_base_opts,
            "outtmpl": str(stem_path) + ".%(ext)s",
            "format": "bestvideo+bestaudio/best",
            "merge_output_format": "mp4",
            "noplaylist": True,
            "retries": 10,
            "fragment_retries": 10,
            "continuedl": True,
            "quiet": True,
            "no_warnings": True,
            "nocheckcertificate": True,
        }

        try:
            with yt_dlp.YoutubeDL(cast(Any, ydl_opts)) as ydl:
                ydl.download([url])
        except DownloadError as exc:
            raise RuntimeError(normalize_download_error_message(str(exc))) from exc

        candidates = [
            p
            for p in self.config.download_path.glob(stem_path.name + ".*")
            if p.suffix not in {".part", ".ytdl", ".temp"}
        ]
        if not candidates:
            raise RuntimeError("下载完成后未找到输出文件。")

        return sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[0].resolve()


class BotApp:
    def __init__(self, script_dir: Path):
        self.script_dir = script_dir
        self.config_path = script_dir / "config.ini"
        self.log_path = script_dir / "bili-bot.log"
        self.history_path = script_dir / "downloaded_history.json"

        self.logger = setup_logging(self.log_path)
        self.stop_event = threading.Event()
        self.session = requests.Session()

        self.config = load_config(self.config_path, self.script_dir)
        check_dependencies(self.logger)

        self.platform_client = self._build_platform_client()
        self._shutdown_notice_sent = False
        self.history = DownloadHistory(self.history_path, self.logger)
        self.download_manager = DownloadManager(
            config=self.config,
            platform_client=self.platform_client,
            history=self.history,
            stop_event=self.stop_event,
            logger=self.logger,
        )

    def _build_platform_client(self) -> PlatformClient:
        if self.config.platform == "telegram":
            if not self.config.telegram_token or not self.config.telegram_allowed_user_id:
                raise ValueError(
                    "Telegram mode requires telegram.token and telegram.allowed_user_id"
                )
            return TelegramClient(
                session=self.session,
                token=self.config.telegram_token,
                allowed_user_id=self.config.telegram_allowed_user_id,
                poll_interval=self.config.poll_interval,
                logger=self.logger,
            )

        if self.config.platform == "dingtalk":
            required = [
                self.config.dingtalk_app_key,
                self.config.dingtalk_app_secret,
                self.config.dingtalk_allowed_user_id,
            ]
            if not all(required):
                raise ValueError(
                    "DingTalk mode requires dingtalk.app_key, dingtalk.app_secret, "
                    "dingtalk.allowed_user_id"
                )
            return DingTalkStreamClient(
                session=self.session,
                app_key=self.config.dingtalk_app_key,
                app_secret=self.config.dingtalk_app_secret,
                allowed_user_id=self.config.dingtalk_allowed_user_id,
                notify_webhook=self.config.dingtalk_notify_webhook,
                poll_interval=self.config.poll_interval,
                logger=self.logger,
            )

        if self.config.platform == "feishu":
            required = [
                self.config.feishu_app_id,
                self.config.feishu_app_secret,
                self.config.feishu_allowed_open_id,
            ]
            if not all(required):
                raise ValueError(
                    "Feishu mode requires feishu.app_id, feishu.app_secret, "
                    "feishu.allowed_open_id"
                )
            return FeishuLongConnClient(
                session=self.session,
                app_id=self.config.feishu_app_id,
                app_secret=self.config.feishu_app_secret,
                allowed_open_id=self.config.feishu_allowed_open_id,
                poll_interval=self.config.poll_interval,
                logger=self.logger,
            )

        raise ValueError("platform must be telegram, dingtalk or feishu")

    def _send_lifecycle_notice(self, text: str) -> None:
        try:
            chat_id = self.platform_client.lifecycle_chat_id()
            if not chat_id:
                self.logger.warning("Lifecycle notice skipped: no target chat_id available")
                return
            self.platform_client.send_text(chat_id, text)
        except Exception as exc:  # pylint: disable=broad-except
            self.logger.error("Failed to send lifecycle notice: %s", exc)

    def _send_shutdown_notice_once(self) -> None:
        if self._shutdown_notice_sent:
            return
        self._shutdown_notice_sent = True
        self._send_lifecycle_notice(
            "⚠️ 机器人即将停止。\n"
            "从现在开始你再发送 B 站链接也不会再处理，请等待脚本重新启动。"
        )

    def _handle_message(self, msg: PlatformMessage) -> None:
        if msg.user_id != self.platform_client.allowed_user():
            return

        links = extract_bili_links(msg.text)
        if not links:
            return

        for link in links:
            video_id = resolve_video_id(link, self.session)
            if video_id and self.history.has(video_id):
                saved_path = self.history.get_path(video_id)
                self.platform_client.send_text(
                    msg.chat_id,
                    (
                        "⚠️ 这个视频已经下载过了"
                        f"（BV号：{video_id}），保存在：{saved_path}。"
                        "如需重新下载，请删除 downloaded_history.json 中的对应条目。"
                    ),
                )
                continue

            ok, queue_msg = self.download_manager.enqueue(
                DownloadTask(
                    url=link,
                    user_id=msg.user_id,
                    chat_id=msg.chat_id,
                    hinted_video_id=video_id,
                )
            )
            self.platform_client.send_text(msg.chat_id, queue_msg)
            if ok:
                self.logger.info("Enqueued: %s", link)

    def _signal_handler(self, signum, _frame) -> None:
        self.logger.info("Received signal %s, preparing shutdown...", signum)
        self._send_shutdown_notice_once()
        self.stop_event.set()
        self.download_manager.stop_accepting()

    def run(self) -> None:
        signal.signal(signal.SIGINT, self._signal_handler)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, self._signal_handler)

        self.download_manager.start()
        self.platform_client.start()
        self.logger.info("Bot started in %s mode", self.config.platform)
        self._send_lifecycle_notice(
            "✅ 机器人已启动。\n"
            "你现在可以发送 B 站链接（bilibili.com / b23.tv），我会自动加入队列下载。"
        )

        is_stream_mode = self.platform_client.is_stream_mode()
        next_poll = 0.0
        try:
            while not self.stop_event.is_set():
                now = time.time()
                if is_stream_mode or now >= next_poll:
                    messages = self.platform_client.fetch_messages()
                    for msg in messages:
                        self._handle_message(msg)
                    if not is_stream_mode:
                        next_poll = now + self.config.poll_interval

                sleep_with_stop(self.stop_event, 1)
        except KeyboardInterrupt:
            self.logger.info("KeyboardInterrupt received, stopping...")
            self._send_shutdown_notice_once()
            self.stop_event.set()
            self.download_manager.stop_accepting()
        finally:
            self._send_shutdown_notice_once()
            self.stop_event.set()
            self.download_manager.stop_accepting()
            self.logger.info("Waiting for current download task to finish (max 60s)...")
            self.download_manager.join(timeout=60)
            self.platform_client.close()
            self.logger.info("Shutdown complete")


if __name__ == "__main__":
    base_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Bilibili download bot")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["run", "bilibili-login"],
        default="run",
        help="run: start bot; bilibili-login: perform terminal QR login and save credentials",
    )
    args = parser.parse_args()

    config = load_config(base_dir / "config.ini", base_dir)
    logger = setup_logging(base_dir / "bili-bot.log")

    if args.command == "bilibili-login":
        raise SystemExit(asyncio.run(run_bilibili_qr_login(config, logger)))

    app = BotApp(base_dir)
    app.run()
