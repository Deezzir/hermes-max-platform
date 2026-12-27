from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

import aiohttp
from tenacity import RetryCallState, retry, retry_if_exception, stop_after_attempt

_REQUEST_TIMEOUT_SECONDS = 30
_MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
_ATTACHMENT_NOT_READY_ERROR = "errors.process.attachment.file.not.processed"


def _is_attachment_host(hostname: str) -> bool:
    return hostname in {"max.ru", "oneme.ru"} or hostname.endswith((".max.ru", ".oneme.ru"))


class MaxApiError(RuntimeError):
    def __init__(self, status: int, message: str, code: str = "") -> None:
        super().__init__(f"{code}: {message}" if code else message)
        self.status = status
        self.code = code
        self.processing = code == "attachment.not.ready" or (
            not code and _ATTACHMENT_NOT_READY_ERROR in message
        )
        self.retryable = self.processing or status in {429, 500, 502, 503, 504}


def _retry_delay(state: RetryCallState) -> float:
    error = state.outcome.exception() if state.outcome else None
    initial = 30 if isinstance(error, MaxApiError) and error.processing else 1
    return float(initial * 2 ** (state.attempt_number - 1))


async def _response_data(response: aiohttp.ClientResponse) -> dict[str, Any]:
    try:
        data = await response.json(content_type=None)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        data = {}
    if response.status >= 400 or data.get("success") is False:
        raise MaxApiError(
            response.status,
            str(data.get("message") or "MAX request failed"),
            str(data.get("code") or ""),
        )
    return data


class MaxClient:
    def __init__(
        self,
        token: str,
        *,
        api_base: str = "https://platform-api2.max.ru",
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._base = api_base.rstrip("/")
        self._sleep = sleep
        self._headers = {"Authorization": token}
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SECONDS)
        )
        self._lock = asyncio.Lock()
        self._last_request = 0.0

    async def close(self) -> None:
        await self._session.close()

    @staticmethod
    def _is_retryable(error: BaseException) -> bool:
        return isinstance(error, MaxApiError) and error.retryable

    async def _request_once(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        async with self._lock:
            now = asyncio.get_running_loop().time()
            delay = max(0.0, 1 / 30 - (now - self._last_request))
            if delay:
                await self._sleep(delay)
            self._last_request = asyncio.get_running_loop().time()
        try:
            async with self._session.request(
                method, f"{self._base}{path}", headers=self._headers, **kwargs
            ) as response:
                data = await _response_data(response)
                if not data:
                    raise MaxApiError(response.status, "Empty or invalid MAX API response")
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise MaxApiError(503, str(exc)) from exc

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        retrying = retry(
            retry=retry_if_exception(self._is_retryable),
            stop=stop_after_attempt(3),
            wait=_retry_delay,
            sleep=self._sleep,
            reraise=True,
        )(self._request_once)
        return cast(dict[str, Any], await retrying(method, path, **kwargs))

    async def get_me(self) -> dict[str, Any]:
        return await self._request("GET", "/me")

    async def set_commands(self, commands: list[dict[str, str]]) -> dict[str, Any]:
        return await self._request("PATCH", "/me/commands", json={"commands": commands})

    async def register_subscription(
        self, url: str, secret: str, update_types: list[str]
    ) -> dict[str, Any]:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("MAX webhook URL must use HTTPS")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{5,256}", secret):
            raise ValueError("MAX webhook secret must match [a-zA-Z0-9_-]{5,256}")
        return await self._request(
            "POST",
            "/subscriptions",
            json={"url": url, "secret": secret, "update_types": update_types},
        )

    async def send_message(
        self,
        *,
        chat_id: str | None = None,
        user_id: str | None = None,
        text: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        reply_to: str | None = None,
    ) -> dict[str, Any]:
        if text is not None and len(text) > 4000:
            raise ValueError("MAX messages are limited to 4000 characters")
        if bool(chat_id) == bool(user_id):
            raise ValueError("Specify exactly one MAX chat_id or user_id")
        params = {
            key: value for key, value in {"chat_id": chat_id, "user_id": user_id}.items() if value
        }
        body: dict[str, Any] = {}
        if text is not None:
            body.update(text=text, format="markdown")
        if attachments:
            body["attachments"] = attachments
        if reply_to:
            body["link"] = {"type": "reply", "mid": reply_to}
        data = await self._request("POST", "/messages", params=params, json=body)
        message = data.get("message", data)
        if not isinstance(message, dict):
            raise MaxApiError(200, "Invalid MAX message response")
        if "message_id" not in message:
            body = message.get("body") or {}
            if body.get("mid"):
                message = {**message, "message_id": str(body["mid"])}
        if not message.get("message_id"):
            raise MaxApiError(200, "MAX message response has no ID")
        return message

    async def edit_message(
        self, message_id: str, text: str, attachments: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        if len(text) > 4000:
            raise ValueError("MAX messages are limited to 4000 characters")
        body: dict[str, Any] = {"text": text, "format": "markdown"}
        if attachments is not None:
            body["attachments"] = attachments
        return await self._request("PUT", "/messages", params={"message_id": message_id}, json=body)

    async def send_action(self, chat_id: str, action: str = "typing_on") -> None:
        await self._request("POST", f"/chats/{chat_id}/actions", json={"action": action})

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        body: dict[str, Any] = {"notification": text or "OK"}
        await self._request("POST", "/answers", params={"callback_id": callback_id}, json=body)

    async def download_attachment(self, url: str) -> tuple[bytes, str]:
        parsed = urlparse(url)
        hostname = parsed.hostname or ""
        if parsed.scheme != "https" or not _is_attachment_host(hostname):
            raise ValueError("MAX attachment URL must use an HTTPS max.ru host")
        try:
            async with self._session.get(url, allow_redirects=False) as response:
                if response.status in range(300, 400):
                    raise ValueError("Unexpected MAX attachment redirect")
                response.raise_for_status()
                content_length = int(response.headers.get("Content-Length") or 0)
                if content_length > _MAX_ATTACHMENT_BYTES:
                    raise ValueError("MAX attachment exceeds 50 MiB")
                chunks = []
                size = 0
                async for chunk in response.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > _MAX_ATTACHMENT_BYTES:
                        raise ValueError("MAX attachment exceeds 50 MiB")
                    chunks.append(chunk)
                data = b"".join(chunks)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise MaxApiError(503, str(exc)) from exc
        return data, response.headers.get("Content-Type", "").split(";", 1)[0].lower()

    async def upload_file(self, path: Path, media_type: str) -> dict[str, Any]:
        limits = {"image": 50, "audio": 256, "video": 250, "file": 4096}
        if media_type not in limits or len(path.name) > 200:
            raise ValueError("Invalid MAX media type or filename longer than 200 characters")
        if path.stat().st_size > limits[media_type] * 1024 * 1024:
            raise ValueError(f"MAX {media_type} exceeds {limits[media_type]} MiB")
        upload = await self._request("POST", "/uploads", params={"type": media_type})
        url = upload.get("url")
        if not isinstance(url, str) or not urlparse(url).hostname:
            raise MaxApiError(200, "MAX did not return an upload URL")
        parsed = urlparse(url)
        base = urlparse(self._base)
        if parsed.scheme != "https" and (parsed.scheme, parsed.netloc) != (
            base.scheme,
            base.netloc,
        ):
            raise ValueError("MAX upload URL must use HTTPS")
        # Only the MAX image endpoint requires bot authorization; media URLs are signed.
        headers = (
            self._headers
            if media_type == "image" and _is_attachment_host(parsed.hostname or "")
            else {}
        )
        form = aiohttp.FormData()
        with path.open("rb") as file:
            form.add_field("data", file, filename=path.name)
            try:
                async with self._session.post(
                    url,
                    data=form,
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120),
                ) as response:
                    if response.status in range(300, 400):
                        raise ValueError("Unexpected MAX upload redirect")
                    data = await _response_data(response)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                raise MaxApiError(503, "MAX upload failed") from None
        if media_type == "image" and data.get("photos"):
            return {"photos": data["photos"]}
        token = upload.get("token") if media_type in {"audio", "video"} else data.get("token")
        if not token:
            raise MaxApiError(200, "MAX did not return an attachment token")
        return {"token": token}
