"""
Main Blueprint - All Routes, Form Classes, and Business Logic
- Strict visibility enforcement per requirements.
- Cost calculations delegated to model (single source of truth, tested).
- Admin-only routes protected with helper decorator.
- Clean separation: forms defined here, templates consume them.
- All POSTs use CSRF (via Flask-WTF).
"""

from flask import (
    Blueprint, render_template, redirect, url_for, flash, request, abort, jsonify, send_file, current_app
)
from flask_login import login_user, logout_user, login_required, current_user
from flask_wtf import FlaskForm
from aiogram.types import Update as TelegramUpdate
from pydantic import ValidationError as PydanticValidationError
from wtforms import (
    StringField, PasswordField, BooleanField, TextAreaField, 
    FloatField, IntegerField, DateField, SelectField, SelectMultipleField, SubmitField, FieldList, FormField, FileField
)
from wtforms.validators import DataRequired, Email, Length, Optional, NumberRange, EqualTo, URL, Regexp, ValidationError
from datetime import datetime, date
from datetime import timedelta, timezone
from functools import wraps
from itertools import zip_longest
from pathlib import PurePosixPath
from time import perf_counter
from urllib.parse import urlsplit
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.exc import StaleDataError
from werkzeug.security import generate_password_hash
import secrets
import ipaddress
import html
import re

from .branding import brand_text, bot_credit
from . import db, csrf, limiter, login_manager
from .abuse_protection import (
    TurnstileSettings, certificate_granted, grant_certificate_access, public_certificate_protection_enabled,
    rate_identity, revoke_certificate_grant, save_turnstile_settings, shared_rate_limits_available,
    turnstile_settings, verify_challenge,
)
from .public_certificates import (
    certificate_limit, certificate_return_path, deliver_original, deliver_watermarked, lookup_watermark_viewers,
    private_response, public_results_limit,
)
import os
import json

from .models import (
    User,
    GroupTest,
    Participation,
    NotificationTemplate,
    TelegramCommandTemplate,
    BotCommandMessage,
    TelegramCommandInvocation,
    NotificationConfig,
    Tag,
    PublicResult,
    DashboardHiddenGroupTest,
    TelegramInteraction,
    BSTVendor,
    BSTTopic,
    TelegramStatusDigestEvent,
    UserDigestEvent,
    PaymentOption,
    ResultAnalysisRun,
    group_test_tags,
    public_result_tags,
)
from . import costs as cost_policy
from .costs import CostPolicyError
from .usernames import username_field, unique_identity_field, identity_key
from .notification_setup import clear_setup, resolve_setup
from . import account_merge
from .system_accounts import is_reserved_identity
from .links import safe_http_url, validate_http_link
from .service_urls import public_url, public_base_url
from .password_reset import RESET_BOUND_FIELDS, read_reset_token, reset_link, reset_token_matches
from .telegram_client import TelegramFailure, TelegramFileReadDeferred, telegram_wire_dict
from .telegram_dispatcher import HANDLED_UPDATES
from .telegram_limits import has_private_interaction
from .telegram_queue import bot_identity, enqueue_update, queue_guard
from .saas import (
    entitlement_revision,
    entitlement_enabled,
    entitlements,
    managed_admin_docs_url,
    managed_mode_enabled,
    managed_user_docs_url,
    managed_public_url,
    report_instance_event,
    subscription_access_allowed,
    subscription_is_readonly,
    subscription_status,
)
from .export import generate_sanitized_test_export, generate_test_export
from .notifications import (
    _get_config,
    append_notification_log,
    read_notification_log,
    send_password_reset,
    telegram_private_destination,
    send_group_test_notification,
    render_notification_template,
    select_template_body,
    template_bodies,
    send_notification_message,
    send_root_message,
    send_telegram_chat_message,
    answer_telegram_callback_query,
    delete_telegram_message,
    edit_telegram_message,
    edit_telegram_ephemeral_message,
    register_telegram_webhook,
    unregister_telegram_webhook,
    set_telegram_commands,
    send_telegram_command_response,
    send_telegram_interactive_message,
    download_telegram_photo,
    normalize_telegram_thread_id,
)
from .bot_channels import (
    available_notification_channel_choices,
    channel_available,
    channel_link_available,
    chat_channels,
    configured_status,
    entitlement_for,
    is_configured,
    notification_channel_choices,
)
from .bot_identity import active_link_token, claim_link_token, issue_link_token
from .root_bridge import generate_bridge_key_id, generate_bridge_secret
from .public_results_bot import public_result_tag_page, public_results_for_tag_page
from .storage import (
    StorageConfigurationError,
    StorageUploadError,
    delete_result_image,
    generate_result_image_presigned_url,
    get_storage_settings,
    upload_result_image,
    upload_telegram_animation,
)
from .version import (
    APP_NAME,
    APP_RELEASE,
    APP_VERSION,
    PROJECT_LICENSE,
    PROJECT_LICENSE_NOTICE,
    THIRD_PARTY_ATTRIBUTIONS,
)
from .result_analysis.providers import build_provider
from .result_analysis.providers.base import ProviderError
from .result_analysis.diagnostics import append_provider_diagnostic, log_ai_failure, read_provider_diagnostics
from .result_analysis.service import AnalysisConflict, apply_analysis_run, enqueue_analysis, latest_run_for_target
from .result_attachments import (
    MAX_ATTACHMENTS, active_attachments, add_attachment, add_attachment_batch, certificate_report_context,
    discard_failed_uploads, queue_target_file_deletions, remove_attachment, remove_primary_attachment,
)
from .models import ResultAttachment
from .result_analysis.settings import ENV_KEYS, PROVIDERS, get_analysis_settings, provider_config

main_bp = Blueprint('main', __name__)


def _safe_next_url(value):
    if not value or not value.startswith('/') or value.startswith('//'):
        return None
    return value


@main_bp.before_request
def enforce_managed_tenant_contract():
    if request.method in {'GET', 'HEAD', 'OPTIONS'}:
        return None

    recovery_actions = {
        'main.logout',
        'main.login',
        'main.password_reset',
        'main.verify_certificate_access',
        'main.request_managed_support',
        'main.emergency_disable_managed_support',
    }
    if subscription_is_readonly() and request.endpoint not in recovery_actions:
        flash('This tenant is in read-only recovery mode. Write actions are disabled until the subscription is restored.', 'warning')
        return redirect(url_for('main.dashboard'))

    if not subscription_access_allowed() and request.endpoint not in recovery_actions:
        flash('This tenant is not allowed to perform write actions right now.', 'warning')
        return redirect(url_for('main.dashboard'))

    return None


@main_bp.errorhandler(CostPolicyError)
def handle_cost_policy_error(error):
    db.session.rollback()
    flash(str(error), 'warning')
    test_id = (request.view_args or {}).get('test_id')
    if not test_id and (request.view_args or {}).get('part_id'):
        part = db.session.get(Participation, request.view_args['part_id'])
        test_id = part.group_test_id if part else None
    if test_id:
        return redirect(url_for('main.manage_participants', test_id=test_id))
    return redirect(url_for('main.action_queue', **_queue_redirect_params()))


@main_bp.errorhandler(StaleDataError)
def handle_concurrent_record_change(error):
    db.session.rollback()
    flash('This record changed while you were editing it. Reload and review the latest values before retrying.', 'warning')
    return redirect(url_for('main.dashboard'))


@main_bp.route('/version')
def version_info():
    return render_template(
        'version.html',
        app_name=APP_NAME,
        app_version=APP_VERSION,
        app_release=APP_RELEASE,
        plan_details={
            'managed': managed_mode_enabled(),
            'subscription_status': subscription_status(),
            'entitlement_revision': entitlement_revision(),
            'entitlements': sorted(entitlements()),
        },
        project_license=PROJECT_LICENSE,
        project_license_notice=PROJECT_LICENSE_NOTICE,
        third_party_attributions=THIRD_PARTY_ATTRIBUTIONS,
    )


@main_bp.route('/terms')
def terms_of_service():
    """Public terms for the web application and its bot integrations."""
    return render_template('terms.html')


@main_bp.route('/privacy')
def privacy_policy():
    """Public privacy notice for the web application and its integrations."""
    return render_template('privacy.html')


# ==================== FORMS ====================

class LoginForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=80)])
    password = PasswordField('Password', validators=[DataRequired()])
    remember = BooleanField('Remember me')
    submit = SubmitField('Login')


class AccountIdentityForm(FlaskForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.identity_user_id = getattr(kwargs.get('obj'), 'id', None)


class RegisterForm(AccountIdentityForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=80), username_field])
    email = StringField('Email', validators=[DataRequired(), Email(), Length(max=120)])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=8)])
    confirm_password = PasswordField('Confirm Password', validators=[DataRequired(), EqualTo('password')])
    tg_username = StringField('Telegram Username (optional)', validators=[Optional(), Length(max=80), unique_identity_field])
    discord_username = StringField('Discord Username (optional)', validators=[Optional(), Length(max=80), unique_identity_field])
    notification_channel = SelectField('Notify via', choices=notification_channel_choices(), default='email')
    submit = SubmitField('Register')


class GroupTestForm(FlaskForm):
    """Admin form for creating/editing a group test. Matches original spreadsheet closely."""
    title = StringField('Test Title', validators=[DataRequired(), Length(max=200)])
    description = TextAreaField('Description / Notes', validators=[Optional()])
    start_date = DateField('Start Date', validators=[Optional()], default=date.today)
    
    vendor = StringField('Vendor', validators=[Optional(), Length(max=120)])
    batch_number = StringField('Batch Number', validators=[Optional(), Length(max=100)])
    compound = StringField('Compound', validators=[Optional(), Length(max=100)])
    size = StringField('Size / Vial Spec', validators=[Optional(), Length(max=50)])
    
    status = SelectField('Status', choices=[
        ('recruiting', 'Recruiting (Open for new requests)'),
        ('ready_for_payment', 'Ready for Payment (Collecting participant payments)'),
        ('testing', 'Testing (No new joins, visible to approved members)'),
        ('closed', 'Closed (Results link visible to approved members)')
    ], validators=[DataRequired()])
    
    lab_name = StringField('Lab / Provider', validators=[Optional(), Length(max=200)])
    total_lab_cost = FloatField('Total Lab Cost ($)', validators=[Optional(), NumberRange(min=0)], default=0.0)
    shipping_cost = FloatField('Shipping to Lab ($)', validators=[Optional(), NumberRange(min=0)], default=0.0)
    donor_shipping_cost = FloatField('Donor Shipping Cost ($)', validators=[Optional(), NumberRange(min=0)], default=0.0)
    donor_shipping_reimbursement = SelectField('Donor Shipping Reimbursement', choices=[
        ('credit', 'Credit to the donor'),
        ('participant', 'Covered by selected participant')
    ], default='credit', validators=[Optional()])
    donor_shipping_reimbursed_by_id = SelectField('Who covers it?', coerce=int, validators=[Optional()], choices=[])
    refund_per_donor = FloatField('Refund per Donor ($)', validators=[Optional(), NumberRange(min=0)], default=20.0)
    
    order_number = StringField('Order Number', validators=[Optional()])
    quote_number = StringField('Quote Number', validators=[Optional()])
    
    # results_link only relevant when closed; shown in template conditionally
    results_link = StringField('Results Link (URL - shown only to approved members when Closed)',
                               validators=[Optional(), Length(max=500), validate_http_link])
    tag_text = StringField('Tags (comma-separated)', validators=[Optional(), Length(max=500)])
    payment_option_ids = SelectMultipleField('Available Payment Options', coerce=int, choices=[], validators=[Optional()])
    
    submit = SubmitField('Save Group Test')


class PublicResultForm(FlaskForm):
    title = StringField('Result Title', validators=[DataRequired(), Length(max=200)])
    summary = TextAreaField('Summary / Notes', validators=[Optional()])
    results_link = StringField('Results Link (optional when a file is uploaded)', validators=[Optional(), Length(max=500), validate_http_link])
    tag_text = StringField('Tags (comma-separated)', validators=[Optional(), Length(max=500)])
    submit = SubmitField('Save Public Result')


class EditPublicResultForm(PublicResultForm):
    publication_change = SelectField('Publication status', choices=[
        ('', 'Keep current status'), ('published', 'Published'), ('unpublished', 'Unpublished'),
    ], default='')


class ResultAnalysisSettingsForm(FlaskForm):
    enabled = BooleanField('Enable automatic analysis for new uploads')
    active_provider = SelectField('Active Provider', choices=[
        ('openai', 'OpenAI'), ('xai', 'xAI Grok'), ('anthropic', 'Anthropic Claude'),
    ], validators=[DataRequired()])
    openai_enabled = BooleanField('Enable OpenAI')
    openai_api_key = PasswordField('OpenAI API Key', validators=[Optional(), Length(max=500)])
    openai_model = StringField('OpenAI Model', validators=[DataRequired(), Length(max=120)])
    xai_enabled = BooleanField('Enable xAI Grok')
    xai_api_key = PasswordField('xAI API Key', validators=[Optional(), Length(max=500)])
    xai_model = StringField('Grok Model', validators=[DataRequired(), Length(max=120)])
    anthropic_enabled = BooleanField('Enable Anthropic Claude')
    anthropic_api_key = PasswordField('Anthropic API Key', validators=[Optional(), Length(max=500)])
    anthropic_model = StringField('Claude Model', validators=[DataRequired(), Length(max=120)])
    max_document_mb = StringField('Maximum document size (MB)', validators=[DataRequired(), Length(max=3)])
    max_pdf_pages = StringField('Maximum PDF pages', validators=[DataRequired(), Length(max=3)])
    download_timeout_seconds = StringField('Download timeout (seconds)', validators=[DataRequired(), Length(max=3)])
    max_attempts = StringField('Maximum attempts', validators=[DataRequired(), Length(max=2)])
    submit = SubmitField('Save Result Analysis Settings')


class ParticipationRequestForm(FlaskForm):
    """User-facing form to request joining a recruiting test."""
    name = StringField('Full Name', validators=[DataRequired(), Length(max=120)])
    tg_username = StringField('Telegram Username', validators=[Optional(), Length(max=80)])
    us_based = BooleanField('US Based?', default=True)
    state = StringField('State (if US)', validators=[Optional(), Length(max=50)])
    vial_donor = BooleanField('I can donate vial(s) for testing (recommended for lower cost)', default=False)
    notes = TextAreaField('Notes / Special Requests', validators=[Optional()])
    submit = SubmitField('Submit Participation Request')


class ParticipationEditForm(FlaskForm):
    """Admin form to update a participant's details and payment status."""
    name = StringField('Name', validators=[Optional()])
    tg_username = StringField('TG Username', validators=[Optional()])
    approved = BooleanField('Approved')
    verified = BooleanField('Identity Verified')
    active = BooleanField('Active', default=True)
    order_status = SelectField('Order Status', choices=[
        ('pending', 'Pending'), ('ordered', 'Ordered'), ('shipped', 'Shipped to Lab'),
        ('received', 'Received at Lab'), ('complete', 'Complete')
    ])
    us_based = BooleanField('US Based')
    vial_donor = BooleanField('Vial Donor')
    state = StringField('State')
    pay_vial_collector = BooleanField('Pays Vial Collector')
    pay_lab = BooleanField('Pays Lab Fees')
    paid_lab = BooleanField('Lab Fees Paid?')
    amount_paid = FloatField('Amount Paid ($)', validators=[Optional(), NumberRange(min=0)])
    notes = TextAreaField('Admin Notes')
    submit = SubmitField('Update Participant')


class AddParticipantForm(FlaskForm):
    user_id = SelectField('Select User', coerce=int, validators=[DataRequired()])
    submit = SubmitField('Add to Test (Auto-Approved)')


class ParticipantStatusForm(FlaskForm):
    """Form for participants to update their own status (aligned with admin form)."""
    order_status = SelectField('Order Status', choices=[
        ('pending', 'Not Ordered Yet'),
        ('ordered_from_vendor', 'Ordered from Vendor'),
        ('received_from_vendor', 'Received from Vendor'),
        ('ready_to_ship', 'Ready to Ship to Lab')
    ])
    notes = TextAreaField('Notes / Comments', validators=[Optional()])
    submit = SubmitField('Update My Status')


class UserForm(AccountIdentityForm):
    """Form for admins to create/edit users."""
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=80), username_field])
    email = StringField('Email', validators=[DataRequired(), Email()])
    tg_username = StringField('Telegram Username', validators=[Optional(), Length(max=80), unique_identity_field])
    discord_username = StringField('Discord Username', validators=[Optional(), Length(max=80), unique_identity_field])
    is_admin = BooleanField('Administrator')
    is_active = BooleanField('Active', default=True)
    receive_group_test_notifications = BooleanField('Receive Group Test Notifications?', default=True)
    notification_channel = SelectField('Notify via', choices=notification_channel_choices(), default='email')
    digest_frequency = SelectField('Digest Email Frequency', choices=[('off', 'Off'), ('hourly', 'Hourly'), ('daily', 'Daily')], default='off')
    digest_hourly_minute_utc = FloatField('Digest Minute (UTC, hourly mode)', validators=[Optional(), NumberRange(min=0, max=59)], default=0)
    digest_daily_hour_utc = FloatField('Digest Hour (UTC, daily mode)', validators=[Optional(), NumberRange(min=0, max=23)], default=9)
    password = PasswordField('New Password (leave blank to keep current)', validators=[Optional(), Length(min=6)])
    submit = SubmitField('Save User')


class ProfileForm(AccountIdentityForm):
    """Form for users to edit their own profile details."""
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=80), username_field])
    email = StringField('Email', validators=[DataRequired(), Email()])
    tg_username = StringField('Telegram Username', validators=[Optional(), Length(max=80), unique_identity_field])
    discord_username = StringField('Discord Username', validators=[Optional(), Length(max=80), unique_identity_field])
    receive_group_test_notifications = BooleanField('Receive Group Test Notifications?', default=True)
    notification_channel = SelectField('Notify via', choices=notification_channel_choices(), default='email')
    digest_frequency = SelectField('Digest Email Frequency', choices=[('off', 'Off'), ('hourly', 'Hourly'), ('daily', 'Daily')], default='off')
    digest_hourly_minute_utc = FloatField('Digest Minute (UTC, hourly mode)', validators=[Optional(), NumberRange(min=0, max=59)], default=0)
    digest_daily_hour_utc = FloatField('Digest Hour (UTC, daily mode)', validators=[Optional(), NumberRange(min=0, max=23)], default=9)
    password = PasswordField('New Password (leave blank to keep current)', validators=[Optional(), Length(min=6)])
    current_password = PasswordField('Confirm with your current password', validators=[Optional(), Length(max=200)])
    submit = SubmitField('Save Profile')


class NotificationTemplateForm(FlaskForm):
    name = StringField('Template Name', validators=[DataRequired(), Length(max=120)])
    description = TextAreaField('Description', validators=[Optional()])
    email_subject = StringField('Email Subject', validators=[Optional(), Length(max=200)])
    email_body = TextAreaField('Email Message (HTML)', validators=[Optional()])
    telegram_body = TextAreaField('Telegram Message', validators=[Optional()])
    discord_body = TextAreaField('Discord Message', validators=[Optional()])
    root_body = TextAreaField('Root Message', validators=[Optional()])
    hide_from_participant_notifications = BooleanField('Hide from "Notify Test Participants"')
    is_default_password_reset = BooleanField('Default Password Reset Template')
    is_default_registration_welcome = BooleanField('Default Registration Welcome Template')
    is_default_payment_review = BooleanField('Default Payment Review Request Template')
    is_active = BooleanField('Active', default=True)
    submit = SubmitField('Save Template')


class NotificationConfigForm(FlaskForm):
    mailjet_api_key = StringField('Mailjet API Key', validators=[Optional()])
    mailjet_secret_key = StringField('Mailjet Secret Key', validators=[Optional()])
    mailjet_sender_email = StringField('Mailjet Sender Email', validators=[Optional(), Email()])
    notification_debug_enabled = BooleanField('Enable debug-level notification logs')
    submit = SubmitField('Save Configuration')


class BotIntegrationsForm(FlaskForm):
    telegram_bot_token = StringField('Telegram Bot Token', validators=[Optional()])
    telegram_bot_username = StringField('Telegram Bot Username', validators=[Optional(), Length(max=80)])
    telegram_webhook_url = StringField('Telegram Webhook URL (optional override)', validators=[Optional(), URL(require_tld=False), Length(max=500)])
    telegram_webhook_secret = PasswordField('Telegram Webhook Secret', validators=[Optional(), Length(max=200)])
    telegram_webhook_allowed_ips = StringField('Telegram Webhook Allowed IPs (comma-separated CIDRs)', validators=[Optional(), Length(max=500)])
    telegram_status_chat_id = StringField('Telegram Status Chat / Channel ID', validators=[Optional(), Length(max=120)])
    telegram_digest_enabled = BooleanField('Enable Telegram Digest Mode')
    telegram_digest_window_minutes = FloatField('Telegram Digest Window (minutes)', validators=[Optional(), NumberRange(min=1, max=120)], default=10)
    service_base_url = StringField('Service Base URL', validators=[Optional(), URL(require_tld=False)])
    discord_bot_token = PasswordField('Discord Bot Token', validators=[Optional(), Length(max=500)])
    discord_bot_token_remove = BooleanField('Remove configured Discord bot token')
    discord_application_id = StringField('Discord Application ID', validators=[Optional(), Length(max=80)])
    discord_guild_id = StringField('Discord Guild ID (optional for command sync)', validators=[Optional(), Length(max=80)])
    discord_status_channel_id = StringField('Discord Status Channel ID', validators=[Optional(), Length(max=120)])
    discord_webhook_url = PasswordField('Discord Webhook URL', validators=[Optional(), Length(max=500)])
    discord_webhook_remove = BooleanField('Remove configured Discord webhook')
    discord_outbound_suspended = BooleanField('Suspend Discord background delivery')
    discord_webhook_username = StringField('Discord Display Name', validators=[Optional(), Length(max=80)])
    root_community_id = StringField('Root Community ID', validators=[Optional(), Length(max=120)])
    root_status_channel_id = StringField('Root Status Channel ID', validators=[Optional(), Length(max=120)])
    root_bridge_key_id = StringField('Root Bridge Key ID', validators=[Optional(), Length(max=80)])
    root_bridge_secret = StringField('Root Bridge Secret', validators=[Optional(), Length(max=128)])
    submit = SubmitField('Save Bot Integrations')


class TelegramConfigForm(FlaskForm):
    telegram_outbound_suspended = BooleanField('Suspend Telegram outbound activity')
    telegram_global_messages_per_second = IntegerField(
        'Messages per bot per second', validators=[Optional(), NumberRange(min=1, max=20)], default=20,
    )
    telegram_group_messages_per_minute = IntegerField(
        'Messages per group or channel per minute', validators=[Optional(), NumberRange(min=1, max=15)], default=15,
    )
    telegram_bot_token = StringField('Telegram Bot Token', validators=[Optional()])
    telegram_bot_username = StringField('Telegram Bot Username', validators=[Optional(), Length(max=80)])
    telegram_webhook_url = StringField('Telegram Webhook URL (optional override)', validators=[Optional(), URL(require_tld=False), Length(max=500)])
    telegram_webhook_secret = PasswordField('Telegram Webhook Secret', validators=[Optional(), Length(max=200)])
    telegram_webhook_allowed_ips = StringField('Telegram Webhook Allowed IPs (comma-separated CIDRs)', validators=[Optional(), Length(max=500)])
    telegram_status_chat_id = StringField('Telegram Status Chat / Channel ID', validators=[Optional(), Length(max=120)])
    telegram_digest_enabled = BooleanField('Enable Telegram Digest Mode')
    telegram_digest_window_minutes = FloatField('Telegram Digest Window (minutes)', validators=[Optional(), NumberRange(min=1, max=120)], default=10)
    telegram_status_digest_header_template = TextAreaField('Telegram Status Digest Header Template', validators=[Optional(), Length(max=2000)])
    telegram_status_digest_line_template = TextAreaField('Telegram Status Digest Line Template', validators=[Optional(), Length(max=2000)])
    telegram_status_digest_participants_template = TextAreaField('Telegram Status Digest Participants Template', validators=[Optional(), Length(max=2000)])
    telegram_status_new_test_template = TextAreaField('Telegram New Test Message Template', validators=[Optional(), Length(max=2000)])
    telegram_status_user_no_request_template = TextAreaField('Telegram /status No Request Template', validators=[Optional(), Length(max=2000)])
    telegram_status_user_denied_template = TextAreaField('Telegram /status Denied Template', validators=[Optional(), Length(max=2000)])
    telegram_status_user_results_template = TextAreaField('Telegram /status Completed + Paid Results Template', validators=[Optional(), Length(max=2000)])
    telegram_status_user_approved_template = TextAreaField('Telegram /status Approved Template', validators=[Optional(), Length(max=2000)])
    telegram_status_user_pending_template = TextAreaField('Telegram /status Pending Template', validators=[Optional(), Length(max=2000)])
    service_base_url = StringField('Service Base URL', validators=[Optional(), URL(require_tld=False)])
    submit = SubmitField('Save Telegram Configuration')


class TelegramCommandTemplateForm(FlaskForm):
    command = StringField('Bot Command', validators=[DataRequired(), Length(max=40)])
    category = StringField('Category', validators=[Optional(), Length(max=80)])
    description = TextAreaField('Description', validators=[Optional()])
    args_policy = SelectField(
        'Arguments Policy',
        choices=[
            ('any', 'Any args accepted'),
            ('none', 'No args allowed'),
            ('required', 'Args required'),
            ('regex', 'Args must match regex'),
        ],
        default='any',
        validators=[Optional()],
    )
    args_regex = StringField('Arguments Regex (for regex mode)', validators=[Optional(), Length(max=500)])
    args_help_text = TextAreaField('Arguments Help Text', validators=[Optional(), Length(max=2000)])
    rate_limit_window_seconds = FloatField('Rate Limit Window (seconds)', validators=[Optional(), NumberRange(min=1, max=3600)])
    rate_limit_max_calls = FloatField('Rate Limit Max Calls', validators=[Optional(), NumberRange(min=1, max=1000)])
    rate_limit_message = TextAreaField('Rate Limit Message', validators=[Optional(), Length(max=2000)])
    allow_non_private = BooleanField('Allow in groups/channels', default=False)
    allowed_chat_ids = StringField('Allowed Chat IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    allowed_thread_ids = StringField('Allowed Thread IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    reply_text = TextAreaField('Reply Text', validators=[Optional(), Length(max=4000)])
    response_image = FileField('Response Image', validators=[Optional()])
    remove_response_image = BooleanField('Remove existing response image')
    allow_admin_bot_updates = BooleanField('Allow linked admins to update this command by replying to its bot message')
    is_active = BooleanField('Active', default=True)
    submit = SubmitField('Save Command Template')


class BuiltinCommandConfigForm(FlaskForm):
    qa_enabled = BooleanField('Enable public result conversations')
    qa_private = BooleanField('Send replies privately')
    qa_model = StringField('Conversation model (blank uses active analysis model)', validators=[Length(max=120)])
    qa_aliases = TextAreaField('Additional aliases (one abbreviation = full name per line)', validators=[Length(max=4000)])
    qa_minute = IntegerField('Questions per user per minute', default=5, validators=[NumberRange(1, 1000)])
    qa_daily = IntegerField('Total questions per UTC day', default=500, validators=[NumberRange(1, 1000000)])

    def validate_qa_aliases(self, field):
        for line in (field.data or '').splitlines():
            if line.strip() and (line.count('=') != 1 or not all(part.strip() for part in line.split('='))):
                raise ValidationError('Enter one pair per line, e.g. tirz = tirzepatide.')

    tests_enabled = BooleanField('Enable /tests', default=True)
    mytests_enabled = BooleanField('Enable /mytests', default=True)
    status_enabled = BooleanField('Enable /status', default=True)
    join_enabled = BooleanField('Enable /join', default=True)
    testing_enabled = BooleanField('Enable /testing', default=True)
    testing_allow_non_private = BooleanField('Allow /testing in groups/channels', default=False)
    testing_allowed_chat_ids = StringField('Allowed /testing Chat IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    testing_allowed_thread_ids = StringField('Allowed /testing Thread IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    publicresults_enabled = BooleanField('Enable /publicresults', default=True)
    publicresults_timeout_seconds = IntegerField('Telegram menu timeout (seconds)', default=300, validators=[Optional(), NumberRange(min=10, max=86400)])
    publicresults_ephemeral = BooleanField('Use private ephemeral replies in Telegram groups', default=True)
    publicresults_allow_non_private = BooleanField('Allow /publicresults in groups/channels', default=False)
    publicresults_allowed_chat_ids = StringField('Allowed Chat/Guild IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    publicresults_allowed_thread_ids = StringField('Allowed Thread IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    submitcoa_enabled = BooleanField('Enable /submitcoa', default=False)
    submitcoa_watch_enabled = BooleanField('Automatically submit attachments and links in selected Telegram chats/topics', default=False)
    submitcoa_watch_chat_ids = StringField('Automatic submission Chat IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    submitcoa_watch_thread_ids = StringField('Automatic submission Thread IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    submitcoa_allow_non_private = BooleanField('Allow /submitcoa in groups', default=False)
    submitcoa_allowed_chat_ids = StringField('Allowed /submitcoa Chat IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    submitcoa_allowed_thread_ids = StringField('Allowed /submitcoa Thread IDs (comma-separated)', validators=[Optional(), Length(max=1000)])
    submitcoa_review_chat_id = StringField('Review Chat ID (blank uses submission chat)', validators=[Optional(), Length(max=120)])
    submitcoa_review_thread_id = StringField('Review Thread ID (optional)', validators=[Optional(), Length(max=80)])
    submit = SubmitField('Save Built-in Command Settings')


class PublicResultAccessForm(FlaskForm):
    allow_anonymous = BooleanField('Allow viewing published Public Results without login')
    certificate_protection = SelectField('Certificate protection', choices=[
        ('enabled', 'Enabled'), ('disabled', 'Disabled'),
    ], default='enabled')
    submit = SubmitField('Save Access Settings')


class TurnstileSettingsForm(FlaskForm):
    enabled = BooleanField('Enable Turnstile')
    site_key = StringField('Site key', validators=[Optional(), Length(max=255)])
    secret_key = PasswordField('New secret key', validators=[Optional(), Length(max=255)])
    hostname = StringField('Allowed hostname', validators=[Optional(), Length(max=253)])
    submit = SubmitField('Save Turnstile settings')


class BotStatusTemplateForm(FlaskForm):
    telegram_status_digest_header_template = TextAreaField('Status Digest Header', validators=[Optional(), Length(max=2000)])
    telegram_status_digest_line_template = TextAreaField('Status Digest Line', validators=[Optional(), Length(max=2000)])
    telegram_status_digest_participants_template = TextAreaField('Status Digest Participants', validators=[Optional(), Length(max=2000)])
    telegram_status_new_test_template = TextAreaField('New Test Announcement', validators=[Optional(), Length(max=2000)])
    telegram_status_user_no_request_template = TextAreaField('User Status: No Request', validators=[Optional(), Length(max=2000)])
    telegram_status_user_denied_template = TextAreaField('User Status: Denied', validators=[Optional(), Length(max=2000)])
    telegram_status_user_results_template = TextAreaField('User Status: Results Available', validators=[Optional(), Length(max=2000)])
    telegram_status_user_approved_template = TextAreaField('User Status: Approved', validators=[Optional(), Length(max=2000)])
    telegram_status_user_pending_template = TextAreaField('User Status: Pending', validators=[Optional(), Length(max=2000)])
    submit = SubmitField('Save Bot Status Templates')


class StorageConfigForm(FlaskForm):
    storage_enabled = BooleanField('Enable object storage result file uploads')
    storage_provider = SelectField('Provider', choices=[('aws', 'AWS S3'), ('do', 'DigitalOcean Spaces')], validators=[DataRequired()])
    storage_bucket = StringField('Bucket / Space Name', validators=[Optional(), Length(max=120)])
    storage_region = StringField('Region', validators=[Optional(), Length(max=80)])
    storage_endpoint_url = StringField('Endpoint URL (optional)', validators=[Optional(), URL(require_tld=False)])
    storage_access_key_id = StringField('Access Key ID', validators=[Optional(), Length(max=200)])
    storage_secret_access_key = PasswordField('Secret Access Key', validators=[Optional(), Length(max=200)])
    storage_path_prefix = StringField('Object Path Prefix', validators=[Optional(), Length(max=120)])
    storage_public_base_url = StringField('Public Base URL (optional)', validators=[Optional(), URL(require_tld=False)])
    storage_make_public = BooleanField('Upload with public-read ACL')
    storage_force_path_style = BooleanField('Force path-style S3 addressing')
    storage_signed_url_ttl_seconds = FloatField('Signed URL TTL (seconds)', validators=[Optional(), NumberRange(min=15, max=900)], default=60)
    storage_max_upload_size_mb = FloatField('Max Upload Size (MB)', validators=[Optional(), NumberRange(min=1, max=50)])
    storage_allowed_formats = StringField('Allowed Formats (comma-separated)', validators=[Optional(), Length(max=200)])
    submit = SubmitField('Save Storage Configuration')


class PaymentOptionForm(FlaskForm):
    label = StringField('Display Label', validators=[DataRequired(), Length(max=120)])
    method_type = SelectField(
        'Method Type',
        choices=[
            ('venmo', 'Venmo'),
            ('cashapp', 'Cash App'),
            ('paypal', 'PayPal'),
            ('crypto', 'Crypto Wallet'),
            ('other', 'Other'),
        ],
        validators=[DataRequired()],
    )
    recipient_name = StringField('Recipient Name', validators=[Optional(), Length(max=120)])
    account_handle = StringField('App Handle / Username', validators=[Optional(), Length(max=200)])
    wallet_address = StringField('Wallet Address', validators=[Optional(), Length(max=255)])
    network = StringField('Network / Chain', validators=[Optional(), Length(max=120)])
    details = TextAreaField('Details / Notes', validators=[Optional()])
    qr_payload_override = StringField('QR Payload Override', validators=[Optional(), Length(max=500)])
    is_active = BooleanField('Active', default=True)
    proof_image_enabled = BooleanField('Accept image proof')
    proof_transaction_enabled = BooleanField('Accept transaction ID')
    proof_requirement = SelectField('Proof requirement', choices=[
        ('optional', 'Optional'), ('either', 'At least one accepted proof'), ('all', 'All accepted proofs'),
    ], default='optional', validators=[DataRequired()])

    def validate_proof_requirement(self, field):
        if field.data != 'optional' and not (self.proof_image_enabled.data or self.proof_transaction_enabled.data):
            raise ValidationError('Enable at least one proof type before requiring proof.')

    submit = SubmitField('Save Payment Option')


class PasswordResetForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=80)])
    # validate_choice is off here on purpose. Narrowed choices are for display only,
    # and rejecting a submitted channel would turn "that transport is unavailable"
    # into a visibly different response, breaking the uniform reset reply. The view
    # decides transport; profile and admin forms keep strict validation because there
    # the value is persisted.
    notification_channel = SelectField('Notify via', choices=notification_channel_choices(), default='email', validate_choice=False)
    submit = SubmitField('Send Reset')


class CompletePasswordResetForm(FlaskForm):
    token = StringField('Reset token', validators=[DataRequired(), Length(max=512)])
    password = PasswordField('New password', validators=[DataRequired(), Length(min=8, max=128)])
    confirm_password = PasswordField('Confirm password', validators=[DataRequired(), EqualTo('password')])
    submit = SubmitField('Change Password')


class NotifyParticipantsForm(FlaskForm):
    template_id = SelectField('Notification Template', coerce=int, validators=[DataRequired()])
    submit = SubmitField('Send Notifications')


# ==================== DECORATORS ====================

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            flash('Admin access required.', 'danger')
            return redirect(url_for('main.dashboard'))
        return f(*args, **kwargs)
    return decorated_function


# ==================== ROUTES ====================


def populate_donor_shipping_choices(form):
    users = User.query.order_by(User.username).all()
    choices = [(0, 'Select a participant')]
    choices.extend([(user.id, user.username) for user in users])
    form.donor_shipping_reimbursed_by_id.choices = choices


def populate_payment_option_choices(form, include_ids=None):
    include_ids = include_ids or []
    active_options = PaymentOption.query.filter_by(is_active=True).order_by(PaymentOption.label, PaymentOption.recipient_name).all()
    options = list(active_options)
    if include_ids:
        existing = {option.id for option in active_options}
        extra_options = PaymentOption.query.filter(PaymentOption.id.in_(include_ids)).all()
        for option in extra_options:
            if option.id not in existing:
                options.append(option)
    options.sort(key=lambda option: ((option.label or '').lower(), (option.recipient_name or '').lower()))
    form.payment_option_ids.choices = [
        (option.id, option.display_title() + ('' if option.is_active else ' [inactive]'))
        for option in options
    ]


def _result_file_kind(result_key):
    value = (result_key or '').strip().lower()
    if value.endswith('.pdf'):
        return 'pdf'
    return 'image'


def _build_payment_option_context(option):
    if option is None:
        return None

    profile = option.to_payment_profile()
    return {
        'id': option.id,
        'label': option.label,
        'title': option.display_title(),
        'method_type': option.method_type,
        'proof_summary': (' + '.join(filter(None, ['Image' if option.proof_image_enabled else '', 'Transaction ID' if option.proof_transaction_enabled else ''])) or 'None') + ' / ' + {'optional': 'optional', 'either': 'at least one required', 'all': 'all required'}.get(option.proof_requirement, 'optional'),
        'is_active': bool(option.is_active),
        'provider_name': profile.get('provider_name') or option.method_type,
        'icon_class': profile.get('icon_class') or 'bi bi-credit-card-2-front',
        'badge_class': profile.get('badge_class') or 'text-bg-secondary',
        'recipient_name': option.recipient_name,
        'account_handle': option.account_handle,
        'wallet_address': option.wallet_address,
        'network': option.network,
        'details': option.details,
        'destination_label': profile.get('destination_label') or 'Destination',
        'destination_value': profile.get('destination_value') or '',
        'payment_link': profile.get('payment_link') or '',
        'qr_payload': profile.get('qr_payload') or '',
        'link_type': profile.get('link_type') or 'none',
        'mobile_action_label': profile.get('mobile_action_label') or 'Open payment app',
        'desktop_action_label': profile.get('desktop_action_label') or 'Open payment page',
        'copy_value': profile.get('copy_value') or '',
    }


def _payment_method_matrix_rows():
    return [
        {
            'method_type': 'venmo',
            'provider_name': 'Venmo',
            'input_field': 'account_handle',
            'input_example': '@sampleuser',
            'destination_example': '@sampleuser',
            'link_example': 'https://venmo.com/sampleuser',
        },
        {
            'method_type': 'cashapp',
            'provider_name': 'Cash App',
            'input_field': 'account_handle',
            'input_example': '$sampleuser',
            'destination_example': '$sampleuser',
            'link_example': 'https://cash.app/$sampleuser',
        },
        {
            'method_type': 'paypal',
            'provider_name': 'PayPal',
            'input_field': 'account_handle',
            'input_example': 'sampleuser',
            'destination_example': 'sampleuser',
            'link_example': 'https://paypal.me/sampleuser',
        },
        {
            'method_type': 'crypto',
            'provider_name': 'Crypto Wallet',
            'input_field': 'wallet_address + network',
            'input_example': '0xabc... + ETH',
            'destination_example': 'wallet address',
            'link_example': 'ethereum:0xabc...',
        },
        {
            'method_type': 'other',
            'provider_name': 'Other',
            'input_field': 'account_handle or wallet_address',
            'input_example': 'https://pay.example.com/u/demo',
            'destination_example': 'destination value',
            'link_example': 'uses direct URL when provided',
        },
    ]


def _validate_payment_option_input(method_type, account_handle, wallet_address, qr_payload_override):
    method = str(method_type or '').strip().lower()
    handle = str(account_handle or '').strip()
    wallet = str(wallet_address or '').strip()
    override = str(qr_payload_override or '').strip()

    if override:
        return []

    if method in {'venmo', 'cashapp', 'paypal'} and not handle:
        return ['This method requires an app handle/username unless QR Payload Override is provided.']
    if method == 'crypto' and not wallet:
        return ['Crypto method requires a wallet address unless QR Payload Override is provided.']
    if method == 'other' and not (handle or wallet):
        return ['Other method requires a destination value unless QR Payload Override is provided.']
    return []


def _build_telegram_deep_link(token_value=None, *, config=None):
    settings = _config_values_map() if config is None else config
    bot_username = str(settings.get('telegram_bot_username') or '').strip().lstrip('@')
    if not re.fullmatch(r'[A-Za-z0-9_]+', bot_username):
        return None
    bot_url = f'https://t.me/{bot_username}'
    return f'{bot_url}?start={token_value}' if token_value else bot_url


def _telegram_link_instructions(config):
    instructions = brand_text('Open your Group Test Manager profile and select Generate Telegram Link.')
    if profile_url := public_url('main.profile', config=config, anchor='telegram-link'):
        return f'{instructions}\n\n{profile_url}'
    return instructions


def _resolve_telegram_webhook_url(config_map):
    managed_url = managed_public_url()
    if managed_url:
        return public_url('main.telegram_webhook', config=config_map)
    explicit_url = str(config_map.get('telegram_webhook_url') or '').strip()
    if explicit_url:
        if explicit_url.endswith('/telegram/webhook'):
            return explicit_url
        return f"{explicit_url.rstrip('/')}{url_for('main.telegram_webhook')}"

    return public_url('main.telegram_webhook', config=config_map)


def _telegram_testing_message(config_map):
    register_url = public_url('main.register', config=config_map)
    login_url = public_url('main.login', config=config_map)
    return (
        f"To join and view group testing, sign up or log in at {brand_text('Group Test Manager')}.\n"
        f"Sign up: {register_url}\n"
        f"Log in: {login_url}"
    )


def _telegram_linked_user(telegram_user_id, chat_id=None):
    user = User.query.filter_by(telegram_user_id=str(telegram_user_id)).first() if telegram_user_id else None
    if user is None and chat_id:
        user = User.query.filter_by(telegram_chat_id=str(chat_id)).first()
    return user


def _telegram_coa_source(message):
    """Extract one source, including caption links and Telegram hidden links."""
    document = message.get('document') or {}
    photos = message.get('photo') or []
    attachment = document or (photos[-1] if photos else {})
    candidates = [entity.get('url') for entity in
                  (message.get('entities') or []) + (message.get('caption_entities') or [])
                  if entity.get('type') == 'text_link']
    text = str(message.get('text') or message.get('caption') or '')
    candidates.extend(re.findall(r'https?://[^\s<>]+', text, flags=re.IGNORECASE))
    link = next((safe_http_url(value) for value in candidates if safe_http_url(value)), None)
    return document, attachment, link


def _telegram_coa_watch_allowed(chat_id, chat_type, thread_id):
    # Never turn an empty allowlist into a global passive collector.
    allowed_chats = _normalize_allowed_chat_ids(_builtin_config_value('builtin_submitcoa_watch_chat_ids', ''))
    allowed_threads = _normalize_allowed_thread_ids(_builtin_config_value('builtin_submitcoa_watch_thread_ids', ''))
    return (_builtin_enabled('submitcoa')
            and str(_builtin_config_value('builtin_submitcoa_watch_enabled', 'false')).lower() == 'true'
            and chat_type in {'group', 'supergroup', 'channel'}
            and str(chat_id) in allowed_chats
            and allowed_threads is not None
            and (not allowed_threads or str(thread_id or '') in allowed_threads))


def _submit_telegram_coa(message, user, chat_id, chat_type, thread_id, assumed=False, prompt=None, watch=False):
    scope_allowed = _telegram_coa_watch_allowed if watch else _builtin_submitcoa_scope_allowed
    if user is None or not user.is_active or not scope_allowed(chat_id, chat_type, thread_id):
        return False
    text = str(message.get('text') or message.get('caption') or '').strip()
    if not assumed and not text.lower().startswith('/submitcoa'):
        return False
    document, attachment, link = _telegram_coa_source(message)
    if not attachment and not link:
        from .telegram_coa_editor import entry_keyboard

        sender_id = message.get('from', {}).get('id')
        workflow = {
            'kind': 'coa_prompt', 'user': str(sender_id),
            'thread': str(thread_id) if thread_id is not None else None,
            'command': str(message['message_id']) if message.get('message_id') else None,
            'timeout': 86400,
        } if sender_id else None
        prompt_id = send_telegram_interactive_message(
            chat_id, 'Reply to this message with a PDF/image or a public HTTP/HTTPS COA link. '
            'You can also attach it to /submitcoa. This prompt expires in 24 hours.',
            message_thread_id=thread_id, reply_to_message_id=message.get('message_id'),
            reply_markup=entry_keyboard(),
            continuation=workflow,
        )
        if prompt_id and message.get('from', {}).get('id'):
            db.session.add(TelegramInteraction(
                kind='coa_prompt', chat_id=str(chat_id), thread_id=str(thread_id) if thread_id is not None else None,
                telegram_user_id=str(message['from']['id']), bot_message_id=str(prompt_id),
                command_message_id=str(message['message_id']) if message.get('message_id') else None,
                expires_at=datetime.utcnow() + timedelta(days=1),
            ))
            db.session.commit()
        return True
    from .telegram_result_review import PENDING_COA_TITLE

    result = PublicResult(
        title=PENDING_COA_TITLE,
        results_link=link,
        item_results=[],
        created_by=user.id,
        publication_status='queued',
        submission_platform='telegram',
        submission_chat_id=str(chat_id),
        submission_thread_id=str(thread_id) if thread_id is not None else None,
        submission_message_id=str(message.get('message_id') or ''),
        review_state_json={'selected': {}, 'messages': [], 'submission_messages':
                           [str(value) for value in (prompt.command_message_id, prompt.bot_message_id) if value] if prompt else []},
    )
    db.session.add(result)
    db.session.flush()
    if attachment:
        max_bytes = int(get_storage_settings()['max_upload_size_mb'] * 1024 * 1024)
        upload = download_telegram_photo(attachment.get('file_id'), max_bytes=max_bytes, report_unavailable=True)
        if upload is None:
            db.session.rollback()
            send_telegram_chat_message(chat_id, 'The COA could not be downloaded or exceeds the upload limit.', message_thread_id=thread_id)
            return True
        upload.filename = str(document.get('file_name') or upload.filename or 'telegram-coa')
        try:
            key = upload_result_image(upload, 'public-results')
            add_attachment(result, key, upload.filename, user.id)
        except (StorageConfigurationError, StorageUploadError) as exc:
            db.session.rollback()
            send_telegram_chat_message(chat_id, str(exc), message_thread_id=thread_id)
            return True
    db.session.commit()
    if prompt is not None:
        prompt.closed_at = datetime.utcnow()
        db.session.commit()
    run = enqueue_analysis(result, 'upload' if attachment else 'link', requested_by_id=user.id)
    confirmation_id = send_telegram_interactive_message(
        chat_id, f'COA submission #{result.id} queued as analysis run #{run.id}.', message_thread_id=thread_id,
        continuation={'kind': 'coa_confirmation', 'result': result.id},
    )
    if confirmation_id:
        state = dict(result.review_state_json or {})
        state['submission_messages'] = list(dict.fromkeys([*state.get('submission_messages', []), str(confirmation_id)]))
        result.review_state_json = state
        db.session.commit()
    return True


def _is_telegram_webhook_ip_allowed(source_ip, config_map):
    allowed = str(config_map.get('telegram_webhook_allowed_ips') or '').strip()
    if not allowed:
        return True

    if not source_ip:
        return False

    try:
        candidate_ip = ipaddress.ip_address(source_ip)
    except ValueError:
        return False

    for raw_entry in allowed.split(','):
        entry = raw_entry.strip()
        if not entry:
            continue
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if candidate_ip in network:
            return True
    return False


def _queue_status_update(test, previous_status):
    if previous_status == test.status:
        return
    participants = test.participations.filter_by(approved=True, denied=False).all()
    config_map = _config_values_map()
    target_chat = str(config_map.get('telegram_status_chat_id') or '').strip()
    digest_enabled = str(config_map.get('telegram_digest_enabled', 'false')).lower() == 'true'
    try:
        window_minutes = int(float(config_map.get('telegram_digest_window_minutes') or 10))
    except (TypeError, ValueError):
        window_minutes = 10
    window_minutes = max(1, min(window_minutes, 120))

    now = datetime.utcnow()
    bucket_seconds = window_minutes * 60
    bucket_index = int(now.replace(tzinfo=timezone.utc).timestamp() // bucket_seconds)
    window_bucket = f"{window_minutes}:{bucket_index}"
    if not digest_enabled:
        window_bucket = f'single:{window_bucket}'
    event_key = f"{test.id}:{previous_status}:{test.status}"

    from .telegram_delivery import status_targets
    targets = status_targets(config_map)
    due = (datetime.fromtimestamp((bucket_index + 1) * bucket_seconds, timezone.utc).replace(tzinfo=None)
           if digest_enabled and test.status != 'closed' else now)
    event = TelegramStatusDigestEvent(
        chat_id=target_chat,
        window_bucket=window_bucket,
        event_key=event_key,
        test_id=test.id,
        test_title=test.title,
        old_status=previous_status,
        new_status=test.status,
        due_at=due if targets else None,
        targets=targets,
    )
    if targets:
        queue_guard('digest')
        try:
            with db.session.begin_nested():
                db.session.add(event)
                db.session.flush()
        except IntegrityError:
            duplicate = TelegramStatusDigestEvent.query.filter_by(
                chat_id=target_chat, window_bucket=window_bucket, event_key=event_key,
            ).with_for_update().first()
            if duplicate is None:
                raise
            append_notification_log(f"telegram: digest suppressed duplicate status update for test {test.id}")
            return
        if digest_enabled:
            pending = TelegramStatusDigestEvent.query.filter_by(
                chat_id=target_chat, window_bucket=window_bucket, delivery_key=None,
            ).filter(TelegramStatusDigestEvent.due_at.is_not(None))
            compatible = [item for item in pending if item.targets == targets]
            if test.status == 'closed' or len(compatible) > 1:
                for item in compatible:
                    item.due_at = now
    for participant in participants:
        user = participant.user
        if (user and user.receive_group_test_notifications
                and (user.digest_frequency or 'off') in {'hourly', 'daily'}):
            db.session.add(UserDigestEvent(
                user_id=user.id, test_id=test.id, test_title=test.title,
                old_status=previous_status, new_status=test.status,
            ))


def _render_status_digest(pending_events, config_map):
    first = pending_events[-1]
    header_text = _render_telegram_status_template(
        config_map,
        'telegram_status_digest_header_template',
        'Group test status updates',
        {
            'test_id': first.test_id,
            'test_title': html.escape(first.test_title),
            'old_status': first.old_status,
            'old_status_label': _format_status_label(first.old_status),
            'new_status': first.new_status,
            'new_status_label': _format_status_label(first.new_status),
            'new_status_phrase': _format_status_phrase(first.new_status),
        },
    )
    lines = [header_text, ""]
    mentioned_usernames = {}
    mentioned_user_ids = {}
    ids_with_handles = set()
    for item in pending_events:
        line_text = _render_telegram_status_template(
            config_map,
            'telegram_status_digest_line_template',
            '{{ test_title }} is now {{ new_status_phrase }}',
            {
                'test_id': item.test_id,
                'test_title': html.escape(item.test_title),
                'old_status': item.old_status,
                'old_status_label': _format_status_label(item.old_status),
                'new_status': item.new_status,
                'new_status_label': _format_status_label(item.new_status),
                'new_status_phrase': _format_status_phrase(item.new_status),
            },
        )
        lines.append(f"- {line_text}")

    # Resolve mentions from current participation state so recently denied
    # users are excluded even if older digest events included them.
    pending_test_ids = sorted({item.test_id for item in pending_events if item.test_id})
    if pending_test_ids:
        mention_rows = (
            db.session.query(User.username, User.tg_username, User.telegram_user_id)
            .join(Participation, Participation.user_id == User.id)
            .filter(
                Participation.group_test_id.in_(pending_test_ids),
                Participation.approved.is_(True),
                or_(Participation.denied.is_(False), Participation.denied.is_(None)),
            )
            .order_by(User.id)
            .all()
        )
        for app_username, tg_username, telegram_user_id in mention_rows:
            user_id = str(telegram_user_id or '').strip()
            if tg_username:
                username = str(tg_username).strip().lstrip('@')
                if re.fullmatch(r'[A-Za-z0-9_]{1,32}', username):
                    mentioned_usernames.setdefault(username.casefold(), username)
                    if user_id:
                        ids_with_handles.add(user_id)
                    continue
            if re.fullmatch(r'[1-9][0-9]{0,19}', user_id):
                readable_name = str(app_username or '').strip() or f'user-{user_id[-4:]}'
                mentioned_user_ids.setdefault(user_id, readable_name)

    mention_tokens = []
    for user_id, readable_name in sorted(mentioned_user_ids.items()):
        if user_id in ids_with_handles:
            continue
        mention_tokens.append(
            f'<a href="tg://user?id={html.escape(user_id)}">{html.escape(readable_name)}</a>'
        )
    for key in sorted(mentioned_usernames):
        mention_tokens.append(f"@{mentioned_usernames[key]}")

    marker = '\x00telegram-mentions\x00'
    template = _render_telegram_status_template(
        config_map,
        'telegram_status_digest_participants_template',
        'Participants: {{ mentions }}',
        {'mentions': marker},
    )
    before, found, after = template.partition(marker)
    if not found:
        before += ' '
    after = after.replace(marker, '')

    def participant_line(mentions):
        return before + mentions + after

    return lines, mention_tokens, participant_line, _status_channel_action_buttons(pending_events, config_map)


def _queue_new_test_announcement(test, test_url):
    from .telegram_delivery import add_new_test_broadcast

    config_map = _config_values_map()

    message_text = _render_telegram_status_template(
        config_map,
        'telegram_status_new_test_template',
        'New group test created\n\n- #{{ test_id }} {{ test_title }}\n- Status: {{ status_label }}\n- Link: {{ test_url }}',
        {
            'test_id': test.id,
            'test_title': test.title,
            'status': test.status or 'recruiting',
            'status_label': _format_status_label(test.status or 'recruiting'),
            'status_phrase': _format_status_phrase(test.status or 'recruiting'),
            'test_url': test_url,
        },
    )

    add_new_test_broadcast(test, message_text, config_map)


def mask_secret(value, reveal_prefix=4, reveal_suffix=6):
    if not value:
        return ''
    value = str(value)
    if len(value) <= reveal_prefix + reveal_suffix:
        return value
    return f"{value[:reveal_prefix]}{'*' * (len(value) - reveal_prefix - reveal_suffix)}{value[-reveal_suffix:]}"


def _format_status_label(status_value):
    status_text = str(status_value or '').strip()
    if not status_text:
        return 'Unknown'
    return status_text.replace('_', ' ').title()


def _format_status_phrase(status_value):
    status_text = str(status_value or '').strip()
    if not status_text:
        return 'unknown'
    return status_text.replace('_', ' ').lower()


def _render_telegram_status_template(config_map, key, default_text, context):
    template_value = str(config_map.get(key) or '').strip()
    return render_notification_template(template_value or default_text, context)


def _status_channel_action_buttons(events, config_map):
    buttons = []
    seen = set()
    for event in events:
        status = str(event.new_status or '').strip().lower()
        if status == 'ready_for_payment':
            label = 'View Payment Options'
            anchor = 'payment-options'
        elif status == 'closed':
            label = 'View Test'
            anchor = None
        else:
            continue
        target = public_url('main.test_detail', config=config_map, fallback=False, anchor=anchor, test_id=event.test_id)
        if not target:
            continue
        key = (label, target)
        if key not in seen:
            buttons.append({'label': label, 'url': target})
            seen.add(key)
    return buttons


def _clamp_int(value, default, low, high):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = int(default)
    return max(low, min(high, parsed))


_STORAGE_CONFIG_KEYS = {
    'storage_enabled',
    'storage_provider',
    'storage_bucket',
    'storage_region',
    'storage_endpoint_url',
    'storage_access_key_id',
    'storage_secret_access_key',
    'storage_path_prefix',
    'storage_public_base_url',
    'storage_make_public',
    'storage_force_path_style',
    'storage_signed_url_ttl_seconds',
    'storage_max_upload_size_mb',
    'storage_allowed_formats',
}


def _config_values_map():
    configs = {cfg.key: cfg.value for cfg in NotificationConfig.query.all()}
    from .managed_integrations import managed_integration_value
    for key in _STORAGE_CONFIG_KEYS:
        configured, value = managed_integration_value(key)
        if configured:
            configs[key] = value
    return configs


def _save_config_value(key, value):
    config = NotificationConfig.query.filter_by(key=key).first() or NotificationConfig(key=key)
    config.value = value
    db.session.add(config)


def parse_tag_names(tag_text):
    if not tag_text:
        return []
    seen = set()
    tags = []
    for raw_tag in str(tag_text).replace('\n', ',').split(','):
        name = raw_tag.strip()
        if not name:
            continue
        normalized = name.lower()
        if normalized in seen:
            continue
        seen.add(normalized)
        tags.append(name)
    return tags


def _resolve_tag(tag):
    """Follow merge pointers to the tag that actually survived."""
    seen = set()
    current = tag
    while current is not None and current.merged_into_id is not None:
        if current.id in seen:
            break
        seen.add(current.id)
        parent = db.session.get(Tag, current.merged_into_id)
        if parent is None:
            break
        current = parent
    return current


def _dedupe_tags(tags):
    unique = []
    seen = set()
    for tag in tags:
        if tag is None or tag.id in seen:
            continue
        seen.add(tag.id)
        unique.append(tag)
    return unique


def get_or_create_tags(tag_text):
    tags = []
    for name in parse_tag_names(tag_text):
        normalized = name.lower()
        tag = Tag.query.filter_by(normalized_name=normalized).first()
        if tag is None:
            tag = Tag(name=name, normalized_name=normalized)
            db.session.add(tag)
            db.session.flush()
        elif tag.merged_into_id is not None:
            # Someone re-typed a spelling that was merged away, so land on the tag
            # that survived instead of resurrecting the duplicate. If that survivor
            # was retired in the meantime, using it again is the signal to bring it
            # back — otherwise a record ends up tagged with an unpickable spelling.
            tag = _resolve_tag(tag)
            if not tag.is_active:
                tag.is_active = True
        elif not tag.is_active:
            # Deliberately reusing retired vocabulary brings it back into the picker.
            tag.is_active = True
        tags.append(tag)
    return _dedupe_tags(tags)


def apply_tags_to_record(record, tag_text):
    record.set_tags(get_or_create_tags(tag_text))


def get_all_tag_names():
    """Retired and merged-away spellings stay out of the picker, but public pages and
    bot callbacks address tags by id, so retiring never hides already-tagged content."""
    return [
        tag.name
        for tag in Tag.query.filter(
            Tag.is_active.is_(True),
            Tag.merged_into_id.is_(None),
        ).order_by(Tag.name).all()
    ]


# (association table, owning column, usage counter name)
_TAG_LINKS = (
    (group_test_tags, 'group_test_id', 'tests'),
    (public_result_tags, 'public_result_id', 'results'),
)


def _tag_record_ids(link_table, owner_column, tag_id):
    return {
        row[0]
        for row in db.session.execute(
            select(link_table.c[owner_column]).where(link_table.c.tag_id == tag_id)
        )
    }


def _tag_usage(tag_ids):
    """tag id -> usage counts, in two queries rather than one per tag."""
    wanted = set(tag_ids)
    usage = {tag_id: {'tests': 0, 'results': 0} for tag_id in wanted}
    if not wanted:
        return usage
    for link_table, owner_column, counter in _TAG_LINKS:
        rows = db.session.execute(select(link_table.c.tag_id, link_table.c[owner_column]))
        for tag_id, _owner_id in rows:
            if tag_id in wanted:
                usage[tag_id][counter] += 1
    return usage


def _levenshtein_distance(left, right):
    if abs(len(left) - len(right)) > 2:
        return 3
    previous = list(range(len(right) + 1))
    for i, left_char in enumerate(left, start=1):
        current = [i]
        for j, right_char in enumerate(right):
            current.append(min(
                previous[j + 1] + 1,
                current[j] + 1,
                previous[j] + (0 if left_char == right_char else 1),
            ))
        previous = current
    return previous[-1]


def _duplicate_tag_pairs(tags):
    """Candidate merge pairs for an admin: shared stem or a two-character edit apart.

    Buckets on the first three characters so this stays quadratic only inside a
    bucket. It only *suggests*; deciding whether two tags mean the same thing is
    the admin's call, so there is no automatic data cleanup here.
    """
    buckets = {}
    for tag in tags:
        slug = re.sub(r'[^a-z0-9]', '', tag.name.lower())
        if len(slug) < 3:
            continue
        buckets.setdefault(slug[:3], []).append(tag)

    pairs = []
    for bucket in buckets.values():
        if len(bucket) < 2 or len(bucket) > 40:
            continue
        for index, left in enumerate(bucket):
            for right in bucket[index + 1:]:
                left_name = left.name.lower().strip()
                right_name = right.name.lower().strip()
                distance = _levenshtein_distance(left_name, right_name)
                shares_stem = left_name.startswith(right_name) or right_name.startswith(left_name)
                if distance <= 2 or shares_stem:
                    pairs.append({'left': left, 'right': right, 'distance': distance})
    pairs.sort(key=lambda pair: (pair['distance'], pair['left'].name.lower(), pair['right'].name.lower()))
    return pairs


def _merge_tag_links(source_id, target_id):
    """Re-point links from source to target, dropping the ones target already has.

    The association tables have composite primary keys, so a record tagged with both
    source and target would collide on a plain update.
    """
    moved = {}
    for link_table, owner_column, counter in _TAG_LINKS:
        source_rows = _tag_record_ids(link_table, owner_column, source_id)
        target_rows = _tag_record_ids(link_table, owner_column, target_id)
        overlap = source_rows & target_rows
        if overlap:
            db.session.execute(
                delete(link_table).where(
                    link_table.c.tag_id == source_id,
                    link_table.c[owner_column].in_(overlap),
                )
            )
        remaining = source_rows - overlap
        if remaining:
            db.session.execute(
                update(link_table)
                .where(
                    link_table.c.tag_id == source_id,
                    link_table.c[owner_column].in_(remaining),
                )
                .values(tag_id=target_id)
            )
        moved[counter] = len(remaining)
    return moved


def parse_item_results(names, results):
    items = []
    for item_name, result_text in zip_longest(names, results, fillvalue=''):
        item_name = (item_name or '').strip()
        result_text = (result_text or '').strip()
        if not item_name:
            continue
        item = {'name': item_name}
        if result_text:
            item['result'] = result_text
        items.append(item)
    return items


def _queue_uploaded_result_analysis(target, requested_by_id, attachment=None):
    """Best-effort post-commit queueing; a queue failure never rolls back the saved result."""
    if attachment is None and not target.results_image_key:
        return None
    try:
        if attachment is None:
            return enqueue_analysis(target, 'upload', requested_by_id=requested_by_id, automatic=True)
        return enqueue_analysis(target, 'upload', requested_by_id=requested_by_id, automatic=True, attachment=attachment)
    except (ValueError, RuntimeError, PermissionError, SQLAlchemyError) as exc:
        db.session.rollback()
        log_ai_failure('automatic_queue', None, exc, reason='queue_error')
        return None


def _analysis_template_context(target):
    try:
        settings = get_analysis_settings()
    except Exception:
        settings = {'enabled': False, 'provider': 'openai', 'providers': {}}
    return {
        'analysis_run': latest_run_for_target(target),
        'analysis_settings': settings,
        'certificate_files': active_attachments(target),
        'analysis_runs': target.analysis_runs.filter(ResultAnalysisRun.attachment_id.isnot(None))
        .order_by(ResultAnalysisRun.id.desc()).limit(50).all(),
    }


def get_group_test_sort_value(test, sort_by):
    if sort_by == 'title':
        return (test.title or '').lower()
    if sort_by == 'tags':
        return test.tag_names().lower()
    if sort_by == 'status':
        return (test.status or '').lower()
    return test.updated_at or datetime.min


def get_result_sort_value(result, sort_by):
    if sort_by == 'title':
        return (result['title'] or '').lower()
    if sort_by == 'tags':
        return result['tag_text'].lower()
    return result['posted_at'] or datetime.min


@main_bp.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))
    return render_template('index.html')  # Simple landing or redirect to login


@main_bp.route('/register', methods=['GET', 'POST'])
@limiter.limit('5 per hour', methods=['POST'], key_func=rate_identity)
def register():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))
    form = RegisterForm()
    _apply_available_channels(form)
    form.notification_channel.choices = [
        (name, label) for name, label in form.notification_channel.choices
        if name == 'email' or channel_link_available(name, _config_values_map())
    ]
    if form.is_submitted() and verify_challenge('signup') and form.validate():
        if is_reserved_identity(form.username.data, form.email.data):
            flash('That username or email is reserved.', 'warning')
            return render_template('register.html', form=form)
        if User.query.filter_by(username=form.username.data).first():
            flash('Username already taken.', 'warning')
            return render_template('register.html', form=form)
        if User.query.filter_by(email=form.email.data).first():
            flash('Email already registered.', 'warning')
            return render_template('register.html', form=form)
        
        user = User(
            username=form.username.data,
            email=form.email.data,
            tg_username=form.tg_username.data or None,
            discord_username=form.discord_username.data or None,
        )
        user.set_password(form.password.data)
        if form.notification_channel.data != 'email':
            user.pending_notification_channel = form.notification_channel.data
            user.notification_setup_expires_at = datetime.utcnow() + timedelta(days=7)
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('An account already uses one of those usernames or that email. Please review your details.', 'warning')
            return render_template('register.html', form=form)

        login_url = public_url('main.login')
        template = NotificationTemplate.query.filter_by(is_default_registration_welcome=True, is_active=True).first()
        subject = template.email_subject or 'Your account was created successfully' if template else 'Your account was created successfully'
        body = (
            render_notification_template(template.email_body or '', {'username': user.username, 'login_url': login_url})
            if template and template.email_body
            else (
                f"Hello {user.username},\n\n"
                f"Your account was created successfully.\n"
                f"Your username is: {user.username}\n"
                f"You can sign in here: {login_url}\n"
            )
        )
        send_notification_message(user, 'email', subject, body)

        flash('Registration successful! Please login.', 'success')
        return redirect(url_for('main.login'))
    return render_template('register.html', form=form)


@main_bp.route('/login', methods=['GET', 'POST'])
@limiter.limit('10 per minute', methods=['POST'], key_func=rate_identity)
def login():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))
    form = LoginForm()
    if form.is_submitted() and verify_challenge('login') and form.validate():
        user = User.query.filter_by(username=form.username.data).first()
        if user and user.check_password(form.password.data) and user.is_active and (
            not user.is_reserved_support_account or user.support_access_active
        ):
            revoke_certificate_grant()
            login_user(user, remember=form.remember.data)
            flash(f'Welcome back, {user.username}!', 'success')
            pending = resolve_setup(user)
            db.session.commit()
            if pending:
                return redirect(url_for('main.notification_setup', next=_safe_next_url(request.args.get('next'))))
            next_page = _safe_next_url(request.args.get('next'))
            return redirect(next_page or url_for('main.dashboard'))
        flash('Invalid username or password.', 'danger')
    return render_template('login.html', form=form)


@main_bp.route('/logout')
@login_required
def logout():
    revoke_certificate_grant()
    logout_user()
    flash('Logged out successfully.', 'info')
    return redirect(url_for('main.index'))


def _apply_available_channels(form, current=None):
    """Narrow a form's "Notify via" options to channels that can actually deliver.

    Must run before validation: SelectField checks the submitted value against
    ``choices``, so an un-gated form would accept a provider the tenant cannot use.
    """
    form.notification_channel.choices = available_notification_channel_choices(
        _config_values_map(), current=current)


def _require_link_channel(channel):
    """Whether a member may mint a link token for this channel here.

    The profile hides the button, but the POST is the actual boundary: minting a token
    for an integration that is not configured produces a link nobody can redeem and a
    token sitting in the database until it expires.
    """
    if channel_link_available(channel, _config_values_map()):
        return True
    flash('That messaging integration is not configured on this instance.', 'danger')
    return False


@main_bp.route('/password-reset', methods=['GET', 'POST'])
@limiter.limit('3 per hour', methods=['POST'], key_func=rate_identity)
def password_reset():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))
    form = PasswordResetForm()
    _apply_available_channels(form)
    if form.is_submitted() and verify_challenge('password_reset') and form.validate():
        user = User.query.filter_by(username=form.username.data).first()
        if user and not user.is_reserved_support_account and user.is_active:
            selected_channel = form.notification_channel.data or user.notification_channel or 'email'
            _send_account_reset_link(user, selected_channel)
        flash('If an account matches, a password reset message has been sent.', 'info')
        return redirect(url_for('main.login'))
    return render_template('password_reset.html', form=form)


def _send_account_reset_link(user, channel):
    if not user.is_active or user.is_reserved_support_account:
        return False
    if (channel not in {'email', 'telegram', 'discord'}
            or (channel == 'telegram' and not telegram_private_destination(user))
            or (channel == 'discord' and not user.discord_user_id)):
        return False
    config = _config_values_map()
    link = reset_link(user, public_base_url(config, fallback=False))
    if not link:
        current_app.logger.warning('Password reset delivery requires a configured HTTPS service base URL')
        return False
    return send_password_reset(user, link, channel=channel)


@main_bp.route('/password-reset/complete', methods=['GET', 'POST'])
@limiter.limit('10 per minute', methods=['POST'])
def complete_password_reset():
    form = CompletePasswordResetForm()
    if form.validate_on_submit():
        claims = read_reset_token(form.token.data)
        if claims:
            user_id, fingerprint = claims
            user = db.session.get(User, user_id)
            if user and user.is_active and not user.is_reserved_support_account and reset_token_matches(user, fingerprint):
                result = db.session.execute(update(User).where(
                    User.id == user_id, User.is_active.is_(True),
                    User.system_account_key == user.system_account_key,
                    *(getattr(User, field) == getattr(user, field) for field in RESET_BOUND_FIELDS),
                ).values(
                    password_hash=generate_password_hash(form.password.data, method='scrypt', salt_length=16),
                    session_epoch=User.session_epoch + 1,
                ))
                if result.rowcount == 1:
                    db.session.commit()
                    flash('Your password has been changed. Sign in with your new password.', 'success')
                    return redirect(url_for('main.login'))
                db.session.rollback()
        flash('This password reset link is invalid or expired. Request a new link.', 'danger')
    return render_template('password_reset_complete.html', form=form), {
        # Flask-WTF checks the HTTPS form's referrer. Keep it private to this origin.
        'Cache-Control': 'no-store', 'Referrer-Policy': 'same-origin',
    }


@main_bp.route('/notification-setup', methods=['GET', 'POST'])
@login_required
def notification_setup():
    """A skippable, one-time linking step after normal authentication."""
    destination = _safe_next_url(request.args.get('next')) or url_for('main.dashboard')
    form = FlaskForm()
    user = User.query.filter_by(id=current_user.id).with_for_update().populate_existing().one()
    valid_post = form.validate_on_submit()
    if valid_post and request.form.get('action') == 'skip':
        # Honor an explicit choice even if the bot completed linking while this
        # page was open in another tab.
        user.notification_channel = 'email'
        clear_setup(user)
        db.session.commit()
        flash('Your notification preference is Email. You can link another method in My Profile anytime.', 'success')
        return redirect(destination)
    channel = user.pending_notification_channel
    pending = resolve_setup(user)
    if not pending:
        db.session.commit()
        label = dict(notification_channel_choices()).get(user.notification_channel, 'Email')
        flash(f'Your notification preference is {label}. You can change it in My Profile anytime.', 'success' if label != 'Email' else 'info')
        return redirect(destination)
    if not channel_link_available(channel, _config_values_map()):
        clear_setup(user)
        db.session.commit()
        flash('That messaging integration is no longer available. Your notification preference remains Email.', 'info')
        return redirect(destination)
    if valid_post:
        action = request.form.get('action')
        if action == 'generate':
            token = issue_link_token(channel, user)
            # Registration tokens cannot outlive the setup window.
            token.expires_at = min(token.expires_at, user.notification_setup_expires_at)
            db.session.commit()
            return redirect(url_for('main.notification_setup', next=_safe_next_url(request.args.get('next'))))
        if action == 'check':
            flash('Your account is not linked yet. Complete the steps below, then check again, or use Email instead.', 'info')
    token = active_link_token(channel, user)
    return render_template(
        'notification_setup.html', form=form, channel=channel,
        channel_label=dict(notification_channel_choices())[channel],
        token=token,
        link_url=_build_telegram_deep_link(token.token) if token and channel == 'telegram' else None,
        expires_at=user.notification_setup_expires_at,
    )


@main_bp.route('/admin/users/<int:user_id>/send-password-reset', methods=['POST'])
@login_required
@admin_required
def send_password_reset_admin(user_id):
    user = User.query.get_or_404(user_id)
    if user.is_reserved_support_account:
        flash('This is a managed support account and cannot be edited here.', 'danger')
        return redirect(url_for('main.manage_users'))
    if _send_account_reset_link(user, user.notification_channel or 'email'):
        flash(f'A password reset message was sent to {user.username}.', 'success')
    else:
        flash(f'Could not deliver password reset message to {user.username}.', 'danger')
    return redirect(url_for('main.manage_users'))


@main_bp.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    """Allow users to update their own profile info and password."""
    form = ProfileForm(obj=current_user)
    form.identity_user_id = current_user.id
    _apply_available_channels(form, current=current_user.notification_channel)
    if current_user.is_reserved_support_account:
        flash('This is a managed support account and cannot be edited here.', 'danger')
        return redirect(url_for('main.dashboard'))
    if form.validate_on_submit():
        changing_email = form.email.data != current_user.email
        changing_password = bool(form.password.data)

        if (changing_email or changing_password) and not current_user.check_password(
            form.current_password.data or ''
        ):
            flash('Your current password is required to change your email or password.', 'danger')
            return render_template('profile.html', form=form)

        if is_reserved_identity(form.username.data, form.email.data):
            flash('That username or email is reserved.', 'danger')
            return render_template('profile.html', form=form)

        existing_username = User.query.filter(User.username == form.username.data, User.id != current_user.id).first()
        existing_email = User.query.filter(User.email == form.email.data, User.id != current_user.id).first()

        if existing_username:
            flash('Username already taken.', 'danger')
            return render_template('profile.html', form=form)
        if existing_email:
            flash('Email already registered.', 'danger')
            return render_template('profile.html', form=form)

        current_user.username = form.username.data
        current_user.email = form.email.data
        current_user.tg_username = form.tg_username.data or None
        current_user.discord_username = form.discord_username.data or None
        current_user.receive_group_test_notifications = form.receive_group_test_notifications.data
        current_user.notification_channel = form.notification_channel.data or 'email'
        clear_setup(current_user)
        current_user.digest_frequency = (form.digest_frequency.data or 'off').strip().lower()
        current_user.digest_hourly_minute_utc = _clamp_int(form.digest_hourly_minute_utc.data, 0, 0, 59)
        current_user.digest_daily_hour_utc = _clamp_int(form.digest_daily_hour_utc.data, 9, 0, 23)

        if changing_password:
            current_user.set_password(form.password.data)
            # get_id() embeds session_epoch, so rotating it drops every other live
            # session — including the one that may have been used to change the password.
            current_user.session_epoch += 1
            flash('Password updated.', 'success')

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('An account already uses one of those usernames or that email. Please review your details.', 'warning')
            return redirect(url_for('main.profile'))
        if changing_password:
            # The epoch rotation already killed other sessions; end this one cleanly
            # rather than depending on the stale cookie being rejected downstream.
            revoke_certificate_grant()
            logout_user()
            flash('Profile updated. Please sign in again.', 'success')
            return redirect(url_for('main.login'))
        flash('Profile updated.', 'success')
        return redirect(url_for('main.profile'))

    # A bot link section is only offered when the member could actually complete the
    # link on this instance, so the profile never mints a token nobody can redeem.
    link_configs = _config_values_map()
    telegram_enabled = channel_link_available('telegram', link_configs)
    discord_enabled = channel_link_available('discord', link_configs)
    root_enabled = channel_link_available('root', link_configs)

    telegram_linked = bool(current_user.telegram_user_id)
    telegram_bot_url = _build_telegram_deep_link(config=link_configs) if telegram_enabled else None
    telegram_started = False
    if telegram_enabled and telegram_linked and (chat_id := telegram_private_destination(current_user)):
        try:
            telegram_started = has_private_interaction(str(link_configs['telegram_bot_token']).strip(), chat_id)
        except TelegramFailure:
            telegram_started = None

    telegram_active_token = active_link_token('telegram', current_user) if telegram_enabled and not telegram_linked else None
    telegram_link_token = telegram_active_token.token if telegram_active_token else None
    telegram_link_url = _build_telegram_deep_link(telegram_link_token, config=link_configs) if telegram_link_token else None
    telegram_start_command = f"/start {telegram_link_token}" if telegram_link_token else None

    discord_active_token = active_link_token('discord', current_user) if discord_enabled else None
    discord_link_token = discord_active_token.token if discord_active_token else None
    discord_start_command = f"/start {discord_link_token}" if discord_link_token else None

    root_active_token = active_link_token('root', current_user) if root_enabled else None
    root_link_token = root_active_token.token if root_active_token else None
    root_start_command = f"/start {root_link_token}" if root_link_token else None

    return render_template(
        'profile.html',
        form=form,
        telegram_enabled=telegram_enabled,
        telegram_link_url=telegram_link_url,
        telegram_link_token=telegram_link_token,
        telegram_start_command=telegram_start_command,
        telegram_linked=telegram_linked,
        telegram_bot_url=telegram_bot_url,
        telegram_started=telegram_started,
        discord_enabled=discord_enabled,
        discord_link_token=discord_link_token,
        discord_start_command=discord_start_command,
        discord_user_id=current_user.discord_user_id,
        root_enabled=root_enabled,
        root_link_token=root_link_token,
        root_start_command=root_start_command,
        root_user_id=current_user.root_user_id,
    )


@main_bp.route('/profile/telegram-link-token', methods=['POST'])
@login_required
def create_telegram_link_token():
    if current_user.is_reserved_support_account:
        flash('This is a managed support account and cannot be edited here.', 'danger')
        return redirect(url_for('main.dashboard'))
    if not _require_link_channel('telegram'):
        return redirect(url_for('main.profile'))
    token = issue_link_token('telegram', current_user)
    db.session.commit()

    deep_link = _build_telegram_deep_link(token.token)
    if deep_link:
        flash('Telegram link created. Open the bot link and press Start to complete setup.', 'success')
    else:
        flash('Token created, but Telegram bot username is not configured by admin yet.', 'warning')

    return redirect(url_for('main.profile'))


@main_bp.route('/profile/discord-link-token', methods=['POST'])
@login_required
def create_discord_link_token():
    if current_user.is_reserved_support_account:
        flash('This is a managed support account and cannot be edited here.', 'danger')
        return redirect(url_for('main.dashboard'))
    if not _require_link_channel('discord'):
        return redirect(url_for('main.profile'))
    token = issue_link_token('discord', current_user)
    db.session.commit()

    if token is None:
        flash('Could not create Discord link token.', 'danger')
    else:
        flash('Discord link token generated.', 'success')

    return redirect(url_for('main.profile'))


@main_bp.route('/profile/root-link-token', methods=['POST'])
@login_required
def create_root_link_token():
    if current_user.is_reserved_support_account:
        flash('This is a managed support account and cannot be edited here.', 'danger')
        return redirect(url_for('main.dashboard'))
    if not _require_link_channel('root'):
        return redirect(url_for('main.profile'))
    token = issue_link_token('root', current_user)
    if token is None:
        flash('Could not create Root link token.', 'danger')
        return redirect(url_for('main.profile'))
    db.session.commit()

    # Root has no bot-to-user DM, so unlike Telegram there is no deep link to press:
    # the member posts the command themselves into a Root channel the bridge reads.
    flash('Root link token generated. Post the /start command shown below in your Root channel.', 'success')
    return redirect(url_for('main.profile'))


@main_bp.route('/dashboard')
@login_required
def dashboard():
    """
    Main user dashboard.
    - Admins: See ALL tests + quick links to manage/create.
    - Regular users: 
      * recruiting tests (can request)
      * testing/closed tests ONLY if they have an approved Participation.
    """
    group_by = request.args.get('group_by', 'status')
    sort_by = request.args.get('sort_by', 'updated_at')
    show_hidden = str(request.args.get('show_hidden', '0')).lower() in ('1', 'true', 'yes', 'on')

    if current_user.is_admin:
        tests = GroupTest.query.order_by(GroupTest.updated_at.desc()).all()
    else:
        # Efficient query: all recruiting OR (non-recruiting member-only statuses AND user has approved part.)
        recruiting = GroupTest.query.filter_by(status='recruiting').all()
        member_tests = (
            GroupTest.query
            .join(Participation)
            .filter(
                Participation.user_id == current_user.id,
                Participation.approved == True,
                GroupTest.status.in_(['testing', 'ready_for_payment', 'closed'])
            )
            .all()
        )
        # Dedup while preserving order preference
        seen = set()
        tests = []
        for t in recruiting + member_tests:
            if t.id not in seen:
                seen.add(t.id)
                tests.append(t)

    membership_map = {
        part.group_test_id: part
        for part in Participation.query.filter_by(user_id=current_user.id).all()
    }
    hidden_test_ids = {
        item.group_test_id
        for item in DashboardHiddenGroupTest.query.filter_by(user_id=current_user.id).all()
    }

    annotated_tests = []
    for test in tests:
        test.my_participation = membership_map.get(test.id)
        if test.my_participation and test.my_participation.denied:
            test.my_join_state = 'denied'
        elif test.my_participation and test.my_participation.approved:
            test.my_join_state = 'approved'
        elif test.my_participation:
            test.my_join_state = 'pending'
        else:
            test.my_join_state = 'not_joined'
        test.hidden_from_dashboard = test.id in hidden_test_ids
        if show_hidden or not test.hidden_from_dashboard:
            annotated_tests.append(test)

    def group_label(test):
        if group_by == 'title':
            return (test.title or 'Untitled').strip()[:1].upper() or '#'
        if group_by == 'compound':
            return (test.compound or 'Unspecified Compound').strip() or 'Unspecified Compound'
        if group_by == 'tags':
            return test.primary_tag() or 'Untagged'
        if group_by == 'join_state':
            if test.my_join_state == 'denied':
                return 'Denied'
            if test.my_join_state == 'approved':
                return 'Approved'
            if test.my_join_state == 'pending':
                return 'Pending'
            return 'Not Joined'
        if group_by == 'none':
            return 'All Tests'
        return _format_status_label(test.status)

    def group_sort_key(test):
        if sort_by == 'title':
            return (test.title or '').lower()
        if sort_by == 'compound':
            return (test.compound or '').lower()
        if sort_by == 'tags':
            return test.tag_names().lower()
        if sort_by == 'status':
            status_order = {'recruiting': 0, 'ready_for_payment': 1, 'testing': 2, 'closed': 3}
            return (status_order.get(test.status, 99), (test.title or '').lower())
        if sort_by == 'join_state':
            join_order = {'approved': 0, 'pending': 1, 'denied': 2, 'not_joined': 3}
            return (join_order.get(test.my_join_state, 99), (test.title or '').lower())
        return test.updated_at or datetime.min

    grouped_tests = []
    if group_by == 'none':
        grouped_tests.append({
            'label': 'All Tests',
            'key': 'all',
            'tests': sorted(annotated_tests, key=group_sort_key, reverse=sort_by == 'updated_at'),
        })
    else:
        grouped = {}
        for test in annotated_tests:
            grouped.setdefault(group_label(test), []).append(test)

        if group_by == 'status':
            group_order = {'Recruiting': 0, 'Ready For Payment': 1, 'Testing': 2, 'Closed': 3}
            group_names = sorted(grouped.keys(), key=lambda label: (group_order.get(label, 99), label.lower()))
        elif group_by == 'join_state':
            group_order = {'Approved': 0, 'Pending': 1, 'Denied': 2, 'Not Joined': 3}
            group_names = sorted(grouped.keys(), key=lambda label: (group_order.get(label, 99), label.lower()))
        else:
            group_names = sorted(grouped.keys(), key=str.lower)

        for label in group_names:
            grouped_tests.append({
                'label': label,
                'key': label.lower().replace(' ', '-'),
                'tests': sorted(grouped[label], key=group_sort_key, reverse=sort_by == 'updated_at'),
            })

    return render_template(
        'dashboard.html',
        tests=annotated_tests,
        grouped_tests=grouped_tests,
        current_user=current_user,
        group_by=group_by,
        sort_by=sort_by,
        show_hidden=show_hidden,
    )


@main_bp.route('/test/<int:test_id>/request-quick', methods=['POST'])
@login_required
def request_participation_quick(test_id):
    test = GroupTest.query.get_or_404(test_id)
    if test.status != 'recruiting':
        flash('This test is not currently open for new requests.', 'warning')
        return redirect(url_for('main.dashboard'))

    existing = Participation.query.filter_by(group_test_id=test_id, user_id=current_user.id).first()
    if existing:
        if existing.denied:
            reason_suffix = f" Reason: {existing.denied_reason}" if existing.denied_reason else ''
            flash(f'Your request for this test was denied by an admin.{reason_suffix}', 'warning')
        elif existing.approved:
            flash('You are already approved for this test.', 'info')
        else:
            flash('You have already submitted a request for this test.', 'info')
        return redirect(url_for('main.dashboard'))

    part = Participation(
        group_test_id=test_id,
        user_id=current_user.id,
        name=current_user.username,
        tg_username=current_user.tg_username,
        us_based=True,
        state=None,
        vial_donor=False,
        notes='Requested from dashboard',
        denied=False,
        denied_at=None,
        denied_reason=None,
        approved=False,
    )
    db.session.add(part)
    db.session.commit()

    admin_users = User.query.filter_by(is_admin=True, is_active=True).all()
    if admin_users:
        subject = f"New participation request for {test.title}"
        body = (
            f"A new participation request was submitted by {current_user.username} for the test \"{test.title}\".\n"
            f"Email: {current_user.email}\n"
            f"Telegram: {current_user.tg_username or 'Not provided'}\n"
            f"Review the request here: {public_url('main.test_detail', test_id=test.id)}\n"
        )
        for admin_user in admin_users:
            send_notification_message(admin_user, admin_user.notification_channel or 'email', subject, body)

    flash('Participation request submitted successfully. Admin will review shortly.', 'success')
    return redirect(url_for('main.dashboard'))


@main_bp.route('/dashboard/hide/<int:test_id>', methods=['POST'])
@login_required
def toggle_dashboard_hidden(test_id):
    test = GroupTest.query.get_or_404(test_id)
    if not test.can_user_see(current_user):
        abort(403)

    hidden = DashboardHiddenGroupTest.query.filter_by(user_id=current_user.id, group_test_id=test.id).first()
    if hidden:
        db.session.delete(hidden)
        flash(f'"{test.title}" is visible on your dashboard again.', 'success')
    else:
        db.session.add(DashboardHiddenGroupTest(user_id=current_user.id, group_test_id=test.id))
        flash(f'"{test.title}" is now hidden from your dashboard.', 'info')

    db.session.commit()
    return redirect(url_for(
        'main.dashboard',
        group_by=request.form.get('group_by', 'status'),
        sort_by=request.form.get('sort_by', 'updated_at'),
        show_hidden=request.form.get('show_hidden', '0'),
    ))


def _can_user_view_group_test_result_image(test, user):
    if not user.is_authenticated:
        return False
    if user.is_admin:
        return True
    if test.status != 'closed':
        return False

    part = Participation.query.filter_by(
        group_test_id=test.id,
        user_id=user.id,
        approved=True,
        denied=False,
    ).first()
    return bool(part and part.paid_lab)


def _can_user_view_group_test_results(test, user):
    """Gate full group-test result visibility (link, item values, and image)."""
    return _can_user_view_group_test_result_image(test, user)


TELEGRAM_RESERVED_COMMANDS = {
    '/learn',
    '/start',
    '/help',
    '/tests',
    '/mytests',
    '/testing',
    '/status',
    '/join',
    '/publicresults',
    '/submitcoa',
    '/bst',
    '/bstadmin',
    '/bstsetup',
    '/vouch',
    '/report',
    '/reports',
    '/cooldown',
}

TELEGRAM_RESERVED_PREFIXES = (
    '/status_',
    '/join_',
)


def _normalize_telegram_command(raw_value):
    value = str(raw_value or '').strip().lower()
    if not value:
        return ''
    if not value.startswith('/'):
        value = '/' + value
    return value


def _validate_custom_telegram_command(command):
    normalized = _normalize_telegram_command(command)
    if not normalized:
        return normalized, 'Command is required.'
    if ' ' in normalized:
        return normalized, 'Command cannot contain spaces. Use slash command format like /pricecheck.'
    if len(normalized) < 2:
        return normalized, 'Command must include at least one character after /.'
    allowed_chars = set('abcdefghijklmnopqrstuvwxyz0123456789_')
    if any(char not in allowed_chars for char in normalized[1:]):
        return normalized, 'Command may only use letters, numbers, and underscores.'
    if normalized in TELEGRAM_RESERVED_COMMANDS or any(normalized.startswith(prefix) for prefix in TELEGRAM_RESERVED_PREFIXES):
        return normalized, 'That command is reserved by built-in bot behavior.'
    return normalized, None


def _extract_telegram_command_args(message_text):
    text = str(message_text or '').strip()
    if not text:
        return ''
    parts = text.split(maxsplit=1)
    if len(parts) < 2:
        return ''
    return parts[1].strip()


def _parse_csv_tokens(raw_value):
    raw_text = str(raw_value or '').strip()
    if not raw_text:
        return []
    return [token.strip() for token in raw_text.split(',') if token and token.strip()]


def _normalize_allowed_chat_ids(raw_value):
    return _parse_csv_tokens(raw_value)


def _normalize_allowed_thread_ids(raw_value):
    normalized = []
    for token in _parse_csv_tokens(raw_value):
        try:
            normalized.append(str(int(token)))
        except (TypeError, ValueError):
            return None
    return normalized


def _validate_custom_telegram_command_options(form):
    errors = []
    args_policy = str(form.args_policy.data or 'any').strip().lower()
    args_regex = str(form.args_regex.data or '').strip()

    if args_policy not in {'any', 'none', 'required', 'regex'}:
        errors.append('Invalid arguments policy selected.')

    if args_policy == 'regex':
        if not args_regex:
            errors.append('Arguments regex is required when policy is set to regex.')
        else:
            try:
                re.compile(args_regex)
            except re.error:
                errors.append('Arguments regex is invalid. Please provide a valid regular expression.')

    window_value = form.rate_limit_window_seconds.data
    max_calls_value = form.rate_limit_max_calls.data
    has_window = window_value not in (None, '')
    has_max_calls = max_calls_value not in (None, '')
    if has_window != has_max_calls:
        errors.append('Set both rate-limit window and max calls, or leave both blank to disable rate limiting.')

    if has_window and has_max_calls:
        try:
            if int(window_value) < 1 or int(max_calls_value) < 1:
                errors.append('Rate-limit values must be positive integers.')
        except (TypeError, ValueError):
            errors.append('Rate-limit values must be positive integers.')

    allowed_threads = _normalize_allowed_thread_ids(form.allowed_thread_ids.data)
    if allowed_threads is None:
        errors.append('Allowed thread IDs must be integers separated by commas.')

    allowed_chats = _normalize_allowed_chat_ids(form.allowed_chat_ids.data)
    if any(' ' in token for token in allowed_chats):
        errors.append('Allowed chat IDs must be comma-separated values without spaces inside each ID.')

    return errors


def _custom_command_args_error_message(template):
    custom = (template.args_help_text or '').strip()
    if custom:
        return custom
    return f'Usage rules for {template.command} are not met. Please check command usage and try again.'


def _reserve_custom_command_invocation(template, chat_id):
    window_seconds = int(template.rate_limit_window_seconds or 0)
    max_calls = int(template.rate_limit_max_calls or 0)
    if window_seconds > 0 and max_calls > 0:
        # Serialize reservations, including the first invocation when no history exists.
        db.session.execute(update(TelegramCommandTemplate).where(
            TelegramCommandTemplate.id == template.id,
        ).values(id=TelegramCommandTemplate.id))
        since = datetime.utcnow() - timedelta(seconds=window_seconds)
        recent_calls = db.session.execute(select(TelegramCommandInvocation.id).where(
            TelegramCommandInvocation.command_template_id == template.id,
            TelegramCommandInvocation.chat_id == str(chat_id),
            TelegramCommandInvocation.created_at >= since,
        ).limit(max_calls).with_for_update()).all()
        if len(recent_calls) >= max_calls:
            append_notification_log('telegram: custom command suppressed category=rate_limited', debug=True)
            return False
    db.session.add(TelegramCommandInvocation(command_template_id=template.id, chat_id=str(chat_id)))
    return True


def _custom_command_args_allowed(template, args_text):
    args_policy = str(template.args_policy or 'any').strip().lower()
    args_text = str(args_text or '').strip()
    if args_policy == 'none':
        return args_text == ''
    if args_policy == 'required':
        return args_text != ''
    if args_policy == 'regex':
        pattern = str(template.args_regex or '').strip()
        if not pattern:
            return False
        try:
            return re.fullmatch(pattern, args_text or '') is not None
        except re.error:
            return False
    return True


def _custom_command_chat_scope_allowed(template, chat_id, chat_type, message_thread_id):
    chat_type = str(chat_type or '').strip().lower()
    chat_id = str(chat_id or '').strip()
    thread_value = None
    if message_thread_id is not None and str(message_thread_id).strip() != '':
        thread_id = normalize_telegram_thread_id(message_thread_id)
        if thread_id is None:
            return False
        thread_value = str(thread_id)

    if chat_type != 'private' and not bool(template.allow_non_private):
        return False

    allowed_chats = _normalize_allowed_chat_ids(template.allowed_chat_ids)
    if allowed_chats and chat_id not in allowed_chats:
        return False

    allowed_threads = _normalize_allowed_thread_ids(template.allowed_thread_ids)
    if allowed_threads is None:
        return False
    if allowed_threads:
        if thread_value is None or thread_value not in allowed_threads:
            return False

    return True


def _process_custom_command_template(template, linked_user, message_text, chat_id, chat_type, message_thread_id=None, suppress_scope_denied_reply=False):
    if template is None:
        return False

    if not _custom_command_chat_scope_allowed(template, chat_id, chat_type, message_thread_id):
        if suppress_scope_denied_reply:
            return False
        send_telegram_chat_message(chat_id, 'This command is not enabled in this chat or thread.', message_thread_id=message_thread_id)
        return True

    if not _reserve_custom_command_invocation(template, chat_id):
        return True

    command_args = _extract_telegram_command_args(message_text)
    if not _custom_command_args_allowed(template, command_args):
        send_telegram_chat_message(chat_id, _custom_command_args_error_message(template), message_thread_id=message_thread_id)
        return True

    rendered_reply = _render_custom_telegram_reply(template, linked_user, message_text, chat_id)
    if template.response_image_key or template.allow_admin_bot_updates:
        message_id = send_telegram_command_response(
            chat_id,
            rendered_reply,
            image_key=template.response_image_key,
            message_thread_id=message_thread_id,
            continuation={'kind': 'custom_command', 'template': template.id, 'image_key': template.response_image_key},
        )
        if message_id:
            db.session.add(BotCommandMessage(
                command_template_id=template.id,
                provider='telegram',
                chat_id=str(chat_id),
                message_id=str(message_id),
            ))
    elif rendered_reply:
        send_telegram_chat_message(chat_id, rendered_reply, message_thread_id=message_thread_id)
    else:
        send_telegram_chat_message(chat_id, 'Command received, but this command has no reply text configured.', message_thread_id=message_thread_id)
    return True


def _render_custom_telegram_reply(template, linked_user, message_text, chat_id):
    first_name = ''
    if linked_user and linked_user.username:
        first_name = str(linked_user.username).strip().split()[0]
    message_text = str(message_text or '').strip()
    args = _extract_telegram_command_args(message_text)

    context = {
        'username': linked_user.username if linked_user else '',
        'first_name': first_name,
        'tg_username': (linked_user.tg_username or '').lstrip('@') if linked_user else '',
        'command': template.command,
        'args': args,
        'message_text': message_text,
        'chat_id': str(chat_id or ''),
    }
    return render_notification_template(template.reply_text or '', context).strip()


def _telegram_help_custom_commands_block():
    commands = (
        TelegramCommandTemplate.query
        .filter_by(is_active=True)
        .filter(~TelegramCommandTemplate.command.in_(TELEGRAM_RESERVED_COMMANDS))
        .order_by(TelegramCommandTemplate.command.asc())
        .all()
    )
    if not commands:
        return ''
    lines = ['\nCustom commands:']
    for template in commands:
        description = (template.description or '').strip()
        category = (template.category or '').strip()
        prefix = f"[{category}] " if category else ''
        if description:
            lines.append(f"{prefix}{template.command} - {description}")
        else:
            lines.append(f"{prefix}{template.command}")
    return '\n'.join(lines)


def _telegram_help_message():
    body = (
        brand_text("Group Test Manager bot commands:\n"
        "/tests - list tests you can see\n"
        "/mytests - list tests you are interacting with\n"
        "/testing - get signup/login links for group testing\n"
        "/status <test_id> - view your request/approval status\n"
        "/join <test_id> - submit a join request for recruiting tests\n"
        "/submitcoa - submit a COA or update a Public Result (attach a PDF/image or include a public link for quick submission)\n"
        "/help - show this help message")
    ) + _telegram_help_custom_commands_block()
    credit = bot_credit(format='html')
    return html.escape(body) + credit if credit else body


def _send_telegram_help(chat_id):
    from .branding import effective_settings
    if effective_settings()['enabled']:
        return send_telegram_chat_message(chat_id, _telegram_help_message(), parse_mode='HTML')
    return send_telegram_chat_message(chat_id, _telegram_help_message())


def _public_results_telegram_tag_keyboard(tags, page, total_pages):
    rows = [[{'text': tag.name[:64], 'callback_data': f'pr:results:{tag.id}:1'}] for tag in tags]
    navigation = []
    if page > 1:
        navigation.append({'text': 'Previous', 'callback_data': f'pr:tags:{page - 1}'})
    if page < total_pages:
        navigation.append({'text': 'Next', 'callback_data': f'pr:tags:{page + 1}'})
    if navigation:
        rows.append(navigation)
    rows.append([{'text': 'Close', 'callback_data': 'pr:close'}])
    return {'inline_keyboard': rows}


def _public_results_telegram_result_keyboard(results, tag_id, page, total_pages):
    rows = []
    config_map = _config_values_map()
    for result in results:
        result_url = public_url('main.public_result_detail', config=config_map, fallback_scheme='https', result_id=result.id)
        if not result_url:
            append_notification_log(
                f'telegram: publicresults missing application URL tag={tag_id} result={result.id}',
            )
            rows.append([{'text': f'COA: {result.title}'[:64], 'callback_data': f'pr:view:{result.id}'}])
        else:
            rows.append([{'text': f'COA: {result.title}'[:64], 'url': result_url}])
    navigation = [{'text': 'Back to Tags', 'callback_data': 'pr:tags:1'}]
    if page > 1:
        navigation.append({'text': 'Previous', 'callback_data': f'pr:results:{tag_id}:{page - 1}'})
    if page < total_pages:
        navigation.append({'text': 'Next', 'callback_data': f'pr:results:{tag_id}:{page + 1}'})
    rows.append(navigation)
    rows.append([{'text': 'Close', 'callback_data': 'pr:close'}])
    return {'inline_keyboard': rows}


def _public_results_telegram_view(tag_id=None, page=1):
    close_row = [{'text': 'Close', 'callback_data': 'pr:close'}]
    if tag_id is None:
        tags, page, total_pages = public_result_tag_page(page)
        if not tags:
            return 'No Public Results Available.', {'inline_keyboard': [close_row]}
        body = f'Public Result Tags (page {page}/{total_pages}):'
        return body, _public_results_telegram_tag_keyboard(tags, page, total_pages)

    tag, results, page, total_pages = public_results_for_tag_page(tag_id, page)
    if tag is None or not results:
        return 'No Public Results Available.', {'inline_keyboard': [[{'text': 'Back to Tags', 'callback_data': 'pr:tags:1'}], close_row]}
    body = f'Public Results for {tag.name} (page {page}/{total_pages}):\n' + '\n'.join(
        f'- {result.title} ({result.created_at.strftime("%Y-%m-%d")})' for result in results
    )
    return body, _public_results_telegram_result_keyboard(results, tag.id, page, total_pages)


def _process_public_results_telegram(linked_user, chat_id, chat_type, message_thread_id=None, tag_id=None, page=1, message_id=None,
                                     source_message=None, interaction=None):
    if not _builtin_publicresults_enabled():
        return False
    if not _builtin_publicresults_scope_allowed(chat_id, chat_type, message_thread_id):
        return False
    if chat_type == 'private' and linked_user is None:
        return False
    body, keyboard = _public_results_telegram_view(tag_id=tag_id, page=page)
    if interaction is not None:
        if interaction.is_ephemeral:
            return edit_telegram_ephemeral_message(
                chat_id, interaction.telegram_user_id, message_id, body, reply_markup=keyboard, interaction=interaction,
            )
        return edit_telegram_message(chat_id, message_id, body, reply_markup=keyboard, interaction=interaction)
    if message_id is None and source_message and (source_message.get('message_id') or source_message.get('ephemeral_message_id')):
        telegram_id = str((source_message.get('from') or {}).get('id') or '')
        ephemeral = (chat_type in {'group', 'supergroup'} and bool(telegram_id)
                     and str(_builtin_config_value('builtin_publicresults_ephemeral', 'true')).lower() == 'true')
        try:
            timeout = max(10, min(86400, int(_builtin_config_value('builtin_publicresults_timeout_seconds', '300'))))
        except (ValueError, TypeError):
            timeout = 300
        workflow = {
            'kind': 'publicresults', 'user': telegram_id, 'thread': str(message_thread_id) if message_thread_id is not None else None,
            'command': str(source_message.get('ephemeral_message_id') or source_message.get('message_id')),
            'ephemeral': ephemeral, 'command_ephemeral': bool(source_message.get('ephemeral_message_id')), 'timeout': timeout,
        }
        kwargs = {'message_thread_id': message_thread_id, 'reply_markup': keyboard, 'continuation': workflow,
                  'report_deferral': True}
        if ephemeral:
            kwargs['receiver_user_id'] = telegram_id
            if source_message.get('ephemeral_message_id'):
                kwargs['reply_to_ephemeral_message_id'] = source_message['ephemeral_message_id']
        try:
            sent_id = send_telegram_interactive_message(chat_id, body, **kwargs)
        except TelegramFailure as exc:
            return exc.code == 'deferred'
        if sent_id is None and ephemeral:
            # Fall back to the shared browser in the invoking group/topic.
            # Its record must use ordinary edit/delete methods afterwards.
            ephemeral = False
            workflow['ephemeral'] = False
            try:
                sent_id = send_telegram_interactive_message(
                    chat_id, body, message_thread_id=message_thread_id, reply_markup=keyboard, continuation=workflow,
                    report_deferral=True,
                )
            except TelegramFailure as exc:
                if exc.code != 'deferred':
                    raise
                return True
        if sent_id is not None:
            from .telegram_response_workflows import track_interaction
            track_interaction(workflow, str(chat_id), str(sent_id))
            db.session.commit()
        return sent_id is not None
    if message_id is None:
        delivered = send_telegram_chat_message(chat_id, body, message_thread_id=message_thread_id, reply_markup=keyboard)
    else:
        delivered = edit_telegram_message(chat_id, message_id, body, reply_markup=keyboard)
        if not delivered:
            append_notification_log(
                f'telegram: publicresults edit fallback send chat={chat_id} message={message_id} tag={tag_id} page={page}',
            )
            delivered = send_telegram_chat_message(
                chat_id,
                body,
                message_thread_id=message_thread_id,
                reply_markup=keyboard,
            )
    if not delivered:
        append_notification_log(
            f'telegram: publicresults update failed chat={chat_id} message={message_id} tag={tag_id} page={page}',
        )
    return bool(delivered)


def _process_telegram_admin_command_update(message, chat_id, telegram_user_id, message_thread_id=None):
    reply_to_message = message.get('reply_to_message') or {}
    replied_message_id = reply_to_message.get('message_id')
    if not replied_message_id or not telegram_user_id:
        return False

    admin_user = User.query.filter_by(
        telegram_user_id=str(telegram_user_id),
        is_admin=True,
        is_active=True,
    ).first()
    if admin_user is None:
        return False

    ownership = BotCommandMessage.query.filter_by(
        provider='telegram',
        chat_id=str(chat_id),
        message_id=str(replied_message_id),
    ).first()
    if ownership is None:
        return False

    template = TelegramCommandTemplate.query.get(ownership.command_template_id)
    if template is None or not template.allow_admin_bot_updates:
        return False

    new_text = str(message.get('caption') or message.get('text') or '').strip()
    photo_sizes = message.get('photo') or []
    photo = photo_sizes[-1] if photo_sizes else None
    document = message.get('document') or None
    if document and not str(document.get('mime_type') or '').startswith('image/'):
        document = None
    # Telegram sends GIFs as an "animation" attachment, not "photo".
    animation = message.get('animation') or None
    media = photo or document or animation
    if not new_text and not media:
        send_telegram_chat_message(
            chat_id,
            'Reply with text, an image or GIF, or both to replace this command response.',
            message_thread_id=message_thread_id,
        )
        return True

    new_image_key = None
    old_image_key = template.response_image_key
    try:
        if media and media.get('file_id'):
            uploaded_file = download_telegram_photo(media['file_id'], report_unavailable=True)
            if uploaded_file is None:
                raise StorageUploadError('Telegram image download failed.')
            if animation and media is animation:
                new_image_key = upload_telegram_animation(uploaded_file, 'bot-commands')
            else:
                new_image_key = upload_result_image(uploaded_file, 'bot-commands')
        template.reply_text = new_text
        template.response_image_key = new_image_key
        db.session.commit()
        if old_image_key and old_image_key != new_image_key:
            delete_result_image(old_image_key)
    except (StorageConfigurationError, StorageUploadError) as exc:
        db.session.rollback()
        send_telegram_chat_message(chat_id, str(exc), message_thread_id=message_thread_id)
        return True

    send_telegram_chat_message(chat_id, 'Command response updated.', message_thread_id=message_thread_id)
    return True


def _telegram_sort_tests_by_id(tests, limit=20):
    unique_tests = {}
    for test in tests:
        if test is None or test.id in unique_tests:
            continue
        unique_tests[test.id] = test
    sorted_tests = [unique_tests[test_id] for test_id in sorted(unique_tests)]
    return sorted_tests[:limit]


def _telegram_user_visible_tests(user):
    if user.is_admin:
        return GroupTest.query.order_by(GroupTest.id.asc()).limit(20).all()

    recruiting = GroupTest.query.filter_by(status='recruiting').order_by(GroupTest.id.asc()).all()
    member_tests = (
        GroupTest.query
        .join(Participation)
        .filter(
            Participation.user_id == user.id,
            Participation.approved == True,
            Participation.denied == False,
            GroupTest.status.in_(['testing', 'ready_for_payment', 'closed'])
        )
        .order_by(GroupTest.id.asc())
        .all()
    )
    return _telegram_sort_tests_by_id(recruiting + member_tests)


def _telegram_user_interacting_tests(user):
    participations = (
        Participation.query
        .filter_by(user_id=user.id)
        .order_by(Participation.group_test_id.asc(), Participation.requested_at.asc())
        .all()
    )
    return [part for part in participations if part.group_test is not None][:20]


def _telegram_participation_state(participation):
    if participation.denied:
        return 'Denied'
    if participation.approved:
        return 'Approved'
    return 'Pending'


def _telegram_extract_command_test_id(text, command_name):
    raw_text = str(text or '').strip()
    if not raw_text:
        return None

    parts = raw_text.split()
    head = parts[0].lower()
    command_prefix = f'/{command_name.lower()}'
    if head == command_prefix:
        if len(parts) < 2 or not parts[1].isdigit():
            return None
        return int(parts[1])

    underscored_prefix = f'{command_prefix}_'
    if head.startswith(underscored_prefix):
        suffix = head[len(underscored_prefix):].strip()
        if suffix.isdigit():
            return int(suffix)
    return None


def _telegram_participations_map(user, tests):
    test_ids = [test.id for test in tests if test is not None and getattr(test, 'id', None) is not None]
    if not user or not test_ids:
        return {}
    participations = (
        Participation.query
        .filter(
            Participation.user_id == user.id,
            Participation.group_test_id.in_(test_ids),
        )
        .all()
    )
    return {part.group_test_id: part for part in participations}


def _telegram_format_test_list(tests, user=None, participations_by_test_id=None):
    participation_map = participations_by_test_id or _telegram_participations_map(user, tests)
    lines = []
    for test in _telegram_sort_tests_by_id(tests):
        status_label = _format_status_label(test.status)
        participation = participation_map.get(test.id)
        if participation is not None:
            state_label = _telegram_participation_state(participation)
            lines.append(f"#{test.id} {test.title} [{status_label}] - {state_label}")
        else:
            lines.append(f"#{test.id} {test.title} [{status_label}]")

        command_tokens = [f"/status_{test.id}"]
        if test.status == 'recruiting' and participation is None:
            command_tokens.append(f"/join_{test.id}")
        lines.append('  ' + ' | '.join(command_tokens))
    return lines


def _telegram_status_summary_for_user(user, test):
    part = Participation.query.filter_by(group_test_id=test.id, user_id=user.id).first()
    config_map = _config_values_map()
    base_context = {
        'test_id': test.id,
        'test_title': test.title,
    }
    if part is None:
        return _render_telegram_status_template(
            config_map,
            'telegram_status_user_no_request_template',
            'You have no request for #{{ test_id }} {{ test_title }}.',
            base_context,
        )
    if part.denied:
        denied_context = {
            **base_context,
            'denied_reason': part.denied_reason or '',
        }
        return _render_telegram_status_template(
            config_map,
            'telegram_status_user_denied_template',
            '#{{ test_id }} {{ test_title }}: Denied. {{ denied_reason }}',
            denied_context,
        ).strip()
    if part.approved and part.paid_lab and test.status == 'closed' and test.results_link:
        results_context = {
            **base_context,
            'results_url': test.results_link,
            'order_status': part.order_status or 'pending',
            'amount_owed': f"{(part.amount_owed or 0):.2f}",
            'amount_paid': f"{(part.amount_paid or 0):.2f}",
        }
        return _render_telegram_status_template(
            config_map,
            'telegram_status_user_results_template',
            '#{{ test_id }} {{ test_title }}: Results are available: {{ results_url }}',
            results_context,
        )
    if part.approved:
        approved_context = {
            **base_context,
            'order_status': part.order_status or 'pending',
            'amount_owed': f"{(part.amount_owed or 0):.2f}",
            'amount_paid': f"{(part.amount_paid or 0):.2f}",
        }
        return _render_telegram_status_template(
            config_map,
            'telegram_status_user_approved_template',
            '#{{ test_id }} {{ test_title }}: Approved. Order status: {{ order_status }}. Amount owed: ${{ amount_owed }}. Paid: ${{ amount_paid }}.',
            approved_context,
        )
    return _render_telegram_status_template(
        config_map,
        'telegram_status_user_pending_template',
        '#{{ test_id }} {{ test_title }}: Pending admin review.',
        base_context,
    )


def _telegram_join_test_for_user(user, test):
    if test.status != 'recruiting':
        return f"#{test.id} {test.title} is not accepting new requests right now."

    existing = Participation.query.filter_by(group_test_id=test.id, user_id=user.id).first()
    if existing:
        if existing.denied:
            reason_suffix = f" Reason: {existing.denied_reason}" if existing.denied_reason else ""
            return f"Your request for #{test.id} was denied.{reason_suffix}"
        if existing.approved:
            return f"You are already approved for #{test.id} {test.title}."
        return f"You already have a pending request for #{test.id} {test.title}."

    part = Participation(
        group_test_id=test.id,
        user_id=user.id,
        name=user.username,
        tg_username=user.tg_username,
        us_based=True,
        vial_donor=False,
        notes='Requested from Telegram bot',
        denied=False,
        approved=False,
    )
    db.session.add(part)
    db.session.commit()
    return f"Request submitted for #{test.id} {test.title}. An admin will review shortly."


@main_bp.route('/telegram/webhook', methods=['POST'])
@csrf.exempt
def telegram_webhook():
    started = perf_counter()
    try:
        config_map = _config_values_map()
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.error('Telegram inbox configuration unavailable: %s', type(exc).__name__)
        return jsonify({'ok': False}), 503, {'Retry-After': '5'}
    source_ip = (request.remote_addr or '').strip()
    if not _is_telegram_webhook_ip_allowed(source_ip, config_map):
        return jsonify({'ok': False}), 403

    secret = str(config_map.get('telegram_webhook_secret') or '').strip()
    if not secret:
        return jsonify({'ok': False}), 503
    provided_secret = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    if not (provided_secret and secrets.compare_digest(secret.encode(), provided_secret.encode())):
        return jsonify({'ok': False}), 403

    if not request.is_json:
        return jsonify({'ok': False}), 415

    request.max_content_length = 1024 * 1024
    try:
        payload = request.get_json(silent=True)
    except RecursionError:
        return jsonify({'ok': False}), 400
    if not isinstance(payload, dict) or type(payload.get('update_id')) is not int:
        return jsonify({'ok': False}), 400
    update_id = payload['update_id']
    if not 0 < update_id <= 9_223_372_036_854_775_807 or len(payload) != 2:
        return jsonify({'ok': False}), 400
    kind = next(key for key in payload if key != 'update_id')
    if kind not in HANDLED_UPDATES:
        return jsonify({'ok': True})
    if not isinstance(payload[kind], dict):
        return jsonify({'ok': False}), 400
    try:
        typed_update = TelegramUpdate.model_validate(payload)
    except PydanticValidationError:
        return jsonify({'ok': False}), 400
    origin = safe_http_url(request.url_root, max_length=500)
    if not origin or urlsplit(origin).username is not None:
        return jsonify({'ok': False}), 400
    try:
        result = enqueue_update(typed_update, kind, origin, bot_identity(config_map.get('telegram_bot_token')))
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.error('Telegram inbox write failed: %s', type(exc).__name__)
        return jsonify({'ok': False}), 503, {'Retry-After': '5'}
    from .telegram_health import measure
    token = config_map.get('telegram_bot_token')
    if result == 'full':
        measure(token, 'inbox_overflow')
        return jsonify({'ok': False}), 503, {'Retry-After': '5'}
    if result == 'duplicate':
        measure(token, 'duplicate')
        append_notification_log("telegram: duplicate webhook update ignored", debug=True)
    else:
        measure(token, 'webhook', elapsed=perf_counter() - started)
    return jsonify({'ok': True})


def _handle_telegram_update(dispatched, config_map):
    event = telegram_wire_dict(dispatched.event)
    from .telegram_limits import observe_chat
    from .telegram_responses import inbound_received
    token = str(config_map.get('telegram_bot_token') or '').strip()
    bot_id = bot_identity(token)
    if dispatched.kind == 'membership' and str((event.get('new_chat_member', {}).get('user') or {}).get('id')) != bot_id:
        current_app.logger.warning('Ignoring Telegram membership update for a different bot')
        return jsonify({'ok': True})
    if bot_id and dispatched.kind in {'membership', 'message', 'callback'}:
        message = (event.get('message') or {}) if dispatched.kind == 'callback' else event
        chat = message.get('chat') or {}
        sender = event.get('from') or {}
        if chat.get('id') is not None:
            private_interaction = (dispatched.kind != 'membership' and chat.get('type') == 'private'
                                   and sender.get('id') == chat['id'] and not sender.get('is_bot'))
            moved = event.get('migrate_to_chat_id') if dispatched.kind == 'message' else None
            moved_from = event.get('migrate_from_chat_id') if dispatched.kind == 'message' else None
            if private_interaction or moved or dispatched.kind == 'membership':
                received = inbound_received.get()
                observe_chat(token, chat['id'], chat.get('type'), private_interaction=private_interaction,
                             membership=event.get('new_chat_member'), old_membership=event.get('old_chat_member'),
                             migrate_to=moved,
                             observed_at=received.replace(tzinfo=timezone.utc).timestamp() if received else None)
            if moved or moved_from:
                from .telegram_migration import migrate_configured_chat
                old_chat, new_chat = (chat['id'], moved) if moved else (moved_from, chat['id'])
                if moved_from:
                    observe_chat(token, old_chat, 'group', migrate_to=new_chat)
                migrate_configured_chat(old_chat, new_chat)
                return jsonify({'ok': True})
    if dispatched.kind == 'membership':
        return jsonify({'ok': True})
    if dispatched.kind == 'group_member':
        from .bst_reputation import observe_member
        observe_member(event)
        return jsonify({'ok': True})
    if dispatched.kind == 'edited':
        from .bst_moderation import moderate
        moderate(event, edited=True)
        db.session.commit()
        return jsonify({'ok': True})

    # Commands are intentionally not replayed from edited_message or
    # edited_channel_post updates because edits receive a new update_id and may
    # otherwise repeat state-changing actions such as COA submissions.
    if dispatched.kind == 'callback':
        callback_query = event
        callback_message = callback_query.get('message') or {}
        callback_chat = callback_message.get('chat') or {}
        callback_from = callback_query.get('from') or {}
        callback_chat_id = str(callback_chat.get('id') or '').strip()
        callback_chat_type = str(callback_chat.get('type') or '').strip().lower()
        callback_data = str(callback_query.get('data') or '').strip()
        callback_message_id = callback_message.get('ephemeral_message_id') or callback_message.get('message_id')
        callback_user = None
        callback_telegram_user_id = str(callback_from.get('id') or '').strip()
        if callback_telegram_user_id:
            callback_user = User.query.filter_by(telegram_user_id=callback_telegram_user_id).first()
        if callback_user is None and callback_chat_type == 'private' and callback_chat_id:
            callback_user = User.query.filter_by(telegram_chat_id=callback_chat_id).first()

        handled = False
        callback_notice = None
        try:
            if callback_data.startswith('qa:'):
                from .telegram_result_chat import handle
                handled = handle(callback_message, callback_from, config_map, callback_user, callback_data[3:])
                if not handled:
                    callback_notice = 'This selection is unavailable. Please ask again.'
            elif callback_data.startswith('bs:'):
                from .bst_bot import handle_callback
                callback_notice = handle_callback(callback_query)
                handled = True
            elif callback_data.startswith('ra:') and callback_message_id and callback_chat_id:
                from .telegram_result_review import handle_review_callback
                handled, callback_notice = handle_review_callback(
                    callback_user,
                    callback_chat_id,
                    callback_message.get('message_thread_id'),
                    callback_data,
                    message_id=callback_message_id,
                )
            elif callback_data.startswith('ce:') and callback_message_id and callback_chat_id:
                from .telegram_coa_editor import handle_callback

                handled, callback_notice = handle_callback(callback_user, callback_query)
            elif callback_data.startswith('pr:') and callback_message_id and callback_chat_id:
                from .telegram_interactions import find_interaction, close_public_results
                interaction = find_interaction(
                    'publicresults', callback_chat_id, callback_message_id,
                    ephemeral=bool(callback_message.get('ephemeral_message_id')),
                    telegram_user_id=callback_telegram_user_id if callback_message.get('ephemeral_message_id') else None,
                )
                if interaction is None and callback_message.get('ephemeral_message_id'):
                    answer_telegram_callback_query(callback_query.get('id'), 'This menu is no longer available. Send /publicresults again.')
                    db.session.commit()
                    return jsonify({'ok': True})
                if interaction is not None:
                    if interaction.telegram_user_id and interaction.telegram_user_id != callback_telegram_user_id:
                        answer_telegram_callback_query(callback_query.get('id'), 'Only the user who opened this menu can use it.')
                        db.session.commit()
                        return jsonify({'ok': True})
                    if interaction.closed_at or interaction.expires_at <= datetime.utcnow():
                        close_public_results(interaction)
                        answer_telegram_callback_query(callback_query.get('id'), 'This menu has expired. Send /publicresults again.')
                        db.session.commit()
                        return jsonify({'ok': True})
                parts = callback_data.split(':')
                if parts[1] == 'close' and len(parts) == 2:
                    handled = close_public_results(interaction) if interaction else delete_telegram_message(callback_chat_id, callback_message_id)
                elif parts[1] == 'tags' and len(parts) == 3:
                    handled = _process_public_results_telegram(
                        callback_user, callback_chat_id, callback_chat_type,
                        message_thread_id=callback_message.get('message_thread_id'),
                        tag_id=None, page=int(parts[2]), message_id=callback_message_id,
                        interaction=interaction,
                    )
                elif parts[1] == 'results' and len(parts) == 4:
                    handled = _process_public_results_telegram(
                        callback_user, callback_chat_id, callback_chat_type,
                        message_thread_id=callback_message.get('message_thread_id'),
                        tag_id=int(parts[2]), page=int(parts[3]), message_id=callback_message_id,
                        interaction=interaction,
                    )
                elif parts[1] == 'view' and len(parts) == 3:
                    result = PublicResult.query.get(int(parts[2]))
                    handled = bool(result and result.publication_status == 'published')
                    if handled:
                        callback_notice = 'Configure an HTTPS service base URL to open this result from Telegram.'
                if not handled:
                    callback_notice = 'Unable to load that Public Results page. Check the bot log.'
        except TelegramFailure as exc:
            if exc.code != 'deferred':
                raise
            handled = True
            callback_notice = 'Telegram delivery is delayed. Wait for the message instead of trying again.'
        except (IndexError, TypeError, ValueError):
            handled = False
            callback_notice = 'Invalid Public Results navigation request.'
            current_app.logger.warning('Telegram callback parsing failed')
        if not handled:
            db.session.rollback()
        if callback_notice:
            answer_telegram_callback_query(callback_query.get('id'), callback_notice)
        else:
            answer_telegram_callback_query(callback_query.get('id'))
        db.session.commit()
        return jsonify({'ok': True})

    message = event
    chat = message.get('chat') or {}
    from_user = message.get('from') or {}
    chat_id_raw = chat.get('id')
    chat_type = str(chat.get('type') or '').strip().lower()
    telegram_user_id_raw = from_user.get('id')
    incoming_username = str(from_user.get('username') or '').strip().lstrip('@')
    chat_id = str(chat_id_raw).strip() if chat_id_raw is not None else ''
    message_thread_id = message.get('message_thread_id')
    telegram_user_id = str(telegram_user_id_raw).strip() if telegram_user_id_raw is not None else ''
    text = (message.get('text') or '').strip()
    command, command_args, addressed_elsewhere = dispatched.command, dispatched.args, dispatched.addressed_elsewhere
    potential_user = _telegram_linked_user(telegram_user_id, chat_id if chat_type == 'private' else None)
    if not command and not from_user.get('is_bot') and not message.get('sender_chat'):
        from .telegram_coa_editor import handle_input

        if handle_input(potential_user, message):
            db.session.commit()
            return jsonify({'ok': True})
    from .bst_bot import handle_message as handle_bst_message
    from .bst_moderation import moderate
    if not from_user.get('is_bot') and not addressed_elsewhere and handle_bst_message(message, command, command_args):
        db.session.commit()
        return jsonify({'ok': True})
    known_command = not addressed_elsewhere and (
        command in TELEGRAM_RESERVED_COMMANDS or command.startswith(TELEGRAM_RESERVED_PREFIXES))
    if not known_command and moderate(message):
        db.session.commit()
        return jsonify({'ok': True})
    if from_user.get('is_bot') is True:
        db.session.commit()
        return jsonify({'ok': True})
    if addressed_elsewhere:
        db.session.commit()
        return jsonify({'ok': True})
    normalized_command_text = f'{command} {command_args}'.strip() if command else text
    if command == '/learn':
        from .bot_facts import manage
        from .telegram_learn import group_learn, learn_input

        if (not telegram_user_id or message.get('sender_chat') or message.get('via_bot')
                or message.get('forward_origin') or message.get('forward_date')
                or message.get('is_automatic_forward') or not entitlement_enabled('result_analysis')):
            return jsonify({'ok': True})
        instruction, source = learn_input(message, command_args)
        if chat_type == 'private' and chat_id == telegram_user_id:
            response = manage('tg', telegram_user_id, instruction, source=source)
            send_telegram_chat_message(chat_id, response, message_thread_id=message_thread_id)
        elif (chat_type in {'group', 'supergroup'} and _builtin_publicresults_enabled()
              and _builtin_publicresults_scope_allowed(chat_id, chat_type, message_thread_id)):
            group_learn(chat_id, message_thread_id, telegram_user_id, message['message_id'], instruction, source)
        return jsonify({'ok': True})
    if command == '/submitcoa' and _builtin_submitcoa_scope_allowed(chat_id, chat_type, message_thread_id):
        if potential_user is None:
            send_telegram_chat_message(chat_id, 'Your Telegram account must be linked before submitting a COA.', message_thread_id=message_thread_id)
        else:
            normalized_message = dict(message)
            normalized_message['text' if message.get('text') is not None else 'caption'] = normalized_command_text
            _submit_telegram_coa(normalized_message, potential_user, chat_id, chat_type, message_thread_id)
        db.session.commit()
        return jsonify({'ok': True})

    if text or message.get('document') or message.get('photo'):
        from .telegram_result_review import handle_review_reply
        if handle_review_reply(potential_user, chat_id, message_thread_id, message):
            db.session.commit()
            return jsonify({'ok': True})

    # Review replies take precedence over passive collection, so administrator
    # corrections never become a second COA submission.
    from .telegram_interactions import find_interaction
    replied_id = (message.get('reply_to_message') or {}).get('message_id')
    prompt = find_interaction('coa_prompt', chat_id, replied_id) if replied_id else None
    if prompt is not None:
        if (prompt.telegram_user_id == telegram_user_id and prompt.closed_at is None
                and prompt.expires_at > datetime.utcnow()
                and prompt.thread_id == (str(message_thread_id) if message_thread_id is not None else None)):
            now = datetime.utcnow()
            claimed = db.session.execute(update(TelegramInteraction).where(
                TelegramInteraction.id == prompt.id, TelegramInteraction.closed_at.is_(None),
                or_(TelegramInteraction.next_attempt_at.is_(None), TelegramInteraction.next_attempt_at <= now),
            ).values(next_attempt_at=now + timedelta(minutes=2)))
            db.session.commit()
            if claimed.rowcount:
                try:
                    _submit_telegram_coa(message, potential_user, chat_id, chat_type, message_thread_id, assumed=True, prompt=prompt)
                except TelegramFileReadDeferred:
                    db.session.rollback()
                    prompt.next_attempt_at = None
                    db.session.commit()
                    raise
                prompt.next_attempt_at = None
        db.session.commit()
        return jsonify({'ok': True})
    if text and not command and config_map.get('qa_enabled') == 'true':
        from .telegram_result_chat import handle
        if handle(message, from_user, config_map, potential_user):
            db.session.commit()
            return jsonify({'ok': True})
    if not command and not message.get('ephemeral_message_id') and _telegram_coa_watch_allowed(chat_id, chat_type, message_thread_id):
        document, attachment, link = _telegram_coa_source(message)
        supported_document = (not document or str(document.get('mime_type') or '').startswith('image/')
                              or document.get('mime_type') == 'application/pdf'
                              or str(document.get('file_name') or '').lower().endswith(('.pdf', '.png', '.jpg', '.jpeg', '.webp')))
        if (attachment and supported_document) or link:
            if potential_user is not None and potential_user.is_active:
                source_message = dict(message)
                if not supported_document:
                    source_message.pop('document', None)
                _submit_telegram_coa(source_message, potential_user, chat_id, chat_type, message_thread_id, assumed=True, watch=True)
            elif telegram_user_id:
                send_telegram_chat_message(chat_id, 'Link an active Telegram account to Group Test Manager before submitting a COA.', message_thread_id=message_thread_id)
            else:
                append_notification_log(f'telegram: COA watch skipped anonymous channel post chat={chat_id}; linked author required')
            db.session.commit()
            return jsonify({'ok': True})

    if not chat_id or not text:
        if _process_telegram_admin_command_update(message, chat_id, telegram_user_id, message_thread_id=message_thread_id):
            db.session.commit()
            return jsonify({'ok': True})
        db.session.commit()
        return jsonify({'ok': True})

    if _process_telegram_admin_command_update(message, chat_id, telegram_user_id, message_thread_id=message_thread_id):
        db.session.commit()
        return jsonify({'ok': True})

    lower = normalized_command_text.lower()
    command_head = command
    custom_template = TelegramCommandTemplate.query.filter_by(command=command_head, is_active=True).first()
    if command_head == '/testing' and not command_args and _builtin_testing_scope_allowed(chat_id, chat_type, message_thread_id):
        send_telegram_chat_message(
            chat_id,
            _telegram_testing_message(config_map),
            message_thread_id=message_thread_id,
        )
        db.session.commit()
        return jsonify({'ok': True})

    if chat_type and chat_type != 'private':
        non_private_user = None
        if telegram_user_id:
            non_private_user = User.query.filter_by(telegram_user_id=telegram_user_id).first()
        if command_head == '/publicresults' and _process_public_results_telegram(
            non_private_user,
            chat_id,
            chat_type,
            message_thread_id=message_thread_id,
            source_message=message,
        ):
            db.session.commit()
            return jsonify({'ok': True})

        if _process_custom_command_template(
            custom_template,
            non_private_user,
            normalized_command_text,
            chat_id,
            chat_type,
            message_thread_id=message_thread_id,
            suppress_scope_denied_reply=True,
        ):
            db.session.commit()
            return jsonify({'ok': True})

        append_notification_log(
            f"telegram: ignoring non-private bot command/update from chat {chat_id} ({chat_type})",
            debug=True,
        )
        db.session.commit()
        return jsonify({'ok': True})

    starting = command_head == '/start'
    private_sender = chat_type == 'private' and bool(telegram_user_id) and chat_id == telegram_user_id
    linked_user = User.query.filter_by(telegram_user_id=telegram_user_id).first() if telegram_user_id else None

    if starting and command_args:
        _, claim_reason = claim_link_token(
            'telegram',
            command_args,
            external_id=telegram_user_id,
            chat_id=chat_id,
            username=incoming_username,
        )
        if claim_reason == 'ok':
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                send_telegram_chat_message(chat_id, 'That account identity is already in use. Contact an administrator for linking support.')
                return jsonify({'ok': True})
            send_telegram_chat_message(chat_id, 'Your Telegram account is now linked. Use /help to see available commands.')
            return jsonify({'ok': True})

        if claim_reason != 'invalid' or not (private_sender and linked_user):
            refusal_messages = {
                'inactive-user': 'This account is deactivated. Contact an administrator for account support.',
                'external-owned': 'This Telegram account is already linked to a different user. Contact an admin for relink support.',
                'user-owned': 'This account is already linked to a different Telegram user. Contact an admin for relink support.',
                'username-owned': 'That Telegram username is already recorded on another account. Contact an administrator to resolve it before linking.',
            }
            reply = refusal_messages.get(claim_reason)
            if reply is None:
                reply = f'This link token is invalid or expired. {_telegram_link_instructions(config_map)}'
            send_telegram_chat_message(chat_id, reply)
            db.session.commit()
            return jsonify({'ok': True})

    if starting and not private_sender:
        return jsonify({'ok': True})

    if linked_user is None and not starting:
        linked_user = User.query.filter_by(telegram_chat_id=chat_id).first()
    if linked_user is None:
        send_telegram_chat_message(chat_id, f'Your Telegram account is not linked yet. {_telegram_link_instructions(config_map)}')
        db.session.commit()
        return jsonify({'ok': True})

    if not linked_user.is_active:
        send_telegram_chat_message(chat_id, 'This account is deactivated. Contact an administrator for account support.')
        db.session.commit()
        return jsonify({'ok': True})

    if telegram_user_id and not linked_user.telegram_user_id:
        linked_user.telegram_user_id = telegram_user_id
    if incoming_username and incoming_username != (linked_user.tg_username or '').strip().lstrip('@'):
        handle_owner = User.query.filter(
            User.tg_username_key == identity_key(incoming_username, handle=True),
            User.id != linked_user.id,
        ).first()
        if handle_owner is None:
            linked_user.tg_username = incoming_username
    if chat_id != (linked_user.telegram_chat_id or '').strip():
        linked_user.telegram_chat_id = chat_id
    db.session.commit()

    if starting:
        reply = 'Your Telegram account is fully linked.'
        if linked_user.notification_channel == 'telegram':
            reply += ' Your Telegram notifications are restored.'
        else:
            reply += ' To receive notifications here, select Telegram as your notification channel in your profile.'
        send_telegram_chat_message(chat_id, reply)
        return jsonify({'ok': True})

    if lower == '/help':
        _send_telegram_help(chat_id)
        return jsonify({'ok': True})

    if lower == '/tests':
        if not _builtin_enabled('tests'):
            send_telegram_chat_message(chat_id, 'This command is currently disabled.')
            return jsonify({'ok': True})
        tests = _telegram_user_visible_tests(linked_user)
        if not tests:
            send_telegram_chat_message(chat_id, 'No eligible tests found right now.')
            return jsonify({'ok': True})
        lines = _telegram_format_test_list(tests, user=linked_user)
        send_telegram_chat_message(chat_id, 'Eligible tests:\n' + '\n'.join(lines))
        return jsonify({'ok': True})

    if lower == '/mytests':
        if not _builtin_enabled('mytests'):
            send_telegram_chat_message(chat_id, 'This command is currently disabled.')
            return jsonify({'ok': True})
        participations = _telegram_user_interacting_tests(linked_user)
        if not participations:
            send_telegram_chat_message(chat_id, 'You have no group test requests or approvals yet.')
            return jsonify({'ok': True})
        tests = [part.group_test for part in participations if part.group_test is not None]
        participations_by_test_id = {part.group_test_id: part for part in participations}
        lines = _telegram_format_test_list(tests, user=linked_user, participations_by_test_id=participations_by_test_id)
        send_telegram_chat_message(chat_id, 'Your group tests:\n' + '\n'.join(lines))
        return jsonify({'ok': True})

    if lower == '/publicresults':
        if _process_public_results_telegram(
            linked_user,
            chat_id,
            chat_type,
            message_thread_id=message_thread_id,
            source_message=message,
        ):
            db.session.commit()
            return jsonify({'ok': True})

    if command_head == '/status' or command_head.startswith('/status_'):
        if not _builtin_enabled('status'):
            send_telegram_chat_message(chat_id, 'This command is currently disabled.')
            return jsonify({'ok': True})
        test_id = _telegram_extract_command_test_id(normalized_command_text, 'status')
        if test_id is None:
            send_telegram_chat_message(chat_id, 'Usage: /status <test_id> or /status_<test_id>')
            return jsonify({'ok': True})
        test = GroupTest.query.get(test_id)
        user_participation = None
        if test is not None:
            user_participation = Participation.query.filter_by(group_test_id=test.id, user_id=linked_user.id).first()
        if test is None or (user_participation is None and not test.can_user_see(linked_user)):
            send_telegram_chat_message(chat_id, 'Test not found or not visible to your account.')
            return jsonify({'ok': True})
        send_telegram_chat_message(chat_id, _telegram_status_summary_for_user(linked_user, test))
        return jsonify({'ok': True})

    if command_head == '/join' or command_head.startswith('/join_'):
        if not _builtin_enabled('join'):
            send_telegram_chat_message(chat_id, 'This command is currently disabled.')
            return jsonify({'ok': True})
        test_id = _telegram_extract_command_test_id(normalized_command_text, 'join')
        if test_id is None:
            send_telegram_chat_message(chat_id, 'Usage: /join <test_id> or /join_<test_id>')
            return jsonify({'ok': True})
        test = GroupTest.query.get(test_id)
        if test is None or not test.can_user_see(linked_user):
            send_telegram_chat_message(chat_id, 'Test not found or not visible to your account.')
            return jsonify({'ok': True})
        send_telegram_chat_message(chat_id, _telegram_join_test_for_user(linked_user, test))
        return jsonify({'ok': True})

    if _process_custom_command_template(
        custom_template,
        linked_user,
        normalized_command_text,
        chat_id,
        chat_type,
        message_thread_id=message_thread_id,
    ):
        db.session.commit()
        return jsonify({'ok': True})

    _send_telegram_help(chat_id)
    return jsonify({'ok': True})


@main_bp.route('/result-image/group-test/<int:test_id>')
@login_required
def serve_group_test_result_image(test_id):
    with certificate_limit:
        test = GroupTest.query.get_or_404(test_id)
        if not test.results_image_key:
            abort(404)
        if not _can_user_view_group_test_result_image(test, current_user):
            abort(403)
        return deliver_watermarked(test, test.results_image_key, 'certificate',
                                   download=request.args.get('download') == '1')


def _public_results_allow_anonymous():
    return str(_get_config('public_results_allow_anonymous', 'false')).strip().lower() == 'true'


def _public_result_login_redirect():
    if not current_user.is_authenticated and not _public_results_allow_anonymous():
        return login_manager.unauthorized()
    return None


def _check_public_result_publication(result):
    if result.publication_status == 'published':
        return
    if result.is_telegram_draft:
        if not (current_user.is_authenticated and current_user.is_active
                and (current_user.id == result.created_by or (current_user.is_admin and result.publication_status == 'coa_review'))):
            abort(404)
    elif not (current_user.is_authenticated and current_user.is_admin):
        abort(404)


def _certificate_verification_redirect():
    if certificate_granted():
        return None
    return private_response(redirect(url_for('main.verify_certificate_access', next=request.full_path)))


@main_bp.route('/public-results/verify', methods=['GET', 'POST'])
@limiter.limit('12 per minute', key_func=rate_identity)
def verify_certificate_access():
    destination = certificate_return_path(request.args.get('next'))
    if destination is None:
        abort(400)
    login_redirect = _public_result_login_redirect()
    if login_redirect is not None:
        return private_response(login_redirect)
    if request.method == 'POST' and not certificate_granted() and verify_challenge('certificate'):
        grant_certificate_access()
    if certificate_granted():
        return private_response(redirect(destination, code=303))
    return private_response(render_template('verify_certificate_access.html'))


def _redirect_to_stored_certificate(storage_key, filename=None):
    try:
        url = (generate_result_image_presigned_url(storage_key, download_name=filename)
               if filename else generate_result_image_presigned_url(storage_key))
        return redirect(url)
    except (StorageConfigurationError, StorageUploadError):
        abort(503)


@main_bp.route('/result-image/public/<int:result_id>')
def serve_public_result_image(result_id):
    with certificate_limit:
        login_redirect = _public_result_login_redirect()
        if login_redirect is not None:
            return private_response(login_redirect)
        result = PublicResult.query.get_or_404(result_id)
        _check_public_result_publication(result)
        if not result.results_image_key:
            abort(404)
        if not public_certificate_protection_enabled():
            filename = 'certificate' + PurePosixPath(result.results_image_key).suffix
            return _redirect_to_stored_certificate(result.results_image_key,
                                                   filename if request.args.get('download') == '1' else None)
        challenge = _certificate_verification_redirect()
        if challenge is not None:
            return challenge
        return deliver_watermarked(result, result.results_image_key, 'certificate',
                                   download=request.args.get('download') == '1')


@main_bp.route('/result-attachments/<int:attachment_id>')
def serve_result_attachment(attachment_id):
    login_redirect = _public_result_login_redirect()
    if login_redirect is not None:
        return login_redirect
    attachment = ResultAttachment.query.filter_by(id=attachment_id, removed_at=None).first()
    if attachment is None:
        with certificate_limit:
            abort(404)
    target = attachment.target
    filename = attachment.original_filename or f'certificate{PurePosixPath(attachment.storage_key).suffix}'
    download = request.args.get('download') == '1'
    if isinstance(target, PublicResult):
        with certificate_limit:
            _check_public_result_publication(target)
            if not public_certificate_protection_enabled():
                return _redirect_to_stored_certificate(attachment.storage_key, filename if download else None)
            challenge = _certificate_verification_redirect()
            if challenge is not None:
                return challenge
            return deliver_watermarked(target, attachment.storage_key, filename, download=download,
                                       attachment_id=attachment.id)
    if not current_user.is_authenticated:
        return login_manager.unauthorized()
    with certificate_limit:
        if not _can_user_view_group_test_results(target, current_user):
            abort(403)
        return deliver_watermarked(target, attachment.storage_key, filename, download=download,
                                   attachment_id=attachment.id)


def _original_certificate_source(target, attachment_id):
    owner = {'group_test_id' if isinstance(target, GroupTest) else 'public_result_id': target.id}
    attachments = ResultAttachment.query.filter_by(**owner, removed_at=None)
    if attachment_id is not None:
        attachment = attachments.filter_by(id=attachment_id).first_or_404()
        storage_key = attachment.storage_key
    else:
        storage_key = target.results_image_key
        if not storage_key:
            abort(404)
        attachment = attachments.filter_by(storage_key=storage_key).first()
    filename = (attachment.original_filename if attachment else None) or f'certificate{PurePosixPath(storage_key).suffix}'
    return storage_key, filename, attachment.id if attachment else None


@main_bp.route('/admin/public-results/<int:result_id>/certificate-original')
@main_bp.route('/admin/public-results/<int:result_id>/certificate-original/<int:attachment_id>')
def download_public_certificate_original(result_id, attachment_id=None):
    with certificate_limit:
        if not current_user.is_authenticated or not current_user.is_active or not current_user.is_admin:
            abort(403)
        result = PublicResult.query.filter(PublicResult.outside_telegram_editor()).filter_by(id=result_id).first_or_404()
        source = _original_certificate_source(result, attachment_id)
        challenge = _certificate_verification_redirect()
        if challenge is not None:
            return challenge
        return deliver_original(result, *source)


@main_bp.route('/admin/group-tests/<int:test_id>/certificate-original')
@main_bp.route('/admin/group-tests/<int:test_id>/certificate-original/<int:attachment_id>')
def download_group_test_certificate_original(test_id, attachment_id=None):
    with certificate_limit:
        if not current_user.is_authenticated or not current_user.is_active or not current_user.is_admin:
            abort(403)
        test = GroupTest.query.get_or_404(test_id)
        return deliver_original(test, *_original_certificate_source(test, attachment_id))


@main_bp.route('/public-results/<int:result_id>')
@public_results_limit
def public_result_detail(result_id):
    login_redirect = _public_result_login_redirect()
    if login_redirect is not None:
        return login_redirect
    result = PublicResult.query.get_or_404(result_id)
    _check_public_result_publication(result)
    return private_response(render_template('result_detail.html', **_public_result_context(result)))


def _public_result_context(result, certificates=None):
    return dict(
        result=result,
        public_certificate=True,
        **(certificates or certificate_report_context(result)),
        result_file_kind=_result_file_kind(result.results_image_key),
        result_file_url=url_for('main.serve_public_result_image', result_id=result.id) if result.results_image_key else None,
    )


@main_bp.route('/public-results/tag/<int:tag_id>')
@public_results_limit
def tag_results(tag_id):
    login_redirect = _public_result_login_redirect()
    if login_redirect is not None:
        return login_redirect
    tag = _resolve_tag(Tag.query.get_or_404(tag_id))
    if tag.merged_into_id:
        abort(404)
    results = (PublicResult.query.options(selectinload(PublicResult.tags))
               .filter_by(publication_status='published')
               .filter(PublicResult.tags.any(Tag.id == tag.id))
               .order_by(PublicResult.posted_at.desc(), PublicResult.id.desc()).all())
    if not results:
        abort(404)
    if tag.id != tag_id:
        return redirect(url_for('main.tag_results', tag_id=tag.id))
    from .result_attachments import public_certificate_contexts
    certificates = public_certificate_contexts(results)
    cards = [_public_result_context(row, certificates[row.id]) for row in results]
    return private_response(render_template('tag_results.html', tag=tag, cards=cards, public_certificate=True))


@main_bp.route('/test/<int:test_id>/results')
@login_required
def group_test_result_detail(test_id):
    test = GroupTest.query.get_or_404(test_id)
    if not test.can_user_see(current_user) or not _can_user_view_group_test_results(test, current_user):
        abort(403)
    if test.status != 'closed' or not (test.results_link or test.results_image_key or active_attachments(test)):
        abort(404)
    return render_template(
        'result_detail.html',
        public_certificate=False,
        result={
            'id': test.id,
            'title': test.title,
            'summary': test.description,
            'item_results': [item for item in (test.lab_test_details or []) if item.get('result')],
            'results_link': test.results_link,
            'results_image_key': test.results_image_key,
        },
        result_file_kind=_result_file_kind(test.results_image_key),
        **certificate_report_context(test),
        result_file_url=url_for('main.serve_group_test_result_image', test_id=test.id) if test.results_image_key else None,
    )


@main_bp.route('/test/<int:test_id>', methods=['GET', 'POST'])
@login_required
def test_detail(test_id):
    test = GroupTest.query.get_or_404(test_id)
    if not test.can_user_see(current_user):
        abort(403)
    
    costs = test.calculate_costs()
    reimbursed_by_user = None
    if test.donor_shipping_reimbursement == 'participant' and test.donor_shipping_reimbursed_by_id:
        reimbursed_by_user = User.query.get(test.donor_shipping_reimbursed_by_id)
    
    # Current user's participation (if any)
    my_part = Participation.query.filter_by(
        group_test_id=test_id, user_id=current_user.id
    ).first()
    
    # Show full participant list (approved + pending) to admins + approved members
    show_participant_list = current_user.is_admin or (my_part is not None and my_part.approved)
    
    if show_participant_list:
        parts = (
            test.participations
            .filter(Participation.denied == False)
            .order_by(Participation.approved.desc(), Participation.requested_at)
            .all()
        )
    else:
        parts = []

    form = NotifyParticipantsForm()
    templates = NotificationTemplate.query.filter_by(is_active=True, hide_from_participant_notifications=False).order_by(NotificationTemplate.name).all()
    form.template_id.choices = [(template.id, template.name) for template in templates]
    can_view_results = _can_user_view_group_test_results(test, current_user)
    payment_option_contexts = [_build_payment_option_context(option) for option in test.payment_options if option.is_active]
    selected_payment_option = None
    if my_part and my_part.preferred_payment_option_id:
        selected_payment_option = _build_payment_option_context(my_part.preferred_payment_option)

    if current_user.is_admin and form.validate_on_submit():
        template = NotificationTemplate.query.get_or_404(form.template_id.data)
        outcomes = dict.fromkeys(('delivered', 'accepted', 'queued', 'rejected', 'deferred', 'uncertain', 'suppressed'), 0)
        for part in parts:
            if part.user_id and part.user and part.approved:
                if not part.user.receive_group_test_notifications:
                    outcomes['suppressed'] += 1
                    continue
                amount_owed = part.amount_owed
                if amount_owed is None:
                    amount_owed = 0
                outcome = send_group_test_notification(test, part.user, template, amount_owed=amount_owed, report_outcome=True)
                outcomes[outcome if outcome in outcomes else 'rejected'] += 1
        attempted = sum(outcomes.values()) - outcomes['suppressed']
        warning = any(outcomes[key] for key in ('rejected', 'deferred', 'uncertain'))
        flash(f"Participant notifications: {attempted} attempted, {outcomes['delivered']} sent, "
              f"{outcomes['accepted']} accepted by email provider, {outcomes['queued']} queued, "
              f"{outcomes['suppressed']} suppressed by preferences, {outcomes['rejected']} rejected, "
              f"{outcomes['deferred']} deferred but not queued, "
              f"{outcomes['uncertain']} uncertain.", 'warning' if warning else 'success')
        return redirect(url_for('main.test_detail', test_id=test_id))
    
    return render_template(
        'group_test_detail.html',
        test=test,
        test_results_image_url=(
            url_for('main.serve_group_test_result_image', test_id=test.id)
            if test.results_image_key and _can_user_view_group_test_result_image(test, current_user)
            else None
        ),
        test_results_file_kind=_result_file_kind(test.results_image_key) if test.results_image_key else None,
        can_view_results=can_view_results,
        **(certificate_report_context(test) if can_view_results else {}),
        costs=costs,
        participations=parts,
        my_part=my_part,
        show_participant_list=show_participant_list,
        reimbursed_by_user=reimbursed_by_user,
        cost_explanation=cost_policy.explanation_costs(test, costs),
        notify_form=form,
        notification_templates=templates,
        payment_options=payment_option_contexts,
        selected_payment_option=selected_payment_option,
    )


def _listed_certificates(target):
    return sorted((file for file in target.result_attachments if file.removed_at is None),
                  key=lambda file: (file.position, file.id))


@main_bp.route('/my-results')
@login_required
@public_results_limit
def my_results():
    group_by = request.args.get('group_by', 'none')
    sort_by = request.args.get('sort_by', 'posted_at')
    sort_dir = request.args.get('sort_dir', 'desc')
    query = (request.args.get('q') or '').strip().lower()

    group_results = []
    has_results = db.or_(
        GroupTest.results_link.isnot(None), GroupTest.results_image_key.isnot(None),
        GroupTest.result_attachments.any(ResultAttachment.removed_at.is_(None)),
    )
    if current_user.is_admin:
        member_tests = (
            GroupTest.query
            .options(selectinload(GroupTest.result_attachments))
            .filter(
                GroupTest.status == 'closed',
                has_results,
            )
            .all()
        )
    else:
        member_tests = (
            GroupTest.query
            .options(selectinload(GroupTest.result_attachments))
            .join(Participation)
            .filter(
                Participation.user_id == current_user.id,
                Participation.approved == True,
                Participation.denied == False,
                Participation.paid_lab == True,
                GroupTest.status == 'closed',
                has_results,
            )
            .all()
        )
    for test in member_tests:
        if not _can_user_view_group_test_results(test, current_user):
            continue

        group_results.append({
            'kind': 'group_test',
            'detail_url': url_for('main.group_test_result_detail', test_id=test.id),
            'title': test.title,
            'summary': test.description or '',
            'results_link': test.results_link,
            'results_image_url': (
                url_for('main.serve_group_test_result_image', test_id=test.id)
                    if test.results_image_key and _can_user_view_group_test_result_image(test, current_user)
                else None
            ),
            'results_file_kind': _result_file_kind(test.results_image_key) if test.results_image_key else None,
            'certificates': _listed_certificates(test),
            'posted_at': test.results_posted_at or test.updated_at or test.created_at,
            'source_label': 'Group Test',
            'lab_item_results': [
                {
                    'name': item.get('name') or '',
                    'result': item.get('result') or '',
                }
                for item in (test.lab_test_details or [])
                if item.get('result')
            ],
            'tags': [tag.name for tag in test.tags],
            'tag_text': test.tag_names(),
            'search_text': ' '.join([
                test.title or '',
                test.description or '',
                test.results_link or '',
                test.tag_names(),
            ]),
        })

    public_results = (PublicResult.query.options(selectinload(PublicResult.result_attachments), selectinload(PublicResult.tags))
                      .filter_by(publication_status='published').order_by(PublicResult.posted_at.desc()).all())
    for result in public_results:
        group_results.append({
            'kind': 'public_result',
            'detail_url': url_for('main.public_result_detail', result_id=result.id),
            'title': result.title,
            'summary': result.summary or '',
            'results_link': result.results_link,
            'results_image_url': url_for('main.serve_public_result_image', result_id=result.id) if result.results_image_key else None,
            'results_file_kind': _result_file_kind(result.results_image_key) if result.results_image_key else None,
            'certificates': _listed_certificates(result),
            'posted_at': result.posted_at,
            'source_label': 'Public Result',
            'lab_item_results': [
                {
                    'name': item.get('name') or '',
                    'result': item.get('result') or '',
                }
                for item in (result.item_results or [])
                if item.get('name')
            ],
            'tags': [tag.name for tag in result.tags],
            'tag_ids': {tag.name: tag.id for tag in result.tags},
            'tag_text': result.tag_names(),
            'search_text': ' '.join([
                result.title or '',
                result.summary or '',
                result.results_link or '',
                result.tag_names(),
            ]),
        })

    if query:
        group_results = [item for item in group_results if query in item['search_text'].lower()]

    reverse = str(sort_dir).lower() != 'asc'
    if sort_by == 'title':
        group_results.sort(key=lambda item: (item['title'] or '').lower(), reverse=reverse)
    elif sort_by == 'tags':
        group_results.sort(key=lambda item: item['tag_text'].lower(), reverse=reverse)
    else:
        group_results.sort(key=lambda item: item['posted_at'] or datetime.min, reverse=reverse)

    grouped_results = []
    if group_by == 'none':
        grouped_results.append({
            'label': 'All Results',
            'results': group_results,
        })
    else:
        grouped = {}
        for item in group_results:
            if group_by == 'tags':
                tags = item['tags'] or ['Untagged']
                for tag in tags:
                    grouped.setdefault(tag, []).append(item)
            elif group_by == 'date':
                label = item['posted_at'].strftime('%Y-%m-%d') if item['posted_at'] else 'Unknown Date'
                grouped.setdefault(label, []).append(item)
            elif group_by == 'source':
                grouped.setdefault(item['source_label'] or 'Other', []).append(item)
            else:
                grouped.setdefault((item['title'] or 'Untitled')[0].upper(), []).append(item)

        if group_by == 'date':
            group_names = sorted(grouped.keys(), reverse=reverse)
        else:
            group_names = sorted(grouped.keys(), key=str.lower)

        for label in group_names:
            grouped_results.append({
                'label': label,
                'results': grouped[label],
            })

    return render_template(
        'my_results.html',
        results=group_results,
        grouped_results=grouped_results,
        group_by=group_by,
        sort_by=sort_by,
        sort_dir=sort_dir,
        query=query,
    )


def _notify_payment_claim(test, part):
    """Alert active administrators that a participant reported a lab-fee payment."""
    template = NotificationTemplate.query.filter_by(is_default_payment_review=True, is_active=True).first()
    context = {
        'username': (part.user.username if part.user else None) or part.name or 'participant',
        'test_title': test.title or '',
        'test_id': str(test.id),
        'test_link': public_url('main.test_detail', test_id=test.id),
        'amount_paid': f"{(part.amount_paid or 0):.2f}",
        'amount_owed': f"{(part.amount_owed or 0):.2f}",
    }
    if template is not None:
        subject = render_notification_template(template.email_subject or 'Payment confirmation needed', context)
        bodies = template_bodies(template, context)
    else:
        subject = f"Payment confirmation needed: {test.title}"
        bodies = {}
    fallback = (
        f"{context['username']} reported paying ${context['amount_paid']} toward \"{test.title}\" "
        f"(${context['amount_owed']} owed). Confirm or reject the claim in the Admin Action Queue: {context['test_link']}"
    )
    for admin_user in User.query.filter_by(is_admin=True, is_active=True).all():
        channel = admin_user.notification_channel or 'email'
        body = select_template_body(bodies, channel) or fallback
        send_notification_message(admin_user, channel, subject, body)


@main_bp.route('/test/<int:test_id>/my-status', methods=['GET', 'POST'])
@login_required
def update_my_participant_status(test_id):
    """Allow approved participants to update their order status and report payments for review."""
    test = GroupTest.query.get_or_404(test_id)
    part = Participation.query.filter_by(group_test_id=test_id, user_id=current_user.id, approved=True).first()

    if not part:
        flash("You are not an approved participant in this test.", "warning")
        return redirect(url_for('main.test_detail', test_id=test_id))

    form = ParticipantStatusForm(obj=part)
    if form.validate_on_submit():
        part.order_status = form.order_status.data
        part.notes = form.notes.data or part.notes
        db.session.commit()
        flash("Your status has been updated.", "success")
        return redirect(url_for('main.test_detail', test_id=test_id))

    return render_template('participant_update_status.html', form=form, test=test, part=part)


@main_bp.route('/test/<int:test_id>/request', methods=['GET', 'POST'])
@login_required
def request_participation(test_id):
    test = GroupTest.query.get_or_404(test_id)
    if test.status != 'recruiting':
        flash('This test is not currently open for new requests.', 'warning')
        return redirect(url_for('main.test_detail', test_id=test_id))
    
    # Check if already requested
    existing = Participation.query.filter_by(
        group_test_id=test_id, user_id=current_user.id
    ).first()
    if existing:
        if existing.denied:
            reason_suffix = f" Reason: {existing.denied_reason}" if existing.denied_reason else ''
            flash(f'Your request for this test was denied by an admin.{reason_suffix}', 'warning')
        elif existing.approved:
            flash('You are already approved for this test.', 'info')
        else:
            flash('You have already submitted a request for this test.', 'info')
        return redirect(url_for('main.test_detail', test_id=test_id))
    
    form = ParticipationRequestForm()
    # Prefill from user profile
    if not form.is_submitted():
        form.name.data = current_user.username  # or add full_name field later
        form.tg_username.data = current_user.tg_username
    
    if form.validate_on_submit():
        part = Participation(
            group_test_id=test_id,
            user_id=current_user.id,
            name=form.name.data,
            tg_username=form.tg_username.data,
            us_based=form.us_based.data,
            state=form.state.data,
            vial_donor=form.vial_donor.data,
            notes=form.notes.data,
            denied=False,
            denied_at=None,
            denied_reason=None,
            approved=False  # Admin must approve
        )
        db.session.add(part)
        db.session.commit()

        admin_users = User.query.filter_by(is_admin=True, is_active=True).all()
        if admin_users:
            subject = f"New participation request for {test.title}"
            body = (
                f"A new participation request was submitted by {current_user.username} for the test \"{test.title}\".\n"
                f"Email: {current_user.email}\n"
                f"Telegram: {current_user.tg_username or 'Not provided'}\n"
                f"Review the request here: {public_url('main.test_detail', test_id=test.id)}\n"
            )
            for admin_user in admin_users:
                send_notification_message(admin_user, admin_user.notification_channel or 'email', subject, body)

        flash('Participation request submitted successfully. Admin will review shortly.', 'success')
        return redirect(url_for('main.dashboard'))
    
    return render_template('request_participation.html', test=test, form=form)


@main_bp.route('/test/<int:test_id>/reapply', methods=['POST'])
@login_required
def reapply_participation(test_id):
    test = GroupTest.query.get_or_404(test_id)
    if test.status != 'recruiting':
        flash('This test is not currently open for re-requests.', 'warning')
        return redirect(url_for('main.test_detail', test_id=test_id))

    part = Participation.query.filter_by(group_test_id=test_id, user_id=current_user.id).first()
    if not part:
        flash('No prior request found. Submit a new participation request instead.', 'info')
        return redirect(url_for('main.request_participation', test_id=test_id))

    if part.approved:
        flash('You are already approved for this test.', 'info')
        return redirect(url_for('main.test_detail', test_id=test_id))

    if not part.denied:
        flash('Your request is already pending admin review.', 'info')
        return redirect(url_for('main.test_detail', test_id=test_id))

    part.denied = False
    part.denied_at = None
    part.denied_reason = None
    part.approved = False
    part.approved_at = None
    part.requested_at = datetime.utcnow()
    db.session.commit()

    admin_users = User.query.filter_by(is_admin=True, is_active=True).all()
    if admin_users:
        subject = f"Reapply request for {test.title}"
        body = (
            f"{current_user.username} has re-applied for the test \"{test.title}\".\n"
            f"Email: {current_user.email}\n"
            f"Telegram: {current_user.tg_username or 'Not provided'}\n"
            f"Review the request here: {public_url('main.test_detail', test_id=test.id)}\n"
        )
        for admin_user in admin_users:
            send_notification_message(admin_user, admin_user.notification_channel or 'email', subject, body)

    flash('Your request has been re-submitted for admin review.', 'success')
    return redirect(url_for('main.test_detail', test_id=test_id))


# ==================== ADMIN ROUTES ====================

@main_bp.route('/admin/create-test', methods=['GET', 'POST'])
@login_required
@admin_required
def create_test():
    form = GroupTestForm()
    populate_donor_shipping_choices(form)
    populate_payment_option_choices(form)
    if not form.is_submitted():
        form.tag_text.data = ''
        form.payment_option_ids.data = []
    if form.validate_on_submit():
        lab_items = []
        names = request.form.getlist('lab_item_name')
        prices = request.form.getlist('lab_item_price')
        vials = request.form.getlist('lab_item_vials')
        results = request.form.getlist('lab_item_result')
        for name, price, vial_count, result_text in zip_longest(names, prices, vials, results, fillvalue=''):
            name = (name or '').strip()
            if not name:
                continue
            try:
                price_value = float(price or 0)
            except ValueError:
                price_value = 0.0
            try:
                vial_value = int(vial_count or 0)
            except ValueError:
                vial_value = 0
            item = {
                'name': name,
                'price': round(price_value, 2),
                'vials_needed': vial_value,
            }
            result_text = (result_text or '').strip()
            if result_text:
                item['result'] = result_text
            lab_items.append(item)

        uploaded_image_key = None
        upload_file = request.files.get('results_image')
        if upload_file and upload_file.filename:
            try:
                uploaded_image_key = upload_result_image(upload_file, 'group-tests')
            except (StorageConfigurationError, StorageUploadError) as exc:
                flash(str(exc), 'danger')
                return render_template('admin/create_test.html', form=form, tag_suggestions=get_all_tag_names(), storage_settings=get_storage_settings())

        test = GroupTest(
            title=form.title.data,
            description=form.description.data,
            start_date=form.start_date.data,
            vendor=form.vendor.data,
            batch_number=form.batch_number.data,
            compound=form.compound.data,
            size=form.size.data,
            status=form.status.data,
            lab_name=form.lab_name.data or None,
            lab_test_details=lab_items,
            total_lab_cost=form.total_lab_cost.data or 0.0,
            shipping_cost=form.shipping_cost.data or 0.0,
            donor_shipping_cost=form.donor_shipping_cost.data or 0.0,
            donor_shipping_reimbursement=form.donor_shipping_reimbursement.data or 'credit',
            donor_shipping_reimbursed_by_id=form.donor_shipping_reimbursed_by_id.data or None,
            refund_per_donor=form.refund_per_donor.data if form.refund_per_donor.data is not None else 20.0,
            order_number=form.order_number.data,
            quote_number=form.quote_number.data,
            results_link=form.results_link.data if form.status.data == 'closed' else None,
            results_image_key=uploaded_image_key,
            results_posted_at=datetime.utcnow() if form.status.data == 'closed' and (form.results_link.data or uploaded_image_key) else None,
            created_by=current_user.id
        )
        selected_payment_ids = form.payment_option_ids.data or []
        if selected_payment_ids:
            test.payment_options = PaymentOption.query.filter(PaymentOption.id.in_(selected_payment_ids)).all()
        db.session.add(test)
        db.session.flush()
        if uploaded_image_key:
            add_attachment(test, uploaded_image_key, upload_file.filename, current_user.id)
        apply_tags_to_record(test, form.tag_text.data)
        if test.status != 'recruiting':
            cost_policy.freeze(test, current_user.id)
        test_url = public_url('main.test_detail', test_id=test.id)
        _queue_new_test_announcement(test, test_url)
        db.session.commit()
        if uploaded_image_key:
            _queue_uploaded_result_analysis(test, current_user.id)
        flash(f'Group test "{test.title}" created successfully.', 'success')
        return redirect(url_for('main.test_detail', test_id=test.id))
    return render_template('admin/create_test.html', form=form, tag_suggestions=get_all_tag_names(), storage_settings=get_storage_settings())


@main_bp.route('/admin/edit-test/<int:test_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_test(test_id):
    test = GroupTest.query.get_or_404(test_id)
    form = GroupTestForm(obj=test)  # Pre-populate
    populate_donor_shipping_choices(form)
    populate_payment_option_choices(form, include_ids=[option.id for option in test.payment_options])
    # tag_text has no matching model attribute, so it never arrives via obj=; and a
    # re-render that omitted the field must not save an empty list and clear the tags.
    if 'tag_text' not in request.form:
        form.tag_text.data = test.tag_names()
    if not form.is_submitted():
        form.payment_option_ids.data = [option.id for option in test.payment_options if option.is_active]
    if form.donor_shipping_reimbursed_by_id.data in (None, '') and test.donor_shipping_reimbursed_by_id:
        form.donor_shipping_reimbursed_by_id.data = test.donor_shipping_reimbursed_by_id
    elif form.donor_shipping_reimbursed_by_id.data is None:
        form.donor_shipping_reimbursed_by_id.data = 0
    
    if form.validate_on_submit():
        previous_status = test.status
        was_unlocked = not test.costs_locked
        cost_policy.ensure_snapshot(test)
        form.populate_obj(test)
        lab_items = []
        names = request.form.getlist('lab_item_name')
        prices = request.form.getlist('lab_item_price')
        vials = request.form.getlist('lab_item_vials')
        results = request.form.getlist('lab_item_result')
        for name, price, vial_count, result_text in zip_longest(names, prices, vials, results, fillvalue=''):
            name = (name or '').strip()
            if not name:
                continue
            try:
                price_value = float(price or 0)
            except ValueError:
                price_value = 0.0
            try:
                vial_value = int(vial_count or 0)
            except ValueError:
                vial_value = 0
            item = {
                'name': name,
                'price': round(price_value, 2),
                'vials_needed': vial_value,
            }
            result_text = (result_text or '').strip()
            if result_text:
                item['result'] = result_text
            lab_items.append(item)
        test.lab_name = form.lab_name.data or None
        test.lab_test_details = lab_items
        test.total_lab_cost = form.total_lab_cost.data or 0.0
        test.donor_shipping_cost = form.donor_shipping_cost.data or 0.0
        test.donor_shipping_reimbursement = form.donor_shipping_reimbursement.data or 'credit'
        test.donor_shipping_reimbursed_by_id = form.donor_shipping_reimbursed_by_id.data or None

        clear_existing_image = (request.form.get('clear_results_image') or '').lower() in {'1', 'true', 'on', 'yes'}
        upload_file = request.files.get('results_image')
        has_new_upload = bool(upload_file and upload_file.filename)
        test.results_link = (form.results_link.data or '').strip() or None
        if has_new_upload:
            if not test.results_image_key and len(active_attachments(test)) >= MAX_ATTACHMENTS:
                flash(f'A result can have at most {MAX_ATTACHMENTS} certificates.', 'danger')
                return redirect(url_for('main.edit_test', test_id=test.id))
            try:
                new_key = upload_result_image(upload_file, 'group-tests')
            except (StorageConfigurationError, StorageUploadError) as exc:
                flash(str(exc), 'danger')
                return render_template(
                    'admin/edit_test.html',
                    form=form,
                    test=test,
                    tag_suggestions=get_all_tag_names(),
                    storage_settings=get_storage_settings(),
                    existing_results_image_url=url_for('main.serve_group_test_result_image', test_id=test.id) if test.results_image_key else None,
                    **_analysis_template_context(test),
                )

            remove_primary_attachment(test)
            add_attachment(test, new_key, upload_file.filename, current_user.id)
            test.results_image_key = new_key
        elif clear_existing_image and test.results_image_key:
            remove_primary_attachment(test)

        apply_tags_to_record(test, form.tag_text.data)
        selected_payment_ids = form.payment_option_ids.data or []
        if selected_payment_ids:
            test.payment_options = PaymentOption.query.filter(PaymentOption.id.in_(selected_payment_ids)).all()
        else:
            test.payment_options = []
        if test.status != 'closed':
            test.results_link = None  # Clear if not closed
            if test.results_image_key and not any(
                item.storage_key == test.results_image_key for item in active_attachments(test)
            ):
                remove_primary_attachment(test)
            test.results_image_key = None
            test.results_posted_at = None
        else:
            if not test.results_image_key:
                files = active_attachments(test)
                test.results_image_key = files[0].storage_key if files else None
            if (test.results_link or test.results_image_key) and not test.results_posted_at:
                test.results_posted_at = datetime.utcnow()

        if was_unlocked and test.status != 'recruiting':
            cost_policy.freeze(test, current_user.id)
        else:
            _recalculate_approved_amounts_for_test(test)
        _queue_status_update(test, previous_status)
        db.session.commit()

        if has_new_upload and test.results_image_key:
            _queue_uploaded_result_analysis(test, current_user.id)
        flash('Group test updated.', 'success')
        return redirect(url_for('main.test_detail', test_id=test_id))
    
    return render_template(
        'admin/edit_test.html',
        form=form,
        test=test,
        tag_suggestions=get_all_tag_names(),
        storage_settings=get_storage_settings(),
        existing_results_image_url=url_for('main.serve_group_test_result_image', test_id=test.id) if test.results_image_key else None,
        **_analysis_template_context(test),
    )


def _analysis_target(target_type, target_id):
    if target_type == 'group-test':
        return GroupTest.query.get_or_404(target_id)
    if target_type == 'public-result':
        return PublicResult.query.filter(PublicResult.outside_telegram_editor()).filter_by(id=target_id).first_or_404()
    abort(404)


@main_bp.post('/admin/results/<target_type>/<int:target_id>/certificates')
@login_required
@admin_required
def update_result_attachments(target_type, target_id):
    target = _analysis_target(target_type, target_id)
    target = db.session.execute(select(type(target)).where(
        type(target).id == target_id,
    ).with_for_update().execution_options(populate_existing=True)).scalar_one()
    endpoint = 'main.edit_test' if isinstance(target, GroupTest) else 'main.edit_public_result'
    id_arg = 'test_id' if isinstance(target, GroupTest) else 'result_id'
    previous_primary = target.results_image_key
    action = request.form.get('action')
    uploaded = []
    try:
        if action == 'add':
            uploaded = add_attachment_batch(target, request.files.getlist('certificates'), current_user.id)
            if isinstance(target, GroupTest) and target.status == 'closed' and not target.results_posted_at:
                target.results_posted_at = datetime.utcnow()
        elif action in {'remove', 'update'}:
            attachment = next((item for item in active_attachments(target)
                               if str(item.id) == request.form.get('attachment_id')), None)
            if attachment is None:
                abort(404)
            if action == 'remove':
                remove_attachment(attachment)
            else:
                label = (request.form.get('label') or '').strip()
                position = request.form.get('position', type=int)
                if not 0 < len(label) <= 200 or position is None or not 1 <= position <= 100:
                    raise ValueError('Enter a certificate name and an order between 1 and 100.')
                attachment.label = label
                attachment.position = position - 1
        else:
            abort(400)
        if isinstance(target, PublicResult) and target.results_image_key != previous_primary:
            from .telegram_result_review import sync_web_review_edits

            sync_web_review_edits(target, certificate_changed=True)
        db.session.commit()
    except (ValueError, StorageConfigurationError, StorageUploadError) as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except SQLAlchemyError:
        keys = [item.storage_key for item in uploaded]
        db.session.rollback()
        discard_failed_uploads(keys)
        raise
    else:
        queued = sum(bool(_queue_uploaded_result_analysis(target, current_user.id, attachment)) for attachment in uploaded)
        flash(f'Certificates saved. {queued} analyses queued.' if uploaded else 'Certificate updated.', 'success')
    return redirect(url_for(endpoint, **{id_arg: target_id}))


@main_bp.route('/admin/result-analysis/<target_type>/<int:target_id>/queue/<source_kind>', methods=['POST'])
@login_required
@admin_required
def queue_result_analysis(target_type, target_id, source_kind):
    target = _analysis_target(target_type, target_id)
    attachment = None
    if 'attachment_id' in request.form:
        attachment = next((item for item in active_attachments(target)
                           if str(item.id) == request.form.get('attachment_id')), None)
        if attachment is None:
            abort(404)
    provider = (request.form.get('provider') or get_analysis_settings()['provider']).strip().lower()
    try:
        run = enqueue_analysis(
            target,
            source_kind,
            requested_by_id=current_user.id,
            provider=provider,
            bypass_duplicate_check=True,
            attachment=attachment,
        )
        flash(f'Result analysis run {run.id} queued with {provider}.', 'success')
    except (ValueError, RuntimeError, PermissionError) as exc:
        log_ai_failure('manual_queue', provider, exc, reason='queue_error')
        flash(str(exc), 'danger')
    if isinstance(target, GroupTest):
        return redirect(url_for('main.edit_test', test_id=target.id))
    return redirect(url_for('main.edit_public_result', result_id=target.id))


@main_bp.route('/admin/result-analysis/<int:run_id>')
@login_required
@admin_required
def review_result_analysis(run_id):
    run = _web_result_analysis_run(run_id)
    return render_template('admin/result_analysis_review.html', run=run, target=run.target)


@main_bp.route('/admin/result-analysis/<int:run_id>/acknowledge-failure', methods=['POST'])
@login_required
@admin_required
def acknowledge_result_analysis_failure(run_id):
    run = _web_result_analysis_run(run_id)
    if run.status != 'failed':
        flash('Only failed result-analysis runs can be acknowledged.', 'warning')
    elif run.reviewed_at is not None:
        flash('This result-analysis failure was already acknowledged.', 'info')
    else:
        run.reviewed_by_id = current_user.id
        run.reviewed_at = datetime.utcnow()
        db.session.commit()
        flash(f'Acknowledged result-analysis failure {run.id}.', 'success')
    return redirect(url_for('main.action_queue', **_queue_redirect_params()))


@main_bp.route('/admin/result-analysis/<int:run_id>/apply', methods=['POST'])
@login_required
@admin_required
def apply_result_analysis(run_id):
    run = _web_result_analysis_run(run_id)
    decisions = {}
    for finding in run.findings:
        decisions[finding.id] = {
            'accepted': request.form.get(f'accept_{finding.id}') == 'yes',
            'value': request.form.get(f'value_{finding.id}', ''),
        }
    try:
        count = apply_analysis_run(
            run,
            decisions,
            reviewed_by_id=current_user.id,
            include_metadata=request.form.get('include_metadata') == 'yes',
        )
        flash(f'Applied {count} reviewed result finding(s).', 'success')
    except AnalysisConflict as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
        return redirect(url_for('main.review_result_analysis', run_id=run.id))
    if run.group_test_id:
        return redirect(url_for('main.edit_test', test_id=run.group_test_id))
    return redirect(url_for('main.edit_public_result', result_id=run.public_result_id))


def _web_result_analysis_run(run_id):
    run = ResultAnalysisRun.query.get_or_404(run_id)
    if run.public_result and run.public_result.is_telegram_draft:
        abort(404)
    return run


@main_bp.route('/admin/manage-participants/<int:test_id>')
@login_required
@admin_required
def manage_participants(test_id):
    test = GroupTest.query.get_or_404(test_id)
    parts = test.participations.order_by(Participation.approved.desc(), Participation.requested_at).all()
    costs = test.calculate_costs()

    # Frozen and individually priced participants display their assigned charge.
    for p in parts:
        p.current_fair_share = p.amount_owed if test.costs_locked or p.is_late_buy_in else costs.get('donor_pays' if p.vial_donor else 'non_donor_pays', 0)

    return render_template('admin/manage_participants.html', test=test, participations=parts, costs=costs,
                           cost_explanation=cost_policy.explanation_costs(test, costs))


def _recalculate_approved_amounts_for_test(test):
    cost_policy.recalculate(test)


def _approve_participation_record(part, buy_in_amount=None):
    cost_policy.price_approval(part, buy_in_amount)
    part.approved = True
    part.approved_at = datetime.utcnow()
    part.denied = False
    part.denied_at = None
    part.denied_reason = None


def _deny_participation_record(part, reason):
    part.denied = True
    part.denied_at = datetime.utcnow()
    part.denied_reason = reason
    part.approved = False
    part.approved_at = None
    part.payment_claimed_at = None


def _reopen_participation_record(part):
    part.denied = False
    part.denied_at = None
    part.denied_reason = None
    part.approved = False
    part.approved_at = None
    part.requested_at = datetime.utcnow()
    part.payment_claimed_at = None


def _clear_payment_review_state(part):
    part.payment_claimed_at = None
    part.payment_verified_at = None
    part.payment_verified_by_id = None


def _parse_participation_ids(raw_ids):
    valid_ids = []
    for raw_id in raw_ids:
        try:
            value = int(raw_id)
        except (TypeError, ValueError):
            continue
        if value > 0:
            valid_ids.append(value)
    return valid_ids


def _build_pending_queue_query(status_filter, search):
    # One queue section for everything except result review: unapproved join
    # requests plus approved participants whose unpaid lab-fee claim is waiting
    # for administrator confirmation.
    pending_query = (
        Participation.query
        .join(GroupTest, Participation.group_test_id == GroupTest.id)
        .join(User, Participation.user_id == User.id)
        .filter(Participation.denied == False)
        .filter(or_(
            Participation.approved == False,
            and_(
                Participation.payment_claimed_at.isnot(None),
                Participation.paid_lab.isnot(True),
            ),
        ))
    )

    if status_filter != 'all':
        pending_query = pending_query.filter(GroupTest.status == status_filter)

    if search:
        like_term = f"%{search}%"
        pending_query = pending_query.filter(
            or_(
                GroupTest.title.ilike(like_term),
                GroupTest.compound.ilike(like_term),
                Participation.name.ilike(like_term),
                User.username.ilike(like_term),
                User.email.ilike(like_term),
            )
        )

    return pending_query


def _queue_redirect_params():
    return {
        'type': (request.form.get('type') or request.args.get('type') or 'all').strip(),
        'status': (request.form.get('status') or request.args.get('status') or 'all').strip().lower(),
        'q': (request.form.get('q') or request.args.get('q') or '').strip(),
        'page': request.form.get('page') or request.args.get('page') or 1,
        'analysis_page': request.form.get('analysis_page') or request.args.get('analysis_page') or 1,
    }


@main_bp.route('/admin/action-queue')
@login_required
@admin_required
def action_queue():
    status_filter = (request.args.get('status') or 'all').strip().lower()
    search = (request.args.get('q') or '').strip()
    page = request.args.get('page', default=1, type=int) or 1
    analysis_page = request.args.get('analysis_page', default=1, type=int) or 1
    per_page = 25
    if status_filter not in {'all', 'recruiting', 'testing', 'closed'}:
        status_filter = 'all'
    if page < 1:
        page = 1
    if analysis_page < 1:
        analysis_page = 1

    from .admin_queue import build_queue
    item_type = request.args.get('type', 'all')
    if item_type not in {'all', 'join', 'payment', 'analysis', 'bst'}:
        item_type = 'all'
    bst_group = request.args.get('bst_group', type=int) if item_type == 'bst' else None
    pagination, queue_items = build_queue(status_filter, search, page, item_type, bst_group)
    return render_template(
        'admin/action_queue.html', queue_items=queue_items,
        pending_parts=[item.target for item in queue_items if item.kind in {'join', 'payment'}],
        pending_parts_pagination=pagination, pagination=pagination,
        status_filter=status_filter, search=search, page=page, analysis_page=1, item_type=item_type, bst_group=bst_group,
    )


@main_bp.route('/admin/action-queue/approve/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def approve_from_queue(part_id):
    part = Participation.query.get_or_404(part_id)
    if part.approved:
        flash('Participant is already approved.', 'info')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    _approve_participation_record(part, request.form.get('buy_in_amount'))
    _recalculate_approved_amounts_for_test(part.group_test)
    db.session.commit()
    flash(f'Approved {part.name or part.user.username}.', 'success')
    return redirect(url_for('main.action_queue', **_queue_redirect_params()))


@main_bp.route('/admin/action-queue/approve-selected', methods=['POST'])
@login_required
@admin_required
def approve_selected_from_queue():
    part_ids = request.form.getlist('part_ids')
    if not part_ids:
        flash('Select at least one pending participant to approve.', 'warning')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    valid_ids = _parse_participation_ids(part_ids)

    if not valid_ids:
        flash('No valid participants were selected.', 'warning')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    pending_parts = (
        Participation.query
        .filter(Participation.id.in_(valid_ids), Participation.approved == False, Participation.denied == False)
        .all()
    )

    if not pending_parts:
        flash('Selected participants were already approved or unavailable.', 'info')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    affected_test_ids = set()
    for part in pending_parts:
        _approve_participation_record(part)
        affected_test_ids.add(part.group_test_id)

    for test_id in affected_test_ids:
        test = GroupTest.query.get(test_id)
        if test:
            _recalculate_approved_amounts_for_test(test)

    db.session.commit()
    flash(f'Approved {len(pending_parts)} pending participant(s) across {len(affected_test_ids)} test(s).', 'success')
    return redirect(url_for('main.action_queue', **_queue_redirect_params()))


@main_bp.route('/admin/action-queue/approve-filtered', methods=['POST'])
@login_required
@admin_required
def approve_filtered_from_queue():
    status_filter = (request.form.get('status') or 'all').strip().lower()
    search = (request.form.get('q') or '').strip()
    confirm_text = (request.form.get('confirm_text') or '').strip()
    if status_filter not in {'all', 'recruiting', 'testing', 'closed'}:
        status_filter = 'all'

    if confirm_text != 'APPROVE FILTERED':
        flash('Bulk approve canceled. Type APPROVE FILTERED to continue.', 'warning')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    pending_parts = [part for part in _build_pending_queue_query(status_filter, search).all() if not part.approved]
    if not pending_parts:
        flash('No pending requests matched your current filters.', 'info')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    affected_test_ids = set()
    for part in pending_parts:
        _approve_participation_record(part)
        affected_test_ids.add(part.group_test_id)

    for test_id in affected_test_ids:
        test = GroupTest.query.get(test_id)
        if test:
            _recalculate_approved_amounts_for_test(test)

    db.session.commit()
    flash(
        f'Approved all filtered pending requests: {len(pending_parts)} participant(s) across {len(affected_test_ids)} test(s).',
        'success',
    )
    return redirect(url_for(
        'main.action_queue',
        status=status_filter,
        q=search,
        page=1,
        analysis_page=request.form.get('analysis_page') or 1,
    ))


@main_bp.route('/admin/action-queue/deny/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def deny_from_queue(part_id):
    part = Participation.query.get_or_404(part_id)
    if part.approved:
        flash('Approved participants cannot be denied from this queue.', 'warning')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))
    if part.denied:
        flash('This request is already denied.', 'info')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    deny_reason = (request.form.get('deny_reason') or '').strip()
    if not deny_reason:
        flash('A denial reason is required.', 'warning')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    name = part.name or part.user.username
    _deny_participation_record(part, deny_reason)
    db.session.commit()
    flash(f'Denied request for {name}.', 'success')
    return redirect(url_for('main.action_queue', **_queue_redirect_params()))


@main_bp.route('/admin/action-queue/deny-selected', methods=['POST'])
@login_required
@admin_required
def deny_selected_from_queue():
    part_ids = request.form.getlist('part_ids')
    if not part_ids:
        flash('Select at least one pending participant to deny.', 'warning')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    valid_ids = _parse_participation_ids(part_ids)
    if not valid_ids:
        flash('No valid participants were selected.', 'warning')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    deny_reason = (request.form.get('deny_reason') or '').strip()
    if not deny_reason:
        flash('A denial reason is required.', 'warning')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    pending_parts = Participation.query.filter(
        Participation.id.in_(valid_ids),
        Participation.approved == False,
        Participation.denied == False,
    ).all()
    if not pending_parts:
        flash('Selected participants were already approved or unavailable.', 'info')
        return redirect(url_for('main.action_queue', **_queue_redirect_params()))

    denied_count = len(pending_parts)
    for part in pending_parts:
        _deny_participation_record(part, deny_reason)

    db.session.commit()
    flash(f'Denied {denied_count} pending participant request(s).', 'success')
    return redirect(url_for('main.action_queue', **_queue_redirect_params()))


@main_bp.route('/admin/update-participant/<int:part_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def update_participant(part_id):
    part = Participation.query.get_or_404(part_id)
    test = part.group_test
    form = ParticipationEditForm(obj=part)
    
    if form.validate_on_submit():
        previous_paid = bool(part.paid_lab)
        if part.payment_submissions and (
            bool(form.paid_lab.data) != previous_paid or form.amount_paid.data != part.amount_paid
        ):
            flash('Use Review Payment to change a submitted payment. Participants can update their reported amount in the payment modal.', 'warning')
            return redirect(url_for('main.manage_participants', test_id=test.id))
        cost_policy.ensure_snapshot(test)
        previously_approved = bool(part.approved)
        becoming_approved = bool(form.approved.data and not previously_approved)
        if becoming_approved:
            cost_policy.price_approval(part, request.form.get('buy_in_amount'))
        form.populate_obj(part)
        if part.is_late_buy_in and not becoming_approved and request.form.get('buy_in_amount', '').strip():
            part.amount_owed = float(cost_policy.money(request.form['buy_in_amount']))
        if part.paid_lab:
            part.payment_claimed_at = None
            if not previous_paid or part.payment_verified_at is None:
                part.payment_verified_at = datetime.utcnow()
                part.payment_verified_by_id = current_user.id
        else:
            part.payment_verified_at = None
            part.payment_verified_by_id = None
        if becoming_approved:
            part.approved_at = datetime.utcnow()
            part.denied = False
            part.denied_at = None
            part.denied_reason = None
        elif not form.approved.data:
            part.approved = False
            part.approved_at = None
            part.payment_claimed_at = None

        _recalculate_approved_amounts_for_test(test)
        db.session.commit()
        flash('Participant updated successfully.', 'success')
        return redirect(url_for('main.manage_participants', test_id=test.id))
    
    return render_template('admin/update_participant.html', form=form, part=part, test=test)


@main_bp.route('/admin/approve-request/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def approve_request(part_id):
    """Quick approve endpoint (can be called from manage page)."""
    part = Participation.query.get_or_404(part_id)
    if not part.approved:
        _approve_participation_record(part, request.form.get('buy_in_amount'))
        _recalculate_approved_amounts_for_test(part.group_test)
        db.session.commit()
        flash(f'Approved {part.name or part.user.username} for test.', 'success')
    return redirect(url_for('main.manage_participants', test_id=part.group_test_id))


@main_bp.route('/admin/manage-participants/<int:test_id>/deny/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def deny_participant_from_manage(test_id, part_id):
    test = GroupTest.query.get_or_404(test_id)
    part = Participation.query.get_or_404(part_id)
    if part.group_test_id != test.id:
        abort(404)
    if part.approved:
        flash('Approved participants cannot be denied directly. Unapprove first if needed.', 'warning')
        return redirect(url_for('main.manage_participants', test_id=test.id))
    if part.denied:
        flash('This request is already denied.', 'info')
        return redirect(url_for('main.manage_participants', test_id=test.id))

    deny_reason = (request.form.get('deny_reason') or '').strip()
    if not deny_reason:
        flash('A denial reason is required.', 'warning')
        return redirect(url_for('main.manage_participants', test_id=test.id))

    _deny_participation_record(part, deny_reason)
    db.session.commit()
    flash(f'Denied request for {part.name or part.user.username}.', 'success')
    return redirect(url_for('main.manage_participants', test_id=test.id))


@main_bp.route('/admin/manage-participants/<int:test_id>/reopen/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def reopen_participant_from_manage(test_id, part_id):
    test = GroupTest.query.get_or_404(test_id)
    part = Participation.query.get_or_404(part_id)
    if part.group_test_id != test.id:
        abort(404)
    if not part.denied:
        flash('Only denied requests can be reopened.', 'info')
        return redirect(url_for('main.manage_participants', test_id=test.id))

    _reopen_participation_record(part)
    db.session.commit()
    flash(f'Reopened request for {part.name or part.user.username}.', 'success')
    return redirect(url_for('main.manage_participants', test_id=test_id))


@main_bp.route('/admin/manage-participants/<int:test_id>/unapprove/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def unapprove_participant_from_manage(test_id, part_id):
    test = GroupTest.query.get_or_404(test_id)
    part = Participation.query.get_or_404(part_id)
    if part.group_test_id != test.id:
        abort(404)
    if not part.approved or part.denied:
        flash('This participant is not currently approved.', 'info')
        return redirect(url_for('main.manage_participants', test_id=test.id))

    cost_policy.ensure_snapshot(test)
    part.approved = False
    part.approved_at = None
    part.payment_claimed_at = None
    _recalculate_approved_amounts_for_test(test)
    db.session.commit()
    flash(f'Removed approval for {part.name or part.user.username}.', 'success')
    return redirect(url_for('main.manage_participants', test_id=test.id))


def _payment_action_redirect():
    manage_test_id = request.form.get('manage_test_id')
    if manage_test_id:
        try:
            return redirect(url_for('main.manage_participants', test_id=int(manage_test_id)))
        except (TypeError, ValueError):
            pass
    return redirect(url_for('main.action_queue', **_queue_redirect_params()))


@main_bp.route('/admin/payment/confirm/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def confirm_participant_payment(part_id):
    """Administrator confirmation of lab fees; the only path that sets paid_lab."""
    part = Participation.query.get_or_404(part_id)
    from .payments import review_payment
    message, status = review_payment(part, True)
    flash(message, 'success' if status == 200 else 'warning')
    return _payment_action_redirect()


@main_bp.route('/admin/payment/unmark/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def unmark_participant_payment(part_id):
    part = Participation.query.get_or_404(part_id)
    if not part.paid_lab:
        flash('This participant is not marked paid.', 'info')
    else:
        part.paid_lab = False
        part.payment_verified_at = None
        part.payment_verified_by_id = None
        db.session.commit()
        flash(f'Payment record removed for {part.name or part.user.username}.', 'warning')
    return _payment_action_redirect()


@main_bp.route('/admin/payment/reject-claim/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def reject_participant_payment_claim(part_id):
    part = Participation.query.get_or_404(part_id)
    from .payments import review_payment
    message, status = review_payment(part, False)
    flash(message, 'info' if status == 200 else 'warning')
    return _payment_action_redirect()


@main_bp.route('/admin/remove-participant/<int:part_id>', methods=['POST'])
@login_required
@admin_required
def remove_participant(part_id):
    """Remove a participant from a test when they should not be included."""
    part = Participation.query.get_or_404(part_id)
    test = part.group_test
    cost_policy.ensure_snapshot(test)
    db.session.delete(part)
    _recalculate_approved_amounts_for_test(test)
    db.session.commit()
    flash(f'Removed {part.name or part.user.username} from the test.', 'success')
    return redirect(url_for('main.manage_participants', test_id=test.id))


@main_bp.route('/admin/recalculate-costs/<int:test_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def recalculate_all_costs(test_id):
    test = GroupTest.query.get_or_404(test_id)
    changes, token = cost_policy.preview(test)
    if request.method == 'POST' and request.form.get('preview_token'):
        cost_policy.confirm_recalculation(test, request.form['preview_token'], current_user.id)
        db.session.commit()
        flash('Costs recalculated. ' + ('Automatic recruiting updates are enabled.' if not test.costs_locked else 'Costs remain frozen.'), 'success')
        return redirect(url_for('main.manage_participants', test_id=test.id))
    return render_template('admin/review_cost_changes.html', test=test, changes=changes, preview_token=token,
                           proposed_costs=test.calculate_live_costs())


@main_bp.route('/admin/test/<int:test_id>/buy-in-price', methods=['POST'])
@login_required
@admin_required
def set_buy_in_price(test_id):
    test = GroupTest.query.get_or_404(test_id)
    cost_policy.ensure_snapshot(test)
    test.late_buy_in_amount = cost_policy.money(request.form.get('buy_in_amount'))
    db.session.commit()
    flash('Default price saved for future late buy-ins. Existing assigned charges are unchanged.', 'success')
    return redirect(url_for('main.manage_participants', test_id=test.id))


@main_bp.route('/admin/add-participant/<int:test_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def add_participant_to_test(test_id):
    """Admin can add any existing user to a test (auto-approved)."""
    test = GroupTest.query.get_or_404(test_id)
    form = AddParticipantForm()

    # Users with active (not denied) records are already represented in this test.
    # Denied records remain eligible so admins can manually add/approve them later.
    existing_participant_ids = [
        p.user_id
        for p in test.participations.filter(Participation.denied == False).all()
    ]
    available_users = User.query.filter(User.id.notin_(existing_participant_ids)).all()

    form.user_id.choices = [(u.id, f"{u.username} ({u.email})") for u in available_users]

    if form.validate_on_submit():
        user = User.query.get(form.user_id.data)
        if not user:
            flash('User not found.', 'danger')
            return redirect(url_for('main.add_participant_to_test', test_id=test_id))

        cost_policy.ensure_snapshot(test)
        part = Participation.query.filter_by(group_test_id=test.id, user_id=user.id).first()
        if part:
            # Reuse prior denied row to preserve request history while restoring access.
            part.name = user.username
            part.tg_username = user.tg_username
            part.active = True

            part.denied = False
            part.denied_at = None
            part.denied_reason = None
        else:
            # Create participation with auto-approval
            part = Participation(
                group_test_id=test.id,
                user_id=user.id,
                name=user.username,
                tg_username=user.tg_username,
                approved=False,
                denied=False,
                active=True
            )
            db.session.add(part)

        db.session.flush()
        _approve_participation_record(part, request.form.get('buy_in_amount'))
        _recalculate_approved_amounts_for_test(test)
        db.session.commit()
        flash(f'Added {user.username} to the test (auto-approved).', 'success')
        return redirect(url_for('main.manage_participants', test_id=test.id))

    return render_template('admin/add_participant.html', form=form, test=test)


# ==================== USER MANAGEMENT (Admin) ====================

@main_bp.route('/admin/settings')
@login_required
@admin_required
def admin_settings():
    configs = {config.key: config.value for config in NotificationConfig.query.all()}
    analysis_settings = get_analysis_settings()
    active_tags = Tag.query.filter(
        Tag.is_active.is_(True),
        Tag.merged_into_id.is_(None),
    ).all()
    tag_usage = _tag_usage([tag.id for tag in active_tags])
    unused_tag_count = sum(
        1 for counts in tag_usage.values() if not (counts['tests'] or counts['results'])
    )
    return render_template(
        'admin/settings.html',
        tag_count=len(active_tags),
        unused_tag_count=unused_tag_count,
        settings_status={
            **configured_status(configs, ('email', 'telegram', 'discord')),
            'storage': bool(str(configs.get('storage_enabled') or '').lower() == 'true'),
            'result_analysis': analysis_settings['enabled'] and entitlement_enabled('result_analysis'),
            'result_analysis_in_plan': entitlement_enabled('result_analysis'),
            'discord_in_plan': entitlement_enabled(entitlement_for('discord')),
        },
    )


@main_bp.route('/admin/settings/turnstile', methods=['GET', 'POST'])
@login_required
@admin_required
def turnstile_config():
    current = turnstile_settings()
    shared_limits = shared_rate_limits_available()
    form = TurnstileSettingsForm(enabled=current.enabled, site_key=current.site_key, hostname=current.hostname)
    if form.validate_on_submit():
        site_key = (form.site_key.data or '').strip()
        secret_key = (form.secret_key.data or '').strip() or current.secret_key
        hostname = (form.hostname.data or '').strip().lower()
        if hostname and any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                            for label in hostname.split('.')):
            form.hostname.errors.append('Enter a hostname such as gtt.example.com.')
        if form.enabled.data:
            for field, value in ((form.site_key, site_key), (form.secret_key, secret_key), (form.hostname, hostname)):
                if not value:
                    field.errors.append('Required to enable Turnstile.')
            if not shared_limits:
                form.enabled.errors.append('Configure shared rate limiting before enabling Turnstile.')
            if not current_app.testing and not request.is_secure:
                form.enabled.errors.append('Open this page over HTTPS before enabling Turnstile.')
        if not form.errors:
            save_turnstile_settings(TurnstileSettings(form.enabled.data, site_key, secret_key, hostname))
            db.session.commit()
            flash('Turnstile settings saved.', 'success')
            return redirect(url_for('main.turnstile_config'))
    return private_response(render_template(
        'admin/turnstile_config.html', form=form, has_secret=bool(current.secret_key),
        shared_limits=shared_limits, forced_disabled=current_app.config['TURNSTILE_FORCE_DISABLED'],
    ))


def _save_notification_config_values(values):
    for key, value in values.items():
        config = NotificationConfig.query.filter_by(key=key).first() or NotificationConfig(key=key)
        config.value = value or None
        db.session.add(config)


_ANALYSIS_SECRET_PLACEHOLDER = '••••••••••••'


@main_bp.route('/admin/settings/result-analysis', methods=['GET', 'POST'])
@login_required
@admin_required
def result_analysis_config():
    if not entitlement_enabled('result_analysis'):
        abort(404)
    from .models import PublicBotFact
    facts = PublicBotFact.query.order_by(PublicBotFact.updated_at.desc(), PublicBotFact.id.desc()).all()
    form = ResultAnalysisSettingsForm()
    configs = {config.key: config.value for config in NotificationConfig.query.all()}
    effective = get_analysis_settings()

    if form.validate_on_submit():
        numeric_fields = {
            'max_document_mb': (1, 20),
            'max_pdf_pages': (1, 25),
            'download_timeout_seconds': (3, 60),
            'max_attempts': (1, 5),
        }
        parsed = {}
        for name, (minimum, maximum) in numeric_fields.items():
            try:
                value = int(getattr(form, name).data)
            except (TypeError, ValueError):
                value = 0
            if not minimum <= value <= maximum:
                flash(f'{getattr(form, name).label.text} must be between {minimum} and {maximum}.', 'danger')
                return render_template('admin/result_analysis_config.html', form=form, facts=facts, environment_keys=ENV_KEYS)
            parsed[name] = value

        values = {
            'result_analysis_enabled': 'true' if form.enabled.data else 'false',
            'result_analysis_provider': form.active_provider.data,
            'result_analysis_max_document_mb': str(parsed['max_document_mb']),
            'result_analysis_max_pdf_pages': str(parsed['max_pdf_pages']),
            'result_analysis_download_timeout_seconds': str(parsed['download_timeout_seconds']),
            'result_analysis_max_attempts': str(parsed['max_attempts']),
        }
        for provider in PROVIDERS:
            values[f'result_analysis_{provider}_enabled'] = 'true' if getattr(form, f'{provider}_enabled').data else 'false'
            values[f'result_analysis_{provider}_model'] = getattr(form, f'{provider}_model').data.strip()
            submitted_key = (getattr(form, f'{provider}_api_key').data or '').strip()
            existing_key = str(configs.get(f'result_analysis_{provider}_api_key') or '')
            if submitted_key == _ANALYSIS_SECRET_PLACEHOLDER:
                submitted_key = existing_key
            values[f'result_analysis_{provider}_api_key'] = submitted_key
        active = form.active_provider.data
        active_key = os.environ.get(ENV_KEYS[active]) or values.get(f'result_analysis_{active}_api_key')
        if form.enabled.data and values.get(f'result_analysis_{active}_enabled') != 'true':
            flash('The active provider must be enabled before automatic analysis can be enabled.', 'danger')
            return render_template('admin/result_analysis_config.html', form=form, facts=facts, environment_keys=ENV_KEYS)
        if form.enabled.data and not active_key:
            flash('The active provider needs an API key before automatic analysis can be enabled.', 'danger')
            return render_template('admin/result_analysis_config.html', form=form, facts=facts, environment_keys=ENV_KEYS)
        _save_notification_config_values(values)
        db.session.commit()
        flash('Result Analysis settings saved.', 'success')
        return redirect(url_for('main.result_analysis_config'))

    if not form.is_submitted():
        form.enabled.data = effective['enabled']
        form.active_provider.data = effective['provider']
        form.max_document_mb.data = str(effective['max_document_mb'])
        form.max_pdf_pages.data = str(effective['max_pdf_pages'])
        form.download_timeout_seconds.data = str(effective['download_timeout_seconds'])
        form.max_attempts.data = str(effective['max_attempts'])
        for provider in PROVIDERS:
            item = effective['providers'][provider]
            getattr(form, f'{provider}_enabled').data = item['enabled']
            getattr(form, f'{provider}_model').data = item['model']
            getattr(form, f'{provider}_api_key').data = _ANALYSIS_SECRET_PLACEHOLDER if item['api_key'] else ''
    return render_template(
        'admin/result_analysis_config.html',
        form=form,
        environment_keys=ENV_KEYS,
        configured={provider: bool(effective['providers'][provider]['api_key']) for provider in PROVIDERS},
        diagnostic_log=read_provider_diagnostics(),
        facts=facts,
    )


@main_bp.route('/admin/settings/result-analysis/assistant', methods=['GET', 'POST'])
@login_required
@admin_required
def assistant_console():
    import json

    from . import assistant_metrics, assistant_prompts
    from .assistant_runtime import LIMITS, REPLY_DEBUG_SETTING, limits, usage_summary
    from .result_chat import ask
    from itsdangerous import URLSafeTimedSerializer, BadSignature
    from types import SimpleNamespace
    from time import time

    if not current_user.is_active or not entitlement_enabled('result_analysis'):
        abort(404)
    rows = db.session.query(NotificationConfig.key, NotificationConfig.value).filter(
        NotificationConfig.key.startswith('qa_', autoescape=True))
    if request.method == 'POST' and request.form.get('action') == 'save_prompts':
        rows = rows.with_for_update()
    settings = dict(rows.all())
    draft = {}
    trace = {}
    answer = None
    checks = []
    conversation = ''
    exchanges = []
    signer = URLSafeTimedSerializer(current_app.secret_key, salt=f'assistant-preview-{current_user.id}')
    if request.method == 'POST':
        action = request.form.get('action')
        try:
            draft = assistant_prompts.edits(request.form)
        except ValueError:
            abort(400)
        if action == 'save_prompts':
            before = assistant_prompts.snapshot(settings)
            if draft.keys() != before.keys():
                abort(400)
            if request.form.get('revision') != (settings.get('qa_compose_revision') or ''):
                abort(409, 'Another admin changed the prompts. Copy your edits and reload before saving.')
            if draft != before:
                _save_notification_config_values({
                    **draft,
                    'qa_compose_revision': secrets.token_hex(16),
                    'assistant_previous_prompts': json.dumps(before, ensure_ascii=False),
                })
                db.session.commit()
            flash('Compose prompts saved.', 'success')
            return redirect(url_for('main.assistant_console'))
        if action == 'save':
            values = {
                REPLY_DEBUG_SETTING: 'true' if request.form.get('debug_replies') == 'true' else 'false',
            }
            # Older clients submitted style guidance with the budget settings.
            if 'qa_instructions' in draft:
                values['qa_instructions'] = draft['qa_instructions']
            for side in ('input', 'output'):
                price = request.form.get('price_' + side, '').strip()
                if price and not re.fullmatch(r'[0-9]{1,5}(?:[.][0-9]{1,6})?', price):
                    abort(400)
                values['qa_price_' + side] = price
            try:
                values.update({'qa_limit_' + k: str(int(request.form[k])) for k in LIMITS})
                limits(values)
            except ValueError:
                abort(400)
            _save_notification_config_values(values)
            db.session.commit()
            flash('Assistant settings saved.', 'success')
            return redirect(url_for('main.assistant_console'))
        question = request.form.get('question', '').strip()
        choice = request.form.get('choice')
        if action != 'test' or len(question) > 1200 or not (question or choice):
            abort(400)
        user = f'preview:{current_user.id}'
        token = request.form.get('conversation')
        now = time()
        options = limits(settings)
        if token:
            if len(token) > 32000:
                abort(400)
            try:
                exchanges = signer.loads(token, max_age=options['minutes'] * 60)
            except BadSignature:
                flash('Preview expired. Start a new conversation.', 'warning')
                return redirect(url_for('main.assistant_console'))
        exchanges = [e for e in exchanges if now - e['at'] < options['minutes'] * 60][:options['messages']//2]
        preview = [SimpleNamespace(context=e['context'], created_at=datetime.utcfromtimestamp(e['at']),
                                   expires_at=datetime.utcfromtimestamp(e['at']) + timedelta(minutes=options['minutes']))
                   for e in exchanges]
        if choice and (not preview or choice not in preview[0].context.get('allowed', {})):
            abort(400)
        answer = ask(user, user, question if not choice else '', choice=choice, mentioned=True,
                     trace=trace, preview=preview, preview_settings=draft)
        if answer:
            if options['messages'] and answer.context:
                exchanges.insert(0, {'at': now, 'context': {**answer.context, 'private':answer.private}})
                exchanges = exchanges[:options['messages']//2]
            # A temporary failure should not erase the preceding conversation.
            if exchanges:
                conversation = signer.dumps(exchanges)
            for field, expected in [('include', True), ('exclude', False)]:
                for phrase in request.form.get(field, '')[:500].splitlines():
                    phrase = phrase.strip()
                    if phrase:
                        checks.append((field, phrase, (phrase.casefold() in answer.text.casefold()) == expected))
        else:
            flash('Enable public result conversations to test the assistant.', 'warning')
    previous = _builtin_config_value('assistant_previous_prompts')
    return private_response(render_template(
        'admin/assistant_console.html', settings=settings, fields=LIMITS, values=limits(settings),
        usage=usage_summary(), daily=assistant_metrics.daily(), cost_scale=assistant_metrics.COST_SCALE,
        trace=trace, answer=answer, checks=checks,
        conversation=conversation, exchanges=exchanges,
        sections=assistant_prompts.SECTIONS, prompt_limit=assistant_prompts.MAX_LENGTH,
        previous=json.loads(previous) if previous else None,
        using_draft=bool(answer and any(settings.get(k) != v for k, v in draft.items())),
    ))


@main_bp.route('/admin/settings/result-analysis/facts', methods=['POST'])
@login_required
@admin_required
def manage_bot_facts():
    from .bot_facts import publish, remove
    from .models import PublicBotFact

    if not current_user.is_active or not entitlement_enabled('result_analysis'):
        abort(404)
    action = request.form.get('action')
    if action not in ('add', 'edit', 'delete'):
        abort(400)
    fact = None
    if action != 'add':
        fact_id = request.form.get('id', type=int)
        if not fact_id:
            abort(400)
        fact = PublicBotFact.query.filter_by(id=fact_id).with_for_update().first_or_404()
        if request.form.get('version') != fact.fingerprint:
            flash('This fact changed. Review the current text and try again.', 'warning')
            return redirect(url_for('main.result_analysis_config', _anchor='bot-facts'))
    if action == 'delete':
        remove(fact)
        db.session.commit()
        flash('Deleted the fact from both bots.', 'success')
    else:
        message = publish(current_user, request.form.get('body', ''), fact)
        if message.startswith('Published'):
            flash('Saved the public fact for both bots.', 'success')
        else:
            flash(message, 'warning')
    return redirect(url_for('main.result_analysis_config', _anchor='bot-facts'))


@main_bp.route('/admin/settings/result-analysis/test/<provider>', methods=['POST'])
@login_required
@admin_required
def test_result_analysis_provider(provider):
    if not entitlement_enabled('result_analysis'):
        abort(404)
    if provider not in PROVIDERS:
        abort(404)
    config = None
    try:
        config = provider_config(provider)
        health = build_provider(config).test_connection()
        append_provider_diagnostic(provider, 'connection_test', config['model'], 'success')
        flash(f'{provider.title()}: {health.message}', 'success')
    except (ValueError, RuntimeError, ProviderError) as exc:
        model = config['model'] if config else get_analysis_settings()['providers'][provider]['model']
        log_ai_failure('connection_test', provider, exc)
        append_provider_diagnostic(provider, 'connection_test', model, 'failed', exception=exc)
        safe_message = getattr(exc, 'safe_message', str(exc))
        flash(f'{provider.title()} connection test failed: {safe_message}', 'danger')
    return redirect(url_for('main.result_analysis_config'))


def _builtin_config_value(key, default=None):
    config = NotificationConfig.query.filter_by(key=key).first()
    return config.value if config is not None else default


def _builtin_publicresults_enabled():
    return _builtin_enabled('publicresults')


def _builtin_enabled(command_name):
    return str(_builtin_config_value(f'builtin_{command_name}_enabled', 'true')).lower() == 'true'


def _builtin_publicresults_scope_allowed(chat_id, chat_type, message_thread_id=None):
    chat_type = str(chat_type or '').strip().lower()
    if chat_type == 'private':
        return True
    if str(_builtin_config_value('builtin_publicresults_allow_non_private', 'false')).lower() != 'true':
        return False
    allowed_chats = _normalize_allowed_chat_ids(_builtin_config_value('builtin_publicresults_allowed_chat_ids', ''))
    if allowed_chats and str(chat_id or '').strip() not in allowed_chats:
        return False
    allowed_threads = _normalize_allowed_thread_ids(_builtin_config_value('builtin_publicresults_allowed_thread_ids', ''))
    if allowed_threads is None:
        return False
    if allowed_threads and str(message_thread_id or '').strip() not in allowed_threads:
        return False
    return True


def _builtin_testing_scope_allowed(chat_id, chat_type, message_thread_id=None):
    if not _builtin_enabled('testing'):
        return False
    if str(chat_type or '').strip().lower() == 'private':
        return True
    if str(_builtin_config_value('builtin_testing_allow_non_private', 'false')).lower() != 'true':
        return False
    allowed_chats = _normalize_allowed_chat_ids(_builtin_config_value('builtin_testing_allowed_chat_ids', ''))
    if allowed_chats and str(chat_id or '').strip() not in allowed_chats:
        return False
    allowed_threads = _normalize_allowed_thread_ids(_builtin_config_value('builtin_testing_allowed_thread_ids', ''))
    return allowed_threads is not None and (not allowed_threads or str(message_thread_id or '').strip() in allowed_threads)


def _telegram_command_menu_entries(include_groups=False):
    descriptions = {
        'start': brand_text('Link your Group Test Manager account'),
        'help': 'Show available bot commands',
        'tests': 'List tests you can see',
        'mytests': 'List your test requests and approvals',
        'testing': 'Get group-testing signup and login links',
        'status': 'View your status for a test',
        'join': 'Request to join a recruiting test',
        'publicresults': 'Browse published public results',
        'submitcoa': 'Submit a COA or update a Public Result',
        'bst': 'Apply to sell or view your BST applications',
        'bstadmin': 'Manage BST topics and vendors (admins)',
    }
    if include_groups:
        names = ['bst', 'bstadmin']
        if str(_builtin_config_value('builtin_testing_allow_non_private', 'false')).lower() == 'true' and _builtin_enabled('testing'):
            names.append('testing')
        if str(_builtin_config_value('builtin_publicresults_allow_non_private', 'false')).lower() == 'true' and _builtin_enabled('publicresults'):
            names.append('publicresults')
        if str(_builtin_config_value('builtin_submitcoa_allow_non_private', 'false')).lower() == 'true' and _builtin_enabled('submitcoa'):
            names.append('submitcoa')
    else:
        names = ['start', 'help', 'bst', 'bstadmin'] + [
            name for name in ('tests', 'mytests', 'testing', 'status', 'join', 'publicresults', 'submitcoa')
            if _builtin_enabled(name)
        ]
    custom = TelegramCommandTemplate.query.filter_by(is_active=True).order_by(TelegramCommandTemplate.command.asc()).all()
    entries = [{'command': name, 'description': descriptions[name]} for name in names]
    for template in custom:
        if include_groups and not template.allow_non_private:
            continue
        entries.append({
            'command': template.command.lstrip('/'),
            'description': (template.description or 'Custom command').strip() or 'Custom command',
        })
    return entries[:100]


def _sync_telegram_command_menus():
    results = []
    for scope, group_scope in (('all_private_chats', False), ('all_group_chats', True)):
        ok, response = set_telegram_commands(_telegram_command_menu_entries(group_scope), scope)
        results.append((scope, ok, response))
    return results


def _builtin_submitcoa_scope_allowed(chat_id, chat_type, message_thread_id=None):
    if not _builtin_enabled('submitcoa'):
        return False
    chat_type = str(chat_type or '').strip().lower()
    if chat_type == 'private':
        return True
    if chat_type not in {'group', 'supergroup', 'channel'}:
        return False
    if str(_builtin_config_value('builtin_submitcoa_allow_non_private', 'false')).lower() != 'true':
        return False
    allowed_chats = _normalize_allowed_chat_ids(_builtin_config_value('builtin_submitcoa_allowed_chat_ids', ''))
    allowed_threads = _normalize_allowed_thread_ids(_builtin_config_value('builtin_submitcoa_allowed_thread_ids', ''))
    if allowed_chats and str(chat_id) not in allowed_chats:
        return False
    return allowed_threads is not None and (not allowed_threads or str(message_thread_id or '') in allowed_threads)


@main_bp.route('/admin/settings/bots', methods=['GET', 'POST'])
@login_required
@admin_required
def bot_integrations():
    from .discord_delivery import delivery_dashboard, webhook_config
    from .notifications import _get_config
    from .telegram_health import dashboard as telegram_dashboard
    from .telegram_ownership import SETTING
    from .worker_health import analysis_dashboard, worker_dashboard

    form = BotIntegrationsForm()
    discord_in_plan = entitlement_enabled(entitlement_for('discord'))
    root_in_plan = entitlement_enabled(entitlement_for('root'))
    configs = {config.key: config.value for config in NotificationConfig.query.all()}
    existing_discord_bot_token = str(configs.get('discord_bot_token') or '').strip()
    existing_discord_webhook = str(configs.get('discord_webhook_url') or '').strip()
    existing_telegram_bot_token = str(configs.get('telegram_bot_token') or '').strip()
    existing_webhook_secret = str(configs.get('telegram_webhook_secret') or '').strip()
    existing_root_bridge_secret = str(configs.get('root_bridge_secret') or '').strip()
    existing_root_bridge_key_id = str(configs.get('root_bridge_key_id') or '').strip()

    if form.validate_on_submit():
        webhook = str(form.discord_webhook_url.data or '').strip()
        if discord_in_plan and webhook and not webhook_config(webhook):
            flash('Enter a valid Discord HTTPS webhook URL.', 'danger')
            return redirect(url_for('main.bot_integrations'))
        submitted_discord_bot_token = (form.discord_bot_token.data or '').strip()
        if form.discord_bot_token_remove.data:
            submitted_discord_bot_token = None
        elif not submitted_discord_bot_token or submitted_discord_bot_token == mask_secret(existing_discord_bot_token):
            submitted_discord_bot_token = existing_discord_bot_token
        submitted_telegram_bot_token = (form.telegram_bot_token.data or '').strip()
        if submitted_telegram_bot_token == mask_secret(existing_telegram_bot_token):
            submitted_telegram_bot_token = existing_telegram_bot_token
        webhook_secret = (form.telegram_webhook_secret.data or '').strip()
        # The bridge pair is minted out-of-band by the generate action, so a form
        # rendered before a generation posts these back blank. Blank and the masked
        # echo both mean "unchanged" -- same convention as telegram_webhook_secret --
        # and the two keys move together or the bridge stops authenticating.
        submitted_root_bridge_secret = (form.root_bridge_secret.data or '').strip()
        if not submitted_root_bridge_secret or submitted_root_bridge_secret == mask_secret(existing_root_bridge_secret):
            submitted_root_bridge_secret = existing_root_bridge_secret
        submitted_root_bridge_key_id = (form.root_bridge_key_id.data or '').strip()
        if not submitted_root_bridge_key_id:
            submitted_root_bridge_key_id = existing_root_bridge_key_id

        _save_notification_config_values({
            'telegram_bot_token': submitted_telegram_bot_token,
            'telegram_bot_username': form.telegram_bot_username.data,
            'telegram_webhook_url': form.telegram_webhook_url.data,
            'telegram_webhook_allowed_ips': form.telegram_webhook_allowed_ips.data,
            'telegram_status_chat_id': form.telegram_status_chat_id.data,
            'telegram_digest_enabled': 'true' if form.telegram_digest_enabled.data else 'false',
            'telegram_digest_window_minutes': str(int(form.telegram_digest_window_minutes.data or 10)),
            'service_base_url': form.service_base_url.data,
            'discord_bot_token': submitted_discord_bot_token if discord_in_plan else existing_discord_bot_token,
            'discord_application_id': form.discord_application_id.data if discord_in_plan else configs.get('discord_application_id'),
            'discord_guild_id': form.discord_guild_id.data if discord_in_plan else configs.get('discord_guild_id'),
            'discord_status_channel_id': form.discord_status_channel_id.data if discord_in_plan else configs.get('discord_status_channel_id'),
            'discord_webhook_url': (
                None if form.discord_webhook_remove.data else webhook or existing_discord_webhook
            ) if discord_in_plan else existing_discord_webhook,
            'discord_outbound_suspended': str(bool(form.discord_outbound_suspended.data)).lower() if discord_in_plan else configs.get('discord_outbound_suspended'),
            'discord_webhook_username': form.discord_webhook_username.data if discord_in_plan else configs.get('discord_webhook_username'),
            'root_community_id': form.root_community_id.data if root_in_plan else configs.get('root_community_id'),
            'root_status_channel_id': form.root_status_channel_id.data if root_in_plan else configs.get('root_status_channel_id'),
            'root_bridge_key_id': submitted_root_bridge_key_id if root_in_plan else existing_root_bridge_key_id,
            'root_bridge_secret': submitted_root_bridge_secret if root_in_plan else existing_root_bridge_secret,
        })
        if webhook_secret:
            _save_notification_config_values({'telegram_webhook_secret': webhook_secret})
        elif existing_webhook_secret:
            _save_notification_config_values({'telegram_webhook_secret': existing_webhook_secret})
        db.session.commit()
        append_notification_log('configuration: bot integrations updated')
        flash('Bot integration configuration saved.', 'success')
        return redirect(url_for('main.bot_integrations'))

    if not form.is_submitted():
        form.telegram_bot_token.data = mask_secret(existing_telegram_bot_token)
        form.telegram_bot_username.data = configs.get('telegram_bot_username')
        form.telegram_webhook_url.data = configs.get('telegram_webhook_url')
        form.telegram_webhook_secret.data = ''
        form.telegram_webhook_allowed_ips.data = configs.get('telegram_webhook_allowed_ips')
        form.telegram_status_chat_id.data = configs.get('telegram_status_chat_id')
        form.telegram_digest_enabled.data = str(configs.get('telegram_digest_enabled', 'false')).lower() == 'true'
        try:
            form.telegram_digest_window_minutes.data = float(configs.get('telegram_digest_window_minutes') or 10)
        except (TypeError, ValueError):
            form.telegram_digest_window_minutes.data = 10
        form.service_base_url.data = configs.get('service_base_url')
        form.discord_application_id.data = configs.get('discord_application_id')
        form.discord_guild_id.data = configs.get('discord_guild_id')
        form.discord_status_channel_id.data = configs.get('discord_status_channel_id')
        form.discord_outbound_suspended.data = configs.get('discord_outbound_suspended') == 'true'
        form.discord_webhook_username.data = configs.get('discord_webhook_username')
        form.root_community_id.data = configs.get('root_community_id')
        form.root_status_channel_id.data = configs.get('root_status_channel_id')
        form.root_bridge_key_id.data = configs.get('root_bridge_key_id')
        form.root_bridge_secret.data = mask_secret(existing_root_bridge_secret)

    return render_template(
        'admin/bot_integrations.html',
        form=form,
        webhook_secret_mask=mask_secret(existing_webhook_secret),
        discord_command_sync={
            'pending': bool(configs.get('discord_command_sync_request_id')) and (
                configs.get('discord_command_sync_request_id')
                != configs.get('discord_command_sync_processed_id')
            ),
            'status': configs.get('discord_command_sync_status'),
        },
        integration_status=configured_status(configs, chat_channels()),
        worker_health=worker_dashboard(),
        telegram_health=telegram_dashboard(_get_config('telegram_bot_token'), configs.get(SETTING)),
        analysis_health=analysis_dashboard(),
        discord_health=delivery_dashboard(_get_config('discord_bot_token'), webhook_config(_get_config('discord_webhook_url'))),
        discord_token_configured=bool(existing_discord_bot_token),
        discord_webhook_configured=bool(existing_discord_webhook),
        discord_in_plan=discord_in_plan,
        root_in_plan=root_in_plan,
        root_bridge_enabled=root_in_plan and is_configured('root', configs),
    )


@main_bp.route('/admin/settings/bots/discord/sync-commands', methods=['POST'])
@login_required
@admin_required
def synchronize_discord_commands():
    from .notifications import _get_config

    if not subscription_access_allowed(entitlement_for('discord')) or subscription_is_readonly():
        abort(404)
    if not str(_get_config('discord_bot_token') or '').strip():
        flash('Configure and save a Discord bot token before synchronizing commands.', 'danger')
        return redirect(url_for('main.bot_integrations'))

    requested_at = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    request_id = f'{requested_at}-{secrets.token_hex(4)}'
    _save_notification_config_values({
        'discord_command_sync_request_id': request_id,
        'discord_command_sync_status': (
            f'Command synchronization requested at {requested_at}. '
            'Waiting for the Discord worker.'
        ),
    })
    db.session.commit()
    append_notification_log('discord: administrator requested command synchronization')
    flash('Discord command synchronization queued. The worker normally processes it within 5 seconds.', 'success')
    return redirect(url_for('main.bot_integrations'))


@main_bp.route('/admin/settings/bots/root/bridge-credentials', methods=['POST'])
@login_required
@admin_required
def generate_root_bridge_credentials():
    """Mint a key id + HMAC secret pair for this tenant's Root bridge.

    The secret is rendered exactly once here. Every later view shows it masked, so a
    lost secret means generating a new pair and updating the bridge, never reading the
    stored value back out of the UI.
    """
    if not entitlement_enabled(entitlement_for('root')):
        abort(404)

    key_id = generate_bridge_key_id()
    secret = generate_bridge_secret()
    _save_notification_config_values({
        'root_bridge_key_id': key_id,
        'root_bridge_secret': secret,
    })
    db.session.commit()
    append_notification_log('root: bridge credentials generated')
    return render_template('admin/root_bridge_credentials.html', key_id=key_id, secret=secret)


@main_bp.route('/admin/settings/bots/root/test-message', methods=['POST'])
@login_required
@admin_required
def send_root_test_message():
    """Queue a message through the Root outbox so an admin can prove the wiring."""
    if not entitlement_enabled(entitlement_for('root')):
        abort(404)

    if send_root_message(brand_text('Test message from Group Test Manager.')):
        flash('Root test message queued. It appears once the bridge polls for it.', 'success')
    else:
        flash('Could not queue the Root test message. Save a Root status channel ID first.', 'danger')
    return redirect(url_for('main.bot_integrations'))


@main_bp.route('/admin/settings/commands')
@login_required
@admin_required
def bot_commands():
    return redirect(url_for('main.telegram_command_templates'))


@main_bp.route('/admin/settings/commands/builtins', methods=['GET', 'POST'])
@login_required
@admin_required
def builtin_command_settings():
    form = BuiltinCommandConfigForm()
    settings = get_analysis_settings()
    provider = settings['provider']
    active = settings['providers'][provider]
    form.provider_label = f"{provider} · {active['model']}"
    form.setup_warnings = []
    if not entitlement_enabled('result_analysis'):
        form.setup_warnings.append('Result Analysis is unavailable on this plan.')
    elif not active['enabled'] or not active['api_key']:
        form.setup_warnings.append('Enable the active provider and configure its key in Result Analysis.')
    if not public_base_url(fallback=False):
        form.setup_warnings.append('Configure the public service URL to include result links.')
    if form.validate_on_submit():
        testing_threads = _normalize_allowed_thread_ids(form.testing_allowed_thread_ids.data)
        allowed_threads = _normalize_allowed_thread_ids(form.publicresults_allowed_thread_ids.data)
        submit_threads = _normalize_allowed_thread_ids(form.submitcoa_allowed_thread_ids.data)
        watch_threads = _normalize_allowed_thread_ids(form.submitcoa_watch_thread_ids.data)
        review_thread = str(form.submitcoa_review_thread_id.data or '').strip()
        if form.submitcoa_watch_enabled.data and (
                not form.submitcoa_enabled.data or not _normalize_allowed_chat_ids(form.submitcoa_watch_chat_ids.data)):
            flash('COA watching requires /submitcoa enabled and explicit automatic submission Chat IDs.', 'danger')
            return render_template('admin/builtin_command_settings.html', form=form)
        if testing_threads is None or allowed_threads is None or submit_threads is None or watch_threads is None or (review_thread and not review_thread.lstrip('-').isdigit()):
            flash('Allowed thread IDs must be integers separated by commas.', 'danger')
            return render_template('admin/builtin_command_settings.html', form=form)
        _save_notification_config_values({
            'qa_enabled': 'true' if form.qa_enabled.data else 'false',
            'qa_private': 'true' if form.qa_private.data else 'false',
            'qa_model': (form.qa_model.data or '').strip(),
            'qa_aliases': form.qa_aliases.data,
            'qa_minute': str(form.qa_minute.data),
            'qa_daily': str(form.qa_daily.data),
            'builtin_tests_enabled': 'true' if form.tests_enabled.data else 'false',
            'builtin_mytests_enabled': 'true' if form.mytests_enabled.data else 'false',
            'builtin_status_enabled': 'true' if form.status_enabled.data else 'false',
            'builtin_join_enabled': 'true' if form.join_enabled.data else 'false',
            'builtin_testing_enabled': 'true' if form.testing_enabled.data else 'false',
            'builtin_testing_allow_non_private': 'true' if form.testing_allow_non_private.data else 'false',
            'builtin_testing_allowed_chat_ids': ','.join(_normalize_allowed_chat_ids(form.testing_allowed_chat_ids.data)),
            'builtin_testing_allowed_thread_ids': ','.join(testing_threads or []),
            'builtin_publicresults_enabled': 'true' if form.publicresults_enabled.data else 'false',
            'builtin_publicresults_timeout_seconds': str(form.publicresults_timeout_seconds.data or 300),
            'builtin_publicresults_ephemeral': 'true' if form.publicresults_ephemeral.data else 'false',
            'builtin_publicresults_allow_non_private': 'true' if form.publicresults_allow_non_private.data else 'false',
            'builtin_publicresults_allowed_chat_ids': ','.join(_normalize_allowed_chat_ids(form.publicresults_allowed_chat_ids.data)),
            'builtin_publicresults_allowed_thread_ids': ','.join(allowed_threads or []),
            'builtin_submitcoa_enabled': 'true' if form.submitcoa_enabled.data else 'false',
            'builtin_submitcoa_watch_enabled': 'true' if form.submitcoa_watch_enabled.data else 'false',
            'builtin_submitcoa_watch_chat_ids': ','.join(_normalize_allowed_chat_ids(form.submitcoa_watch_chat_ids.data)),
            'builtin_submitcoa_watch_thread_ids': ','.join(watch_threads or []),
            'builtin_submitcoa_allow_non_private': 'true' if form.submitcoa_allow_non_private.data else 'false',
            'builtin_submitcoa_allowed_chat_ids': ','.join(_normalize_allowed_chat_ids(form.submitcoa_allowed_chat_ids.data)),
            'builtin_submitcoa_allowed_thread_ids': ','.join(submit_threads or []),
            'telegram_coa_review_chat_id': form.submitcoa_review_chat_id.data,
            'telegram_coa_review_thread_id': review_thread,
        })
        db.session.commit()
        _sync_telegram_command_menus()
        flash('Built-in command settings saved.', 'success')
        return redirect(url_for('main.builtin_command_settings'))

    if not form.is_submitted():
        form.qa_enabled.data = _builtin_config_value('qa_enabled') == 'true'
        form.qa_private.data = _builtin_config_value('qa_private') == 'true'
        form.qa_model.data = _builtin_config_value('qa_model')
        form.qa_aliases.data = _builtin_config_value('qa_aliases')
        form.qa_minute.data = _clamp_int(_builtin_config_value('qa_minute'), 5, 1, 1000)
        form.qa_daily.data = _clamp_int(_builtin_config_value('qa_daily'), 500, 1, 1000000)
        form.tests_enabled.data = _builtin_enabled('tests')
        form.mytests_enabled.data = _builtin_enabled('mytests')
        form.status_enabled.data = _builtin_enabled('status')
        form.join_enabled.data = _builtin_enabled('join')
        form.testing_enabled.data = _builtin_enabled('testing')
        form.testing_allow_non_private.data = str(_builtin_config_value('builtin_testing_allow_non_private', 'false')).lower() == 'true'
        form.testing_allowed_chat_ids.data = _builtin_config_value('builtin_testing_allowed_chat_ids', '')
        form.testing_allowed_thread_ids.data = _builtin_config_value('builtin_testing_allowed_thread_ids', '')
        form.publicresults_enabled.data = _builtin_publicresults_enabled()
        form.publicresults_timeout_seconds.data = _clamp_int(_builtin_config_value('builtin_publicresults_timeout_seconds', '300'), 300, 10, 86400)
        form.publicresults_ephemeral.data = str(_builtin_config_value('builtin_publicresults_ephemeral', 'true')).lower() == 'true'
        form.publicresults_allow_non_private.data = str(_builtin_config_value('builtin_publicresults_allow_non_private', 'false')).lower() == 'true'
        form.publicresults_allowed_chat_ids.data = _builtin_config_value('builtin_publicresults_allowed_chat_ids', '')
        form.publicresults_allowed_thread_ids.data = _builtin_config_value('builtin_publicresults_allowed_thread_ids', '')
        form.submitcoa_enabled.data = _builtin_enabled('submitcoa')
        form.submitcoa_watch_enabled.data = str(_builtin_config_value('builtin_submitcoa_watch_enabled', 'false')).lower() == 'true'
        form.submitcoa_watch_chat_ids.data = _builtin_config_value('builtin_submitcoa_watch_chat_ids', '')
        form.submitcoa_watch_thread_ids.data = _builtin_config_value('builtin_submitcoa_watch_thread_ids', '')
        form.submitcoa_allow_non_private.data = str(_builtin_config_value('builtin_submitcoa_allow_non_private', 'false')).lower() == 'true'
        form.submitcoa_allowed_chat_ids.data = _builtin_config_value('builtin_submitcoa_allowed_chat_ids', '')
        form.submitcoa_allowed_thread_ids.data = _builtin_config_value('builtin_submitcoa_allowed_thread_ids', '')
        form.submitcoa_review_chat_id.data = _builtin_config_value('telegram_coa_review_chat_id', '')
        form.submitcoa_review_thread_id.data = _builtin_config_value('telegram_coa_review_thread_id', '')
    return render_template('admin/builtin_command_settings.html', form=form)

@main_bp.route('/admin/notification-templates', methods=['GET', 'POST'])
@login_required
@admin_required
def notification_templates():
    form = NotificationTemplateForm()
    if form.validate_on_submit():
        template = NotificationTemplate(
            name=form.name.data,
            description=form.description.data,
            email_subject=form.email_subject.data,
            email_body=form.email_body.data,
            telegram_body=form.telegram_body.data,
            discord_body=form.discord_body.data,
            root_body=form.root_body.data,
            hide_from_participant_notifications=form.hide_from_participant_notifications.data,
            is_default_password_reset=form.is_default_password_reset.data,
            is_default_registration_welcome=form.is_default_registration_welcome.data,
            is_default_payment_review=form.is_default_payment_review.data,
            is_active=form.is_active.data,
        )
        db.session.add(template)
        db.session.commit()
        flash('Notification template created.', 'success')
        return redirect(url_for('main.notification_templates'))
    templates = NotificationTemplate.query.order_by(NotificationTemplate.name).all()
    status_form = BotStatusTemplateForm()
    configs = _config_values_map()
    if not status_form.is_submitted():
        for field_name in status_form._fields:
            if field_name != 'submit':
                getattr(status_form, field_name).data = configs.get(field_name)
    return render_template('admin/notification_templates.html', form=form, status_form=status_form, templates=templates, editing_template=None)


@main_bp.route('/admin/settings/message-templates/status', methods=['POST'])
@login_required
@admin_required
def save_bot_status_templates():
    form = BotStatusTemplateForm()
    if form.validate_on_submit():
        _save_notification_config_values({
            field_name: getattr(form, field_name).data
            for field_name in form._fields
            if field_name != 'submit'
        })
        db.session.commit()
        append_notification_log('configuration: bot status templates updated')
        flash('Bot status templates saved.', 'success')
    else:
        flash('Bot status templates could not be saved.', 'danger')
    return redirect(url_for('main.notification_templates', _anchor='bot-status-templates'))


@main_bp.route('/admin/notification-templates/<int:template_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_notification_template(template_id):
    template = NotificationTemplate.query.get_or_404(template_id)
    form = NotificationTemplateForm(obj=template)
    form.submit.label.text = 'Save Changes'

    if form.validate_on_submit():
        template.name = form.name.data
        template.description = form.description.data
        template.email_subject = form.email_subject.data
        template.email_body = form.email_body.data
        template.telegram_body = form.telegram_body.data
        template.discord_body = form.discord_body.data
        template.root_body = form.root_body.data
        template.hide_from_participant_notifications = form.hide_from_participant_notifications.data
        template.is_default_password_reset = form.is_default_password_reset.data
        template.is_default_registration_welcome = form.is_default_registration_welcome.data
        template.is_default_payment_review = form.is_default_payment_review.data
        template.is_active = form.is_active.data
        db.session.commit()
        flash('Notification template updated.', 'success')
        return redirect(url_for('main.notification_templates'))

    templates = NotificationTemplate.query.order_by(NotificationTemplate.name).all()
    status_form = BotStatusTemplateForm()
    configs = _config_values_map()
    for field_name in status_form._fields:
        if field_name != 'submit':
            getattr(status_form, field_name).data = configs.get(field_name)
    return render_template('admin/notification_templates.html', form=form, status_form=status_form, templates=templates, editing_template=template)


def _render_telegram_command_templates_page(form, editing_template=None):
    templates = TelegramCommandTemplate.query.order_by(TelegramCommandTemplate.command.asc()).all()
    return render_template(
        'admin/telegram_command_templates.html',
        form=form,
        templates=templates,
        editing_template=editing_template,
        reserved_commands=sorted(TELEGRAM_RESERVED_COMMANDS),
        reserved_prefixes=list(TELEGRAM_RESERVED_PREFIXES),
    )


def _apply_command_response_media(form, template):
    """Apply command text/media; returns object keys safe to delete only after the caller commits."""
    uploaded_key = None
    file_storage = form.response_image.data
    if file_storage and getattr(file_storage, 'filename', ''):
        uploaded_key = upload_result_image(file_storage, 'bot-commands')

    obsolete_keys = []
    previous_key = template.response_image_key
    if uploaded_key:
        template.response_image_key = uploaded_key
        if previous_key and previous_key != uploaded_key:
            obsolete_keys.append(previous_key)
    elif form.remove_response_image.data:
        template.response_image_key = None
        if previous_key:
            obsolete_keys.append(previous_key)

    template.reply_text = (form.reply_text.data or '').strip()
    if not template.reply_text and not template.response_image_key:
        raise StorageUploadError('A command must have text, an image, or both.')
    return obsolete_keys


@main_bp.route('/admin/telegram-command-templates', methods=['GET', 'POST'])
@login_required
@admin_required
def telegram_command_templates():
    form = TelegramCommandTemplateForm()
    if form.validate_on_submit():
        normalized_command, validation_error = _validate_custom_telegram_command(form.command.data)
        if validation_error:
            flash(validation_error, 'danger')
            return _render_telegram_command_templates_page(form)

        option_errors = _validate_custom_telegram_command_options(form)
        if option_errors:
            for err in option_errors:
                flash(err, 'danger')
            return _render_telegram_command_templates_page(form)

        existing = TelegramCommandTemplate.query.filter_by(command=normalized_command).first()
        if existing is not None:
            flash('A command template with that command already exists.', 'danger')
            return _render_telegram_command_templates_page(form)

        rate_limit_window_seconds = int(form.rate_limit_window_seconds.data) if form.rate_limit_window_seconds.data not in (None, '') else None
        rate_limit_max_calls = int(form.rate_limit_max_calls.data) if form.rate_limit_max_calls.data not in (None, '') else None
        allowed_chat_ids = _normalize_allowed_chat_ids(form.allowed_chat_ids.data)
        allowed_thread_ids = _normalize_allowed_thread_ids(form.allowed_thread_ids.data) or []

        template = TelegramCommandTemplate(
            command=normalized_command,
            category=(form.category.data or '').strip() or None,
            description=form.description.data,
            args_policy=str(form.args_policy.data or 'any').strip().lower(),
            args_regex=(form.args_regex.data or '').strip() or None,
            args_help_text=(form.args_help_text.data or '').strip() or None,
            rate_limit_window_seconds=rate_limit_window_seconds,
            rate_limit_max_calls=rate_limit_max_calls,
            rate_limit_message=(form.rate_limit_message.data or '').strip() or None,
            allow_non_private=bool(form.allow_non_private.data),
            allowed_chat_ids=','.join(allowed_chat_ids) if allowed_chat_ids else None,
            allowed_thread_ids=','.join(allowed_thread_ids) if allowed_thread_ids else None,
            reply_text=(form.reply_text.data or '').strip(),
            allow_admin_bot_updates=bool(form.allow_admin_bot_updates.data),
            is_active=bool(form.is_active.data),
        )
        try:
            obsolete_media_keys = _apply_command_response_media(form, template)
        except (StorageConfigurationError, StorageUploadError) as exc:
            flash(str(exc), 'danger')
            return _render_telegram_command_templates_page(form)
        db.session.add(template)
        db.session.commit()
        for obsolete_key in obsolete_media_keys:
            delete_result_image(obsolete_key)
        _sync_telegram_command_menus()
        flash('Telegram command template created.', 'success')
        return redirect(url_for('main.telegram_command_templates'))

    return _render_telegram_command_templates_page(form)


@main_bp.route('/admin/telegram-command-templates/<int:template_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_telegram_command_template(template_id):
    template = TelegramCommandTemplate.query.get_or_404(template_id)
    form = TelegramCommandTemplateForm(obj=template)
    form.submit.label.text = 'Save Changes'

    if form.validate_on_submit():
        normalized_command, validation_error = _validate_custom_telegram_command(form.command.data)
        if validation_error:
            flash(validation_error, 'danger')
            return _render_telegram_command_templates_page(form, editing_template=template)

        option_errors = _validate_custom_telegram_command_options(form)
        if option_errors:
            for err in option_errors:
                flash(err, 'danger')
            return _render_telegram_command_templates_page(form, editing_template=template)

        duplicate = TelegramCommandTemplate.query.filter(
            TelegramCommandTemplate.command == normalized_command,
            TelegramCommandTemplate.id != template.id,
        ).first()
        if duplicate is not None:
            flash('A command template with that command already exists.', 'danger')
            return _render_telegram_command_templates_page(form, editing_template=template)

        rate_limit_window_seconds = int(form.rate_limit_window_seconds.data) if form.rate_limit_window_seconds.data not in (None, '') else None
        rate_limit_max_calls = int(form.rate_limit_max_calls.data) if form.rate_limit_max_calls.data not in (None, '') else None
        allowed_chat_ids = _normalize_allowed_chat_ids(form.allowed_chat_ids.data)
        allowed_thread_ids = _normalize_allowed_thread_ids(form.allowed_thread_ids.data) or []

        template.command = normalized_command
        template.category = (form.category.data or '').strip() or None
        template.description = form.description.data
        template.args_policy = str(form.args_policy.data or 'any').strip().lower()
        template.args_regex = (form.args_regex.data or '').strip() or None
        template.args_help_text = (form.args_help_text.data or '').strip() or None
        template.rate_limit_window_seconds = rate_limit_window_seconds
        template.rate_limit_max_calls = rate_limit_max_calls
        template.rate_limit_message = (form.rate_limit_message.data or '').strip() or None
        template.allow_non_private = bool(form.allow_non_private.data)
        template.allowed_chat_ids = ','.join(allowed_chat_ids) if allowed_chat_ids else None
        template.allowed_thread_ids = ','.join(allowed_thread_ids) if allowed_thread_ids else None
        try:
            obsolete_media_keys = _apply_command_response_media(form, template)
        except (StorageConfigurationError, StorageUploadError) as exc:
            flash(str(exc), 'danger')
            return _render_telegram_command_templates_page(form, editing_template=template)
        template.allow_admin_bot_updates = bool(form.allow_admin_bot_updates.data)
        template.is_active = bool(form.is_active.data)
        db.session.commit()
        for obsolete_key in obsolete_media_keys:
            delete_result_image(obsolete_key)
        _sync_telegram_command_menus()
        flash('Telegram command template updated.', 'success')
        return redirect(url_for('main.telegram_command_templates'))

    return _render_telegram_command_templates_page(form, editing_template=template)


@main_bp.route('/admin/telegram-command-templates/<int:template_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_telegram_command_template(template_id):
    template = TelegramCommandTemplate.query.get_or_404(template_id)
    db.session.delete(template)
    db.session.commit()
    _sync_telegram_command_menus()
    flash('Telegram command template deleted.', 'success')
    return redirect(url_for('main.telegram_command_templates'))


@main_bp.route('/admin/notification-config', methods=['GET', 'POST'])
@login_required
@admin_required
def notification_config():
    form = NotificationConfigForm()
    configs = {cfg.key: cfg.value for cfg in NotificationConfig.query.all()}
    existing_mailjet_api_key = str(configs.get('mailjet_api_key') or '').strip()
    existing_mailjet_secret_key = str(configs.get('mailjet_secret_key') or '').strip()

    if form.validate_on_submit():
        submitted_mailjet_api_key = (form.mailjet_api_key.data or '').strip()
        submitted_mailjet_secret_key = (form.mailjet_secret_key.data or '').strip()

        # Protect against masked placeholders being re-saved as real credentials.
        if submitted_mailjet_api_key == mask_secret(existing_mailjet_api_key):
            submitted_mailjet_api_key = existing_mailjet_api_key
        if submitted_mailjet_secret_key == mask_secret(existing_mailjet_secret_key):
            submitted_mailjet_secret_key = existing_mailjet_secret_key

        _save_notification_config_values({
            'mailjet_api_key': submitted_mailjet_api_key,
            'mailjet_secret_key': submitted_mailjet_secret_key,
            'mailjet_sender_email': form.mailjet_sender_email.data,
            'notification_debug_enabled': 'true' if form.notification_debug_enabled.data else 'false',
        })

        db.session.commit()
        append_notification_log('configuration: notification settings updated')
        flash('Notification configuration saved.', 'success')
        return redirect(url_for('main.notification_config'))

    if not form.is_submitted():
        form.mailjet_api_key.data = mask_secret(configs.get('mailjet_api_key'))
        form.mailjet_secret_key.data = mask_secret(configs.get('mailjet_secret_key'))
        form.mailjet_sender_email.data = configs.get('mailjet_sender_email')
        form.notification_debug_enabled.data = str(configs.get('notification_debug_enabled', 'false')).lower() == 'true'

    log_contents = read_notification_log()
    return render_template(
        'admin/notification_config.html',
        form=form,
        log_contents=log_contents,
    )


@main_bp.route('/admin/telegram-config', methods=['GET', 'POST'])
@login_required
@admin_required
def telegram_config():
    from .telegram_health import dashboard
    from .telegram_ownership import SETTING

    form = TelegramConfigForm()
    configs = {cfg.key: cfg.value for cfg in NotificationConfig.query.all()}
    existing_webhook_secret = str(configs.get('telegram_webhook_secret') or '').strip()
    existing_telegram_bot_token = str(configs.get('telegram_bot_token') or '').strip()

    if form.validate_on_submit():
        webhook_secret = (form.telegram_webhook_secret.data or '').strip()
        submitted_telegram_bot_token = (form.telegram_bot_token.data or '').strip()

        # Protect against masked placeholders being re-saved as real credentials.
        if submitted_telegram_bot_token == mask_secret(existing_telegram_bot_token):
            submitted_telegram_bot_token = existing_telegram_bot_token

        for key, value in {
            'telegram_outbound_suspended': 'true' if form.telegram_outbound_suspended.data else 'false',
            'telegram_global_messages_per_second': str(form.telegram_global_messages_per_second.data or 20),
            'telegram_group_messages_per_minute': str(form.telegram_group_messages_per_minute.data or 15),
            'telegram_bot_token': submitted_telegram_bot_token,
            'telegram_bot_username': form.telegram_bot_username.data,
            'telegram_webhook_url': form.telegram_webhook_url.data,
            'telegram_webhook_allowed_ips': form.telegram_webhook_allowed_ips.data,
            'telegram_status_chat_id': form.telegram_status_chat_id.data,
            'telegram_digest_enabled': 'true' if form.telegram_digest_enabled.data else 'false',
            'telegram_digest_window_minutes': str(int(form.telegram_digest_window_minutes.data or 10)),
            'telegram_status_digest_header_template': form.telegram_status_digest_header_template.data,
            'telegram_status_digest_line_template': form.telegram_status_digest_line_template.data,
            'telegram_status_digest_participants_template': form.telegram_status_digest_participants_template.data,
            'telegram_status_new_test_template': form.telegram_status_new_test_template.data,
            'telegram_status_user_no_request_template': form.telegram_status_user_no_request_template.data,
            'telegram_status_user_denied_template': form.telegram_status_user_denied_template.data,
            'telegram_status_user_results_template': form.telegram_status_user_results_template.data,
            'telegram_status_user_approved_template': form.telegram_status_user_approved_template.data,
            'telegram_status_user_pending_template': form.telegram_status_user_pending_template.data,
            'service_base_url': form.service_base_url.data,
        }.items():
            config = NotificationConfig.query.filter_by(key=key).first() or NotificationConfig(key=key)
            config.value = value or None
            db.session.add(config)

        if webhook_secret:
            config = NotificationConfig.query.filter_by(key='telegram_webhook_secret').first() or NotificationConfig(key='telegram_webhook_secret')
            config.value = webhook_secret
            db.session.add(config)
        elif not existing_webhook_secret:
            config = NotificationConfig.query.filter_by(key='telegram_webhook_secret').first() or NotificationConfig(key='telegram_webhook_secret')
            config.value = None
            db.session.add(config)

        db.session.commit()
        append_notification_log('configuration: telegram settings updated')
        flash('Telegram configuration saved.', 'success')
        return redirect(url_for('main.telegram_config'))

    if not form.is_submitted():
        form.telegram_outbound_suspended.data = str(configs.get('telegram_outbound_suspended', 'false')).lower() == 'true'
        form.telegram_global_messages_per_second.data = _clamp_int(configs.get('telegram_global_messages_per_second'), 20, 1, 20)
        form.telegram_group_messages_per_minute.data = _clamp_int(configs.get('telegram_group_messages_per_minute'), 15, 1, 15)
        form.telegram_bot_token.data = mask_secret(configs.get('telegram_bot_token'))
        form.telegram_bot_username.data = configs.get('telegram_bot_username')
        form.telegram_webhook_url.data = configs.get('telegram_webhook_url')
        form.telegram_webhook_secret.data = ''
        form.telegram_webhook_allowed_ips.data = configs.get('telegram_webhook_allowed_ips')
        form.telegram_status_chat_id.data = configs.get('telegram_status_chat_id')
        form.telegram_digest_enabled.data = str(configs.get('telegram_digest_enabled', 'false')).lower() == 'true'
        try:
            form.telegram_digest_window_minutes.data = float(configs.get('telegram_digest_window_minutes') or 10)
        except (TypeError, ValueError):
            form.telegram_digest_window_minutes.data = 10
        form.telegram_status_digest_header_template.data = configs.get('telegram_status_digest_header_template')
        form.telegram_status_digest_line_template.data = configs.get('telegram_status_digest_line_template')
        form.telegram_status_digest_participants_template.data = configs.get('telegram_status_digest_participants_template')
        form.telegram_status_new_test_template.data = configs.get('telegram_status_new_test_template')
        form.telegram_status_user_no_request_template.data = configs.get('telegram_status_user_no_request_template')
        form.telegram_status_user_denied_template.data = configs.get('telegram_status_user_denied_template')
        form.telegram_status_user_results_template.data = configs.get('telegram_status_user_results_template')
        form.telegram_status_user_approved_template.data = configs.get('telegram_status_user_approved_template')
        form.telegram_status_user_pending_template.data = configs.get('telegram_status_user_pending_template')
        form.service_base_url.data = configs.get('service_base_url')

    return render_template(
        'admin/telegram_config.html',
        form=form,
        webhook_secret_mask=mask_secret(existing_webhook_secret),
        effective_telegram_webhook_url=_resolve_telegram_webhook_url(configs),
        telegram_health=dashboard(existing_telegram_bot_token, configs.get(SETTING)),
    )


@main_bp.route('/admin/telegram-config/webhook/register', methods=['POST'])
@login_required
@admin_required
def register_telegram_webhook_action():
    from .telegram_ownership import SETTING, owned_webhook_url

    configs = _config_values_map()
    bot_token = str(configs.get('telegram_bot_token') or '').strip()
    if not bot_token:
        flash('Telegram bot token is required before webhook registration.', 'danger')
        return redirect(url_for('main.telegram_config'))

    webhook_url = _resolve_telegram_webhook_url(configs)
    if not webhook_url.lower().startswith('https://'):
        flash('Webhook URL must use https:// for Telegram to accept it.', 'danger')
        return redirect(url_for('main.telegram_config'))

    secret = str(configs.get('telegram_webhook_secret') or '').strip() or None
    if not secret:
        flash('Set a Telegram webhook secret before registration.', 'danger')
        return redirect(url_for('main.telegram_config'))
    if re.fullmatch(r'[A-Za-z0-9_-]{1,256}', secret) is None:
        flash('Telegram webhook secret may contain only letters, numbers, underscores, and hyphens.', 'danger')
        return redirect(url_for('main.telegram_config'))
    owned_url = owned_webhook_url(webhook_url, secrets.token_hex(16)) if not current_app.testing else webhook_url
    ok, response = register_telegram_webhook(owned_url, secret_token=secret, drop_pending_updates=False)
    description = str((response or {}).get('description') or '')
    if ok:
        if not current_app.testing:
            _save_notification_config_values({SETTING: owned_url})
            db.session.commit()
        append_notification_log(f'telegram: webhook registered url={webhook_url}')
        menu_results = _sync_telegram_command_menus()
        failed_scopes = [scope for scope, menu_ok, _ in menu_results if not menu_ok]
        if failed_scopes:
            flash('Telegram webhook registered, but command menus could not be synchronized. Check the notification log.', 'warning')
        else:
            flash('Telegram webhook and command menus registered successfully.', 'success')
    else:
        append_notification_log(f'telegram: webhook registration failed url={webhook_url} detail={description}')
        if (response or {}).get('error') == 'credentials_invalid':
            flash('Telegram webhook registration failed: bot token appears invalid. Re-enter the full token from BotFather and save configuration, then retry.', 'danger')
        else:
            flash(f'Telegram webhook registration failed: {description or "Unknown error"}', 'danger')
    return redirect(url_for('main.telegram_config'))


@main_bp.route('/admin/telegram-config/webhook/unregister', methods=['POST'])
@login_required
@admin_required
def unregister_telegram_webhook_action():
    from .telegram_ownership import SETTING

    configs = _config_values_map()
    bot_token = str(configs.get('telegram_bot_token') or '').strip()
    if not bot_token:
        flash('Telegram bot token is required before webhook removal.', 'danger')
        return redirect(url_for('main.telegram_config'))

    ok, response = unregister_telegram_webhook(drop_pending_updates=False)
    description = str((response or {}).get('description') or '')
    if ok:
        _save_notification_config_values({SETTING: None})
        db.session.commit()
        append_notification_log('telegram: webhook unregistered')
        flash('Telegram webhook unregistered successfully.', 'success')
    else:
        append_notification_log(f'telegram: webhook unregister failed detail={description}')
        flash(f'Telegram webhook removal failed: {description or "Unknown error"}', 'danger')
    return redirect(url_for('main.telegram_config'))


@main_bp.post('/admin/telegram-config/webhook/status')
@login_required
@admin_required
def telegram_webhook_status():
    from .notifications import _telegram_api_post
    from .telegram_client import TelegramFailure
    from .telegram_health import measure
    from .telegram_ownership import SETTING, record_webhook_observation

    configs = _config_values_map()
    ok, info = _telegram_api_post('getMe', {}, settings=configs, read_only_diagnostic=True)
    if ok:
        ok, info = _telegram_api_post('getWebhookInfo', {}, settings=configs, read_only_diagnostic=True)
    if not ok:
        flash(f'Telegram webhook could not be checked ({info.get("error", "provider_rejected")}).', 'warning')
    else:
        webhook = info.get('result') or {}
        pending = webhook.get('pending_update_count', 0)
        token = str(configs.get('telegram_bot_token') or '').strip()
        owner = configs.get(SETTING)
        matched = bool(owner and owner == webhook.get('url'))
        try:
            record_webhook_observation(token, owner, matched)
        except TelegramFailure as exc:
            current_app.logger.warning('Telegram ownership observation could not be recorded: %s', exc.code)
        if not matched:
            measure(token, 'webhook_owner_unverified')
        if not webhook.get('url'):
            flash('Telegram webhook is not registered.', 'warning')
        elif not matched:
            flash('Telegram reports a webhook owned by a different or unverified deployment.', 'danger')
        else:
            flash(f'Telegram webhook is registered to this deployment. Provider backlog: {pending}.', 'success')
    return redirect(url_for('main.telegram_config'))


@main_bp.route('/admin/payment-options', methods=['GET', 'POST'])
@login_required
@admin_required
def payment_options():
    form = PaymentOptionForm()
    if form.validate_on_submit():
        input_errors = _validate_payment_option_input(
            form.method_type.data,
            form.account_handle.data,
            form.wallet_address.data,
            form.qr_payload_override.data,
        )
        if input_errors:
            for err in input_errors:
                flash(err, 'danger')
            options = PaymentOption.query.order_by(PaymentOption.is_active.desc(), PaymentOption.label.asc(), PaymentOption.recipient_name.asc()).all()
            option_contexts = [_build_payment_option_context(option) for option in options]
            return render_template('admin/payment_options.html', form=form, options=options, option_contexts=option_contexts, matrix_rows=_payment_method_matrix_rows())

        option = PaymentOption(
            label=form.label.data,
            method_type=form.method_type.data,
            recipient_name=form.recipient_name.data or None,
            account_handle=form.account_handle.data or None,
            wallet_address=form.wallet_address.data or None,
            network=form.network.data or None,
            details=form.details.data or None,
            qr_payload_override=form.qr_payload_override.data or None,
            is_active=bool(form.is_active.data),
            proof_image_enabled=bool(form.proof_image_enabled.data),
            proof_transaction_enabled=bool(form.proof_transaction_enabled.data),
            proof_requirement=form.proof_requirement.data,
        )
        db.session.add(option)
        db.session.commit()
        flash('Payment option saved.', 'success')
        return redirect(url_for('main.payment_options'))

    options = PaymentOption.query.order_by(PaymentOption.is_active.desc(), PaymentOption.label.asc(), PaymentOption.recipient_name.asc()).all()
    option_contexts = [_build_payment_option_context(option) for option in options]
    return render_template(
        'admin/payment_options.html',
        form=form,
        options=options,
        option_contexts=option_contexts,
        matrix_rows=_payment_method_matrix_rows(),
    )


@main_bp.route('/admin/payment-options/<int:option_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_payment_option(option_id):
    option = PaymentOption.query.get_or_404(option_id)
    form = PaymentOptionForm(obj=option)
    form.submit.label.text = 'Save Changes'

    if form.validate_on_submit():
        input_errors = _validate_payment_option_input(
            form.method_type.data,
            form.account_handle.data,
            form.wallet_address.data,
            form.qr_payload_override.data,
        )
        if input_errors:
            for err in input_errors:
                flash(err, 'danger')
            return render_template('admin/edit_payment_option.html', form=form, option=option, matrix_rows=_payment_method_matrix_rows(), option_context=_build_payment_option_context(option))

        option.label = form.label.data
        option.method_type = form.method_type.data
        option.recipient_name = form.recipient_name.data or None
        option.account_handle = form.account_handle.data or None
        option.wallet_address = form.wallet_address.data or None
        option.network = form.network.data or None
        option.details = form.details.data or None
        option.qr_payload_override = form.qr_payload_override.data or None
        option.proof_image_enabled = bool(form.proof_image_enabled.data)
        option.proof_transaction_enabled = bool(form.proof_transaction_enabled.data)
        option.proof_requirement = form.proof_requirement.data
        option.is_active = bool(form.is_active.data)
        db.session.commit()
        flash('Payment option updated.', 'success')
        return redirect(url_for('main.payment_options'))

    return render_template(
        'admin/edit_payment_option.html',
        form=form,
        option=option,
        matrix_rows=_payment_method_matrix_rows(),
        option_context=_build_payment_option_context(option),
    )


@main_bp.route('/admin/payment-options/<int:option_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_payment_option(option_id):
    option = PaymentOption.query.get_or_404(option_id)

    assigned_test_count = GroupTest.query.join(GroupTest.payment_options).filter(PaymentOption.id == option.id).count()
    participant_pref_count = Participation.query.filter_by(preferred_payment_option_id=option.id).count()

    if assigned_test_count > 0 or participant_pref_count > 0:
        option.is_active = False
        db.session.commit()
        flash(
            f'Payment option "{option.display_title()}" is in use and cannot be deleted. It was set inactive instead.',
            'warning',
        )
        return redirect(url_for('main.payment_options'))

    title = option.display_title()
    db.session.delete(option)
    db.session.commit()
    flash(f'Payment option "{title}" was deleted.', 'success')
    return redirect(url_for('main.payment_options'))


@main_bp.route('/admin/payment-options/<int:option_id>/toggle', methods=['POST'])
@login_required
@admin_required
def toggle_payment_option(option_id):
    option = PaymentOption.query.get_or_404(option_id)
    option.is_active = not option.is_active
    db.session.commit()
    flash(f'Payment option "{option.display_title()}" updated.', 'success')
    return redirect(url_for('main.payment_options'))


@main_bp.route('/admin/tags')
@login_required
@admin_required
def tags():
    all_tags = Tag.query.order_by(Tag.name.asc()).all()
    usage = _tag_usage([tag.id for tag in all_tags])

    published_ids = set(db.session.scalars(
        db.select(public_result_tags.c.tag_id).join(PublicResult).filter_by(publication_status='published').distinct()
    ))
    link_config = _config_values_map()

    def as_row(tag):
        return {
            'tag': tag,
            'tests': usage[tag.id]['tests'],
            'results': usage[tag.id]['results'],
            'results_url': public_url('main.tag_results', config=link_config, tag_id=tag.id)
                           if tag.id in published_ids else None,
            'total': usage[tag.id]['tests'] + usage[tag.id]['results'],
            'merged_into': _resolve_tag(tag) if tag.merged_into_id else None,
        }

    live = [tag for tag in all_tags if tag.is_active and tag.merged_into_id is None]
    retired = [tag for tag in all_tags if not tag.is_active or tag.merged_into_id is not None]
    rows = [as_row(tag) for tag in live]
    # Unused tags first: that set is safe to act on without any consequences, so it
    # is where a cleanup pass on an existing deployment starts.
    rows.sort(key=lambda row: (1 if row['total'] else 0, -row['total'], row['tag'].name.lower()))
    retired_rows = sorted(
        (as_row(tag) for tag in retired),
        key=lambda row: (not row['tag'].is_alias, row['tag'].name.lower()),
    )

    # The merge picker is driven by query params so a row's "Merge" link, a rename
    # clash, and a duplicate suggestion can all pre-fill it without any scripting.
    merge_source_id = request.args.get('merge_source', type=int)
    merge_target_id = request.args.get('merge_target', type=int)
    merge_source = next((tag for tag in all_tags if tag.id == merge_source_id), None)
    merge_options = [
        {'id': tag.id, 'name': tag.name}
        for tag in live
        if merge_source is None or tag.id != merge_source.id
    ]

    # Suggest which way round each merge goes: keep the better-used spelling and
    # absorb the weaker one into it, alphabetical only when usage ties.
    duplicate_pairs = []
    for pair in _duplicate_tag_pairs(live):
        left, right = pair['left'], pair['right']
        left_total = usage[left.id]['tests'] + usage[left.id]['results']
        right_total = usage[right.id]['tests'] + usage[right.id]['results']
        if left_total < right_total or (left_total == right_total and left.name.lower() > right.name.lower()):
            source, target = left, right
        else:
            source, target = right, left
        duplicate_pairs.append({'source': source, 'target': target, 'distance': pair['distance']})

    return render_template(
        'admin/tags.html',
        tag_rows=rows,
        retired_rows=retired_rows,
        duplicate_pairs=duplicate_pairs,
        unused_count=sum(1 for row in rows if not row['total']),
        merge_source=merge_source,
        merge_counts=usage,
        merge_options=merge_options,
        merge_target_id=merge_target_id,
    )


@main_bp.route('/admin/tags/<int:tag_id>/rename', methods=['POST'])
@login_required
@admin_required
def rename_tag(tag_id):
    tag = Tag.query.get_or_404(tag_id)
    new_name = (request.form.get('name') or '').strip()

    if not new_name:
        flash('A tag needs a name.', 'danger')
        return redirect(url_for('main.tags'))
    if len(new_name) > 120:
        flash('Tag names are limited to 120 characters.', 'danger')
        return redirect(url_for('main.tags'))

    normalized = new_name.lower()
    clash = Tag.query.filter(
        Tag.normalized_name == normalized,
        Tag.id != tag.id,
    ).first()
    if clash is not None:
        clash = _resolve_tag(clash)
        if clash.id == tag.id:
            # The other spelling already forwards here, so renaming onto it would
            # reclaim a spelling that was deliberately merged away.
            flash(
                f'"{new_name}" was merged into this tag. Re-tag those records with '
                f'"{tag.name}" instead of reusing the old spelling.',
                'danger',
            )
            return redirect(url_for('main.tags'))
        # normalized_name is unique, so this rename would become a merge. Offer the
        # merge preselected rather than making the admin find both tags again.
        flash(
            f'A tag named "{clash.name}" already exists. Use Merge to move these tags instead.',
            'danger',
        )
        return redirect(url_for('main.tags', merge_source=tag.id, merge_target=clash.id))
    if new_name == tag.name:
        flash('That tag already has this name.', 'info')
        return redirect(url_for('main.tags'))

    tag.name = new_name
    # Both columns are unique and the create path looks up by normalized_name only,
    # so they have to move together or they desynchronise.
    tag.normalized_name = normalized
    db.session.commit()
    flash(
        f'Tag renamed to "{new_name}". Tags drive dashboard grouping and sorting, '
        'so tests may appear in different sections.',
        'success',
    )
    return redirect(url_for('main.tags'))


@main_bp.route('/admin/tags/<int:tag_id>/merge', methods=['POST'])
@login_required
@admin_required
def merge_tag(tag_id):
    source = Tag.query.get_or_404(tag_id)
    target_id = request.form.get('into_tag_id', type=int)
    # Resolve first so a merge can never be aimed at a tag that was itself merged away.
    target = _resolve_tag(Tag.query.get(target_id)) if target_id else None

    if target is None:
        flash('Choose the tag to merge into.', 'danger')
        return redirect(url_for('main.tags'))
    if target.id == source.id:
        flash('A tag cannot be merged into itself.', 'danger')
        return redirect(url_for('main.tags'))

    source_name = source.name
    target_name = target.name
    try:
        moved = _merge_tag_links(source.id, target.id)
        # The row survives as a forward pointer: public-results tag pages and bot
        # callbacks address tags by id, and someone re-typing this spelling should
        # land on the surviving tag rather than recreating the duplicate.
        source.is_active = False
        source.merged_into_id = target.id
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash('The tags changed while you were merging them. Reload and try again.', 'danger')
        return redirect(url_for('main.tags'))

    # Tag links are reached through relationships declared on the other side only, so
    # anything already loaded in this session has to be re-read.
    db.session.expire_all()
    flash(
        f'Merged "{source_name}" into "{target_name}" '
        f'({moved["tests"]} group tests, {moved["results"]} public results updated).',
        'success',
    )
    return redirect(url_for('main.tags'))


@main_bp.route('/admin/tags/<int:tag_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_tag(tag_id):
    tag = Tag.query.get_or_404(tag_id)
    counts = _tag_usage([tag.id])[tag.id]

    if counts['tests'] or counts['results']:
        # Deleting would silently untag live records; renaming or merging keeps them tagged.
        flash(
            f'"{tag.name}" is attached to {counts["tests"]} group tests and '
            f'{counts["results"]} public results. Rename it, or merge it into another '
            'tag, instead of deleting it.',
            'danger',
        )
        return redirect(url_for('main.tags'))

    alias_count = Tag.query.filter_by(merged_into_id=tag.id).count()
    if alias_count:
        # Old spellings still forward here, so removing the row would orphan them.
        flash(
            f'{alias_count} merged spelling{"" if alias_count == 1 else "s"} still point at '
            f'"{tag.name}". Merge this tag into another one first.',
            'danger',
        )
        return redirect(url_for('main.tags'))

    name = tag.name
    db.session.delete(tag)
    db.session.commit()
    db.session.expire_all()
    flash(f'Deleted unused tag "{name}".', 'success')
    return redirect(url_for('main.tags'))


@main_bp.route('/admin/tags/<int:tag_id>/toggle-active', methods=['POST'])
@login_required
@admin_required
def toggle_tag_active(tag_id):
    tag = Tag.query.get_or_404(tag_id)

    if tag.merged_into_id is not None:
        flash(
            f'"{tag.name}" was merged into "{_resolve_tag(tag).name}", so it cannot be '
            'reactivated. Edit the tag it merged into instead.',
            'danger',
        )
        return redirect(url_for('main.tags'))

    tag.is_active = not tag.is_active
    db.session.commit()
    if tag.is_active:
        flash(f'Tag "{tag.name}" is back in the tag picker and available for new tagging.', 'success')
    else:
        flash(
            f'Tag "{tag.name}" is retired from the tag picker. Existing tagged records '
            'and public tag pages are unchanged.',
            'success',
        )
    return redirect(url_for('main.tags'))


@main_bp.route('/admin/tags/<int:tag_id>/toggle-bots', methods=['POST'])
@login_required
@admin_required
def toggle_tag_bots_visibility(tag_id):
    tag = Tag.query.get_or_404(tag_id)

    if tag.merged_into_id is not None:
        survivor = _resolve_tag(tag)
        flash(
            f'"{tag.name}" was merged into "{survivor.name}" and is not shown in the bot '
            'menus on its own. Change the menu setting on that tag instead.',
            'danger',
        )
        return redirect(url_for('main.tags'))

    tag.hidden_from_bots = not tag.hidden_from_bots
    db.session.commit()
    if tag.hidden_from_bots:
        flash(
            f'Tag "{tag.name}" is hidden from the Telegram and Discord public-results '
            'menus. Its published results are still live at their direct links and in '
            'the Public Results list.',
            'success',
        )
    else:
        flash(f'Tag "{tag.name}" is back in the bot menus.', 'success')
    return redirect(url_for('main.tags'))


@main_bp.route('/admin/storage-config', methods=['GET', 'POST'])
@login_required
@admin_required
def storage_config():
    form = StorageConfigForm()
    configs = _config_values_map()
    from .managed_integrations import managed_integration_value
    managed_storage_keys = set()
    for key in _STORAGE_CONFIG_KEYS:
        configured, value = managed_integration_value(key)
        if configured:
            managed_storage_keys.add(key)
            configs[key] = value
            field = form[key]
            field_value = value
            if key in {'storage_enabled', 'storage_make_public', 'storage_force_path_style'}:
                field_value = value.lower() in {'true', '1', 'yes', 'on'}
            elif key in {'storage_signed_url_ttl_seconds', 'storage_max_upload_size_mb'}:
                try:
                    field_value = float(value)
                except (ValueError, TypeError):
                    field_value = 60 if key == 'storage_signed_url_ttl_seconds' else 8
            elif key == 'storage_secret_access_key':
                field_value = ''
            field.process(formdata=None, data=field_value)
            field.render_kw = {**(field.render_kw or {}), 'disabled': True}

    existing_secret = str(configs.get('storage_secret_access_key') or '').strip()

    if form.validate_on_submit():
        enabled = bool(form.storage_enabled.data)
        provider = (form.storage_provider.data or 'aws').strip().lower()
        bucket = (form.storage_bucket.data or '').strip()
        access_key_id = (form.storage_access_key_id.data or '').strip()
        secret_access_key = (form.storage_secret_access_key.data or '').strip()
        region = (form.storage_region.data or '').strip()

        errors = []
        if enabled:
            if provider not in {'aws', 'do'}:
                errors.append('Provider must be AWS S3 or DigitalOcean Spaces.')
            if not bucket:
                errors.append('Bucket / Space name is required when storage is enabled.')
            if not region:
                errors.append('Region is required when storage is enabled.')
            if not access_key_id:
                errors.append('Access Key ID is required when storage is enabled.')
            if not secret_access_key and not existing_secret:
                errors.append('Secret Access Key is required when storage is enabled.')

        if errors:
            for err in errors:
                flash(err, 'danger')
        else:
            updates = {
                'storage_enabled': 'true' if enabled else 'false',
                'storage_provider': provider,
                'storage_bucket': bucket or None,
                'storage_region': region or None,
                'storage_endpoint_url': (form.storage_endpoint_url.data or '').strip() or None,
                'storage_access_key_id': access_key_id or None,
                'storage_path_prefix': (form.storage_path_prefix.data or 'result-images').strip() or 'result-images',
                'storage_public_base_url': (form.storage_public_base_url.data or '').strip() or None,
                'storage_make_public': 'true' if form.storage_make_public.data else 'false',
                'storage_force_path_style': 'true' if form.storage_force_path_style.data else 'false',
                'storage_signed_url_ttl_seconds': str(int(form.storage_signed_url_ttl_seconds.data or 60)),
                'storage_max_upload_size_mb': str(form.storage_max_upload_size_mb.data or 8),
                'storage_allowed_formats': (form.storage_allowed_formats.data or 'JPEG,PNG,WEBP,GIF,PDF').strip(),
            }
            for key, value in updates.items():
                if key not in managed_storage_keys:
                    _save_config_value(key, value)

            if secret_access_key and 'storage_secret_access_key' not in managed_storage_keys:
                _save_config_value('storage_secret_access_key', secret_access_key)

            db.session.commit()
            flash('Storage configuration saved.', 'success')
            return redirect(url_for('main.storage_config'))

    if not form.is_submitted():
        form.storage_enabled.data = str(configs.get('storage_enabled', 'false')).lower() in {'true', '1', 'yes', 'on'}
        form.storage_provider.data = (configs.get('storage_provider') or 'aws').lower()
        form.storage_bucket.data = configs.get('storage_bucket')
        form.storage_region.data = configs.get('storage_region')
        form.storage_endpoint_url.data = configs.get('storage_endpoint_url')
        form.storage_access_key_id.data = configs.get('storage_access_key_id')
        form.storage_secret_access_key.data = ''
        form.storage_path_prefix.data = configs.get('storage_path_prefix') or 'result-images'
        form.storage_public_base_url.data = configs.get('storage_public_base_url')
        form.storage_make_public.data = str(configs.get('storage_make_public', 'false')).lower() in {'true', '1', 'yes', 'on'}
        form.storage_force_path_style.data = str(configs.get('storage_force_path_style', 'false')).lower() in {'true', '1', 'yes', 'on'}
        try:
            form.storage_signed_url_ttl_seconds.data = float(configs.get('storage_signed_url_ttl_seconds') or 60)
        except (TypeError, ValueError):
            form.storage_signed_url_ttl_seconds.data = 60
        try:
            form.storage_max_upload_size_mb.data = float(configs.get('storage_max_upload_size_mb') or 8)
        except (TypeError, ValueError):
            form.storage_max_upload_size_mb.data = 8
        form.storage_allowed_formats.data = configs.get('storage_allowed_formats') or 'JPEG,PNG,WEBP,GIF,PDF'

    secret_mask = mask_secret(existing_secret)
    effective_settings = get_storage_settings()
    return render_template(
        'admin/storage_config.html',
        form=form,
        secret_mask=secret_mask,
        storage_enabled=effective_settings.get('enabled', False),
        managed_storage_keys=sorted(managed_storage_keys),
    )


@main_bp.route('/admin/users', methods=['GET', 'POST'])
@login_required
@admin_required
def manage_users():
    """Admin page to view all users."""
    users = User.query.order_by(User.created_at.desc()).all()
    watermark_input = request.form.get('watermark', '').strip()
    watermark_matches = None
    watermark_error = None
    if request.method == 'POST':
        if len(watermark_input) > 200:
            watermark_error = 'Enter a viewer code or watermark up to 200 characters.'
        else:
            try:
                watermark_matches = lookup_watermark_viewers(watermark_input, users)
            except ValueError as exc:
                watermark_error = str(exc)
    support_user = User.query.filter_by(system_account_key='control_plane_support').first()
    support_status = None
    if support_user is not None:
        if support_user.support_access_active:
            support_status = 'enabled'
        elif support_user.support_state == 'enabled' and support_user.support_expires_at is not None:
            support_status = 'expired'
        else:
            support_status = 'disabled'
    return private_response(render_template(
        'admin/manage_users.html', users=users, support_user=support_user, support_status=support_status,
        watermark_input=watermark_input[:200], watermark_matches=watermark_matches, watermark_error=watermark_error,
    ))


@main_bp.route('/admin/users/merge', methods=['GET', 'POST'])
@login_required
@admin_required
def merge_users():
    users = User.query.filter(User.system_account_key.is_(None)).order_by(User.username).all()
    primary = db.session.get(User, request.values.get('primary_id', type=int)) if request.values.get('primary_id', type=int) else None
    duplicate = db.session.get(User, request.values.get('duplicate_id', type=int)) if request.values.get('duplicate_id', type=int) else None
    plan = None
    try:
        if primary and duplicate:
            if request.method == 'POST':
                account_merge.merge(primary, duplicate, current_user.id, request.form)
                db.session.commit()
                flash('Accounts merged. Existing sessions were signed out; use the primary account to sign in again.', 'success')
                return redirect(url_for('main.manage_users'))
            plan = account_merge.preview(primary, duplicate, current_user.id)
        elif request.method == 'POST':
            raise account_merge.MergeError('Choose a primary account and a duplicate account.')
    except (account_merge.MergeError, IntegrityError, StaleDataError) as error:
        db.session.rollback()
        message = str(error) if isinstance(error, account_merge.MergeError) else 'A related record changed. Reload the preview and try again.'
        flash(message, 'warning')
    return render_template('admin/merge_users.html', users=users, primary=primary, duplicate=duplicate, plan=plan)


@main_bp.route('/admin/managed-support/request', methods=['POST'])
@login_required
@admin_required
def request_managed_support():
    """Ask the private control plane to make temporary support access available."""
    reason = str(request.form.get('reason') or '').strip()
    if len(reason) < 8 or len(reason) > 500:
        flash('Support access requires a reason between 8 and 500 characters.', 'danger')
        return redirect(url_for('main.manage_users'))
    consent_reference = f'support-request:{current_user.id}:{secrets.token_urlsafe(16)}'
    result = report_instance_event('support_access_requested', {
        'reason': reason,
        'consent_reference': consent_reference,
    })
    if result is False:
        flash('Support access request could not be delivered. Contact the service operator.', 'danger')
    else:
        flash('Support access request sent to the service operator.', 'success')
    return redirect(url_for('main.manage_users'))


@main_bp.route('/admin/managed-support/emergency-disable', methods=['POST'])
@login_required
@admin_required
def emergency_disable_managed_support():
    """Immediately disable the reserved support account and notify the control plane."""
    support_user = User.query.filter_by(system_account_key='control_plane_support').first()
    if support_user is not None:
        support_user.is_active = False
        support_user.support_state = 'disabled'
        support_user.support_expires_at = None
        support_user.session_epoch += 1
        db.session.commit()
    result = report_instance_event('support_emergency_disabled', {
        'requested_by_user_id': current_user.id,
        'requested_by_username': current_user.username,
        'support_account_disabled': support_user is not None,
    })
    if result is False:
        flash('Support access was disabled locally, but the control plane notification failed.', 'warning')
    else:
        flash('Support access was disabled and the control plane was notified.', 'success')
    return redirect(url_for('main.manage_users'))


@main_bp.route('/admin/users/new', methods=['GET', 'POST'])
@login_required
@admin_required
def create_user():
    """Admin creates a new user."""
    form = UserForm()
    _apply_available_channels(form)
    if form.validate_on_submit():
        if is_reserved_identity(form.username.data, form.email.data):
            flash('That username or email is reserved.', 'danger')
            return render_template('admin/create_user.html', form=form)
        if User.query.filter_by(username=form.username.data).first():
            flash('Username already exists.', 'danger')
            return render_template('admin/create_user.html', form=form)
        if User.query.filter_by(email=form.email.data).first():
            flash('Email already exists.', 'danger')
            return render_template('admin/create_user.html', form=form)

        user = User(
            username=form.username.data,
            email=form.email.data,
            tg_username=form.tg_username.data,
            discord_username=form.discord_username.data,
            is_admin=form.is_admin.data,
            is_active=form.is_active.data,
            receive_group_test_notifications=form.receive_group_test_notifications.data,
            notification_channel=form.notification_channel.data or 'email',
            digest_frequency=(form.digest_frequency.data or 'off').strip().lower(),
            digest_hourly_minute_utc=_clamp_int(form.digest_hourly_minute_utc.data, 0, 0, 59),
            digest_daily_hour_utc=_clamp_int(form.digest_daily_hour_utc.data, 9, 0, 23),
        )
        if form.password.data:
            user.set_password(form.password.data)
        else:
            import secrets
            temp_pass = secrets.token_urlsafe(12)
            user.set_password(temp_pass)
            flash('A temporary password was generated for the new user. Share it securely through a trusted channel.', 'warning')

        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('An account already uses one of those usernames or that email. Please review your details.', 'warning')
            return render_template('admin/create_user.html', form=form)
        flash(f'User "{user.username}" created successfully.', 'success')
        return redirect(url_for('main.manage_users'))

    return render_template('admin/create_user.html', form=form)


@main_bp.route('/admin/users/<int:user_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_user(user_id):
    """Admin edits an existing user."""
    user = User.query.get_or_404(user_id)
    if user.is_reserved_support_account:
        flash('This is a managed support account and cannot be edited here.', 'danger')
        return redirect(url_for('main.manage_users'))
    form = UserForm(obj=user)
    form.identity_user_id = user.id
    _apply_available_channels(form, current=user.notification_channel)
    form.password.validators = [Optional(), Length(min=6)]

    if form.validate_on_submit():
        if is_reserved_identity(form.username.data, form.email.data):
            flash('That username or email is reserved.', 'danger')
            return render_template('admin/edit_user.html', form=form, user=user)

        existing_username = User.query.filter(User.username == form.username.data, User.id != user_id).first()
        existing_email = User.query.filter(User.email == form.email.data, User.id != user_id).first()

        if existing_username:
            flash('Username already taken.', 'danger')
            return render_template('admin/edit_user.html', form=form, user=user)
        if existing_email:
            flash('Email already taken.', 'danger')
            return render_template('admin/edit_user.html', form=form, user=user)

        user.username = form.username.data
        user.email = form.email.data
        user.tg_username = form.tg_username.data
        user.discord_username = form.discord_username.data
        user.is_admin = form.is_admin.data
        deactivating = user.is_active and not form.is_active.data
        if deactivating and user.id == current_user.id:
            flash('You cannot deactivate your own account.', 'danger')
            return render_template('admin/edit_user.html', form=form, user=user)
        user.is_active = form.is_active.data
        if deactivating:
            # Revoking access must also terminate every live web session.
            user.session_epoch += 1
        user.receive_group_test_notifications = form.receive_group_test_notifications.data
        user.notification_channel = form.notification_channel.data or 'email'
        clear_setup(user)
        user.digest_frequency = (form.digest_frequency.data or 'off').strip().lower()
        user.digest_hourly_minute_utc = _clamp_int(form.digest_hourly_minute_utc.data, 0, 0, 59)
        user.digest_daily_hour_utc = _clamp_int(form.digest_daily_hour_utc.data, 9, 0, 23)

        if form.password.data:
            user.set_password(form.password.data)
            flash('Password updated.', 'success')

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('An account already uses one of those usernames or that email. Please review your details.', 'warning')
            return render_template('admin/edit_user.html', form=form, user=user)
        flash(f'User "{user.username}" updated.', 'success')
        return redirect(url_for('main.manage_users'))

    return render_template('admin/edit_user.html', form=form, user=user)


@main_bp.route('/admin/users/<int:user_id>/toggle-active', methods=['POST'])
@login_required
@admin_required
def toggle_user_active(user_id):
    """Quick toggle active/inactive."""
    user = User.query.get_or_404(user_id)
    if user.is_reserved_support_account:
        flash('This is a managed support account and cannot be edited here.', 'danger')
        return redirect(url_for('main.manage_users'))
    if user.id == current_user.id and user.is_active:
        flash('You cannot deactivate your own account.', 'danger')
        return redirect(url_for('main.manage_users'))
    user.is_active = not user.is_active
    if not user.is_active:
        # Revoking access must also terminate every live web session.
        user.session_epoch += 1
    db.session.commit()
    status = "activated" if user.is_active else "deactivated"
    flash(f'User "{user.username}" {status}.', 'success')
    return redirect(url_for('main.manage_users'))


@main_bp.route('/admin/set-results/<int:test_id>', methods=['POST'])
@login_required
@admin_required
def set_results_link(test_id):
    """Quick update for results link when closing test."""
    test = GroupTest.query.get_or_404(test_id)
    previous_status = test.status
    link = request.form.get('results_link', '').strip()
    if link and safe_http_url(link) is None:
        flash('Results link must be a full http:// or https:// URL.', 'danger')
        return redirect(url_for('main.test_detail', test_id=test_id))
    was_unlocked = not test.costs_locked
    cost_policy.ensure_snapshot(test)
    test.results_link = link if link else None
    if test.status != 'closed':
        test.status = 'closed'
    if not test.results_image_key:
        files = active_attachments(test)
        test.results_image_key = files[0].storage_key if files else None
    if (test.results_link or test.results_image_key) and not test.results_posted_at:
        test.results_posted_at = datetime.utcnow()

    if was_unlocked:
        cost_policy.freeze(test, current_user.id)
    _queue_status_update(test, previous_status)
    db.session.commit()
    flash('Results link updated and test marked closed (if needed). Visible only to approved members.', 'success')
    return redirect(url_for('main.test_detail', test_id=test_id))


@main_bp.route('/admin/delete-test/<int:test_id>', methods=['POST'])
@login_required
@admin_required
def delete_test(test_id):
    test = GroupTest.query.get_or_404(test_id)
    title = test.title
    queue_target_file_deletions(test)
    db.session.delete(test)
    db.session.commit()
    flash(f'Group test "{title}" was deleted.', 'warning')
    return redirect(url_for('main.dashboard'))


@main_bp.route('/admin/public-results', methods=['GET', 'POST'])
@login_required
@admin_required
def manage_public_results():
    form = PublicResultForm()
    if form.validate_on_submit():
        item_results = parse_item_results(
            request.form.getlist('result_item_name'),
            request.form.getlist('result_item_value'),
        )
        uploaded_image_key = None
        upload_file = request.files.get('results_image')
        result_link = (form.results_link.data or '').strip()
        if not result_link and not (upload_file and upload_file.filename):
            flash('Provide a results link or upload an image/PDF.', 'danger')
            public_results = PublicResult.query.filter(PublicResult.outside_telegram_editor()).order_by(PublicResult.posted_at.desc()).all()
            return render_template(
                'admin/public_results.html',
                form=form,
                public_results=public_results,
                tag_suggestions=get_all_tag_names(),
                storage_settings=get_storage_settings(),
            )
        if upload_file and upload_file.filename:
            try:
                uploaded_image_key = upload_result_image(upload_file, 'public-results')
            except (StorageConfigurationError, StorageUploadError) as exc:
                flash(str(exc), 'danger')
                public_results = PublicResult.query.filter(PublicResult.outside_telegram_editor()).order_by(PublicResult.posted_at.desc()).all()
                return render_template(
                    'admin/public_results.html',
                    form=form,
                    public_results=public_results,
                    tag_suggestions=get_all_tag_names(),
                    storage_settings=get_storage_settings(),
                )

        result = PublicResult(
            title=form.title.data,
            summary=form.summary.data,
            results_link=result_link or None,
            results_image_key=uploaded_image_key,
            item_results=item_results,
            created_by=current_user.id,
        )
        db.session.add(result)
        db.session.flush()
        if uploaded_image_key:
            add_attachment(result, uploaded_image_key, upload_file.filename, current_user.id)
        apply_tags_to_record(result, form.tag_text.data)
        db.session.commit()
        if uploaded_image_key:
            _queue_uploaded_result_analysis(result, current_user.id)
        flash('Public result created.', 'success')
        return redirect(url_for('main.manage_public_results'))

    public_results = PublicResult.query.filter(PublicResult.outside_telegram_editor()).order_by(PublicResult.posted_at.desc()).all()
    return render_template(
        'admin/public_results.html',
        form=form,
        public_results=public_results,
        tag_suggestions=get_all_tag_names(),
        storage_settings=get_storage_settings(),
    )


@main_bp.route('/admin/public-results/access', methods=['GET', 'POST'])
@login_required
@admin_required
def public_result_access_settings():
    form = PublicResultAccessForm()
    if form.validate_on_submit():
        _save_config_value('public_results_allow_anonymous', 'true' if form.allow_anonymous.data else 'false')
        if 'certificate_protection' in request.form:
            _save_config_value('public_results_certificate_protection', form.certificate_protection.data)
        db.session.commit()
        flash('Public Results access settings saved.', 'success')
        return redirect(url_for('main.public_result_access_settings'))
    if not form.is_submitted():
        form.allow_anonymous.data = _public_results_allow_anonymous()
        form.certificate_protection.data = 'enabled' if public_certificate_protection_enabled() else 'disabled'
    return render_template('admin/public_result_access.html', form=form)


@main_bp.route('/admin/public-results/<int:result_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_public_result(result_id):
    from .telegram_result_review import PENDING_COA_TITLE, sync_web_review_edits

    result_query = PublicResult.query.filter(PublicResult.outside_telegram_editor()).filter_by(id=result_id)
    if request.method == 'POST':
        result_query = result_query.with_for_update()
    result = result_query.first_or_404()
    form = EditPublicResultForm(obj=result)
    form.submit.label.text = 'Save Changes'
    if 'tag_text' not in request.form:
        form.tag_text.data = result.tag_names()

    valid = form.validate_on_submit()
    if valid and form.publication_change.data == 'published' and form.title.data.strip() == PENDING_COA_TITLE:
        form.title.errors.append('Set the result title before publishing.')
        valid = False
    if valid:
        previous_title = result.title
        previous_link = result.results_link
        previous_primary = result.results_image_key
        previous_tag_ids = {tag.id for tag in result.tags}
        result.item_results = parse_item_results(
            request.form.getlist('result_item_name'),
            request.form.getlist('result_item_value'),
        )
        result.title = form.title.data
        result.summary = form.summary.data
        result_link = (form.results_link.data or '').strip()
        result.results_link = result_link or None

        clear_existing_image = (request.form.get('clear_results_image') or '').lower() in {'1', 'true', 'on', 'yes'}
        upload_file = request.files.get('results_image')
        has_new_upload = bool(upload_file and upload_file.filename)
        if has_new_upload:
            try:
                new_key = upload_result_image(upload_file, 'public-results')
            except (StorageConfigurationError, StorageUploadError) as exc:
                flash(str(exc), 'danger')
                public_results = PublicResult.query.filter(PublicResult.outside_telegram_editor()).order_by(PublicResult.posted_at.desc()).all()
                return render_template(
                    'admin/public_results.html',
                    form=form,
                    public_results=public_results,
                    editing_result=result,
                    tag_suggestions=get_all_tag_names(),
                    storage_settings=get_storage_settings(),
                    editing_result_image_url=url_for('main.serve_public_result_image', result_id=result.id) if result.results_image_key else None,
                    **_analysis_template_context(result),
                )

            remove_primary_attachment(result)
            add_attachment(result, new_key, upload_file.filename, current_user.id)
            result.results_image_key = new_key
        elif clear_existing_image and result.results_image_key:
            remove_primary_attachment(result)

        apply_tags_to_record(result, form.tag_text.data)
        sync_web_review_edits(
            result,
            title_changed=result.title != previous_title,
            link_changed=result.results_link != previous_link,
            certificate_changed=result.results_image_key != previous_primary,
            tags_changed={tag.id for tag in result.tags} != previous_tag_ids,
        )
        if form.publication_change.data:
            result.publication_status = form.publication_change.data
        db.session.commit()
        if has_new_upload and result.results_image_key:
            _queue_uploaded_result_analysis(result, current_user.id)
        flash('Public result updated.', 'success')
        return redirect(url_for('main.manage_public_results'))

    public_results = PublicResult.query.filter(PublicResult.outside_telegram_editor()).order_by(PublicResult.posted_at.desc()).all()
    return render_template(
        'admin/public_results.html',
        form=form,
        public_results=public_results,
        editing_result=result,
        tag_suggestions=get_all_tag_names(),
        storage_settings=get_storage_settings(),
        editing_result_image_url=url_for('main.serve_public_result_image', result_id=result.id) if result.results_image_key else None,
        **_analysis_template_context(result),
    )


@main_bp.route('/admin/public-results/<int:result_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_public_result(result_id):
    result = PublicResult.query.filter(PublicResult.outside_telegram_editor()).filter_by(id=result_id).first_or_404()
    title = result.title
    queue_target_file_deletions(result)
    db.session.delete(result)
    db.session.commit()
    flash(f'Public result "{title}" was deleted.', 'warning')
    return redirect(url_for('main.manage_public_results'))


# ==================== API-ish for future (minimal) ====================

@main_bp.route('/api/test/<int:test_id>/costs')
@login_required
def api_costs(test_id):
    test = GroupTest.query.get_or_404(test_id)
    if not test.can_user_see(current_user):
        return jsonify({'error': 'forbidden'}), 403
    return jsonify(test.calculate_costs())


# ==================== EXPORT / BACKUP ====================

@main_bp.route('/test/<int:test_id>/export')
@login_required
def export_test(test_id):
    """Export full test data as .xlsx formatted like the original spreadsheet.
    Available to admins always. Available to approved members when test is closed.
    """
    test = GroupTest.query.get_or_404(test_id)
    is_member = test.participations.filter_by(user_id=current_user.id, approved=True).first() is not None

    if not (current_user.is_admin or (test.status == 'closed' and is_member)):
        abort(403)

    can_view_results = _can_user_view_group_test_results(test, current_user)
    certificates = [
        (file.label, public_url('main.serve_result_attachment', attachment_id=file.id))
        for file in active_attachments(test)
    ] if can_view_results else []
    output = generate_test_export(test, can_view_results=can_view_results, certificates=certificates)
    filename = f"group_test_{test.id}_{test.compound or 'backup'}_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=filename
    )


@main_bp.route('/test/<int:test_id>/recovery-export')
@login_required
def recovery_export_test(test_id):
    """Export only non-personal group-test data for suspended managed tenants."""
    if not subscription_is_readonly() or not current_user.is_admin:
        abort(403)
    test = GroupTest.query.get_or_404(test_id)
    output = generate_sanitized_test_export(test)
    filename = f"group_test_{test.id}_recovery_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=filename,
    )
