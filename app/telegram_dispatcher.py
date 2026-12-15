"""Typed webhook routing without moving Flask business transactions off-thread."""

from dataclasses import dataclass
import re
from typing import Literal

from aiogram import Dispatcher, Router
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message, Update

from .telegram_client import TelegramFailure, _Runtime, _process_runtime


@dataclass(frozen=True)
class WebhookDispatch:
    kind: Literal['message', 'edited', 'callback', 'membership', 'group_member']
    event: Message | CallbackQuery | ChatMemberUpdated
    command: str = ''
    args: str = ''
    addressed_elsewhere: bool = False


_router = Router(name='group-test-tracker')
_command_filter = Command(re.compile(r'[A-Za-z0-9_]+\Z'), ignore_mention=True)


@_router.message(_command_filter)
@_router.channel_post(_command_filter)
async def _command(event: Message, command: CommandObject, bot_username: str):
    mention = command.mention
    return WebhookDispatch(
        'message', event, '/' + command.command.lower(), (command.args or '').strip(),
        bool(mention and mention.casefold() != bot_username.casefold()),
    )


@_router.message()
@_router.channel_post()
async def _message(event: Message):
    return WebhookDispatch('message', event)


@_router.edited_message()
@_router.edited_channel_post()
async def _edited(event: Message):
    return WebhookDispatch('edited', event)


@_router.callback_query()
async def _callback(event: CallbackQuery):
    return WebhookDispatch('callback', event)


@_router.my_chat_member()
async def _membership(event: ChatMemberUpdated):
    return WebhookDispatch('membership', event)


@_router.chat_member()
async def _group_member(event: ChatMemberUpdated):
    return WebhookDispatch('group_member', event)


_dispatcher = Dispatcher(disable_fsm=True)
_dispatcher.include_router(_router)
HANDLED_UPDATES = tuple(_dispatcher.resolve_used_update_types())


async def _dispatch(runtime: _Runtime, update: Update, bot_username: str) -> WebhookDispatch:
    # Routing is deliberately offline: a configured username is passed to the
    # command handler and no router calls the Bot API or uses its credentials.
    result = await _dispatcher.feed_update(runtime.bot('0:offline-dispatcher'), update, bot_username=bot_username)
    if not isinstance(result, WebhookDispatch):
        raise TelegramFailure('dispatch_unhandled', 'Telegram dispatcher could not route the update.')
    return result


def dispatch_update(update: Update, bot_username: str) -> WebhookDispatch:
    runtime = _process_runtime()
    return runtime.run(_dispatch(runtime, update, bot_username.strip().lstrip('@')), timeout=1)
