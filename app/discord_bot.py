"""Discord bot runtime for Group Test Manager."""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import re
import time
from collections import Counter
from contextlib import AsyncExitStack
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import discord
import regex
from aiohttp import ClientError, ClientSession, ClientTimeout
from discord import app_commands
from discord.ext import commands
from sqlalchemy.exc import IntegrityError

from . import create_app, db
from .saas import subscription_access_allowed
from .service_urls import public_url
from .models import (
    DiscordCommandInvocation,
    GroupTest,
    NotificationConfig,
    Participation,
    TelegramCommandTemplate,
    User,
)
from .branding import brand_text, bot_credit
from .bot_identity import claim_link_token
from .discord_delivery import INVALID_TOKEN_KEY, gateway_lease, poll_discord_delivery, retry_after, token_fingerprint, valid_snowflake, webhook_config
from .discord_state import clear_destination_block, gateway_health, metric_totals, read_state, reserve_interaction, set_setting, write_state
from .notifications import _get_config, append_notification_log, render_notification_template, send_discord_status_channel_message
from .public_results_bot import public_result_tag_page, public_results_for_tag_page
from .storage import StorageConfigurationError, StorageReadError, read_result_file
from .telegram_queue import queue_guard

APP = None
_OWNING_APP = ContextVar('discord_owning_app', default=None)

COMMAND_SYNC_REQUEST_KEY = 'discord_command_sync_request_id'
COMMAND_SYNC_PROCESSED_KEY = 'discord_command_sync_processed_id'
COMMAND_SYNC_STATUS_KEY = 'discord_command_sync_status'
COMMAND_SYNC_STATE_KEY = 'discord_command_sync_state'
COMMAND_SYNC_POLL_SECONDS = 5
COMMAND_DEFINITION_REFRESH_SECONDS = 60
DISCORD_COMMAND_MEDIA_MAX_BYTES = 8 * 1024 * 1024


def _append_bot_log(message, debug=False):
    """Write through Flask-backed notification logging from bot lifecycle hooks."""
    with _owning_app().app_context():
        return append_notification_log(message, debug=debug)


def _send_bot_status_message(body):
    """Send a configured status message from outside a Flask request context."""
    with _owning_app().app_context():
        return send_discord_status_channel_message(body)


def _config_value(key, default=None):
    with _owning_app().app_context():
        return _get_config(key, default)


def _record_command_sync_result(request_id, status, state, *, completed):
    """Persist the latest processed request so web and worker processes can coordinate."""
    with _owning_app().app_context():
        queue_guard('discord-command-sync')
        if completed and request_id:
            set_setting(COMMAND_SYNC_PROCESSED_KEY, request_id)
        if not request_id or request_id == _get_config(COMMAND_SYNC_REQUEST_KEY):
            set_setting(COMMAND_SYNC_STATUS_KEY, str(status or '')[:500])
        write_state(COMMAND_SYNC_STATE_KEY, state)
        db.session.commit()


def _command_sync_inputs():
    return (
        str(_get_config('discord_guild_id') or '').strip(),
        str(_get_config(COMMAND_SYNC_REQUEST_KEY) or '').strip(),
        str(_get_config(COMMAND_SYNC_PROCESSED_KEY) or '').strip(),
        read_state(COMMAND_SYNC_STATE_KEY),
    )


def _command_scope_owned(commands_found, current_names, owned_ids):
    return all(
        (command.type == discord.AppCommandType.chat_input
         and (command.name in current_names or str(command.id) in owned_ids))
        or (command.type == discord.AppCommandType.message and command.name == 'Learn fact'
            and (command.name in current_names or str(command.id) in owned_ids))
        for command in commands_found
    )


def _builtin_enabled(command_name):
    return str(_config_value(f'builtin_{command_name}_enabled', 'true')).lower() == 'true'


def _normalize_command_name(command_name):
    command_name = str(command_name or "").strip().lower().lstrip("/")
    command_name = command_name.replace(" ", "-")
    command_name = re.sub(r"[^a-z0-9_-]", "", command_name)
    return command_name[:32]


def _discord_display_name(interaction):
    user = interaction.user
    display_name = getattr(user, "display_name", None) or getattr(user, "global_name", None)
    return str(display_name or getattr(user, "name", "")).strip() or "Discord user"


def _get_user_by_discord_id(discord_user_id):
    return User.query.filter_by(discord_user_id=str(discord_user_id)).first()


def _claim_discord_link(token_value, discord_user_id, discord_username):
    """Consume a link token through the shared identity layer.

    Returns ``(user, error)`` with error None on success. Reason names keep the
    spelling this module's callers already branch on.
    """
    user, reason = claim_link_token(
        "discord",
        token_value,
        external_id=discord_user_id,
        username=discord_username,
    )
    if reason != "ok":
        return None, {"external-owned": "discord-owned"}.get(reason, reason)

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return None, "conflict"
    return user, None


def _build_help_text():
    base_lines = [
        "Available Discord commands:",
        "/start <token> - link your Discord account",
        "/help - show this help",
        "/tests - list tests you can see",
        "/mytests - list your pending/approved/denied tests",
        "/status <test id> - check a test status",
        "/join <test id> - request to join a recruiting test",
    ]
    with _owning_app().app_context():
        custom_commands = TelegramCommandTemplate.query.filter_by(is_active=True).filter(~TelegramCommandTemplate.command.in_(['/publicresults', '/learn'])).order_by(TelegramCommandTemplate.command.asc()).all()
        if custom_commands:
            base_lines.append("")
            base_lines.append("Custom commands:")
            for template in custom_commands:
                base_lines.append(f"/{_normalize_command_name(template.command)} - {template.description or 'Custom reply'}")
        credit = bot_credit(format='markdown')
        if credit:
            base_lines[0] = brand_text('Group Test Manager on Discord:')
    return "\n".join(base_lines) + credit


async def _run_db(fn, *args, **kwargs):
    return await asyncio.to_thread(_run_db_sync, fn, *args, **kwargs)


def _run_db_sync(fn, *args, **kwargs):
    with _owning_app().app_context():
        return fn(*args, **kwargs)


def _owning_app():
    return _OWNING_APP.get() or APP


def _linked_user_response(discord_user_id, builder, *args):
    user = _get_user_by_discord_id(discord_user_id)
    if user is None:
        return "Your Discord account is not linked yet. Run /start <token> from your profile."
    if not user.is_active:
        return brand_text("This Group Test Manager account is deactivated. Contact an administrator.")
    return builder(user, *args)


def _link_discord_account(token_value, discord_user_id, discord_username):
    user, link_error = _claim_discord_link(token_value, discord_user_id, discord_username)
    if link_error == "invalid":
        return "That link token is invalid or expired. Generate a new token from your profile."
    if link_error == "discord-owned":
        return "This Discord account is already linked to a different user."
    if link_error == "user-owned":
        return brand_text("This Group Test Manager account is already linked to a different Discord account.")
    if link_error == "username-owned":
        return "That Discord username is already recorded on another account. Contact an administrator to resolve it before linking."
    if link_error == "inactive-user":
        return brand_text("This Group Test Manager account is deactivated. Contact an administrator.")
    if link_error in {"missing-user", "conflict"} or user is None:
        return "The linked user no longer exists or the link was claimed concurrently."
    return "Discord account linked successfully."


def _build_status_response(user, test_id):
    _, text = _build_status_text(user, test_id)
    return text


def _build_join_response(user, test_id):
    _, text = _request_join_test(user, test_id)
    return text


def _public_results_discord_page(tag_id=None, page=1):
    if tag_id is None:
        tags, page, total_pages = public_result_tag_page(page)
        if not tags:
            return 'No Public Results Available.', None, []
        return (
            f'Public Result Tags (page {page}/{total_pages}):',
            ('tags', page, total_pages),
            [(tag.id, tag.name) for tag in tags],
        )

    tag, results, page, total_pages = public_results_for_tag_page(tag_id, page)
    if tag is None or not results:
        return 'No Public Results Available.', ('empty',), []
    lines = [f'Public Results for {tag.name} (page {page}/{total_pages}):']
    for result in results:
        lines.append(f'- {result.title} ({result.created_at.strftime("%Y-%m-%d")})')
    service_base_url = str(_config_value('service_base_url') or '').strip()
    items = [
        (result.title, _discord_public_result_url(result, service_base_url)) for result in results
    ]
    if any(not url for _, url in items):
        lines.append('Result links are unavailable. Ask an administrator to configure the public application URL.')
    return '\n'.join(lines), ('results', tag.id, page, total_pages), items


def _discord_public_result_url(result, service_base_url=''):
    return public_url('main.public_result_detail', config={'service_base_url': service_base_url},
                      result_id=result.id) or None


def _run_discord_public_results(user_id, channel_id, guild_id):
    allowed, message = _discord_public_results_access(user_id, channel_id, guild_id)
    if not allowed:
        return message, None
    body, state, items = _public_results_discord_page()
    return body, (*state, items)


def _discord_public_results_access(user_id, channel_id, guild_id):
    enabled = str((NotificationConfig.query.filter_by(key='builtin_publicresults_enabled').first() or type('Config', (), {'value': 'true'})()).value).lower() == 'true'
    if not enabled:
        return False, 'This command is currently disabled.'
    allow_non_private = str((NotificationConfig.query.filter_by(key='builtin_publicresults_allow_non_private').first() or type('Config', (), {'value': 'false'})()).value).lower() == 'true'
    if guild_id is not None and not allow_non_private:
        return False, 'This command is limited to direct messages only.'
    allowed_chats = {entry.strip() for entry in str((NotificationConfig.query.filter_by(key='builtin_publicresults_allowed_chat_ids').first() or type('Config', (), {'value': ''})()).value or '').split(',') if entry.strip()}
    if allowed_chats and str(channel_id) not in allowed_chats and str(guild_id) not in allowed_chats:
        return False, 'This command is not enabled in this Discord server or channel.'
    allowed_threads = {entry.strip() for entry in str((NotificationConfig.query.filter_by(key='builtin_publicresults_allowed_thread_ids').first() or type('Config', (), {'value': ''})()).value or '').split(',') if entry.strip()}
    if allowed_threads:
        return False, 'This command is not enabled in this Discord thread.'
    if guild_id is None:
        dm_user = _get_user_by_discord_id(user_id)
        if dm_user is None:
            return False, 'Your Discord account is not linked yet. Run /start <token> from your profile.'
        if not dm_user.is_active:
            return False, brand_text('This Group Test Manager account is deactivated. Contact an administrator.')
    return True, None


def _is_expired_error(error):
    return isinstance(error, discord.HTTPException) and error.code in {10015, 10062, 50027}


def _interaction_metric(interaction, category):
    if isinstance(interaction, discord.Interaction) and isinstance(interaction.client, DiscordBot):
        samples = interaction.client.interaction_samples
        samples[category] += 1
        if category in {'ack', 'completion'}:
            elapsed = (datetime.now(timezone.utc) - interaction.created_at).total_seconds()
            samples[f'{category}_ms'] += max(0, round(elapsed * 1000))


async def _interaction_operation(interaction, category, action, **kwargs):
    try:
        await action(**kwargs)
    except discord.HTTPException as exc:
        if not _is_expired_error(exc):
            raise
        _interaction_metric(interaction, 'interaction_expired')
        return False
    _interaction_metric(interaction, category)
    return True


async def _defer(interaction, **kwargs):
    if not await _interaction_operation(interaction, 'ack', interaction.response.defer, **kwargs):
        return False
    if isinstance(interaction, discord.Interaction) and isinstance(interaction.client, DiscordBot):
        if not interaction.client.has_gateway_lease() or not subscription_access_allowed('discord_bot'):
            await _edit_response(interaction, content='Discord is restarting. Please run the command again shortly.')
            return False
    return True


async def _edit_response(interaction, **kwargs):
    return await _interaction_operation(interaction, 'completion', interaction.edit_original_response, **kwargs)


class PublicResultsView(discord.ui.View):
    def __init__(self, state, timeout=900, *, owner_id=None):
        super().__init__(timeout=timeout)
        self.state = state
        self.owner_id = owner_id
        self._build_buttons()

    async def interaction_check(self, interaction):
        if self.owner_id is None or self.owner_id == interaction.user.id:
            return True
        await _interaction_operation(interaction, 'ack', interaction.response.send_message,
                                     content='Reopen /publicresults to use your own menu.', ephemeral=True)
        return False

    async def on_error(self, interaction, error, item):
        await _interaction_error_response(interaction, error, 'Discord could not update that menu. Run /publicresults again.')

    def _build_buttons(self):
        if self.state[0] == 'tags':
            _, page, total_pages, items = self.state
            for tag_id, tag_name in items:
                button = discord.ui.Button(label=tag_name[:80], style=discord.ButtonStyle.secondary)
                button.callback = self._tag_callback(tag_id)
                self.add_item(button)
            if page > 1:
                button = discord.ui.Button(label='Previous', style=discord.ButtonStyle.primary)
                button.callback = self._tags_page_callback(page - 1)
                self.add_item(button)
            if page < total_pages:
                button = discord.ui.Button(label='Next', style=discord.ButtonStyle.primary)
                button.callback = self._tags_page_callback(page + 1)
                self.add_item(button)
            close = discord.ui.Button(label='Close', style=discord.ButtonStyle.danger)
            close.callback = self._close_callback()
            self.add_item(close)
            return

        if self.state[0] != 'results':
            back = discord.ui.Button(label='Back to Tags', style=discord.ButtonStyle.secondary)
            back.callback = self._tags_page_callback(1)
            self.add_item(back)
            close = discord.ui.Button(label='Close', style=discord.ButtonStyle.danger)
            close.callback = self._close_callback()
            self.add_item(close)
            return

        _, tag_id, page, total_pages, items = self.state
        for title, result_link in items:
            if result_link:
                button = discord.ui.Button(
                    label=f'COA: {title}'[:80],
                    style=discord.ButtonStyle.link,
                    url=result_link,
                )
            else:
                button = discord.ui.Button(
                    label=f'COA unavailable: {title}'[:80],
                    style=discord.ButtonStyle.secondary,
                    disabled=True,
                )
            self.add_item(button)
        back = discord.ui.Button(label='Back to Tags', style=discord.ButtonStyle.secondary)
        back.callback = self._tags_page_callback(1)
        self.add_item(back)
        if page > 1:
            button = discord.ui.Button(label='Previous', style=discord.ButtonStyle.primary)
            button.callback = self._results_page_callback(tag_id, page - 1)
            self.add_item(button)
        if page < total_pages:
            button = discord.ui.Button(label='Next', style=discord.ButtonStyle.primary)
            button.callback = self._results_page_callback(tag_id, page + 1)
            self.add_item(button)
        close = discord.ui.Button(label='Close', style=discord.ButtonStyle.danger)
        close.callback = self._close_callback()
        self.add_item(close)

    def _render_callback(self, tag_id, page):
        async def callback(button_interaction):
            if not await _defer(button_interaction):
                return
            try:
                allowed, message = await _run_db(
                    _discord_public_results_access,
                    button_interaction.user.id,
                    button_interaction.channel_id,
                    button_interaction.guild_id,
                )
                if not allowed:
                    await _edit_response(button_interaction, content=message, view=None)
                    return
                body, state, items = await _run_db(_public_results_discord_page, tag_id, page)
                if state and state[0] in {'tags', 'results'}:
                    next_view = PublicResultsView((*state, items), owner_id=self.owner_id)
                elif state:
                    next_view = PublicResultsView(state, owner_id=self.owner_id)
                else:
                    next_view = None
                await _edit_response(button_interaction, content=body, view=next_view)
            except Exception as exc:
                _append_bot_log(
                    'discord: publicresults callback failed '
                    f'tag={tag_id or "tags"} page={page} error={type(exc).__name__}'
                )
                await _interaction_error_response(
                    button_interaction, exc, 'Discord could not load those Public Results. Please try again.',
                    view=self,
                )
        return callback

    def _tag_callback(self, tag_id):
        return self._render_callback(tag_id, 1)

    def _tags_page_callback(self, page):
        return self._render_callback(None, page)

    def _results_page_callback(self, tag_id, page):
        return self._render_callback(tag_id, page)

    def _close_callback(self):
        async def callback(button_interaction):
            if await _defer(button_interaction):
                await _interaction_operation(button_interaction, 'completion', button_interaction.delete_original_response)
        return callback


def _visible_tests_for_user(user):
    tests = GroupTest.query.order_by(GroupTest.id.asc()).all()
    if user.is_admin:
        return tests
    return [test for test in tests if test.can_user_see(user)]


def _participation_rows_for_user(user):
    return (
        db.session.query(Participation, GroupTest)
        .join(GroupTest, GroupTest.id == Participation.group_test_id)
        .filter(Participation.user_id == user.id)
        .order_by(GroupTest.id.asc())
        .all()
    )


def _format_test_line(test, user=None):
    status_label = str(test.status or "").replace("_", " ").title() or "Unknown"
    line = f"#{test.id} {test.title} - {status_label}"
    if user is not None:
        participation = Participation.query.filter_by(group_test_id=test.id, user_id=user.id).first()
        if participation is not None:
            if participation.approved:
                line += " - approved"
            elif participation.denied:
                line += " - denied"
            else:
                line += " - pending"
    return line


def _build_tests_text(user):
    tests = _visible_tests_for_user(user)
    if not tests:
        return "No visible tests right now."

    lines = ["Visible tests:"]
    for test in tests:
        lines.append(f"- {_format_test_line(test, user)}")
        if test.status == 'recruiting':
            lines.append(f"  /status {test.id}")
            lines.append(f"  /join {test.id}")
        else:
            lines.append(f"  /status {test.id}")
    return "\n".join(lines)


def _build_mytests_text(user):
    rows = _participation_rows_for_user(user)
    if not rows:
        return "You do not have any test requests yet."

    lines = ["Your test requests:"]
    for participation, test in rows:
        if participation.approved:
            state = 'approved'
        elif participation.denied:
            state = 'denied'
        else:
            state = 'pending'
        lines.append(f"- #{test.id} {test.title} - {state}")
        lines.append(f"  /status {test.id}")
        if state == 'approved' and test.status == 'recruiting':
            lines.append(f"  /join {test.id}")
    return "\n".join(lines)


def _build_status_text(user, test_id):
    test = GroupTest.query.get(test_id)
    if test is None:
        return None, "No test found for that id."
    if not test.can_user_see(user) and not user.is_admin:
        participation = Participation.query.filter_by(group_test_id=test.id, user_id=user.id).first()
        if participation is None:
            return None, "You do not have access to that test."

    participation = Participation.query.filter_by(group_test_id=test.id, user_id=user.id).first()
    status_label = str(test.status or "").replace("_", " ").title() or "Unknown"
    lines = [f"#{test.id} {test.title}", f"Status: {status_label}"]
    if participation is not None:
        if participation.approved:
            lines.append("Your participation: approved")
        elif participation.denied:
            lines.append(f"Your participation: denied{f' ({participation.denied_reason})' if participation.denied_reason else ''}")
        else:
            lines.append("Your participation: pending")
    elif test.status == 'recruiting':
        lines.append("You can request to join this test.")
    return test, "\n".join(lines)


def _request_join_test(user, test_id):
    test = GroupTest.query.get(test_id)
    if test is None:
        return None, "No test found for that id."
    if test.status != 'recruiting':
        return None, "This test is not accepting new requests right now."
    if not test.can_user_see(user):
        return None, "You are not allowed to see this test."

    existing = Participation.query.filter_by(group_test_id=test.id, user_id=user.id).first()
    if existing is not None:
        if existing.approved:
            return test, "You are already approved for this test."
        if existing.denied:
            return test, "This request was denied. Contact an admin if you need it reopened."
        return test, "You already have a pending request for this test."

    participation = Participation(
        group_test_id=test.id,
        user_id=user.id,
        name=user.username,
        tg_username=user.tg_username,
        us_based=True,
        state=None,
        vial_donor=False,
        notes='Requested from Discord',
        denied=False,
        denied_at=None,
        denied_reason=None,
        approved=False,
    )
    db.session.add(participation)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if Participation.query.filter_by(group_test_id=test_id, user_id=user.id).first() is None:
            raise
        return test, "You already have a request for this test."
    return test, "Your request was submitted successfully."


def _check_custom_command_scope(template, interaction):
    channel_id = str(interaction.channel_id or "").strip()
    guild_id = str(interaction.guild_id or "").strip()
    if interaction.guild_id is not None and not template.allow_non_private:
        return False, "This command is limited to direct messages only."

    allowed_chat_ids = {entry.strip() for entry in str(template.allowed_chat_ids or "").split(',') if entry.strip()}
    allowed_thread_ids = {entry.strip() for entry in str(template.allowed_thread_ids or "").split(',') if entry.strip()}
    if allowed_chat_ids and channel_id not in allowed_chat_ids and guild_id not in allowed_chat_ids:
        return False, "This command is not enabled in this Discord channel or server."
    if allowed_thread_ids and channel_id not in allowed_thread_ids:
        return False, "This command is not enabled in this Discord thread."
    return True, None


def _check_custom_command_args(template, args_text):
    args_text = str(args_text or "").strip()
    if len(args_text) > 2000:
        return False, 'This command accepts at most 2000 characters.'
    policy = str(template.args_policy or 'any').strip().lower()
    if policy == 'none' and args_text:
        return False, 'This command does not accept arguments.'
    if policy == 'required' and not args_text:
        return False, 'This command requires arguments.'
    if policy == 'regex':
        pattern = str(template.args_regex or '').strip()
        if not pattern:
            return True, None
        try:
            if not regex.fullmatch(pattern, args_text, timeout=0.025):
                return False, template.args_help_text or 'The provided arguments do not match the required format.'
        except regex.error:
            return False, 'This command has an invalid argument pattern.'
        except TimeoutError:
            return False, 'This command could not validate the supplied arguments. Contact an administrator.'
    return True, None


def _custom_command_rate_limited(template, channel_id):
    window_seconds = template.rate_limit_window_seconds
    max_calls = template.rate_limit_max_calls
    if not window_seconds or not max_calls:
        return False

    threshold = datetime.utcnow() - timedelta(seconds=int(window_seconds))
    calls = (
        DiscordCommandInvocation.query
        .with_entities(DiscordCommandInvocation.id)
        .filter(
            DiscordCommandInvocation.command_template_id == template.id,
            DiscordCommandInvocation.channel_id == str(channel_id),
            DiscordCommandInvocation.created_at >= threshold,
        )
        .with_for_update()
        .limit(int(max_calls))
        .all()
    )
    return len(calls) >= int(max_calls)


def _record_custom_command_invocation(template, channel_id):
    db.session.add(DiscordCommandInvocation(command_template_id=template.id, channel_id=str(channel_id)))
    db.session.commit()


def _render_custom_command_reply(template, interaction, args_text):
    user = interaction.user
    context = {
        'username': _discord_display_name(interaction),
        'discord_username': _discord_display_name(interaction),
        'discord_user_id': str(user.id),
        'args': args_text,
        'command': _normalize_command_name(template.command),
        'display_name': _discord_display_name(interaction),
    }
    return render_notification_template(template.reply_text, context)


def _discord_command_media_filename(object_key):
    extension = os.path.splitext(str(object_key or '').lower())[1]
    if extension not in {'.gif', '.jpg', '.jpeg', '.png', '.webp', '.mp4'}:
        extension = '.bin'
    return f'command-media{extension}'


def _discord_command_content(value):
    content = str(value or '').strip()
    if len(content) <= 2000:
        return content
    return f'{content[:1997]}...'


async def _edit_discord_command_response(interaction, response):
    if not isinstance(response, dict):
        response = {'content': response}

    content = _discord_command_content(response.get('content'))
    media_bytes = response.get('media_bytes')
    attachments = []
    if media_bytes:
        attachments.append(discord.File(
            io.BytesIO(media_bytes),
            filename=response.get('media_filename') or 'command-media.bin',
        ))
    if not content and not attachments:
        content = 'Command completed without a configured response.'

    await interaction.edit_original_response(
        content=content or None,
        attachments=attachments,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def _run_dynamic_command(template_id, discord_user_id, display_name, channel_id, guild_id, args_text):
    template = db.session.get(TelegramCommandTemplate, template_id)
    if template is None or not template.is_active:
        return "This command is no longer active."

    user = _get_user_by_discord_id(discord_user_id)
    if user is None:
        return "Your Discord account is not linked yet. Run /start <token> from your profile."
    if not user.is_active:
        return brand_text("This Group Test Manager account is deactivated. Contact an administrator.")

    class CommandInteraction:
        def __init__(self):
            self.channel_id = channel_id
            self.guild_id = guild_id
            self.user = type("DiscordCommandUser", (), {
                "id": discord_user_id,
                "display_name": display_name,
                "global_name": display_name,
                "name": display_name,
            })()

    command_interaction = CommandInteraction()
    allowed, scope_message = _check_custom_command_scope(template, command_interaction)
    if not allowed:
        return scope_message

    args_ok, args_message = _check_custom_command_args(template, args_text)
    if not args_ok:
        return args_message

    queue_guard(f'discord-command:{template.id}')
    if _custom_command_rate_limited(template, channel_id) or not reserve_interaction(discord_user_id, channel_id, guild_id):
        db.session.rollback()
        return template.rate_limit_message or 'This command is temporarily rate limited.'

    reply_text = _render_custom_command_reply(template, command_interaction, args_text)
    _record_custom_command_invocation(template, channel_id)
    if not template.response_image_key:
        return reply_text or "Command completed without a configured response."

    try:
        media_bytes, _ = read_result_file(
            template.response_image_key,
            DISCORD_COMMAND_MEDIA_MAX_BYTES,
        )
    except (StorageConfigurationError, StorageReadError) as exc:
        append_notification_log(
            f'discord: custom command media unavailable: {type(exc).__name__}'
        )
        return reply_text or 'The configured command media is temporarily unavailable.'

    return {
        'content': reply_text,
        'media_bytes': media_bytes,
        'media_filename': _discord_command_media_filename(template.response_image_key),
    }


async def _interaction_error_response(interaction, error, message, **kwargs):
    original = getattr(error, 'original', error)
    if _is_expired_error(original):
        _interaction_metric(interaction, 'interaction_expired')
        return
    try:
        if interaction.response.is_done():
            await _edit_response(interaction, content=message, **kwargs)
        else:
            await _interaction_operation(interaction, 'ack', interaction.response.send_message,
                                         content=message, ephemeral=True)
    except (discord.HTTPException, discord.RateLimited, TimeoutError, ClientError, OSError) as exc:
        _append_bot_log(f'discord: interaction error response failed: {type(exc).__name__}')


def _discord_question(user, channel, guild, question, reply_id, choice, mentioned):
    from .result_chat import ask

    linked = _get_user_by_discord_id(user)
    if linked and not linked.is_active:
        return None
    if not _discord_public_results_access(user, channel, guild)[0]:
        return None
    return ask(f'dc:{user}:{channel}', f'dc:{user}', question, reply_id, choice, mentioned)


async def _send_result_answer(author, channel, guild_id, answer):
    from .result_chat import remember

    view = discord.ui.View(timeout=900)
    for label, url in answer.links:
        view.add_item(discord.ui.Button(label=label[:80], url=url))
    for label, value in answer.choices:
        button = discord.ui.Button(label=label[:80], style=discord.ButtonStyle.secondary)

        async def select_result(interaction, selection=value):
            if interaction.user.id != author.id:
                await interaction.response.send_message('Please ask your own question.', ephemeral=True)
                return
            if not await _defer(interaction, thinking=True, ephemeral=True):
                return
            result = await _run_db(_discord_question, author.id, channel.id, guild_id,
                                   '', interaction.message.id, selection, False)
            if result:
                await _send_result_answer(author, channel, guild_id, result)
                await interaction.delete_original_response()
            else:
                await _edit_response(interaction, content='This selection is unavailable. Please ask again.')

        button.callback = select_result
        view.add_item(button)
    target = author if answer.private else channel
    text = discord.utils.escape_markdown(answer.text)[:2000]
    footer = discord.utils.escape_markdown(answer.debug)
    if footer and len(text) + len(footer) + 2 <= 2000:
        text += '\n\n' + footer
        footer = ''
    try:
        sent = await target.send(text,
                                 view=view if view.children else None,
                                 allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
    except discord.Forbidden:
        if answer.private and guild_id is not None:
            await channel.send('I could not deliver the private reply. Check your direct message settings.')
            return
        raise
    scope = f'dc:{author.id}:{channel.id}'
    await _run_db(remember, scope, sent.id, answer)
    if answer.private and guild_id is not None:
        await _run_db(remember, f'dc:{author.id}:{sent.channel.id}', sent.id, answer)
    if footer:
        try:
            await target.send(footer, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
        except discord.HTTPException:
            _append_bot_log('discord: assistant debug footer could not be delivered', debug=True)


class DiscordBot(commands.Bot):
    async def on_message(self, message):
        if (message.author.bot or not self.has_gateway_lease() or not subscription_access_allowed('discord_bot')
                or not message.content):
            return
        mention = re.compile(rf'<@!?{self.user.id}>')
        mentioned = bool(mention.search(message.content))
        reply_id = message.reference.message_id if message.reference else None
        if not mentioned and not reply_id:
            return
        guild_id = message.guild.id if message.guild else None
        question = mention.sub('', message.content).strip(' ,')
        answer = await _run_db(_discord_question, message.author.id, message.channel.id, guild_id,
                               question, reply_id, None, mentioned)
        if answer:
            await _send_result_answer(message.author, message.channel, guild_id, answer)

    credential_identity = ''
    has_gateway_lease = staticmethod(lambda: True)

    async def on_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        _append_bot_log(f"discord: application command failed: {type(error).__name__}")
        await _interaction_error_response(interaction, error, 'Discord could not complete that command. Please try again shortly.')

    async def setup_hook(self):
        self.interaction_samples = Counter()
        self.tree.on_error = self.on_app_command_error
        self._dynamic_command_names = set()
        self._register_static_commands()
        self._register_dynamic_commands(await _run_db(_command_definitions))
        self._next_definition_refresh = 0
        self._sync_observed_request = None
        self._command_sync_watcher_task = asyncio.create_task(
            self._watch_command_sync_requests(),
            name='discord-command-sync-watcher',
        )

    def _register_static_commands(self):
        async def teach(interaction, fact, *, source=False):
            from .bot_facts import manage
            from .saas import entitlement_enabled

            guild_id = getattr(interaction, 'guild_id', None)
            if not await _defer(interaction, ephemeral=guild_id is None, thinking=True):
                return
            response = None
            if not await _run_db(entitlement_enabled, 'result_analysis'):
                response = 'Bot facts are unavailable.'
            elif guild_id is not None:
                allowed, reason = await _run_db(
                    _discord_public_results_access, interaction.user.id, interaction.channel_id, guild_id)
                if not allowed:
                    response = reason
            if response is None:
                response = await _run_db(
                    manage, 'dc', interaction.user.id, fact, source=source,
                    check_group_admin=(lambda: interaction.permissions.administrator) if guild_id else None,
                )
            edited = await _edit_response(interaction, content=discord.utils.escape_markdown(response)[:2000],
                                          allowed_mentions=discord.AllowedMentions.none())
            if edited and guild_id is not None:
                status = await interaction.original_response()
                await status.delete(delay=30)

        @self.tree.command(name="learn", description="Server or GTM admins can publish public facts for both bots.")
        @app_commands.describe(fact="Public text for both bots, list, or forget ID")
        async def learn_command(interaction: discord.Interaction, fact: str | None = None):
            await teach(interaction, fact)

        @self.tree.context_menu(name="Learn fact")
        async def learn_message(interaction: discord.Interaction, message: discord.Message):
            snapshots = message.message_snapshots
            content = snapshots[0].content if snapshots else message.content
            await teach(interaction, content, source=True)

        @self.tree.command(name="help", description="Show available commands")
        async def help_command(interaction: discord.Interaction):
            if not await _defer(interaction, ephemeral=True):
                return
            text = await _run_db(_build_help_text)
            await _edit_response(interaction, content=text)

        @self.tree.command(name="start", description="Link this Discord account with your website account")
        @app_commands.describe(token="Link token from your profile page")
        async def start_command(interaction: discord.Interaction, token: str | None = None):
            token_value = str(token or "").strip()
            if not await _defer(interaction, ephemeral=True):
                return
            if not token_value:
                text = await _run_db(brand_text, "Open your Group Test Manager profile, generate a Discord link token, then run /start <token>.")
                await _edit_response(interaction, content=text)
                return

            text = await _run_db(
                _link_discord_account,
                token_value,
                interaction.user.id,
                str(interaction.user.name),
            )
            if self.application_id and interaction.guild_id is None:
                await _run_db(_recover_private_destination, interaction.user.id, self.credential_identity)
            await _edit_response(interaction, content=text)

        @self.tree.command(name="tests", description="List visible tests")
        async def tests_command(interaction: discord.Interaction):
            if not await _defer(interaction, ephemeral=True):
                return
            if not await _run_db(_builtin_enabled, 'tests'):
                await _edit_response(interaction, content='This command is currently disabled.')
                return
            text = await _run_db(
                _linked_user_response,
                interaction.user.id,
                _build_tests_text,
            )
            await _edit_response(interaction, content=text)

        @self.tree.command(name="mytests", description="List your participation requests")
        async def mytests_command(interaction: discord.Interaction):
            if not await _defer(interaction, ephemeral=True):
                return
            if not await _run_db(_builtin_enabled, 'mytests'):
                await _edit_response(interaction, content='This command is currently disabled.')
                return
            text = await _run_db(
                _linked_user_response,
                interaction.user.id,
                _build_mytests_text,
            )
            await _edit_response(interaction, content=text)

        @self.tree.command(name="status", description="Check a test status")
        @app_commands.describe(test_id="Test ID")
        async def status_command(interaction: discord.Interaction, test_id: int):
            if not await _defer(interaction, ephemeral=True):
                return
            if not await _run_db(_builtin_enabled, 'status'):
                await _edit_response(interaction, content='This command is currently disabled.')
                return
            text = await _run_db(
                _linked_user_response,
                interaction.user.id,
                _build_status_response,
                test_id,
            )
            await _edit_response(interaction, content=text)

        @self.tree.command(name="join", description="Request to join a recruiting test")
        @app_commands.describe(test_id="Test ID")
        async def join_command(interaction: discord.Interaction, test_id: int):
            if not await _defer(interaction, ephemeral=True):
                return
            if not await _run_db(_builtin_enabled, 'join'):
                await _edit_response(interaction, content='This command is currently disabled.')
                return
            text = await _run_db(
                _linked_user_response,
                interaction.user.id,
                _build_join_response,
                test_id,
            )
            await _edit_response(interaction, content=text)

        @self.tree.command(name="publicresults", description="Browse public result tags and result pages")
        async def publicresults_command(interaction: discord.Interaction):
            if not await _defer(interaction, ephemeral=True):
                return
            text, view_state = await _run_db(
                _run_discord_public_results,
                interaction.user.id,
                interaction.channel_id,
                interaction.guild_id,
            )
            view = PublicResultsView(view_state, owner_id=interaction.user.id) if view_state else None
            await _edit_response(interaction, content=text, view=view)

    def _register_dynamic_commands(self, templates=None):
        for command_name in getattr(self, '_dynamic_command_names', set()):
            self.tree.remove_command(command_name)
        self._dynamic_command_names = set()

        if templates is None:
            templates = _run_db_sync(_command_definitions)

        reserved_names = {"help", "start", "tests", "mytests", "status", "join", "publicresults", "learn"}

        for template in templates:
            command_name = _normalize_command_name(template.command)
            if not command_name or command_name in reserved_names or command_name in self._dynamic_command_names:
                _append_bot_log(f"discord: skipped dynamic command collision or invalid name: {template.command}", debug=True)
                continue

            def _make_dynamic_command(template):
                async def dynamic_command(interaction: discord.Interaction, args: str | None = None):
                    if not await _defer(interaction, ephemeral=True):
                        return
                    response = await _run_db(
                        _run_dynamic_command,
                        template.id,
                        interaction.user.id,
                        _discord_display_name(interaction),
                        interaction.channel_id,
                        interaction.guild_id,
                        str(args or "").strip(),
                    )
                    try:
                        await _edit_discord_command_response(interaction, response)
                    except discord.HTTPException as exc:
                        if not _is_expired_error(exc):
                            raise
                        _interaction_metric(interaction, 'interaction_expired')
                    else:
                        _interaction_metric(interaction, 'completion')

                return dynamic_command

            description = (template.description or template.reply_text or 'Custom command').strip()[:100]
            self.tree.add_command(
                app_commands.Command(
                    name=command_name,
                    description=description or 'Custom command',
                    callback=_make_dynamic_command(template),
                )
            )
            self._dynamic_command_names.add(command_name)

    async def _sync_commands(self, guild_id):
        if guild_id:
            guild = discord.Object(id=int(guild_id))
            self.tree.clear_commands(guild=guild)
            self.tree.copy_global_to(guild=guild)
            guild_commands = await self.tree.sync(guild=guild)
            if not self.has_gateway_lease():
                raise TimeoutError('Discord gateway lease ended during synchronization')
            global_commands = await self.tree.sync()
            return guild_commands, f'guild {guild_id} and {len(global_commands)} global command(s)', global_commands
        global_commands = await self.tree.sync()
        return global_commands, 'global scope', global_commands

    @staticmethod
    def _command_sync_status(command_count, sync_scope):
        timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        return f'Synchronized {command_count} command(s) to {sync_scope} at {timestamp}.'

    async def _watch_command_sync_requests(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                if self.is_ready() and self.has_gateway_lease():
                    await self._process_pending_command_sync()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _append_bot_log(
                    f'discord: command synchronization watcher error: {type(exc).__name__}'
                )
            await asyncio.sleep(COMMAND_SYNC_POLL_SECONDS)

    async def _process_pending_command_sync(self):
        guild, request, processed, state = await _run_db(_command_sync_inputs)
        now = time.monotonic()
        if request != self._sync_observed_request or now >= self._next_definition_refresh:
            self._register_dynamic_commands(await _run_db(_command_definitions))
            self._sync_observed_request = request
            self._next_definition_refresh = now + COMMAND_DEFINITION_REFRESH_SECONDS
        app_id = str(self.application_id)
        serialized = sorted((cmd.to_dict(self.tree) for cmd in self.tree.get_commands()), key=lambda item: item['name'])
        signature = token_fingerprint(json.dumps([app_id, guild, serialized], sort_keys=True))
        pending = request if request != processed else ''
        if state.get('successful') == signature and not pending:
            return False
        if state.get('rate_limit_application') == app_id and time.time() < state.get('rate_limit_until', 0):
            return False
        job = f'{signature}:{pending}'
        if state.get('job') == job and time.time() < state.get('retry_at', 0):
            return False
        attempts = state.get('attempts', 0) + 1 if state.get('job') == job else 1
        state.update(job=job, attempts=attempts)

        try:
            if guild and not valid_snowflake(guild):
                raise ValueError('invalid scope')
            current_names = {item['name'] for item in serialized}
            managed = state.get('application') == app_id
            scopes = [None, discord.Object(id=int(guild))] if guild else [None]
            for scope in scopes:
                existing = await self.tree.fetch_commands(guild=scope)
                owned_ids = state.get('global_command_ids', []) if managed and scope is None else (
                    state.get('guild_command_ids', []) if managed and guild == state.get('guild') else [])
                if not _command_scope_owned(existing, current_names, set(owned_ids)):
                    raise ValueError('scope contains unmanaged commands')
            if not self.has_gateway_lease():
                return False
            synced_commands, sync_scope, global_commands = await self._sync_commands(guild)
            old_guild = state.get('guild') if state.get('application') == app_id else ''
            status = self._command_sync_status(len(synced_commands), sync_scope)
            if old_guild and old_guild != guild and state.get('guild_command_ids'):
                try:
                    old_commands = await self.tree.fetch_commands(guild=discord.Object(id=int(old_guild)))
                    for command in old_commands:
                        if str(command.id) in state['guild_command_ids'] and self.has_gateway_lease():
                            await command.delete()
                except (discord.HTTPException, discord.RateLimited, TimeoutError, ClientError, OSError):
                    status += ' Old guild cleanup unavailable; review the former scope manually.'
            state = {
                'successful': signature, 'application': app_id, 'guild': guild,
                'last_success': int(time.time()),
                'global_command_ids': [str(cmd.id) for cmd in global_commands if cmd.name in current_names],
                'guild_command_ids': [str(cmd.id) for cmd in synced_commands] if guild else [],
            }
        except (discord.HTTPException, discord.RateLimited, TimeoutError, ClientError, OSError, ValueError) as exc:
            if not self.has_gateway_lease():
                return False
            category = 'invalid_or_unmanaged_scope' if isinstance(exc, ValueError) else type(exc).__name__
            retry = isinstance(exc, (discord.RateLimited, TimeoutError, ClientError, OSError)) or (
                isinstance(exc, discord.HTTPException) and (exc.status == 429 or exc.status >= 500))
            delay = min(300, 5 * 2 ** min(attempts, 6))
            if isinstance(exc, discord.RateLimited) or (isinstance(exc, discord.HTTPException) and exc.status == 429):
                delay = max(delay, retry_after(exc))
                state.update(rate_limit_application=app_id, rate_limit_until=time.time() + delay)
            state.update(failure=category, retry_at=time.time() + delay if retry and attempts < 6 else 253402300799)
            status = f'Command synchronization failed ({category}). ' + (
                'Retry scheduled.' if retry and attempts < 6 else 'Review permissions and scope, then request synchronization.')
            await _run_db(_record_command_sync_result, pending, status, state, completed=False)
        else:
            if self.has_gateway_lease():
                await _run_db(_record_command_sync_result, pending, status, state, completed=True)
        return True

    async def close(self):
        watcher = getattr(self, '_command_sync_watcher_task', None)
        if watcher is not None:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass
        await super().close()

    async def on_guild_channel_update(self, before, after):
        await self._recover_channel(after)

    async def on_thread_update(self, before, after):
        await self._recover_channel(after)

    async def on_guild_role_update(self, before, after):
        try:
            target = int(await _run_db(_config_value, 'discord_status_channel_id') or 0)
        except ValueError:
            return
        channel = after.guild.get_channel(target)
        if channel is not None:
            await self._recover_channel(channel)

    async def _recover_channel(self, channel):
        if not self.has_gateway_lease() or channel.guild.me is None:
            return
        target = await _run_db(_config_value, 'discord_status_channel_id')
        permissions = channel.permissions_for(channel.guild.me)
        can_send = permissions.send_messages_in_threads if isinstance(channel, discord.Thread) else permissions.send_messages
        if str(target or '').strip() == str(channel.id) and permissions.view_channel and can_send:
            await _run_db(clear_destination_block, self.credential_identity, channel.id, 'channel')


def _command_definitions():
    return TelegramCommandTemplate.query.filter_by(is_active=True).order_by(TelegramCommandTemplate.command.asc()).all()

def _recover_private_destination(user_id, identity):
    user = _get_user_by_discord_id(user_id)
    if user is not None and user.is_active:
        clear_destination_block(identity, user_id, 'dm')


async def _run_bot(token, stopped, webhook_url=''):
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2, thread_name_prefix='discord-db'))
    intents = discord.Intents.none()
    intents.guilds = True
    intents.messages = True
    # Discord withholds the text of unpinged guild replies unless this privileged intent is granted.
    intents.message_content = os.environ.get('DISCORD_MESSAGE_CONTENT', '').lower() == 'true'
    lease = await _run_db(gateway_lease)
    if lease is None:
        return
    identity = token_fingerprint(token or webhook_url)
    try:
        await _run_db(gateway_health, identity, 'connecting' if token else 'webhook only')
        async with AsyncExitStack() as stack:
            bot = None
            webhook = None
            if token:
                bot = await stack.enter_async_context(DiscordBot(
                    command_prefix=commands.when_mentioned_or('/'), intents=intents,
                    allowed_mentions=discord.AllowedMentions.none(), max_ratelimit_timeout=30,
                ))
                bot.credential_identity = identity
                bot.has_gateway_lease = lambda: not stopped.is_set() and time.time() < lease
            if webhook_url:
                session = await stack.enter_async_context(ClientSession(timeout=ClientTimeout(total=30)))
                webhook = discord.Webhook.from_url(webhook_url, session=session)

            async def deliver():
                if bot:
                    await bot.wait_until_ready()
                await poll_discord_delivery(bot, token, _run_db, webhook_url=webhook_url,
                                            webhook=webhook, lease=lambda: lease, stopped=stopped)

            tasks = [asyncio.create_task(deliver())]
            if bot:
                tasks.append(asyncio.create_task(bot.start(token)))
            try:
                loop = asyncio.get_running_loop()
                next_check = loop.time()
                connected = False
                while not stopped.is_set():
                    done, _ = await asyncio.wait(tasks, timeout=1, return_when=asyncio.FIRST_COMPLETED)
                    if done:
                        for task in done:
                            await task
                        break
                    if loop.time() >= next_check:
                        if (token, webhook_url) != await asyncio.wait_for(_run_db(_gateway_config), timeout=5):
                            break
                        renewed = await asyncio.wait_for(_run_db(gateway_lease, lease), timeout=5)
                        if renewed is None:
                            _owning_app().logger.warning('Discord gateway ownership expired')
                            break
                        lease = renewed
                        ready = bot is not None and bot.is_ready()
                        connected = connected or ready
                        status = 'connected' if ready else 'reconnecting' if connected else 'connecting' if bot else 'webhook only'
                        latency = round(bot.latency * 1000) if ready and math.isfinite(bot.latency) else None
                        await asyncio.wait_for(_run_db(gateway_health, identity, status, latency=latency), timeout=5)
                        if bot and getattr(bot, 'interaction_samples', None):
                            samples = bot.interaction_samples
                            bot.interaction_samples = Counter()
                            await asyncio.wait_for(_run_db(metric_totals, samples), timeout=5)
                        next_check = loop.time() + 5
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        if time.time() < lease:
            await _run_db(gateway_health, identity, 'shutting down')
            await _run_db(gateway_lease, lease, release=True)


def _gateway_config():
    if not subscription_access_allowed('discord_bot'):
        return '', ''
    token = str(_get_config('discord_bot_token') or '').strip()
    if token and _get_config(INVALID_TOKEN_KEY) == token_fingerprint(token):
        token = ''
    return token, webhook_config(_get_config('discord_webhook_url'))


def run_gateway(app, stopped):
    owner = _OWNING_APP.set(app)
    try:
        token, webhook_url = _run_db_sync(_gateway_config)
        if not token and not webhook_url:
            return
        try:
            asyncio.run(_run_bot(token, stopped, webhook_url))
        except discord.LoginFailure:
            with app.app_context():
                queue_guard('discord-state')
                set_setting(INVALID_TOKEN_KEY, token_fingerprint(token))
                db.session.commit()
            app.logger.error('Discord gateway disabled: invalid credentials; configure a corrected bot token')
    finally:
        _OWNING_APP.reset(owner)


def main(app=None):
    from threading import Event

    run_gateway(app if app is not None else create_app(), Event())


if __name__ == '__main__':
    main()
