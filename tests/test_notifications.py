import asyncio
import json
import os
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock, Mock, patch
import discord
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from flask import current_app
from sqlalchemy.exc import IntegrityError

from app import create_app, db
from app.discord_delivery import complete_delivery, gateway_lease, next_delivery, send_delivery
from app.models import GroupTest, BotLinkToken, NotificationConfig, NotificationTemplate, Participation, PublicResult, RootOutbox, TelegramCommandTemplate, TelegramDelivery, TelegramStatusDigestEvent, User, UserDigestEvent
from app.notifications import append_notification_log, read_notification_log, register_telegram_webhook, render_notification_template, send_discord_status_channel_message, send_mailjet_message, send_notification_message, send_password_reset, send_telegram_command_response, send_telegram_message, send_telegram_status_channel_message, set_telegram_commands
from app.notifications import _send_discord_webhook_message, select_template_body, send_group_test_notification, send_root_message, template_bodies
from app.telegram_limits import observe_chat
from tests.telegram_fixtures import api_message


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        self.log_path = Path(self.temp_dir.name) / "notification.log"
        self.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
            "NOTIFICATION_LOG_PATH": str(self.log_path),
        })
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def test_render_notification_template_resolves_context_variables(self):
        rendered = render_notification_template(
            "Hello {{ username }} — your balance is {{ amount_owed }} — test {{ test_title }}",
            {
                "username": "alice",
                "amount_owed": "12.00",
                "test_title": "Demo Test",
            },
        )
        self.assertEqual(rendered, "Hello alice — your balance is 12.00 — test Demo Test")

    def test_password_reset_uses_selected_channel_and_changes_password_only_once(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="resetter", email="resetter@example.com", notification_channel="telegram", receive_group_test_notifications=True)
            user.set_password("old-password")
            db.session.add_all([user, NotificationConfig(key="service_base_url", value="https://example.test")])
            db.session.commit()

        with patch("app.notifications.send_notification_message") as mock_send:
            response = self.client.post(
                "/password-reset",
                data={"username": "resetter", "notification_channel": "email"},
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            refreshed = User.query.filter_by(username="resetter").first()
            self.assertTrue(refreshed.check_password("old-password"))
            self.assertEqual(refreshed.notification_channel, "telegram")
        self.assertEqual(mock_send.call_args.args[1], "email")
        link = mock_send.call_args.args[3].splitlines()[-1]
        self.assertTrue(link.startswith("https://example.test/password-reset/complete#"))
        self.app.config["WTF_CSRF_ENABLED"] = True
        reset_url, token = link.split("#", 1)
        page = self.client.get(reset_url)
        self.assertEqual(page.headers["Referrer-Policy"], "same-origin")
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
        data = {"token": token, "csrf_token": csrf_token, "password": "new-password", "confirm_password": "new-password"}
        headers = {"Referer": reset_url}
        self.assertEqual(self.client.post(reset_url, data=data, headers=headers).status_code, 302)
        replay = self.client.post(reset_url, headers=headers, data={
            **data, "password": "other-password", "confirm_password": "other-password",
        })
        self.assertIn(b"invalid or expired", replay.data)
        with self.app.app_context():
            refreshed = User.query.filter_by(username="resetter").one()
            self.assertTrue(refreshed.check_password("new-password"))
            self.assertEqual(refreshed.session_epoch, 1)

    def test_password_reset_route_requires_linked_chat_for_telegram(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="reset_tg", email="reset_tg@example.com", notification_channel="telegram")
            user.set_password("old-password")
            db.session.add(user)
            db.session.commit()

        with patch("app.routes.send_password_reset") as mock_reset:
            response = self.client.post(
                "/password-reset",
                data={"username": "reset_tg", "notification_channel": "telegram"},
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("If an account matches, a password reset message has been sent.", response.get_data(as_text=True))
        mock_reset.assert_not_called()

    def test_register_route_sends_welcome_email_with_login_link(self):
        with self.app.app_context():
            db.create_all()
            db.session.add(NotificationConfig(key="service_base_url", value="https://example.test"))
            db.session.commit()

        with patch("app.routes.send_notification_message", return_value=True) as mock_send:
            response = self.client.post(
                "/register",
                data={
                    "username": "newuser",
                    "email": "new@example.com",
                    "password": "secretpass",
                    "confirm_password": "secretpass",
                    "tg_username": "",
                },
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(mock_send.called)
        self.assertEqual(mock_send.call_args.args[1], "email")
        self.assertIn("newuser", mock_send.call_args.args[3])
        self.assertIn("https://example.test/login", mock_send.call_args.args[3])

    def test_notification_log_writes_and_prunes(self):
        with self.app.app_context():
            log_path = append_notification_log("initial entry")
            self.assertTrue(Path(log_path).exists())
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write("x" * 300000)

            append_notification_log("post-prune entry")
            contents = read_notification_log()

            self.assertIn("post-prune entry", contents)
            self.assertLess(len(contents), 400000)

    def test_notification_log_sanitizes_leading_junk(self):
        with self.app.app_context():
            log_path = append_notification_log("clean entry")
            with open(log_path, "w", encoding="utf-8") as handle:
                handle.write("x" * 2000)
                handle.write("\n[2026-01-01 00:00:00] restored entry\n")

            contents = read_notification_log()

            self.assertTrue(contents.startswith("["))
            self.assertIn("restored entry", contents)
            self.assertNotIn("x" * 100, contents)

    def test_edit_notification_template_updates_existing_template(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin", email="admin@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add(admin)
            template = NotificationTemplate(name="Old Template", email_subject="Old", email_body="Old body")
            db.session.add(template)
            db.session.commit()
            template_id = template.id

        self.client.post(
            "/login",
            data={"username": "admin", "password": "secret"},
            follow_redirects=True,
        )

        response = self.client.post(
            f"/admin/notification-templates/{template_id}/edit",
            data={
                "name": "Updated Template",
                "description": "Updated description",
                "email_subject": "Updated subject",
                "email_body": "Updated body",
                "telegram_body": "Updated telegram",
                "hide_from_participant_notifications": False,
                "is_default_password_reset": False,
                "is_active": True,
            },
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            refreshed = NotificationTemplate.query.get(template_id)
            self.assertEqual(refreshed.name, "Updated Template")
            self.assertEqual(refreshed.email_subject, "Updated subject")
            self.assertEqual(refreshed.email_body, "Updated body")

    def test_debug_logging_toggle_persists_and_writes_debug_entries(self):
        with self.app.app_context():
            db.create_all()
            db.session.add(NotificationConfig(key="notification_debug_enabled", value="true"))
            db.session.commit()
            append_notification_log("debug-only entry", debug=True)
            contents = read_notification_log()

        self.assertIn("debug-only entry", contents)

    def test_send_mailjet_message_posts_to_mailjet_api(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="mailer", email="mailer@example.com")
            user.set_password("secret")
            db.session.add(user)
            db.session.add_all([
                NotificationConfig(key="mailjet_api_key", value="api-key"),
                NotificationConfig(key="mailjet_secret_key", value="secret-key"),
                NotificationConfig(key="mailjet_sender_email", value="sender@example.com"),
            ])
            db.session.commit()

            with patch("app.notifications.urlopen") as mock_urlopen:
                response = Mock()
                response.read.return_value = b'{"message":"success"}'
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                mock_urlopen.return_value = response

                result = send_mailjet_message(user, "Hello", "Body")

        self.assertTrue(result)
        mock_urlopen.assert_called_once()
        request = mock_urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.mailjet.com/v3.1/send")

    def test_send_mailjet_message_treats_error_messages_as_failure(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="mailer", email="mailer@example.com")
            user.set_password("secret")
            db.session.add(user)
            db.session.add_all([
                NotificationConfig(key="mailjet_api_key", value="api-key"),
                NotificationConfig(key="mailjet_secret_key", value="secret-key"),
                NotificationConfig(key="mailjet_sender_email", value="sender@example.com"),
            ])
            db.session.commit()

            with patch("app.notifications.urlopen") as mock_urlopen:
                response = Mock()
                response.read.return_value = b'{"Messages":[{"Status":"error","Errors":[{"ErrorMessage":"invalid address"}]}]}'
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                mock_urlopen.return_value = response

                result = send_mailjet_message(user, "Hello", "Body")

        self.assertFalse(result)

    def test_send_mailjet_message_debug_logs_full_response_when_enabled(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="mailer", email="mailer@example.com")
            user.set_password("secret")
            db.session.add(user)
            db.session.add_all([
                NotificationConfig(key="mailjet_api_key", value="api-key"),
                NotificationConfig(key="mailjet_secret_key", value="secret-key"),
                NotificationConfig(key="mailjet_sender_email", value="sender@example.com"),
                NotificationConfig(key="notification_debug_enabled", value="true"),
            ])
            db.session.commit()

            with patch("app.notifications.urlopen") as mock_urlopen:
                response = Mock()
                response.read.return_value = b'{"Messages":[{"Status":"error","Errors":[{"ErrorMessage":"invalid address"}]}]}'
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                mock_urlopen.return_value = response

                send_mailjet_message(user, "Hello", "Body")

        with self.app.app_context():
            log_contents = read_notification_log()

        self.assertIn("mailjet: response", log_contents)
        self.assertIn("invalid address", log_contents)

    def test_send_telegram_message_posts_to_telegram_api(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="telegramer", email="telegramer@example.com", telegram_user_id="42", telegram_chat_id="42")
            user.set_password("secret")
            db.session.add(user)
            db.session.add(NotificationConfig(key="telegram_bot_token", value="123456:ABC"))
            db.session.commit()
            observe_chat("123456:ABC", "42", "private", private_interaction=True)

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True, return_value=api_message(42)) as send:
                result = send_telegram_message(user, "Body")

        self.assertTrue(result)
        send.assert_called_once()
        method = send.call_args.args[2]
        self.assertIsInstance(method, SendMessage)
        self.assertEqual((method.chat_id, method.text), ("42", "Body"))

    def test_set_telegram_commands_publishes_scoped_command_menu(self):
        with self.app.app_context():
            db.create_all()
            db.session.add(NotificationConfig(key="telegram_bot_token", value="123456:ABC"))
            db.session.commit()

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True, return_value=True) as send:
                ok, _ = set_telegram_commands(
                    [{"command": "/testing", "description": "Get testing links"}],
                    "all_group_chats",
                )

        self.assertTrue(ok)
        payload = send.call_args.args[2].model_dump(mode="json", exclude_none=True)
        self.assertEqual(payload["scope"], {"type": "all_group_chats"})
        self.assertEqual(payload["commands"], [{"command": "testing", "description": "Get testing links"}])

    def test_set_telegram_commands_normalizes_and_skips_invalid_entries(self):
        with self.app.app_context():
            db.create_all()
            db.session.add(NotificationConfig(key="telegram_bot_token", value="123456:ABC"))
            db.session.commit()

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True, return_value=True) as send:
                ok, _ = set_telegram_commands([
                    {"command": "/VALID_COMMAND", "description": "  Multiple\nspaces  "},
                    {"command": "/bad-command", "description": "Skipped"},
                    {"command": "/valid_command", "description": "Duplicate"},
                ], "all_private_chats")

        self.assertTrue(ok)
        payload = send.call_args.args[2].model_dump(mode="json", exclude_none=True)
        self.assertEqual(payload["commands"], [
            {"command": "valid_command", "description": "Multiple spaces"},
        ])

    def test_register_telegram_webhook_limits_update_types(self):
        with self.app.app_context():
            db.create_all()
            db.session.add(NotificationConfig(key="telegram_bot_token", value="123456:ABC"))
            db.session.commit()

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True, return_value=True) as send:
                ok, _ = register_telegram_webhook("https://example.test/telegram/webhook", "secret-123")

        self.assertTrue(ok)
        self.assertCountEqual(send.call_args.args[2].allowed_updates,
                              ["message", "channel_post", "callback_query", "edited_message", "edited_channel_post",
                               "my_chat_member", "chat_member"])

    def test_send_telegram_message_treats_failed_bot_api_response_as_failure(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="telegramer", email="telegramer@example.com", telegram_user_id="42", telegram_chat_id="42")
            user.set_password("secret")
            db.session.add(user)
            db.session.add(NotificationConfig(key="telegram_bot_token", value="123456:ABC"))
            db.session.commit()
            observe_chat("123456:ABC", "42", "private", private_interaction=True)

            error = TelegramBadRequest(method=SendMessage(chat_id=42, text="Body"), message="Bad Request: chat not found")
            with patch("app.telegram_client.AiohttpSession.make_request", side_effect=error) as send:
                result = send_telegram_message(user, "Body")
                self.assertFalse(send_telegram_message(user, "Second body"))

        self.assertFalse(result)
        send.assert_called_once()

    def test_send_telegram_message_debug_logs_only_safe_metadata(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="telegramer", email="telegramer@example.com", telegram_user_id="42", telegram_chat_id="42")
            user.set_password("secret")
            db.session.add(user)
            db.session.add_all([
                NotificationConfig(key="telegram_bot_token", value="123456:ABC"),
                NotificationConfig(key="notification_debug_enabled", value="true"),
            ])
            db.session.commit()
            observe_chat("123456:ABC", "42", "private", private_interaction=True)

            with patch("app.telegram_client.AiohttpSession.make_request", return_value=api_message(42)):
                self.assertTrue(send_telegram_message(user, "Sensitive body"))

        with self.app.app_context():
            log_contents = read_notification_log()

        self.assertIn("telegram: sendMessage succeeded", log_contents)
        self.assertNotIn("Sensitive body", log_contents)
        self.assertNotIn("123456:ABC", log_contents)
        self.assertNotIn("chat_id", log_contents)

    def test_send_telegram_status_channel_message_includes_message_thread_id_suffix(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="telegram_bot_token", value="123456:ABC"),
                NotificationConfig(key="telegram_status_chat_id", value="-1003638912415_2 "),
            ])
            db.session.commit()

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True,
                       return_value=api_message(-1003638912415)) as send:
                result = send_telegram_status_channel_message("Thread message")

        self.assertTrue(result)
        method = send.call_args.args[2]
        self.assertEqual(method.chat_id, "-1003638912415")
        self.assertEqual(method.message_thread_id, 2)

    def test_send_telegram_command_response_uses_send_animation_for_mp4_key(self):
        with self.app.app_context():
            db.create_all()
            db.session.add(NotificationConfig(key="telegram_bot_token", value="123456:ABC"))
            db.session.commit()

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True, return_value=api_message(-1001, 5)) as send, \
                    patch("app.storage.generate_result_image_presigned_url", return_value="https://example.com/a.mp4"):
                message_id = send_telegram_command_response("-1001", "caption", image_key="bot-commands/x.mp4")

        self.assertEqual(message_id, "5")
        method = send.call_args.args[2]
        self.assertEqual(method.__api_method__, "sendAnimation")
        self.assertEqual(method.animation, "https://example.com/a.mp4")

    def test_send_telegram_status_channel_message_without_thread_suffix_uses_chat_only(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="telegram_bot_token", value="123456:ABC"),
                NotificationConfig(key="telegram_status_chat_id", value="-1003638912415"),
            ])
            db.session.commit()

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True,
                       return_value=api_message(-1003638912415)) as send:
                result = send_telegram_status_channel_message("No thread")

        self.assertTrue(result)
        method = send.call_args.args[2]
        self.assertEqual(method.chat_id, "-1003638912415")
        self.assertIsNone(method.message_thread_id)

    def test_send_notification_message_dms_a_linked_discord_account(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="discord_webhook_url", value="https://discord.example/webhook"),
                NotificationConfig(key="discord_bot_token", value="bot-token"),
            ])
            db.session.commit()

            user = User(username="discorder", email="discorder@example.com", discord_user_id="555",
                        notification_channel="discord", password_hash="fixture")
            db.session.add(user)
            db.session.commit()
            with patch("app.notifications._send_discord_webhook_message") as mock_post, \
                 patch("app.notifications.send_mailjet_message") as mock_mail:
                result = send_notification_message(
                    user, "discord", "Subject", "Discord body",
                )
            queued = TelegramDelivery.query.filter_by(provider="discord_dm").one()
            self.assertNotIn("Discord body", str(queued.payload))
            self.assertNotIn("555", queued.destination)
            work = next_delivery("bot-token")
            self.assertEqual(work[2:4], ("555", True))
            self.assertEqual(work[4]["content"], "Discord body")

        self.assertTrue(result)
        mock_post.assert_not_called()
        mock_mail.assert_not_called()

    def test_unlinked_discord_user_never_reaches_the_shared_org_webhook(self):
        """A member with no linked Discord account must fall back to email.

        The shared webhook posts to one org-wide channel, so routing a personal
        notification there leaks that member's private body to everyone.
        """
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="discord_webhook_url", value="https://discord.example/ORG-SHARED"),
                NotificationConfig(key="discord_bot_token", value="bot-token"),
            ])
            db.session.commit()

            with patch("app.notifications._send_discord_webhook_message") as mock_post, \
                 patch("app.notifications.send_mailjet_message", return_value=True) as mock_mailjet:
                result = send_notification_message(
                    User(username="alice", email="alice@example.com"),
                    "discord",
                    "Subject",
                    "alice you owe $42.50",
                )

        mock_post.assert_not_called()
        self.assertTrue(result, "should report the email fallback as the delivery")
        mock_mailjet.assert_called_once()
        self.assertIn("alice you owe $42.50", mock_mailjet.call_args.args[2])

    def test_discord_webhook_splits_bodies_past_the_two_thousand_character_limit(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="discord_webhook_url", value="https://discord.com/api/webhooks/123456789012345678/" + "a" * 60),
                NotificationConfig(key="discord_webhook_username", value="Tracker Bot"),
            ])
            db.session.commit()

            body = "\n".join(f"line {index}" for index in range(400))

            result = _send_discord_webhook_message(body)
            rows = TelegramDelivery.query.filter_by(provider="disc_hook").order_by(TelegramDelivery.part).all()
            payloads = [row.payload for row in rows]

        self.assertTrue(result)
        self.assertGreater(len(body), 2000)
        self.assertGreater(len(rows), 1)
        contents = [payload["content"] for payload in payloads]
        self.assertTrue(all(len(content) <= 2000 for content in contents))
        self.assertEqual("".join(contents).replace("\n", ""), body.replace("\n", ""))
        self.assertTrue(all(payload["username"] == "Tracker Bot" for payload in payloads))

    def test_discord_webhook_failure_on_an_early_chunk_stops_the_remaining_ones(self):
        with self.app.app_context():
            db.create_all()
            url = "https://discord.com/api/webhooks/123456789012345678/" + "a" * 60
            db.session.add_all([
                NotificationConfig(key="discord_webhook_url", value=url),
            ])
            db.session.commit()

            body = "\n".join(f"line {index}" for index in range(400))

            self.assertTrue(_send_discord_webhook_message(body))
            row_id, attempt, *args = next_delivery("", webhook=url)
            webhook = Mock(send=AsyncMock(side_effect=TimeoutError()))
            complete_delivery(row_id, attempt, asyncio.run(send_delivery(None, row_id, *args, webhook=webhook)))
            self.assertIsNone(next_delivery("", webhook=url))
            self.assertEqual(TelegramDelivery.query.filter_by(state="uncertain").count(), 1)
            self.assertGreater(TelegramDelivery.query.filter_by(state="suppressed").count(), 0)
            webhook.send.assert_awaited_once()

    def test_send_root_message_queues_a_broadcast_in_the_outbox(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="root_bridge_key_id", value="root-abc123"),
                NotificationConfig(key="root_bridge_secret", value="s" * 64),
                NotificationConfig(key="root_status_channel_id", value="0198ac00-0000-7000-8000-000000000000"),
            ])
            db.session.commit()

            # Root accepts no pushes, so "delivered" here means accepted for pickup.
            with patch("app.notifications._send_discord_webhook_message") as mock_post:
                result = send_root_message("Root body")

            queued = RootOutbox.query.one()

        self.assertTrue(result)
        mock_post.assert_not_called()
        self.assertEqual(queued.channel_id, "0198ac00-0000-7000-8000-000000000000")
        self.assertEqual(queued.body, "Root body")
        self.assertEqual(queued.status, RootOutbox.PENDING)

    def test_root_broadcast_is_refused_without_a_bound_status_channel(self):
        with self.app.app_context():
            db.create_all()
            with patch("app.notifications._send_discord_webhook_message") as mock_post:
                result = send_root_message("Root body")
            self.assertFalse(result)
            self.assertEqual(RootOutbox.query.count(), 0)
        mock_post.assert_not_called()

    def test_root_body_has_markup_stripped_before_queueing(self):
        """Root renders no markup, and the email body can reach it via the fallback chain."""
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="root_status_channel_id", value="chan-1"),
            ])
            db.session.commit()

            send_root_message('<p>You owe $42.50</p><a href="tg://user?id=7">Jane</a>')
            body = RootOutbox.query.one().body

        self.assertEqual(body, "You owe $42.50Jane")

    def test_personal_root_channel_never_broadcasts_to_the_community(self):
        """A member's private text must not reach the shared channel, even if stored as root.

        Root has no bot-to-user DM, so the adapter refuses personal delivery and the
        caller falls back to email; queueing it would publish a new password or an
        amount owed to everyone who can read the status channel.
        """
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="root_bridge_key_id", value="root-abc123"),
                NotificationConfig(key="root_bridge_secret", value="s" * 64),
                NotificationConfig(key="root_status_channel_id", value="0198ac00-0000-7000-8000-000000000000"),
            ])
            db.session.commit()

            with patch("app.notifications.send_mailjet_message", return_value=True) as mock_mail:
                result = send_notification_message(
                    User(username="rooter", email="rooter@example.com"),
                    "root",
                    "Subject",
                    "Your new password is: hunter2",
                )

            self.assertEqual(RootOutbox.query.count(), 0)

        self.assertTrue(result)
        mock_mail.assert_called_once()
        self.assertEqual(mock_mail.call_args.args[1], "Subject")
        self.assertEqual(mock_mail.call_args.args[2], "Your new password is: hunter2")

    def test_select_template_body_prefers_channel_body_then_telegram_then_email(self):
        bodies = {
            "email": "<p>email</p>",
            "telegram": "tg",
            "discord": "",
            "root": "root",
        }
        self.assertEqual(select_template_body(bodies, "email"), "<p>email</p>")
        self.assertEqual(select_template_body(bodies, "telegram"), "tg")
        self.assertEqual(select_template_body(bodies, "discord"), "tg")
        self.assertEqual(select_template_body(bodies, "root"), "root")
        self.assertEqual(select_template_body(bodies, "unknown"), "tg")

    def test_select_template_body_does_not_leak_telegram_body_into_email(self):
        bodies = {"email": "", "telegram": "tg", "discord": "", "root": ""}
        self.assertEqual(select_template_body(bodies, "email"), "")

    def test_template_bodies_renders_every_provider_variant(self):
        with self.app.app_context():
            db.create_all()
            template = NotificationTemplate(
                name="All Bodies",
                email_subject="Subject {{ test_title }}",
                email_body="<p>{{ test_title }}</p>",
                telegram_body="tg {{ test_title }}",
                discord_body="dc {{ test_title }}",
                root_body="root {{ test_title }}",
                is_active=True,
            )
            db.session.add(template)
            db.session.commit()

            bodies = template_bodies(template, {"test_title": "Demo"})

        self.assertEqual(bodies, {
            "email": "<p>Demo</p>",
            "telegram": "tg Demo",
            "discord": "dc Demo",
            "root": "root Demo",
        })

    def _group_test_recipient(self, channel, **template_fields):
        with self.app.app_context():
            db.create_all()
            user = User(username="member", email="member@example.com", notification_channel=channel)
            user.set_password("secret")
            db.session.add(user)
            db.session.commit()
            db.session.add_all([
                GroupTest(title="Demo Test", created_by=user.id),
                NotificationTemplate(
                    name="Group Test Bodies",
                    email_subject="Status",
                    email_body=template_fields.get("email_body", "<p>closed</p>"),
                    telegram_body=template_fields.get("telegram_body", ""),
                    discord_body=template_fields.get("discord_body", ""),
                    root_body=template_fields.get("root_body", ""),
                    is_active=True,
                ),
            ])
            db.session.commit()

            test = GroupTest.query.first()
            template = NotificationTemplate.query.filter_by(name="Group Test Bodies").first()
            with patch("app.notifications.send_notification_message", return_value=True) as mock_send:
                send_group_test_notification(test, user, template)

        return mock_send.call_args

    def test_group_test_notification_delivers_over_discord_channel(self):
        call_args = self._group_test_recipient("discord", discord_body="discord closed")

        self.assertEqual(call_args.args[1], "discord")
        self.assertEqual(call_args.args[3], "discord closed")

    def test_group_test_notification_discord_falls_back_to_plain_text_not_email_html(self):
        call_args = self._group_test_recipient("discord", telegram_body="plain closed")

        self.assertEqual(call_args.args[1], "discord")
        self.assertEqual(call_args.args[3], "plain closed")

    def test_group_test_notification_discord_still_uses_email_html_when_no_text_body_exists(self):
        call_args = self._group_test_recipient("discord")

        self.assertEqual(call_args.args[1], "discord")
        self.assertEqual(call_args.args[3], "<p>closed</p>")

    def test_group_test_notification_keeps_email_channel_on_email_body(self):
        call_args = self._group_test_recipient("email", telegram_body="plain closed")

        self.assertEqual(call_args.args[1], "email")
        self.assertEqual(call_args.args[3], "<p>closed</p>")

    def test_password_reset_uses_discord_body_when_configured(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="discorder", email="d@example.com", notification_channel="discord")
            user.set_password("old-password")
            db.session.add_all([
                user,
                NotificationTemplate(
                    name="Discord Reset",
                    email_subject="Reset",
                    email_body="Email reset: {{ reset_link }}",
                    telegram_body="Telegram reset: {{ reset_link }}",
                    discord_body="Discord reset: {{ reset_link }}",
                    is_default_password_reset=True,
                    is_active=True,
                ),
            ])
            db.session.commit()

            with patch("app.notifications.send_notification_message", return_value=True) as mock_send:
                self.assertTrue(send_password_reset(user, "https://example.test/reset#token", channel="discord"))

        self.assertEqual(mock_send.call_args.args[1], "discord")
        self.assertEqual(mock_send.call_args.args[3], "Discord reset: https://example.test/reset#token")

    def test_password_reset_uses_email_template_for_email_channel(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="resetter", email="resetter@example.com", notification_channel="email")
            user.set_password("old-password")
            db.session.add_all([
                user,
                NotificationTemplate(
                    name="Reset Templates",
                    email_subject="Reset",
                    email_body="Email reset: {{ reset_link }}",
                    telegram_body="Telegram reset: {{ reset_link }}",
                    is_default_password_reset=True,
                    is_active=True,
                ),
            ])
            db.session.commit()

            with patch("app.notifications.send_notification_message", return_value=True) as mock_send:
                self.assertTrue(send_password_reset(user, "https://example.test/reset#token", channel="email"))

        self.assertEqual(mock_send.call_args.args[1], "email")
        self.assertEqual(mock_send.call_args.args[3], "Email reset: https://example.test/reset#token")

    def test_queued_discord_dm_is_suppressed_if_user_changes_preference(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="discorder", email="discorder@example.com", discord_user_id="987654321",
                        notification_channel="discord")
            user.set_password("secret")
            db.session.add(user)
            db.session.add(NotificationConfig(key="discord_bot_token", value="123456:ABC"))
            db.session.commit()

            self.assertTrue(send_notification_message(user, "discord", "Subject", "Discord body"))
            user.notification_channel = "email"
            db.session.commit()
            self.assertIsNone(next_delivery("123456:ABC"))
            queued = TelegramDelivery.query.one()
            self.assertEqual((queued.state, queued.error, queued.payload),
                             ("suppressed", "recipient_not_authorized", None))

    def test_send_discord_status_channel_message_waits_for_gateway(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="discord_bot_token", value="123456:ABC"),
                NotificationConfig(key="discord_status_channel_id", value="999888777"),
            ])
            db.session.commit()

            self.assertTrue(send_discord_status_channel_message("Discord status"))
            work = next_delivery("123456:ABC")
            self.assertEqual(work[2:4], ("999888777", False))
            self.assertEqual(work[4]["content"], "Discord status")

    def test_discord_bot_lifecycle_helpers_push_application_context(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        def assert_context(value, **kwargs):
            self.assertIs(current_app._get_current_object(), self.app)
            return value

        with patch.object(discord_bot, "APP", self.app), \
             patch.object(discord_bot, "append_notification_log", side_effect=assert_context), \
             patch.object(discord_bot, "send_discord_status_channel_message", side_effect=assert_context):
            self.assertEqual(discord_bot._append_bot_log("ready"), "ready")
            self.assertEqual(discord_bot._send_bot_status_message("connected"), "connected")

    def test_discord_guild_sync_copies_global_commands_before_syncing(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        tree = Mock()
        tree.sync = AsyncMock(side_effect=[[Mock(), Mock()], [Mock(), Mock()]])
        subject = Mock(tree=tree)

        commands, scope, global_commands = asyncio.run(discord_bot.DiscordBot._sync_commands(subject, '123456789012345678'))

        guild = tree.sync.await_args_list[0].kwargs['guild']
        self.assertEqual(guild.id, 123456789012345678)
        tree.clear_commands.assert_called_once_with(guild=guild)
        tree.copy_global_to.assert_called_once_with(guild=guild)
        self.assertEqual(tree.sync.await_count, 2)
        self.assertEqual(tree.sync.await_args_list[0].kwargs, {'guild': guild})
        self.assertEqual(tree.sync.await_args_list[1].kwargs, {})
        self.assertEqual(len(commands), 2)
        self.assertEqual(len(global_commands), 2)
        self.assertEqual(
            scope,
            'guild 123456789012345678 and 2 global command(s)',
        )

    def test_discord_global_sync_does_not_build_a_guild_tree(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        tree = Mock()
        tree.sync = AsyncMock(return_value=[Mock()])
        subject = Mock(tree=tree)

        commands, scope, global_commands = asyncio.run(discord_bot.DiscordBot._sync_commands(subject, ''))

        tree.sync.assert_awaited_once_with()
        tree.clear_commands.assert_not_called()
        tree.copy_global_to.assert_not_called()
        self.assertEqual(len(commands), 1)
        self.assertIs(commands, global_commands)
        self.assertEqual(scope, 'global scope')

    def test_discord_worker_processes_a_new_command_sync_request_once(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        subject = Mock()
        subject.application_id = 54321
        subject._sync_observed_request = None
        subject._next_definition_refresh = 0
        subject.tree.get_commands.return_value = []
        subject.tree.fetch_commands = AsyncMock(return_value=[])
        subject._sync_commands = AsyncMock(return_value=([Mock(), Mock(), Mock()], 'guild 123', []))
        subject._command_sync_status = discord_bot.DiscordBot._command_sync_status

        with patch.object(
            discord_bot,
            '_run_db',
            new=AsyncMock(side_effect=[('', 'new-request', '', {}), [], None]),
        ) as mock_run_db, patch.object(discord_bot, '_append_bot_log'):
            processed = asyncio.run(
                discord_bot.DiscordBot._process_pending_command_sync(subject)
            )

        self.assertTrue(processed)
        subject._register_dynamic_commands.assert_called_once_with([])
        subject._sync_commands.assert_awaited_once_with('')
        self.assertEqual(mock_run_db.await_count, 3)
        saved = mock_run_db.await_args_list[2]
        self.assertIs(saved.args[0], discord_bot._record_command_sync_result)
        self.assertEqual(saved.args[1], 'new-request')
        self.assertIn('Synchronized 3 command(s) to guild 123', saved.args[2])
        self.assertTrue(saved.kwargs['completed'])
        self.assertIn('successful', saved.args[3])
        subject._sync_observed_request = None
        with patch.object(discord_bot, '_run_db', new=AsyncMock(side_effect=[
                ('', 'new-request', 'new-request', saved.args[3]), [],
        ])):
            self.assertFalse(asyncio.run(discord_bot.DiscordBot._process_pending_command_sync(subject)))
        self.assertEqual(subject._sync_commands.await_count, 1)

    def test_discord_dynamic_command_refresh_removes_stale_commands(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        with self.app.app_context():
            db.create_all()
            db.session.add(TelegramCommandTemplate(
                command='/fresh',
                description='Fresh command',
                reply_text='Fresh response',
                is_active=True,
            ))
            db.session.commit()

        tree = Mock()
        subject = Mock(tree=tree)
        subject._dynamic_command_names = {'stale'}
        with patch.object(discord_bot, 'APP', self.app):
            discord_bot.DiscordBot._register_dynamic_commands(subject)

        tree.remove_command.assert_called_once_with('stale')
        tree.add_command.assert_called_once()
        self.assertEqual(tree.add_command.call_args.args[0].name, 'fresh')
        self.assertEqual(subject._dynamic_command_names, {'fresh'})

    def test_discord_custom_command_reserves_one_concurrent_invocation(self):
        from app.discord_bot import _run_dynamic_command

        with self.app.app_context():
            db.create_all()
            command = TelegramCommandTemplate(
                command='/one', reply_text='Approved reply', rate_limit_window_seconds=60,
                rate_limit_max_calls=1, rate_limit_message='Please wait',
            )
            db.session.add_all([
                command, User(username='linked', email='linked@example.test',
                              discord_user_id='511', password_hash='fixture'),
            ])
            db.session.commit()
            command_id = command.id
        start = Barrier(2)

        def invoke(_):
            with self.app.app_context():
                start.wait(timeout=5)
                return _run_dynamic_command(command_id, 511, 'Linked', 123, None, '')

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertCountEqual(executor.map(invoke, range(2)), ['Approved reply', 'Please wait'])

    def test_discord_media_only_custom_command_reads_bounded_attachment(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        with self.app.app_context():
            db.create_all()
            user = User(
                username='discord-media',
                email='discord-media@example.com',
                discord_user_id='4455',
            )
            user.set_password('secret')
            template = TelegramCommandTemplate(
                command='/groupbuy',
                reply_text='',
                response_image_key='result-images/bot-commands/example.mp4',
                is_active=True,
            )
            db.session.add_all([user, template])
            db.session.commit()
            template_id = template.id

            with patch.object(
                discord_bot,
                'read_result_file',
                return_value=(b'video-bytes', 'video/mp4'),
            ) as mock_read:
                response = discord_bot._run_dynamic_command(
                    template_id,
                    '4455',
                    'Discord Media',
                    '7788',
                    None,
                    '',
                )

        mock_read.assert_called_once_with(
            'result-images/bot-commands/example.mp4',
            discord_bot.DISCORD_COMMAND_MEDIA_MAX_BYTES,
        )
        self.assertEqual(response['media_bytes'], b'video-bytes')
        self.assertEqual(response['content'], '')
        self.assertEqual(response['media_filename'], 'command-media.mp4')

    def test_discord_custom_command_media_failure_preserves_text_or_fallback(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        with self.app.app_context():
            db.create_all()
            user = User(
                username='discord-media-failure',
                email='discord-media-failure@example.com',
                discord_user_id='5566',
            )
            user.set_password('secret')
            template = TelegramCommandTemplate(
                command='/groupbuy',
                reply_text='',
                response_image_key='private/command.gif',
                is_active=True,
            )
            text_template = TelegramCommandTemplate(
                command='/groupbuytext',
                reply_text='The group buy is open.',
                response_image_key='private/command.gif',
                is_active=True,
            )
            db.session.add_all([user, template, text_template])
            db.session.commit()

            with patch.object(
                discord_bot,
                'read_result_file',
                side_effect=discord_bot.StorageReadError('unavailable'),
            ), patch.object(discord_bot, 'append_notification_log') as mock_log:
                response = discord_bot._run_dynamic_command(
                    template.id,
                    '5566',
                    'Discord Media',
                    '8899',
                    None,
                    '',
                )
                text_response = discord_bot._run_dynamic_command(
                    text_template.id,
                    '5566',
                    'Discord Media',
                    '8899',
                    None,
                    '',
                )

        self.assertEqual(response, 'The configured command media is temporarily unavailable.')
        self.assertEqual(text_response, 'The group buy is open.')
        self.assertEqual(mock_log.call_count, 2)
        self.assertTrue(all(
            'StorageReadError' in call.args[0]
            for call in mock_log.call_args_list
        ))

    def test_discord_custom_command_response_attaches_media_and_disables_mentions(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        async def edit_response():
            interaction = Mock()
            interaction.edit_original_response = AsyncMock()
            await discord_bot._edit_discord_command_response(
                interaction,
                {
                    'content': '@everyone Group buy',
                    'media_bytes': b'GIF89a-media',
                    'media_filename': discord_bot._discord_command_media_filename('../../unsafe.GIF'),
                },
            )
            return interaction

        interaction = asyncio.run(edit_response())
        kwargs = interaction.edit_original_response.await_args.kwargs
        self.assertEqual(kwargs['content'], '@everyone Group buy')
        self.assertEqual(len(kwargs['attachments']), 1)
        self.assertEqual(kwargs['attachments'][0].filename, 'command-media.gif')
        self.assertEqual(kwargs['attachments'][0].fp.read(), b'GIF89a-media')
        self.assertFalse(kwargs['allowed_mentions'].everyone)
        self.assertFalse(kwargs['allowed_mentions'].users)
        self.assertFalse(kwargs['allowed_mentions'].roles)

    def test_discord_public_results_uses_validated_app_url(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        result = Mock(id=42, results_link='https://lab.example/report')
        with self.app.app_context():
            self.assertEqual(
                discord_bot._discord_public_result_url(result, 'https://tracker.example'),
                'https://tracker.example/public-results/42',
            )
            self.assertIsNone(discord_bot._discord_public_result_url(result, ''))
            result.results_link = 'javascript:alert(1)'
            self.assertIsNone(discord_bot._discord_public_result_url(result, 'not-a-url'))
            result.results_link = None
            self.assertEqual(
                discord_bot._discord_public_result_url(result, 'https://tracker.example'),
                'https://tracker.example/public-results/42',
            )

    def test_discord_public_results_explains_missing_application_url(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key', 'GTT_DEPLOYMENT_MODE': 'standalone'}):
            from app import discord_bot

            result = Mock(id=42, title='Report', created_at=datetime(2026, 1, 1),
                          results_link='https://lab.example/report')
            tag = Mock(id=7)
            tag.name = 'Purity'
            with self.app.app_context(), \
                    patch.object(discord_bot, 'public_results_for_tag_page', return_value=(tag, [result], 1, 1)), \
                    patch.object(discord_bot, '_config_value', return_value=''):
                body, state, items = discord_bot._public_results_discord_page(7)
            self.assertIn('configure the public application URL', body)
            self.assertEqual(state, ('results', 7, 1, 1))
            self.assertEqual(items, [('Report', None)])

    def test_notice_links_share_public_base_across_request_and_worker(self):
        from app.routes import _status_channel_action_buttons, _telegram_testing_message
        from app.service_urls import public_url

        config = {'service_base_url': 'https://tracker.example/members/'}
        event = Mock(test_id=42, new_status='ready_for_payment')
        with patch.dict(os.environ, {'GTT_DEPLOYMENT_MODE': 'standalone'}):
            with self.app.test_request_context(base_url='http://admin.example/admin-mount/'):
                self.assertIn('https://tracker.example/members/login', _telegram_testing_message(config))
                self.assertEqual(public_url('main.login', config={}), 'http://admin.example/admin-mount/login')
            with self.app.app_context():
                self.assertEqual(_status_channel_action_buttons([event], config), [{
                    'label': 'View Payment Options',
                    'url': 'https://tracker.example/members/test/42#payment-options',
                }])
                self.assertEqual(public_url('main.login', config={'service_base_url': 'https://test:secret@tracker.example'}), '')
        with patch.dict(os.environ, {'GTT_DEPLOYMENT_MODE': 'managed', 'GTT_PUBLIC_URL': 'https://managed.example/live'}):
            with self.app.test_request_context(base_url='http://admin.example/admin-mount/'):
                self.assertEqual(public_url('main.login', config=config), 'https://managed.example/live/login')

    def test_discord_public_results_tag_callback_defers_and_handles_missing_links(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        async def run_callback():
            view = discord_bot.PublicResultsView(('tags', 1, 1, [(7, 'Purity')]))
            interaction = Mock()
            interaction.user.id = 11
            interaction.channel_id = 22
            interaction.guild_id = 33
            interaction.response.defer = AsyncMock()
            interaction.edit_original_response = AsyncMock()
            with patch.object(
                discord_bot,
                '_run_db',
                new=AsyncMock(side_effect=[
                    (True, None),
                    ('Public Results', ('results', 7, 1, 1), [('Uploaded COA', None)]),
                ]),
            ):
                await view.children[0].callback(interaction)
            return interaction

        interaction = asyncio.run(run_callback())
        interaction.response.defer.assert_awaited_once_with()
        interaction.edit_original_response.assert_awaited_once()
        rendered_view = interaction.edit_original_response.await_args.kwargs['view']
        self.assertTrue(rendered_view.children[0].disabled)
        self.assertIn('COA unavailable', rendered_view.children[0].label)

    def test_discord_public_results_callback_reports_failure_after_deferring(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        async def run_callback():
            view = discord_bot.PublicResultsView(('tags', 1, 1, [(7, 'Purity')]))
            interaction = Mock()
            interaction.user.id = 11
            interaction.channel_id = 22
            interaction.guild_id = 33
            interaction.response.defer = AsyncMock()
            interaction.edit_original_response = AsyncMock()
            with patch.object(discord_bot, '_run_db', new=AsyncMock(side_effect=RuntimeError)), \
                 patch.object(discord_bot, '_append_bot_log') as mock_log:
                await view.children[0].callback(interaction)
            return interaction, mock_log

        interaction, mock_log = asyncio.run(run_callback())
        interaction.response.defer.assert_awaited_once_with()
        self.assertIn(
            'could not load',
            interaction.edit_original_response.await_args.kwargs['content'].lower(),
        )
        self.assertIn('RuntimeError', mock_log.call_args.args[0])

    def test_discord_gateway_disables_unintended_mentions(self):
        channel = Mock(send=AsyncMock(return_value=Mock(id=42)))
        bot = Mock(get_partial_messageable=Mock(return_value=channel))
        outcome = asyncio.run(send_delivery(bot, 1, "999888777", False, {"content": "@everyone hello"}))
        self.assertEqual(outcome, ("delivered", None, "42"))
        bot.get_partial_messageable.assert_called_once_with(999888777)
        self.assertEqual(channel.send.await_args.kwargs["allowed_mentions"].to_dict()["parse"], [])

    def test_discord_gateway_lease_rejects_overlap_and_stale_release(self):
        with self.app.app_context():
            db.create_all()
            with patch("app.discord_delivery.time.time", return_value=100):
                first = gateway_lease()
                self.assertIsNone(gateway_lease())
            with patch("app.discord_delivery.time.time", return_value=131):
                second = gateway_lease()
                self.assertNotEqual(first, second)
                self.assertIsNone(gateway_lease(first, release=True))
                self.assertIsNone(gateway_lease())
                self.assertEqual(gateway_lease(second, release=True), 0)
                self.assertIsNotNone(gateway_lease())

    def test_send_discord_status_channel_message_defers_on_rate_limit(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="discord_bot_token", value="123456:ABC"),
                NotificationConfig(key="discord_status_channel_id", value="999888777"),
            ])
            db.session.commit()

            self.assertTrue(send_discord_status_channel_message("Discord status"))
            self.assertTrue(send_discord_status_channel_message("Later status"))
            row_id, attempt, *args = next_delivery("123456:ABC")
            channel = Mock(send=AsyncMock(side_effect=discord.RateLimited(120)))
            bot = Mock(get_partial_messageable=Mock(return_value=channel))
            outcome = asyncio.run(send_delivery(bot, row_id, *args))
            complete_delivery(row_id, attempt, outcome)
            self.assertIsNone(next_delivery("123456:ABC"))
            queued = db.session.get(TelegramDelivery, row_id)
            self.assertEqual((queued.state, queued.error, queued.attempts), ("pending", "flood_control", 1))
            self.assertGreater(queued.available_at, datetime.utcnow() + timedelta(seconds=115))
            self.assertEqual(TelegramDelivery.query.filter_by(attempts=0).count(), 1)

    def test_discord_private_block_persists_until_authorized_recovery(self):
        from app.discord_delivery import DiscordOutcome, token_fingerprint
        from app.discord_state import clear_destination_block

        with self.app.app_context():
            db.create_all()
            user = User(username="private", email="private@example.test", discord_user_id="123456",
                        notification_channel="discord", password_hash="fixture")
            db.session.add_all([user, NotificationConfig(key="discord_bot_token", value="fixture-token")])
            db.session.commit()
            self.assertTrue(send_notification_message(user, "discord", "Notice", "Private notice"))
            row_id, attempt, destination, *_ = next_delivery("fixture-token")
            complete_delivery(row_id, attempt, DiscordOutcome("private_delivery_unavailable"), destination)
            self.assertTrue(send_notification_message(user, "discord", "Notice", "Still unavailable"))
            with patch('app.discord_delivery.time.time', return_value=2_000_000_000):
                self.assertIsNone(next_delivery("fixture-token"))
            self.assertEqual(TelegramDelivery.query.filter_by(
                state="suppressed", error="private_delivery_unavailable").count(), 1)
            clear_destination_block(token_fingerprint("fixture-token"), "123456", "dm")
            self.assertTrue(send_notification_message(user, "discord", "Notice", "After recovery"))
            self.assertEqual(next_delivery("fixture-token")[2:4], ("123456", True))

    def test_discord_invalid_token_is_held_until_configuration_changes(self):
        from threading import Event
        from app import discord_bot

        with self.app.app_context():
            db.create_all()
            config = NotificationConfig(key="discord_bot_token", value="old-token")
            db.session.add(config)
            db.session.commit()
            with patch.object(discord_bot, "APP", self.app), patch.object(
                    discord_bot, "_run_bot", AsyncMock(side_effect=[discord.LoginFailure(), None])) as run:
                stop = Event()
                discord_bot.run_gateway(self.app, stop)
                discord_bot.run_gateway(self.app, stop)
                run.assert_awaited_once_with("old-token", stop, "")
                config.value = "corrected-token"
                db.session.commit()
                discord_bot.run_gateway(self.app, stop)
                self.assertEqual(run.await_count, 2)
                run.assert_awaited_with("corrected-token", stop, "")

    def test_discord_gateway_reuses_one_client_and_closes_on_stop(self):
        from threading import Event
        from app import discord_bot

        async def exercise():
            stop = Event()
            bot = Mock(
                is_ready=Mock(return_value=True),
                wait_until_ready=AsyncMock(),
                latency=0.02,
            )
            manager = Mock()
            manager.__aenter__ = AsyncMock(return_value=bot)
            manager.__aexit__ = AsyncMock()

            async def gateway(token):
                await asyncio.Event().wait()

            async def deliver(client, token, *_args, **kwargs):
                self.assertIs(client, bot)
                self.assertEqual(token, "fixture")
                self.assertTrue(client.has_gateway_lease())
                stop.set()

            async def run_db(fn, *args, **kwargs):
                if fn is discord_bot.gateway_lease:
                    return datetime.now().timestamp() + 30

            bot.start = AsyncMock(side_effect=gateway)
            with patch.object(discord_bot, "DiscordBot", return_value=manager) as factory, \
                    patch.object(discord_bot, "_run_db", side_effect=run_db), \
                    patch.object(discord_bot, "poll_discord_delivery", side_effect=deliver):
                await asyncio.wait_for(discord_bot._run_bot("fixture", stop), timeout=2)
            factory.assert_called_once()
            bot.start.assert_awaited_once_with("fixture")
            manager.__aexit__.assert_awaited_once()

        asyncio.run(exercise())

    def test_discord_expired_join_does_not_run_business_logic(self):
        from app import discord_bot

        bot = discord_bot.DiscordBot(command_prefix="/", intents=discord.Intents.none())
        bot._register_static_commands()
        expired = discord.NotFound(Mock(status=404, reason="Not Found"), {"code": 10062, "message": "expired"})
        interaction = Mock(response=Mock(defer=AsyncMock(side_effect=expired)), edit_original_response=AsyncMock())
        with patch.object(discord_bot, "_run_db", new=AsyncMock()) as run_db:
            asyncio.run(bot.tree.get_command("join").callback(interaction, 42))
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.edit_original_response.assert_not_awaited()
        run_db.assert_not_awaited()

    def test_send_notification_message_falls_back_to_email_when_telegram_requires_start(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="fallbacker", email="fallbacker@example.com", notification_channel="telegram")
            user.set_password("secret")
            db.session.add(user)
            db.session.add_all([
                NotificationConfig(key="mailjet_api_key", value="api-key"),
                NotificationConfig(key="mailjet_secret_key", value="secret-key"),
                NotificationConfig(key="mailjet_sender_email", value="sender@example.com"),
            ])
            db.session.commit()

            with patch("app.notifications.send_mailjet_message", return_value=True) as mock_mailjet:
                result = send_notification_message(user, "telegram", "Reset", "Body")

        self.assertTrue(result)
        mock_mailjet.assert_called_once()

    def test_telegram_ambiguous_or_unqueued_deferred_delivery_does_not_trigger_email(self):
        with self.app.app_context():
            db.create_all()
            user = User(username='uncertain', email='uncertain@example.test', is_active=True,
                        telegram_chat_id='911', telegram_user_id='911', notification_channel='telegram')
            cases = [('uncertain', {'error': 'uncertain'}),
                     ('deferred', {'error': 'flood_control', 'retry_after': 1800})]
            for expected, info in cases:
                with self.subTest(outcome=expected), \
                        patch('app.notifications._telegram_api_post', return_value=(False, info)) as send, \
                        patch('app.notifications.send_mailjet_message') as email:
                    outcome = send_notification_message(user, 'telegram', 'Notice', 'Body', report_outcome=True)
                    self.assertEqual(outcome, expected)
                    send.assert_called_once()
                    email.assert_not_called()

    def _schedule_status(self, test, previous):
        from app.routes import _queue_status_update

        if not NotificationConfig.query.filter_by(key="telegram_bot_token").first():
            db.session.add(NotificationConfig(key="telegram_bot_token", value="42:test-token"))
        _queue_status_update(test, previous)
        db.session.commit()

    def _planned_telegram_status(self):
        from app.models import TelegramDelivery
        from app.telegram_delivery import plan_next_digest

        self.assertTrue(plan_next_digest())
        payload = TelegramDelivery.query.filter_by(provider='telegram').one().payload
        buttons = [
            {"label": button["text"], "url": button["url"]}
            for row in payload.get("reply_markup", {}).get("inline_keyboard", [])
            for button in row
        ]
        return payload["text"], buttons

    def test_status_digest_event_persists_and_marks_sent(self):
        with self.app.app_context():
            from app.telegram_delivery import process_next_delivery, reconcile_digests

            db.create_all()
            admin = User(username="admin", email="admin@example.com", is_admin=True)
            admin.set_password("secret")
            member = User(username="member", email="member@example.com", tg_username="membername", telegram_user_id="111")
            member.set_password("secret")
            db.session.add_all([admin, member])
            db.session.flush()

            test = GroupTest(title="Digest Test", status="testing", created_by=admin.id)
            db.session.add(test)
            db.session.flush()

            participation = Participation(group_test_id=test.id, user_id=member.id, approved=True, denied=False, name="Member")
            db.session.add(participation)
            db.session.add(NotificationConfig(key="telegram_status_chat_id", value="-10012345"))
            db.session.add(NotificationConfig(key="telegram_digest_enabled", value="true"))
            db.session.add(NotificationConfig(key="telegram_digest_window_minutes", value="10"))
            db.session.commit()

            self._schedule_status(test, "recruiting")
            test.status = "closed"
            self._schedule_status(test, "testing")
            self._planned_telegram_status()
            with patch("app.telegram_delivery._telegram_api_post", return_value=(True, {})) as mock_sender:
                self.assertTrue(process_next_delivery())
            mock_sender.assert_called_once()
            reconcile_digests(datetime.utcnow())
            events = TelegramStatusDigestEvent.query.all()
            self.assertEqual(len(events), 2)
            self.assertTrue(all(event.sent_at is not None for event in events))

    def test_status_digest_suppresses_duplicate_event_key_in_same_window(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin", email="admin@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add(admin)
            db.session.flush()

            test = GroupTest(title="Digest Duplicate Test", status="testing", created_by=admin.id)
            db.session.add(test)
            db.session.add(NotificationConfig(key="telegram_status_chat_id", value="-10012345"))
            db.session.add(NotificationConfig(key="telegram_digest_enabled", value="true"))
            db.session.add(NotificationConfig(key="telegram_digest_window_minutes", value="10"))
            db.session.commit()

            self._schedule_status(test, "recruiting")
            self._schedule_status(test, "recruiting")

            events = TelegramStatusDigestEvent.query.all()
            self.assertEqual(len(events), 1)

    def test_status_digest_formats_ready_for_payment_label(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin-ready", email="admin-ready@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add(admin)
            db.session.flush()

            test = GroupTest(title="Ready Label Test", status="ready_for_payment", created_by=admin.id)
            db.session.add(test)
            db.session.add(NotificationConfig(key="telegram_status_chat_id", value="-10012345"))
            db.session.add(NotificationConfig(key="telegram_digest_enabled", value="false"))
            db.session.add(NotificationConfig(key="service_base_url", value="https://group-tests.example"))
            db.session.commit()

            self._schedule_status(test, "testing")
            sent_body, buttons = self._planned_telegram_status()
            self.assertIn("Ready Label Test is now ready for payment", sent_body)
            self.assertEqual(buttons, [{
                "label": "View Payment Options",
                "url": "https://group-tests.example/test/1#payment-options",
            }])

    def test_status_digest_adds_closed_view_test_button(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin-closed-button", email="admin-closed-button@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add(admin)
            db.session.flush()
            test = GroupTest(title="Closed Button Test", status="closed", created_by=admin.id)
            db.session.add(test)
            db.session.add_all([
                NotificationConfig(key="telegram_status_chat_id", value="-10012345"),
                NotificationConfig(key="telegram_digest_enabled", value="false"),
                NotificationConfig(key="service_base_url", value="https://group-tests.example"),
            ])
            db.session.commit()

            self._schedule_status(test, "testing")
            _, buttons = self._planned_telegram_status()
            test_id = test.id

        self.assertEqual(buttons, [{
            "label": "View Test",
            "url": f"https://group-tests.example/test/{test_id}",
        }])

    def test_status_digest_uses_custom_config_templates(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin-digest-custom", email="admin-digest-custom@example.com", is_admin=True)
            admin.set_password("secret")
            member = User(username="member-digest-custom", email="member-digest-custom@example.com", tg_username="custommember", telegram_user_id="321")
            member.set_password("secret")
            db.session.add_all([admin, member])
            db.session.flush()

            test = GroupTest(title="Custom Digest Test", status="ready_for_payment", created_by=admin.id)
            db.session.add(test)
            db.session.flush()
            db.session.add(Participation(group_test_id=test.id, user_id=member.id, approved=True, denied=False, name="Member"))

            db.session.add_all([
                NotificationConfig(key="telegram_status_chat_id", value="-10012345"),
                NotificationConfig(key="telegram_digest_enabled", value="false"),
                NotificationConfig(key="telegram_status_digest_header_template", value="Digest Header: {{ new_status_label }}"),
                NotificationConfig(key="telegram_status_digest_line_template", value="{{ test_title }} => {{ new_status }}"),
                NotificationConfig(key="telegram_status_digest_participants_template", value="Mentions: {{ mentions }}"),
            ])
            db.session.commit()

            self._schedule_status(test, "testing")
            sent_body, _ = self._planned_telegram_status()
            self.assertIn("Digest Header: Ready For Payment", sent_body)
            self.assertIn("Custom Digest Test => ready_for_payment", sent_body)
            self.assertIn("Mentions:", sent_body)

    def test_status_digest_excludes_denied_participants_from_mentions(self):
        with self.app.app_context():
            from app.telegram_delivery import plan_next_digest

            db.create_all()
            admin = User(username="admin-deny-mention", email="admin-deny-mention@example.com", is_admin=True)
            admin.set_password("secret")
            member = User(
                username="member-deny-mention",
                email="member-deny-mention@example.com",
                tg_username="denyme",
                telegram_user_id="987654",
            )
            member.set_password("secret")
            db.session.add_all([admin, member])
            db.session.flush()

            test = GroupTest(title="Denied Mention Test", status="testing", created_by=admin.id)
            db.session.add(test)
            db.session.flush()

            participation = Participation(
                group_test_id=test.id,
                user_id=member.id,
                approved=True,
                denied=False,
                name="Member",
            )
            db.session.add(participation)
            db.session.add(NotificationConfig(key="telegram_status_chat_id", value="-10012345"))
            db.session.add(NotificationConfig(key="telegram_digest_enabled", value="true"))
            db.session.add(NotificationConfig(key="telegram_digest_window_minutes", value="10"))
            db.session.commit()

            self._schedule_status(test, "recruiting")
            self.assertFalse(plan_next_digest())
            participation.denied = True
            test.status = "closed"
            self._schedule_status(test, "testing")
            sent_body, _ = self._planned_telegram_status()
            self.assertNotIn("@denyme", sent_body)
            self.assertNotIn("tg://user?id=987654", sent_body)

    def test_status_digest_prefers_username_without_duplicate_id_mention(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin-mention-pref", email="admin-mention-pref@example.com", is_admin=True)
            admin.set_password("secret")
            member = User(
                username="member-human-name",
                email="member-human-name@example.com",
                tg_username="singlemention",
                telegram_user_id="12345678",
            )
            member.set_password("secret")
            db.session.add_all([admin, member])
            db.session.flush()

            test = GroupTest(title="No Duplicate Mention Test", status="ready_for_payment", created_by=admin.id)
            db.session.add(test)
            db.session.flush()

            db.session.add(Participation(
                group_test_id=test.id,
                user_id=member.id,
                approved=True,
                denied=False,
                name="Member",
            ))
            db.session.add(NotificationConfig(key="telegram_status_chat_id", value="-10012345"))
            db.session.add(NotificationConfig(key="telegram_digest_enabled", value="false"))
            db.session.commit()

            self._schedule_status(test, "testing")
            sent_body, _ = self._planned_telegram_status()
            self.assertIn("@singlemention", sent_body)
            self.assertEqual(sent_body.count("@singlemention"), 1)
            self.assertNotIn("tg://user?id=12345678", sent_body)

    def test_telegram_status_summary_uses_custom_approved_template(self):
        with self.app.app_context():
            from app.routes import _telegram_status_summary_for_user

            db.create_all()
            user = User(username="member-status-template", email="member-status-template@example.com")
            user.set_password("secret")
            admin = User(username="admin-status-template", email="admin-status-template@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add_all([user, admin])
            db.session.flush()

            test = GroupTest(title="Template Status Test", status="testing", created_by=admin.id)
            db.session.add(test)
            db.session.flush()

            db.session.add(Participation(
                group_test_id=test.id,
                user_id=user.id,
                approved=True,
                denied=False,
                order_status="ordered_from_vendor",
                amount_owed=45.5,
                amount_paid=10.0,
                name="Member",
            ))
            db.session.add(NotificationConfig(
                key="telegram_status_user_approved_template",
                value="Status {{ test_title }} | {{ order_status }} | owed={{ amount_owed }} | paid={{ amount_paid }}",
            ))
            db.session.commit()

            text = _telegram_status_summary_for_user(user, test)

        self.assertIn("Status Template Status Test | ordered_from_vendor | owed=45.50 | paid=10.00", text)

    def test_telegram_status_summary_returns_results_url_for_closed_paid_participant(self):
        with self.app.app_context():
            from app.routes import _telegram_status_summary_for_user

            db.create_all()
            user = User(username="member-results-template", email="member-results-template@example.com")
            user.set_password("secret")
            admin = User(username="admin-results-template", email="admin-results-template@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add_all([user, admin])
            db.session.flush()

            test = GroupTest(
                title="Closed Results Test",
                status="closed",
                results_link="https://example.com/results/closed-results-test",
                created_by=admin.id,
            )
            db.session.add(test)
            db.session.flush()

            db.session.add(Participation(
                group_test_id=test.id,
                user_id=user.id,
                approved=True,
                denied=False,
                paid_lab=True,
                order_status="received",
                amount_owed=20.0,
                amount_paid=20.0,
                name="Member",
            ))
            db.session.commit()

            text = _telegram_status_summary_for_user(user, test)

        self.assertIn("Results are available", text)
        self.assertIn("https://example.com/results/closed-results-test", text)

    def test_telegram_status_summary_uses_custom_results_template(self):
        with self.app.app_context():
            from app.routes import _telegram_status_summary_for_user

            db.create_all()
            user = User(username="member-results-custom", email="member-results-custom@example.com")
            user.set_password("secret")
            admin = User(username="admin-results-custom", email="admin-results-custom@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add_all([user, admin])
            db.session.flush()

            test = GroupTest(
                title="Custom Results Test",
                status="closed",
                results_link="https://example.com/results/custom-results-test",
                created_by=admin.id,
            )
            db.session.add(test)
            db.session.flush()

            db.session.add(Participation(
                group_test_id=test.id,
                user_id=user.id,
                approved=True,
                denied=False,
                paid_lab=True,
                amount_owed=30.0,
                amount_paid=30.0,
                name="Member",
            ))
            db.session.add(NotificationConfig(
                key="telegram_status_user_results_template",
                value="Done {{ test_title }} => {{ results_url }}",
            ))
            db.session.commit()

            text = _telegram_status_summary_for_user(user, test)

        self.assertIn("Done Custom Results Test => https://example.com/results/custom-results-test", text)

    def test_status_digest_reports_nonduplicate_insert_failure(self):
        with self.app.app_context():
            from app.routes import _queue_status_update

            db.create_all()
            admin = User(username="admin-race", email="admin-race@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add(admin)
            db.session.flush()

            test = GroupTest(title="Digest Race Test", status="testing", created_by=admin.id)
            db.session.add(test)
            db.session.add(NotificationConfig(key="telegram_status_chat_id", value="-10012345"))
            db.session.add(NotificationConfig(key="telegram_bot_token", value="42:test-token"))
            db.session.add(NotificationConfig(key="telegram_digest_enabled", value="true"))
            db.session.add(NotificationConfig(key="telegram_digest_window_minutes", value="10"))
            db.session.commit()

            real_flush = db.session.flush

            def flush(*args, **kwargs):
                if any(isinstance(row, TelegramStatusDigestEvent) for row in db.session.new):
                    raise IntegrityError("INSERT", {}, Exception("invalid row"))
                return real_flush(*args, **kwargs)

            with patch("app.routes.db.session.flush", side_effect=flush), self.assertRaises(IntegrityError):
                _queue_status_update(test, "recruiting")

            db.session.commit()
            events = TelegramStatusDigestEvent.query.all()
            self.assertEqual(len(events), 0)

    def test_send_due_user_digests_hourly_dispatches_and_marks_events_sent(self):
        with self.app.app_context():
            from app.notifications import send_due_user_digests

            db.create_all()
            user = User(
                username="digest_hourly",
                email="digest_hourly@example.com",
                digest_frequency="hourly",
                digest_hourly_minute_utc=0,
                receive_group_test_notifications=True,
                is_active=True,
            )
            user.set_password("secret")
            db.session.add(user)
            db.session.flush()

            db.session.add_all([
                UserDigestEvent(user_id=user.id, test_id=1, test_title="One", old_status="recruiting", new_status="testing"),
                UserDigestEvent(user_id=user.id, test_id=2, test_title="Two", old_status="testing", new_status="closed"),
            ])
            db.session.commit()

            now = datetime(2026, 8, 31, 12, 5, 0)
            with patch("app.notifications.send_mailjet_message", return_value=True) as mock_mail:
                result = send_due_user_digests(now=now)

            self.assertEqual(result["users"], 1)
            self.assertEqual(result["events"], 2)
            self.assertTrue(mock_mail.called)

            pending = UserDigestEvent.query.filter_by(user_id=user.id, sent_at=None).count()
            self.assertEqual(pending, 0)
            refreshed = User.query.get(user.id)
            self.assertEqual(refreshed.digest_last_sent_at, now)

    def test_send_due_user_digests_daily_not_due_skips_user(self):
        with self.app.app_context():
            from app.notifications import send_due_user_digests

            db.create_all()
            user = User(
                username="digest_daily",
                email="digest_daily@example.com",
                digest_frequency="daily",
                digest_daily_hour_utc=22,
                digest_last_sent_at=datetime(2026, 8, 31, 22, 0, 0),
                receive_group_test_notifications=True,
                is_active=True,
            )
            user.set_password("secret")
            db.session.add(user)
            db.session.flush()

            db.session.add(UserDigestEvent(user_id=user.id, test_id=3, test_title="Three", old_status="recruiting", new_status="testing"))
            db.session.commit()

            now = datetime(2026, 8, 31, 22, 30, 0)
            with patch("app.notifications.send_mailjet_message", return_value=True) as mock_mail:
                result = send_due_user_digests(now=now)

            self.assertEqual(result["users"], 0)
            self.assertEqual(result["events"], 0)
            self.assertFalse(mock_mail.called)

            pending = UserDigestEvent.query.filter_by(user_id=user.id, sent_at=None).count()
            self.assertEqual(pending, 1)

    def test_send_due_user_digests_keeps_earlier_receipts_when_a_later_user_raises(self):
        with self.app.app_context():
            from app.notifications import send_due_user_digests

            db.create_all()
            users = []
            for index in (1, 2):
                user = User(
                    username=f"digest_isolate_{index}",
                    email=f"digest_isolate_{index}@example.com",
                    digest_frequency="hourly",
                    digest_hourly_minute_utc=0,
                    receive_group_test_notifications=True,
                    is_active=True,
                )
                user.set_password("secret")
                db.session.add(user)
                db.session.flush()
                db.session.add(UserDigestEvent(
                    user_id=user.id,
                    test_id=index,
                    test_title=f"Isolated {index}",
                    old_status="recruiting",
                    new_status="testing",
                ))
                users.append(user)
            db.session.commit()

            now = datetime(2026, 8, 31, 12, 5, 0)
            with patch(
                "app.notifications.send_mailjet_message",
                side_effect=[True, RuntimeError("smtp connection reset")],
            ):
                result = send_due_user_digests(now=now)

            self.assertEqual(result["users"], 1)
            self.assertEqual(result["events"], 1)
            self.assertEqual(
                UserDigestEvent.query.filter_by(user_id=users[0].id, sent_at=None).count(), 0,
                "the delivered user's receipt was rewound by a later user's failure",
            )
            self.assertEqual(
                UserDigestEvent.query.filter_by(user_id=users[1].id, sent_at=None).count(), 1,
            )
            self.assertEqual(User.query.get(users[0].id).digest_last_sent_at, now)
            self.assertIsNone(User.query.get(users[1].id).digest_last_sent_at)

    def test_group_test_notifications_use_each_participants_amount(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin", email="admin@example.com", is_admin=True)
            admin.set_password("secret")
            member_one = User(username="member1", email="member1@example.com")
            member_one.set_password("secret")
            member_two = User(username="member2", email="member2@example.com")
            member_two.set_password("secret")
            opted_out = User(username="opted-out", email="opted-out@example.com", receive_group_test_notifications=False)
            opted_out.set_password("secret")
            test = GroupTest(title="Notify Test", status="closed", created_by=1, results_link="https://example.test/results")
            template = NotificationTemplate(name="Notify Template", email_subject="Hi {{ username }}", email_body="Owed {{ amount_owed }} on {{ test_title }}")
            db.session.add_all([admin, member_one, member_two, opted_out, test, template])
            db.session.flush()
            db.session.add_all([
                Participation(group_test_id=test.id, user_id=member_one.id, approved=True, amount_owed=12.5),
                Participation(group_test_id=test.id, user_id=member_two.id, approved=True, amount_owed=15.0),
                Participation(group_test_id=test.id, user_id=opted_out.id, approved=True),
            ])
            db.session.commit()
            test_id = test.id
            template_id = template.id

        self.client.post(
            "/login",
            data={"username": "admin", "password": "secret"},
            follow_redirects=True,
        )

        with patch("app.routes.send_group_test_notification", side_effect=['queued', 'uncertain']) as mock_send:
            response = self.client.post(
                f"/test/{test_id}",
                data={"template_id": template_id},
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_send.call_count, 2)
        self.assertEqual(mock_send.call_args_list[0].kwargs["amount_owed"], 12.5)
        self.assertEqual(mock_send.call_args_list[1].kwargs["amount_owed"], 15.0)
        body = response.get_data(as_text=True)
        for outcome in ('2 attempted', '0 sent', '1 queued', '1 suppressed by preferences', '1 uncertain'):
            self.assertIn(outcome, body)

    def test_admin_can_edit_public_result_and_tags(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin-public", email="admin-public@example.com", is_admin=True)
            admin.set_password("secret")
            result = PublicResult(
                title="Original Title",
                summary="Original summary",
                results_link="https://example.test/original",
                created_by=1,
            )
            db.session.add_all([admin, result])
            db.session.commit()
            result_id = result.id

        self.client.post(
            "/login",
            data={"username": "admin-public", "password": "secret"},
            follow_redirects=True,
        )

        response = self.client.post(
            f"/admin/public-results/{result_id}/edit",
            data={
                "title": "Updated Title",
                "summary": "Updated summary",
                "results_link": "https://example.test/updated",
                "tag_text": "tirz, Shed GB#3",
            },
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            refreshed = PublicResult.query.get(result_id)
            self.assertEqual(refreshed.title, "Updated Title")
            self.assertEqual(refreshed.summary, "Updated summary")
            self.assertEqual(refreshed.results_link, "https://example.test/updated")
            self.assertEqual([tag.name for tag in refreshed.tags], ["Shed GB#3", "tirz"])

    def test_admin_can_store_itemized_public_result_rows(self):
        with self.app.app_context():
            db.create_all()
            admin = User(username="admin-public-items", email="admin-public-items@example.com", is_admin=True)
            admin.set_password("secret")
            db.session.add(admin)
            db.session.commit()

        self.client.post(
            "/login",
            data={"username": "admin-public-items", "password": "secret"},
            follow_redirects=True,
        )

        response = self.client.post(
            "/admin/public-results",
            data={
                "title": "Public Result With Items",
                "summary": "Summary",
                "results_link": "https://example.test/public-result",
                "tag_text": "tirz",
                "result_item_name": ["MASS", "STERILITY"],
                "result_item_value": ["98.7% purity", "Pass"],
            },
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            result = PublicResult.query.filter_by(title="Public Result With Items").first()
            self.assertIsNotNone(result)
            self.assertEqual(result.item_results, [
                {"name": "MASS", "result": "98.7% purity"},
                {"name": "STERILITY", "result": "Pass"},
            ])

    def test_discord_link_claim_rejects_deactivated_account(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        with self.app.app_context():
            db.create_all()
            user = User(username="ddead", email="ddead@example.com", is_active=False)
            user.set_password("secret")
            db.session.add(user)
            db.session.flush()
            token = BotLinkToken(
                provider="discord",
                user_id=user.id, token="dead-dtoken", expires_at=datetime.utcnow() + timedelta(hours=1),
            )
            db.session.add(token)
            db.session.commit()
            user_id = user.id
            token_id = token.id

            claimed, error = discord_bot._claim_discord_link("dead-dtoken", "555", "ddead")
            self.assertIsNone(claimed)
            self.assertEqual(error, "inactive-user")
            message = discord_bot._link_discord_account("dead-dtoken", "555", "ddead")
            self.assertIn("deactivated", message)
            self.assertIsNone(db.session.get(User, user_id).discord_user_id)
            self.assertIsNone(db.session.get(BotLinkToken, token_id).used_at)

    def test_discord_linked_and_dynamic_commands_block_deactivated_accounts(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        with self.app.app_context():
            db.create_all()
            user = User(username="dcmd", email="dcmd@example.com", discord_user_id="4242", is_active=False)
            user.set_password("secret")
            db.session.add(user)
            db.session.flush()
            template = TelegramCommandTemplate(command="/dync", reply_text="Template reply", is_active=True)
            db.session.add(template)
            db.session.commit()
            user_id = user.id
            template_id = template.id

            blocked = discord_bot._linked_user_response("4242", lambda u: "builder ran")
            self.assertIn("deactivated", blocked)
            self.assertNotIn("builder ran", blocked)

            dynamic = discord_bot._run_dynamic_command(template_id, 4242, "name", "chan", None, "")
            self.assertIn("deactivated", dynamic)

            user.is_active = True
            db.session.commit()
            self.assertEqual(discord_bot._linked_user_response("4242", lambda u: "builder ran"), "builder ran")

    def test_discord_public_results_dm_requires_active_linked_user(self):
        with patch.dict(os.environ, {'SECRET_KEY': 'test-secret-key'}):
            from app import discord_bot

        with self.app.app_context():
            db.create_all()
            user = User(username="dmdad", email="dmdad@example.com", discord_user_id="4343", is_active=False)
            user.set_password("secret")
            db.session.add(user)
            db.session.commit()
            user_id = user.id

            allowed, message = discord_bot._discord_public_results_access(4343, "dm-channel", None)
            self.assertFalse(allowed)
            self.assertIn("deactivated", message)

            allowed_unknown, message_unknown = discord_bot._discord_public_results_access(9999, "dm-channel", None)
            self.assertFalse(allowed_unknown)
            self.assertIn("not linked", message_unknown)

            db.session.get(User, user_id).is_active = True
            db.session.commit()
            allowed_active, message_active = discord_bot._discord_public_results_access(4343, "dm-channel", None)
            self.assertTrue(allowed_active, msg=message_active)

    def test_mailjet_send_passes_network_timeout(self):
        with self.app.app_context():
            db.create_all()
            user = User(username="timeout-mailer", email="timeout-mailer@example.com")
            user.set_password("secret")
            db.session.add(user)
            db.session.add_all([
                NotificationConfig(key="mailjet_api_key", value="api-key"),
                NotificationConfig(key="mailjet_secret_key", value="secret-key"),
                NotificationConfig(key="mailjet_sender_email", value="sender@example.com"),
            ])
            db.session.commit()

            with patch("app.notifications.urlopen") as mock_urlopen:
                response = Mock()
                response.read.return_value = b'{"message":"success"}'
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                mock_urlopen.return_value = response

                self.assertTrue(send_mailjet_message(user, "Hello", "Body"))

        self.assertGreater(mock_urlopen.call_args.kwargs.get("timeout", 0), 0)

    def test_telegram_send_message_passes_network_timeout(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="telegram_bot_token", value="123456:abcdef"),
                NotificationConfig(key="telegram_status_chat_id", value="-100555"),
            ])
            db.session.commit()

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True,
                       return_value=api_message(-100555)) as send:
                self.assertTrue(send_telegram_status_channel_message("Timeout check"))

        self.assertGreater(send.call_args.args[0].timeout, 0)

    def test_discord_gateway_does_not_replay_ambiguous_send(self):
        with self.app.app_context():
            db.create_all()
            db.session.add_all([
                NotificationConfig(key="discord_bot_token", value="discord-bot-token"),
                NotificationConfig(key="discord_status_channel_id", value="99001"),
            ])
            db.session.commit()
            self.assertTrue(send_discord_status_channel_message("Ambiguous send"))
            row_id, attempt, *args = next_delivery("discord-bot-token")
            channel = Mock(send=AsyncMock(side_effect=TimeoutError()))
            bot = Mock(get_partial_messageable=Mock(return_value=channel))
            complete_delivery(row_id, attempt, asyncio.run(send_delivery(bot, row_id, *args)))
            self.assertIsNone(next_delivery("discord-bot-token"))
            self.assertEqual(db.session.get(TelegramDelivery, row_id).state, "uncertain")

    def test_telegram_api_post_passes_network_timeout(self):
        with self.app.app_context():
            db.create_all()
            db.session.add(NotificationConfig(key="telegram_bot_token", value="123456:abcdef"))
            db.session.commit()

            with patch("app.telegram_client.AiohttpSession.make_request", autospec=True,
                       return_value=api_message(555, 77)) as send:
                message_id = send_telegram_command_response("555", "Timeout check")

        self.assertEqual(message_id, "77")
        self.assertGreater(send.call_args.args[0].timeout, 0)


if __name__ == "__main__":
    unittest.main()
