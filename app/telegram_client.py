"""Aiogram transport for synchronous Flask and worker callers."""

import asyncio
import atexit
from collections import OrderedDict
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
import io
import os
import sys
from threading import BoundedSemaphore, Event, Lock, Thread
from typing import Any, Coroutine, TypeVar

from aiohttp import ClientError
from aiogram import Bot, methods
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from aiogram.utils.token import TokenValidationError
from pydantic import BaseModel, ValidationError


_TIMEOUT = 10
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
_METHODS = {
    method.__api_method__: method
    for method in (
        methods.AnswerCallbackQuery, methods.DeleteEphemeralMessage, methods.DeleteMessage,
        methods.DeleteWebhook, methods.EditEphemeralMessageText, methods.EditMessageText,
        methods.GetChat, methods.GetChatAdministrators, methods.GetChatMember, methods.GetMe,
        methods.GetWebhookInfo, methods.PinChatMessage,
        methods.SendAnimation, methods.SendMessage, methods.SendPhoto, methods.SetChatMemberTag, methods.SetMyCommands,
        methods.SetWebhook,
    )
}
_DELETE_METHODS = {'deleteMessage', 'deleteEphemeralMessage'}
_EDIT_METHODS = {'editMessageText', 'editEphemeralMessageText'}
_T = TypeVar('_T')


class TelegramFailure(Exception):
    """Safe details only; never propagate Telegram responses or credential-bearing URLs."""

    def __init__(self, code: str, description: str, *, retry_after: int | None = None,
                 migrate_to_chat_id: int | None = None):
        super().__init__(description)
        self.code = code
        self.retry_after = retry_after
        self.migrate_to_chat_id = migrate_to_chat_id

    def response(self) -> dict[str, Any]:
        response: dict[str, Any] = {'description': str(self), 'error': self.code}
        if self.retry_after is not None:
            response['retry_after'] = self.retry_after
        if self.migrate_to_chat_id is not None:
            response['migrate_to_chat_id'] = self.migrate_to_chat_id
        return response


class TelegramFileReadDeferred(TelegramFailure):
    """A read-only operation can be retried before the workflow changes state."""


_DEFERRED = frozenset({
    'busy', 'flood_control', 'locally_rate_limited', 'rate_storage_unavailable', 'runtime_unavailable', 'suspended',
    'webhook_owner_unverified',
})


@dataclass(frozen=True)
class DeliveryOutcome:
    delivered: bool
    code: str
    retry_after: int | None = None

    @classmethod
    def from_response(cls, ok, info):
        delay = info.get('retry_after')
        return cls(ok, 'delivered' if ok else info.get('error', 'provider_rejected'),
                   delay if isinstance(delay, int) and delay > 0 else None)

    @property
    def deferred(self):
        return self.code in _DEFERRED

    @property
    def uncertain(self):
        return self.code == 'uncertain'


class TelegramUpload(io.BytesIO):
    def __init__(self, filename: str, limit: int):
        super().__init__()
        self.filename = filename
        self.limit = limit

    def write(self, data, /):
        if self.tell() + len(data) > self.limit:
            raise TelegramFailure('file_too_large', 'Telegram file exceeds the download limit.')
        return super().write(data)


def telegram_wire_dict(model: BaseModel) -> dict[str, Any]:
    """Keep Bot API field names and let aiogram omit its unset defaults."""
    data = model.model_dump(mode='python', by_alias=True, exclude_none=True)
    return deserialize_telegram_object_to_python(data)


def _wire_result(result: Any) -> Any:
    if isinstance(result, BaseModel):
        return telegram_wire_dict(result)
    if isinstance(result, list):
        return [_wire_result(item) for item in result]
    return result


class _Runtime:
    def __init__(self):
        self._ready = Event()
        self._lock = Lock()
        self._slots = BoundedSemaphore(32)
        self._closing = False
        self._thread = Thread(target=self._serve, name='telegram-aiogram', daemon=True)
        self._thread.start()
        self._ready.wait()
        if not hasattr(self, '_stopped'):
            raise TelegramFailure('runtime_unavailable', 'Telegram transport could not start.')

    def _serve(self):
        try:
            with asyncio.Runner() as runner:
                self.loop = runner.get_loop()
                self.session = AiohttpSession(timeout=_TIMEOUT, limit=32)
                self.bots: OrderedDict[str, Bot] = OrderedDict()
                self._stopped = asyncio.Event()
                self._ready.set()
                try:
                    runner.run(self._stopped.wait())
                finally:
                    runner.run(self.session.close())
        finally:
            self._ready.set()

    def bot(self, token: str) -> Bot:
        bot = self.bots.get(token)
        if bot is None:
            bot = Bot(token, session=self.session)
            self.bots[token] = bot
            if len(self.bots) > 16:
                self.bots.popitem(last=False)
        else:
            self.bots.move_to_end(token)
        return bot

    def run(self, operation: Coroutine[Any, Any, _T], timeout: float = _TIMEOUT + 2) -> _T:
        with self._lock:
            if self._closing or not self._slots.acquire(blocking=False):
                operation.close()
                raise TelegramFailure('busy', 'Telegram transport is at capacity.')
            future = asyncio.run_coroutine_threadsafe(operation, self.loop)
            future.add_done_callback(lambda _: self._slots.release())
        try:
            return future.result(timeout)
        except FutureTimeout:
            future.cancel()
            raise TelegramFailure('uncertain', 'Telegram operation timed out; its outcome is unknown.') from None

    def close(self):
        with self._lock:
            if self._closing:
                return
            self._closing = True
            self.loop.call_soon_threadsafe(self._stopped.set)
        self._thread.join(timeout=3)


_runtime: _Runtime | None = None
_runtime_lock = Lock()


def _after_fork():
    global _runtime, _runtime_lock
    _runtime = None
    _runtime_lock = Lock()


def _process_runtime() -> _Runtime:
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            _runtime = _Runtime()
        return _runtime


def _shutdown():
    if _runtime is not None:
        _runtime.close()


if sys.platform != 'win32':
    os.register_at_fork(after_in_child=_after_fork)
atexit.register(_shutdown)


def _failure(exc: Exception) -> TelegramFailure:
    if isinstance(exc, (TokenValidationError, TelegramUnauthorizedError)):
        return TelegramFailure('credentials_invalid', 'Telegram bot credentials are invalid.')
    if isinstance(exc, TelegramRetryAfter):
        return TelegramFailure('flood_control', 'Telegram requested a delivery pause.', retry_after=exc.retry_after)
    if isinstance(exc, TelegramMigrateToChat):
        return TelegramFailure('chat_migrated', 'Telegram chat has migrated to a supergroup.',
                               migrate_to_chat_id=exc.migrate_to_chat_id)
    if isinstance(exc, (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound)):
        message = exc.message.lower()
        for part, code, description in (
            ('blocked by the user', 'destination_blocked', 'The user blocked the Telegram bot.'),
            ("can't initiate conversation", 'destination_not_started', 'The user has not started the Telegram bot.'),
            ('user is deactivated', 'destination_unavailable', 'Telegram could not find the destination.'),
            ('chat not found', 'destination_unavailable', 'Telegram could not find the destination.'),
            ('bot was kicked', 'bot_removed', 'The Telegram bot was removed from the destination.'),
            ('bot is not a member', 'bot_removed', 'The Telegram bot is not in the destination.'),
            ('not enough rights', 'permission_denied', 'The Telegram bot lacks the required permission.'),
            ('have no rights', 'permission_denied', 'The Telegram bot lacks the required permission.'),
            ('not enough permissions', 'permission_denied', 'The Telegram bot lacks the required permission.'),
            ('chat_write_forbidden', 'permission_denied', 'The Telegram bot lacks the required permission.'),
        ):
            if part in message:
                return TelegramFailure(code, description)
        if isinstance(exc, TelegramForbiddenError):
            return TelegramFailure('forbidden', 'Telegram forbids this operation.')
    if isinstance(exc, (TelegramNetworkError, TelegramServerError, ClientDecodeError, ClientError, TimeoutError)):
        return TelegramFailure('uncertain', 'Telegram did not confirm the operation; its outcome is unknown.')
    return TelegramFailure('invalid_request', 'Telegram rejected the operation.')


async def _call(runtime: _Runtime, token: str, method_name: str, payload: dict[str, Any]) -> Any:
    method_type = _METHODS[method_name]
    try:
        result = await runtime.bot(token)(method_type.model_validate(payload))
    except TelegramBadRequest as exc:
        message = exc.message.lower()
        if (method_name in _DELETE_METHODS
                and ('message to delete not found' in message or 'message_id_invalid' in message)):
            return True
        if method_name in _EDIT_METHODS and 'message is not modified' in message:
            return True
        if method_name == 'editMessageText' and any(part in message for part in (
                'message to edit not found', "message can't be edited", 'message_id_invalid')):
            raise TelegramFailure('message_edit_unavailable', 'Telegram could not edit the original message.') from None
        raise _failure(exc) from None
    except (TelegramAPIError, ClientDecodeError, TokenValidationError, ValidationError) as exc:
        raise _failure(exc) from None
    return _wire_result(result)


def call_telegram(token: str, method_name: str, payload: dict[str, Any]) -> Any:
    if method_name not in _METHODS:
        raise TelegramFailure('unsupported_method', 'Unsupported Telegram operation.')
    runtime = _process_runtime()
    return runtime.run(_call(runtime, token, method_name, payload))


async def _download(runtime: _Runtime, token: str, file_id: str, limit: int) -> TelegramUpload:
    try:
        bot = runtime.bot(token)
        file = await bot.get_file(file_id)
        if file.file_size is not None and file.file_size > limit:
            raise TelegramFailure('file_too_large', 'Telegram file exceeds the download limit.')
        if not file.file_path:
            raise TelegramFailure('file_unavailable', 'Telegram did not provide a downloadable file.')
        upload = TelegramUpload(file.file_path.rsplit('/', 1)[-1] or 'telegram-file', limit)
        await bot.download_file(file.file_path, destination=upload, timeout=_TIMEOUT)
        return upload
    except (TelegramAPIError, ClientDecodeError, ClientError, TokenValidationError, ValidationError, TimeoutError) as exc:
        raise _failure(exc) from None


def download_telegram_file(token: str, file_id: str, max_bytes: int | None) -> TelegramUpload:
    limit = min(max_bytes if max_bytes is not None else _MAX_DOWNLOAD_BYTES, _MAX_DOWNLOAD_BYTES)
    runtime = _process_runtime()
    return runtime.run(_download(runtime, token, file_id, limit), timeout=2 * _TIMEOUT + 2)
