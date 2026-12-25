"""
SQLAlchemy Models for Group Test Manager
- Clean relationships and constraints.
- Properties for dashboard visibility and cost calculations (no magic numbers).
- Password security via Werkzeug.
- JSON field for flexible lab_test_details (matches original spreadsheet's multiple tests).
"""

from datetime import datetime
from flask_login import UserMixin
from . import db
import json
from urllib.parse import quote
from sqlalchemy.dialects.mysql import DATETIME, MEDIUMBLOB
from sqlalchemy.orm import deferred

# Immutable system-account marker for the control plane's reserved support identity.
# Authorization is tied only to this key, never to username/email text matching.
RESERVED_SUPPORT_SYSTEM_KEY = 'control_plane_support'
RESERVED_SUPPORT_USERNAME = 'gtmsupport'
RESERVED_SUPPORT_EMAIL = 'support@grouptest.online'


group_test_tags = db.Table(
    'group_test_tags',
    db.Column('group_test_id', db.Integer, db.ForeignKey('group_tests.id', ondelete='CASCADE'), primary_key=True),
    db.Column('tag_id', db.Integer, db.ForeignKey('tags.id', ondelete='CASCADE'), primary_key=True),
)


public_result_tags = db.Table(
    'public_result_tags',
    db.Column('public_result_id', db.Integer, db.ForeignKey('public_results.id', ondelete='CASCADE'), primary_key=True),
    db.Column('tag_id', db.Integer, db.ForeignKey('tags.id', ondelete='CASCADE'), primary_key=True),
)


group_test_payment_options = db.Table(
    'group_test_payment_options',
    db.Column('group_test_id', db.Integer, db.ForeignKey('group_tests.id', ondelete='CASCADE'), primary_key=True),
    db.Column('payment_option_id', db.Integer, db.ForeignKey('payment_options.id', ondelete='CASCADE'), primary_key=True),
)

class User(UserMixin, db.Model):
    __tablename__ = 'users'
    # A deleted duplicate's session ID must never identify a later SQLite user.
    __table_args__ = (
        db.UniqueConstraint('username_key', 'identity_uniqueness_scope', name='uq_users_username_key'),
        db.UniqueConstraint('tg_username_key', 'identity_uniqueness_scope', name='uq_users_tg_username_key'),
        db.UniqueConstraint('discord_username_key', 'identity_uniqueness_scope', name='uq_users_discord_username_key'),
        {'sqlite_autoincrement': True},
    )
    
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(256), nullable=False)
    tg_username = db.Column(db.String(80), nullable=True, index=True)
    discord_username = db.Column(db.String(80), nullable=True, index=True)
    username_key = db.Column(db.String(240), nullable=False, index=True)
    tg_username_key = db.Column(db.String(240), nullable=True, index=True)
    discord_username_key = db.Column(db.String(240), nullable=True, index=True)
    # Migration assigns each existing account its own scope, preserving duplicates.
    # New accounts all use zero, so concurrent creations cannot claim the same key.
    identity_uniqueness_scope = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    telegram_user_id = db.Column(db.String(40), nullable=True, unique=True, index=True)
    telegram_chat_id = db.Column(db.String(80), nullable=True, index=True)
    discord_user_id = db.Column(db.String(40), nullable=True, unique=True, index=True)
    root_user_id = db.Column(db.String(40), nullable=True, unique=True, index=True)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    receive_group_test_notifications = db.Column(db.Boolean, default=True, nullable=False)
    notification_channel = db.Column(db.String(20), default='email', nullable=False)
    pending_notification_channel = db.Column(db.String(20), nullable=True)
    notification_setup_expires_at = db.Column(db.DateTime, nullable=True)
    theme_preference = db.Column(db.String(10), nullable=False, default='site', server_default='site')
    digest_frequency = db.Column(db.String(20), default='off', nullable=False)
    digest_hourly_minute_utc = db.Column(db.Integer, default=0, nullable=False)
    digest_daily_hour_utc = db.Column(db.Integer, default=9, nullable=False)
    digest_last_sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    # Non-null only for the one reserved, system-managed control-plane support account.
    system_account_key = db.Column(db.String(64), unique=True, nullable=True, index=True)
    # Incremented to force-invalidate every existing session (e.g. support disable/rotate).
    session_epoch = db.Column(db.Integer, default=0, nullable=False)
    # Reserved support-account state is controlled only by the managed control plane.
    support_state = db.Column(db.String(20), default='disabled', nullable=False)
    support_credential_version = db.Column(db.Integer, nullable=True)
    support_expires_at = db.Column(db.DateTime, nullable=True)
    
    # Relationships
    participations = db.relationship(
        'Participation',
        backref='user',
        lazy='dynamic',
        cascade='all, delete-orphan',
        foreign_keys='Participation.user_id',
    )
    hidden_dashboard_tests = db.relationship(
        'DashboardHiddenGroupTest',
        backref='user',
        lazy='dynamic',
        cascade='all, delete-orphan'
    )
    link_tokens = db.relationship(
        'BotLinkToken',
        backref='user',
        lazy='dynamic',
        cascade='all, delete-orphan'
    )
    digest_events = db.relationship(
        'UserDigestEvent',
        backref='user',
        lazy='dynamic',
        cascade='all, delete-orphan'
    )
    
    def set_password(self, password: str):
        """Hash password using Werkzeug (scrypt or pbkdf2, strong defaults)."""
        from werkzeug.security import generate_password_hash
        self.password_hash = generate_password_hash(password, method='scrypt', salt_length=16)
    
    def check_password(self, password: str) -> bool:
        from werkzeug.security import check_password_hash
        return check_password_hash(self.password_hash, password)

    def get_id(self):
        # Embed the session epoch so rotating it (e.g. support disable) instantly
        # invalidates every existing Flask-Login session, not just the password hash.
        return f'{self.id}:{self.session_epoch}'

    @property
    def is_reserved_support_account(self):
        return self.system_account_key == RESERVED_SUPPORT_SYSTEM_KEY

    @property
    def support_access_active(self):
        return bool(
            self.is_reserved_support_account
            and self.is_active
            and self.support_state == 'enabled'
            and self.support_expires_at is not None
            and self.support_expires_at > datetime.utcnow()
        )

    def __repr__(self):
        return f'<User {self.username}>'


class Tag(db.Model):
    __tablename__ = 'tags'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True, index=True)
    normalized_name = db.Column(db.String(120), nullable=False, unique=True, index=True)
    # Retired vocabulary stays addressable: public-results tag pages and bot
    # callbacks reference tags by id, so a retired tag must never disappear.
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    # Set when a tag was merged away; resolves to the spelling that survived, so an
    # old button or a repeated typo lands on the right tag instead of recreating it.
    merged_into_id = db.Column(db.Integer, db.ForeignKey('tags.id'), nullable=True, index=True)
    # Menu suppression, not content suppression: a hidden tag's published results stay
    # readable at their direct URLs and in the admin's Public Results list.
    hidden_from_bots = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def is_alias(self):
        return self.merged_into_id is not None

    def __repr__(self):
        return f'<Tag {self.name}>'


class DashboardHiddenGroupTest(db.Model):
    __tablename__ = 'dashboard_hidden_group_tests'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    group_test_id = db.Column(db.Integer, db.ForeignKey('group_tests.id', ondelete='CASCADE'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('user_id', 'group_test_id', name='_dashboard_hidden_user_test_uc'),
    )


class PublicResult(db.Model):
    __tablename__ = 'public_results'
    TELEGRAM_DRAFT = 'telegram_draft'

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    summary = db.Column(db.Text, nullable=True)
    results_link = db.Column(db.String(500), nullable=True)
    results_image_key = db.Column(db.String(500), nullable=True)
    item_results = db.Column(db.JSON, nullable=True)
    posted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    publication_status = db.Column(db.String(20), nullable=False, default='published', index=True)
    submission_platform = db.Column(db.String(20), nullable=True)
    submission_chat_id = db.Column(db.String(120), nullable=True)
    submission_thread_id = db.Column(db.String(80), nullable=True)
    submission_message_id = db.Column(db.String(80), nullable=True)
    review_message_id = db.Column(db.String(80), nullable=True)
    review_state_json = db.Column(db.JSON, nullable=True)

    @classmethod
    def outside_telegram_editor(cls):
        return db.or_(cls.submission_platform.is_(None), cls.submission_platform != cls.TELEGRAM_DRAFT,
                      cls.publication_status.in_(('published', 'unpublished')))

    @property
    def is_telegram_draft(self):
        return (self.submission_platform == self.TELEGRAM_DRAFT
                and self.publication_status not in {'published', 'unpublished'})

    tags = db.relationship(
        'Tag',
        secondary=public_result_tags,
        lazy='select',
        order_by='Tag.name',
    )

    def set_tags(self, tags):
        self.tags = tags

    def tag_names(self):
        return ', '.join(tag.name for tag in self.tags)

    def __repr__(self):
        return f'<PublicResult {self.title}>'


class ResultAttachment(db.Model):
    __tablename__ = 'result_attachments'

    id = db.Column(db.Integer, primary_key=True)
    group_test_id = db.Column(db.Integer, db.ForeignKey('group_tests.id', ondelete='CASCADE'), index=True)
    public_result_id = db.Column(db.Integer, db.ForeignKey('public_results.id', ondelete='CASCADE'), index=True)
    storage_key = db.Column(db.String(500), nullable=False)
    label = db.Column(db.String(200), nullable=False)
    original_filename = db.Column(db.String(200))
    size_bytes = db.Column(db.Integer)
    sha256 = db.Column(db.String(64))
    position = db.Column(db.Integer, nullable=False, default=0)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    removed_at = db.Column(db.DateTime)
    purged_at = db.Column(db.DateTime)

    group_test = db.relationship('GroupTest', backref=db.backref('result_attachments', passive_deletes=True, cascade='all, delete-orphan'))
    public_result = db.relationship('PublicResult', backref=db.backref('result_attachments', passive_deletes=True, cascade='all, delete-orphan'))

    __table_args__ = (
        db.CheckConstraint(
            '(group_test_id IS NOT NULL AND public_result_id IS NULL) OR '
            '(group_test_id IS NULL AND public_result_id IS NOT NULL)',
            name='ck_result_attachment_exactly_one_target',
        ),
    )

    @property
    def target(self):
        return self.group_test if self.group_test_id is not None else self.public_result


class ResultFileDeletion(db.Model):
    __tablename__ = 'result_file_deletions'

    id = db.Column(db.Integer, primary_key=True)
    storage_key = db.Column(db.String(500), nullable=False, index=True)
    attempted_at = db.Column(db.DateTime)


class WebRateLimitCounter(db.Model):
    __tablename__ = 'web_rate_limit_counters'

    key = db.Column(db.String(64), primary_key=True)
    hits = db.Column(db.BigInteger, nullable=False)
    expires_at = db.Column(db.BigInteger, nullable=False, index=True)


class CertificateAccessGrant(db.Model):
    __tablename__ = 'certificate_access_grants'

    id = db.Column(db.String(43), primary_key=True)
    viewer = db.Column(db.String(80), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)


class CertificateDownloadAudit(db.Model):
    __tablename__ = 'certificate_download_audits'

    id = db.Column(db.Integer, primary_key=True)
    admin_id = db.Column(db.Integer, nullable=False)
    public_result_id = db.Column(db.Integer)
    group_test_id = db.Column(db.Integer)
    attachment_id = db.Column(db.Integer)
    source_version = db.Column(db.String(64), nullable=False)
    downloaded_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.CheckConstraint(
            '(group_test_id IS NOT NULL AND public_result_id IS NULL) OR '
            '(group_test_id IS NULL AND public_result_id IS NOT NULL)',
            name='ck_certificate_audit_exactly_one_target',
        ),
    )


class ResultAnalysisRun(db.Model):
    __tablename__ = 'result_analysis_runs'

    id = db.Column(db.Integer, primary_key=True)
    group_test_id = db.Column(db.Integer, db.ForeignKey('group_tests.id', ondelete='CASCADE'), nullable=True, index=True)
    public_result_id = db.Column(db.Integer, db.ForeignKey('public_results.id', ondelete='CASCADE'), nullable=True, index=True)
    attachment_id = db.Column(db.Integer, db.ForeignKey('result_attachments.id', ondelete='SET NULL'), index=True)
    source_kind = db.Column(db.String(20), nullable=False)
    source_reference = db.Column(db.String(500), nullable=False)
    source_sha256 = db.Column(db.String(64), nullable=True, index=True)
    source_content_type = db.Column(db.String(100), nullable=True)
    source_size_bytes = db.Column(db.Integer, nullable=True)
    provider = db.Column(db.String(20), nullable=False)
    provider_model = db.Column(db.String(120), nullable=False)
    schema_version = db.Column(db.String(20), nullable=False, default='1')
    bypass_duplicate_check = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(30), nullable=False, default='queued', index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=3)
    next_attempt_at = db.Column(db.DateTime, nullable=True, index=True)
    lease_token = db.Column(db.String(64), nullable=True, index=True)
    lease_expires_at = db.Column(db.DateTime, nullable=True, index=True)
    error_code = db.Column(db.String(60), nullable=True)
    error_message = db.Column(db.String(500), nullable=True)
    metadata_json = db.Column(db.JSON, nullable=True)
    usage_json = db.Column(db.JSON, nullable=True)
    requested_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    queued_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    findings = db.relationship(
        'ResultAnalysisFinding',
        backref='run',
        lazy='select',
        cascade='all, delete-orphan',
        order_by='ResultAnalysisFinding.id',
    )
    group_test = db.relationship('GroupTest', backref=db.backref('analysis_runs', lazy='dynamic', cascade='all, delete-orphan'))
    public_result = db.relationship('PublicResult', backref=db.backref('analysis_runs', lazy='dynamic', cascade='all, delete-orphan'))
    attachment = db.relationship('ResultAttachment')
    requested_by = db.relationship('User', foreign_keys=[requested_by_id])
    reviewed_by = db.relationship('User', foreign_keys=[reviewed_by_id])

    __table_args__ = (
        db.CheckConstraint(
            '(group_test_id IS NOT NULL AND public_result_id IS NULL) OR '
            '(group_test_id IS NULL AND public_result_id IS NOT NULL)',
            name='ck_result_analysis_exactly_one_target',
        ),
        db.CheckConstraint("source_kind IN ('upload', 'link')", name='ck_result_analysis_source_kind'),
        db.CheckConstraint(
            "status IN ('queued', 'analyzing', 'needs_review', 'applied', 'failed', 'superseded')",
            name='ck_result_analysis_status',
        ),
        db.CheckConstraint("provider IN ('openai', 'xai', 'anthropic')", name='ck_result_analysis_provider'),
        db.Index('ix_result_analysis_status_queue', 'status', 'next_attempt_at', 'queued_at'),
    )

    @property
    def target(self):
        return self.group_test or self.public_result


class ResultAnalysisFinding(db.Model):
    __tablename__ = 'result_analysis_findings'

    id = db.Column(db.Integer, primary_key=True)
    analysis_run_id = db.Column(db.Integer, db.ForeignKey('result_analysis_runs.id', ondelete='CASCADE'), nullable=False, index=True)
    canonical_type = db.Column(db.String(80), nullable=True, index=True)
    source_label = db.Column(db.String(200), nullable=False)
    reported_value = db.Column(db.String(500), nullable=False)
    evidence_text = db.Column(db.String(1000), nullable=False)
    page_number = db.Column(db.Integer, nullable=True)
    confidence = db.Column(db.Float, nullable=False)
    is_reported_aggregate = db.Column(db.Boolean, nullable=False, default=False)
    proposed_action = db.Column(db.String(20), nullable=False)
    target_row_key = db.Column(db.String(120), nullable=True)
    review_decision = db.Column(db.String(20), nullable=False, default='pending')
    reviewed_value = db.Column(db.String(500), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.CheckConstraint(
            "proposed_action IN ('fill', 'create', 'conflict', 'unrecognized')",
            name='ck_result_analysis_finding_action',
        ),
        db.CheckConstraint(
            "review_decision IN ('pending', 'accepted', 'rejected')",
            name='ck_result_analysis_finding_review',
        ),
        db.CheckConstraint('confidence >= 0 AND confidence <= 1', name='ck_result_analysis_confidence'),
    )


class NotificationTemplate(db.Model):
    __tablename__ = 'notification_templates'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True, index=True)
    description = db.Column(db.Text, nullable=True)
    email_subject = db.Column(db.String(200), nullable=True)
    email_body = db.Column(db.Text, nullable=True)
    telegram_body = db.Column(db.Text, nullable=True)
    discord_body = db.Column(db.Text, nullable=True)
    root_body = db.Column(db.Text, nullable=True)
    hide_from_participant_notifications = db.Column(db.Boolean, default=False, nullable=False)
    is_default_password_reset = db.Column(db.Boolean, default=False, nullable=False)
    is_default_registration_welcome = db.Column(db.Boolean, default=False, nullable=False)
    is_default_payment_review = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class TelegramCommandTemplate(db.Model):
    __tablename__ = 'telegram_command_templates'

    id = db.Column(db.Integer, primary_key=True)
    command = db.Column(db.String(40), nullable=False, unique=True, index=True)
    category = db.Column(db.String(80), nullable=True, index=True)
    description = db.Column(db.Text, nullable=True)
    reply_text = db.Column(db.Text, nullable=False)
    response_image_key = db.Column(db.String(500), nullable=True)
    allow_admin_bot_updates = db.Column(db.Boolean, default=False, nullable=False)
    args_policy = db.Column(db.String(20), nullable=False, default='any')
    args_regex = db.Column(db.String(500), nullable=True)
    args_help_text = db.Column(db.Text, nullable=True)
    rate_limit_window_seconds = db.Column(db.Integer, nullable=True)
    rate_limit_max_calls = db.Column(db.Integer, nullable=True)
    rate_limit_message = db.Column(db.Text, nullable=True)
    allow_non_private = db.Column(db.Boolean, default=False, nullable=False)
    allowed_chat_ids = db.Column(db.Text, nullable=True)
    allowed_thread_ids = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    invocations = db.relationship(
        'TelegramCommandInvocation',
        backref='template',
        lazy='dynamic',
        cascade='all, delete-orphan'
    )


class BotCommandMessage(db.Model):
    __tablename__ = 'bot_command_messages'

    id = db.Column(db.Integer, primary_key=True)
    command_template_id = db.Column(db.Integer, db.ForeignKey('telegram_command_templates.id', ondelete='CASCADE'), nullable=False, index=True)
    provider = db.Column(db.String(30), nullable=False, index=True)
    chat_id = db.Column(db.String(120), nullable=False, index=True)
    message_id = db.Column(db.String(120), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    __table_args__ = (
        db.UniqueConstraint('provider', 'chat_id', 'message_id', name='_bot_command_provider_message_uc'),
    )


class TelegramCommandInvocation(db.Model):
    __tablename__ = 'telegram_command_invocations'

    id = db.Column(db.Integer, primary_key=True)
    command_template_id = db.Column(db.Integer, db.ForeignKey('telegram_command_templates.id', ondelete='CASCADE'), nullable=False, index=True)
    chat_id = db.Column(db.String(80), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


class DiscordCommandInvocation(db.Model):
    __tablename__ = 'discord_command_invocations'

    id = db.Column(db.Integer, primary_key=True)
    command_template_id = db.Column(db.Integer, db.ForeignKey('telegram_command_templates.id', ondelete='CASCADE'), nullable=False, index=True)
    channel_id = db.Column(db.String(80), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


class NotificationConfig(db.Model):
    __tablename__ = 'notification_configs'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(80), nullable=False, unique=True, index=True)
    value = db.Column(db.Text, nullable=True)


class AssistantDailyUsage(db.Model):
    __tablename__ = 'assistant_daily_usage'

    day = db.Column(db.Date, primary_key=True)
    channel = db.Column(db.String(12), primary_key=True)
    turns = db.Column(db.BigInteger, nullable=False)
    lookups = db.Column(db.BigInteger, nullable=False)
    misses = db.Column(db.BigInteger, nullable=False)
    clarifications = db.Column(db.BigInteger, nullable=False)
    fallbacks = db.Column(db.BigInteger, nullable=False)
    ms = db.Column(db.BigInteger, nullable=False)
    priced = db.Column(db.BigInteger, nullable=False)
    cost_units = db.Column(db.BigInteger, nullable=False)


class ResultChatState(db.Model):
    created_at = db.Column(db.DateTime, nullable=True)
    __tablename__ = 'result_chat_state'

    key = db.Column(db.String(250), primary_key=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    requests = db.Column(db.Integer, nullable=False, default=0)
    context = db.Column(db.JSON)


class BotLinkToken(db.Model):
    """Single-use token that links a chat-platform account to a User.

    One row per provider is kept in a single table so that issuing, listing and
    claiming a token is written once instead of once per integration.
    """
    __tablename__ = 'bot_link_tokens'

    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(20), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    # Uniqueness is per-provider, not global: the claim lookup filters on provider
    # and token, and a global UNIQUE(token) can abort a merge across the two legacy
    # tables, which were each independently unique but never jointly so.
    token = db.Column(db.String(120), nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('provider', 'token', name='_bot_link_token_provider_token_uc'),
    )

    @property
    def is_active(self):
        return self.used_at is None and self.expires_at >= datetime.utcnow()


class TelegramBotRetort(db.Model):
    """At-most-once attempt for another bot interrupting a human command."""
    __tablename__ = 'telegram_bot_retorts'

    id = db.Column(db.Integer, primary_key=True)
    chat_id = db.Column(db.String(80), nullable=False)
    original_message_id = db.Column(db.BigInteger, nullable=False)
    bot_message_id = db.Column(db.BigInteger, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='reserved')
    response_message_id = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('chat_id', 'original_message_id', name='_tg_retort_original_uc'),
    )


class TelegramBotRetortCooldown(db.Model):
    __tablename__ = 'telegram_bot_retort_cooldowns'

    chat_id = db.Column(db.String(80), primary_key=True)
    next_allowed_at = db.Column(db.DateTime, nullable=False)


class TelegramRateSlot(db.Model):
    __tablename__ = 'telegram_rate_slots'

    bot_id = db.Column(db.String(20), primary_key=True)
    scope = db.Column(db.String(80), primary_key=True)
    available_at = db.Column(db.Double, nullable=False)


class TelegramWebhookUpdate(db.Model):
    __tablename__ = 'telegram_webhook_updates'

    id = db.Column(db.Integer, primary_key=True)
    update_id = db.Column(db.BigInteger, nullable=False, unique=True, index=True)
    source_ip = db.Column(db.String(45), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


_QUEUE_DATETIME = db.DateTime().with_variant(DATETIME(fsp=6), 'mysql', 'mariadb')


class TelegramInbox(db.Model):
    __tablename__ = 'telegram_inbox'

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.String(20), nullable=False)
    update_id = db.Column(db.BigInteger, nullable=False)
    lane = db.Column(db.String(80), nullable=False)
    priority = db.Column(db.SmallInteger, nullable=False, default=1)
    payload = db.Column(db.LargeBinary().with_variant(MEDIUMBLOB(), 'mysql', 'mariadb'), nullable=True)
    origin = db.Column(db.String(500), nullable=False)
    state = db.Column(db.String(20), nullable=False, default='pending')
    attempts = db.Column(db.Integer, nullable=False, default=0)
    available_at = db.Column(_QUEUE_DATETIME, nullable=False)
    expires_at = db.Column(_QUEUE_DATETIME, nullable=False)
    finished_at = db.Column(_QUEUE_DATETIME, nullable=True, index=True)
    error = db.Column(db.String(60), nullable=True)

    __table_args__ = (
        db.UniqueConstraint('bot_id', 'update_id', name='uq_telegram_inbox_bot_update'),
        db.Index('ix_telegram_inbox_due', 'state', 'available_at', 'priority'),
        db.Index('ix_telegram_inbox_lane', 'bot_id', 'lane', 'state', 'id'),
    )


class TelegramDelivery(db.Model):
    __tablename__ = 'telegram_deliveries'

    id = db.Column(db.Integer, primary_key=True)
    event_key = db.Column(db.String(120), nullable=False)
    provider = db.Column(db.String(10), nullable=False)
    destination = db.Column(db.String(160), nullable=False)
    part = db.Column(db.Integer, nullable=False)
    payload = db.Column(db.JSON, nullable=True)
    state = db.Column(db.String(20), nullable=False, default='pending')
    attempts = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(_QUEUE_DATETIME, nullable=False, default=datetime.utcnow)
    available_at = db.Column(_QUEUE_DATETIME, nullable=False)
    expires_at = db.Column(_QUEUE_DATETIME, nullable=False)
    finished_at = db.Column(_QUEUE_DATETIME, nullable=True, index=True)
    error = db.Column(db.String(60), nullable=True)
    message_id = db.Column(db.String(40), nullable=True)

    __table_args__ = (
        db.UniqueConstraint('event_key', 'provider', 'part', name='uq_telegram_delivery_event_part'),
        db.Index('ix_telegram_delivery_due', 'state', 'available_at'),
    )


class ControlPlaneNonce(db.Model):
    """Replay defense for signed SaaS control-plane requests (cp_to_instance)."""
    __tablename__ = 'control_plane_nonces'

    id = db.Column(db.Integer, primary_key=True)
    nonce_digest = db.Column(db.String(64), nullable=False, unique=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class RootBridgeNonce(db.Model):
    """Replay defense for signed Root bridge requests."""
    __tablename__ = 'root_bridge_nonces'

    id = db.Column(db.Integer, primary_key=True)
    nonce_digest = db.Column(db.String(64), nullable=False, unique=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class RootInboundEvent(db.Model):
    """Dedupe ledger for Root events, keyed by the platform message id."""
    __tablename__ = 'root_inbound_events'

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.String(120), nullable=False, unique=True, index=True)
    event_type = db.Column(db.String(60), nullable=False)
    channel_id = db.Column(db.String(120), nullable=True)
    source_root_user_id = db.Column(db.String(40), nullable=True)
    processed_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class RootOutbox(db.Model):
    """Messages waiting to be carried into Root.

    Root accepts no pushes, so outbound delivery is pull-based: the bridge polls
    ``claim``, posts the body to Root, then reports back with ``ack``. The lease
    columns follow result_analysis_runs so a bridge that dies mid-flight lets the
    row lapse back into the claimable set instead of stranding it.
    """
    __tablename__ = 'root_outbox'

    PENDING = 'pending'
    CLAIMED = 'claimed'
    SENT = 'sent'
    FAILED = 'failed'

    id = db.Column(db.Integer, primary_key=True)
    channel_id = db.Column(db.String(120), nullable=False, index=True)
    body = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default=PENDING, index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=5)
    next_attempt_at = db.Column(db.DateTime, nullable=True)
    lease_token = db.Column(db.String(64), nullable=True)
    lease_expires_at = db.Column(db.DateTime, nullable=True)
    event_key = db.Column(db.String(120), nullable=True, unique=True)
    last_error = db.Column(db.String(300), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    sent_at = db.Column(db.DateTime, nullable=True)


class ControlPlaneOperationReceipt(db.Model):
    """Idempotency record so a retried control-plane operation is not reapplied."""
    __tablename__ = 'control_plane_operation_receipts'

    id = db.Column(db.Integer, primary_key=True)
    operation_id = db.Column(db.String(160), nullable=False, unique=True, index=True)
    payload_digest = db.Column(db.String(64), nullable=False)
    response_code = db.Column(db.Integer, nullable=False)
    response_body = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class BSTGroup(db.Model):
    __tablename__ = 'bst_groups'
    id = db.Column(db.Integer, primary_key=True)
    chat_id = db.Column(db.String(80), unique=True, nullable=False)
    approval_mode = db.Column(db.String(12), nullable=False, default='formal')
    reputation_levels = db.Column(db.JSON)
    sync_tags = db.Column(db.Boolean, nullable=False, default=False)
    show_directory = db.Column(db.Boolean, nullable=False, default=False)
    show_leaderboard = db.Column(db.Boolean, nullable=False, default=False)
    show_strike_count = db.Column(db.Boolean, nullable=False, default=False)
    show_strike_summaries = db.Column(db.Boolean, nullable=False, default=False)
    vouch_daily_limit = db.Column(db.Integer, nullable=False, default=0)
    vouch_gap_minutes = db.Column(db.Integer, nullable=False, default=0)
    vouch_observed_days = db.Column(db.Integer, nullable=False, default=0)
    vouch_allow_unknown = db.Column(db.Boolean, nullable=False, default=True)
    tag_conflict_policy = db.Column(db.String(12), nullable=False, default='preserve')
    application_definition = db.Column(db.JSON)
    application_revision = db.Column(db.Integer, nullable=False, default=1)
    strike_policy = db.Column(db.JSON)


class BSTMembershipObservation(db.Model):
    __tablename__ = 'bst_membership_observations'
    group_id = db.Column(db.Integer, db.ForeignKey('bst_groups.id'), primary_key=True)
    telegram_user_id = db.Column(db.String(40), primary_key=True)
    observed_at = db.Column(db.DateTime, nullable=False)
    active_since = db.Column(db.DateTime)


class BSTGroupDelegate(db.Model):
    __tablename__ = 'bst_group_delegates'
    group_id = db.Column(db.Integer, db.ForeignKey('bst_groups.id'), primary_key=True)
    telegram_user_id = db.Column(db.String(40), primary_key=True)
    permissions = db.Column(db.JSON, nullable=False)


class BSTReviewPreference(db.Model):
    __tablename__ = 'bst_review_preferences'
    group_id = db.Column(db.Integer, db.ForeignKey('bst_groups.id'), primary_key=True)
    telegram_user_id = db.Column(db.String(40), primary_key=True)
    mode = db.Column(db.String(12), nullable=False, default='immediate')
    reminder_hours = db.Column(db.Integer, nullable=False, default=0)
    digest_since = db.Column(db.DateTime)
    digest_due_at = db.Column(db.DateTime, index=True)


class BSTCooldownPool(db.Model):
    __tablename__ = 'bst_cooldown_pools'
    __table_args__ = (db.UniqueConstraint('group_id', 'name', name='uq_bst_cooldown_pool_name'),
                      db.UniqueConstraint('group_id', 'id', name='uq_bst_pool_group_id'))
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey('bst_groups.id'), nullable=False)
    name = db.Column(db.String(80), nullable=False)
    interval_minutes = db.Column(db.Integer, nullable=False)
    allowance = db.Column(db.Integer, nullable=False)
    rank_benefits = db.Column(db.JSON)


class BSTTopic(db.Model):
    __tablename__ = 'bst_topics'
    __table_args__ = (
        db.UniqueConstraint('chat_id', 'thread_id', name='uq_bst_topic_location'),
        db.UniqueConstraint('group_id', 'id', name='uq_bst_topic_group_id'),
        db.ForeignKeyConstraint(['group_id', 'cooldown_pool_id'], ['bst_cooldown_pools.group_id', 'bst_cooldown_pools.id'],
                                name='fk_bst_topic_pool_group'),
    )
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey('bst_groups.id', name='fk_bst_topic_group'), nullable=False, index=True)
    group = db.relationship('BSTGroup')
    cooldown_pool_id = db.Column(db.Integer)
    chat_id = db.Column(db.String(80), nullable=False)
    thread_id = db.Column(db.Integer, nullable=False)
    name = db.Column(db.String(160), nullable=False)
    code = db.Column(db.String(40), unique=True, nullable=False)
    enabled = db.Column(db.Boolean, default=False, nullable=False)
    options = db.Column(db.JSON, nullable=False, default=dict)
    version = db.Column(db.Integer, default=1, nullable=False)


class BSTVendor(db.Model):
    __tablename__ = 'bst_vendors'
    __table_args__ = (
        db.UniqueConstraint('group_id', 'telegram_user_id', name='uq_bst_group_vendor'),
        db.UniqueConstraint('group_id', 'id', name='uq_bst_vendor_group_id'),
        db.ForeignKeyConstraint(['group_id', 'topic_id'], ['bst_topics.group_id', 'bst_topics.id'],
                                name='fk_bst_vendor_topic_group'),
    )
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey('bst_groups.id', name='fk_bst_vendor_group'), nullable=False)
    group = db.relationship('BSTGroup')
    topic_id = db.Column(db.Integer, nullable=False, index=True)
    topic = db.relationship('BSTTopic', foreign_keys=[topic_id], primaryjoin='BSTVendor.topic_id == BSTTopic.id')
    telegram_user_id = db.Column(db.String(40), nullable=False)
    username = db.Column(db.String(80), nullable=True)
    status = db.Column(db.String(30), default='draft', nullable=False, index=True)
    is_approved = db.Column(db.Boolean, default=False, nullable=False)
    suspended = db.Column(db.Boolean, default=False, nullable=False)
    suspended_until = db.Column(db.DateTime)
    tag_due_at = db.Column(db.DateTime, index=True)
    tag_claim_until = db.Column(db.DateTime)
    tag_applied = db.Column(db.String(16))
    tag_desired = db.Column(db.String(16))
    tag_confirmed = db.Column(db.String(16))
    tag_sync_status = db.Column(db.String(40))
    tag_synced_at = db.Column(db.DateTime)
    tag_sync_version = db.Column(db.Integer, nullable=False, default=0)
    application_revision = db.Column(db.Integer)
    approved_at = db.Column(db.DateTime)
    draft = db.Column(db.JSON, default=dict, nullable=False)
    approved = db.Column(db.JSON, default=dict, nullable=False)
    verified_email = db.Column(db.String(254), nullable=True)
    verification = db.Column(db.JSON, default=dict, nullable=False)
    version = db.Column(db.Integer, default=1, nullable=False)
    reason = db.Column(db.Text, nullable=True)
    submitted_at = db.Column(db.DateTime, nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def suspension_active(self):
        return self.suspended and (self.suspended_until is None or self.suspended_until > datetime.utcnow())


class BSTCooldownOverride(db.Model):
    __tablename__ = 'bst_cooldown_overrides'
    vendor_id = db.Column(db.Integer, db.ForeignKey('bst_vendors.id'), primary_key=True)
    pool_id = db.Column(db.Integer, db.ForeignKey('bst_cooldown_pools.id'), primary_key=True)
    allowance = db.Column(db.Integer)
    interval_minutes = db.Column(db.Integer)
    ends_at = db.Column(db.DateTime)
    reset_at = db.Column(db.DateTime)


class BSTCooldownDeparture(db.Model):
    __tablename__ = 'bst_cooldown_departures'
    __table_args__ = (
        db.ForeignKeyConstraint(['group_id', 'topic_id'], ['bst_topics.group_id', 'bst_topics.id'],
                                name='fk_bst_departure_topic'),
        db.ForeignKeyConstraint(['group_id', 'pool_id'], ['bst_cooldown_pools.group_id', 'bst_cooldown_pools.id'],
                                name='fk_bst_departure_pool'),
    )
    group_id = db.Column(db.Integer, primary_key=True)
    topic_id = db.Column(db.Integer, primary_key=True)
    pool_id = db.Column(db.Integer, primary_key=True)
    through_at = db.Column(db.DateTime, nullable=False)


class BSTPosting(db.Model):
    __tablename__ = 'bst_postings'
    __table_args__ = (
        db.UniqueConstraint('topic_id', 'listing_key', name='uq_bst_posting_listing'),
        db.ForeignKeyConstraint(['group_id', 'topic_id'], ['bst_topics.group_id', 'bst_topics.id'],
                                name='fk_bst_posting_topic_group'),
        db.ForeignKeyConstraint(['group_id', 'vendor_id'], ['bst_vendors.group_id', 'bst_vendors.id'],
                                name='fk_bst_posting_vendor_group'),
        db.Index('ix_bst_posting_vendor_time', 'vendor_id', 'posted_at'),
        db.Index('ix_bst_posting_time', 'posted_at'),
    )
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, nullable=False)
    topic_id = db.Column(db.Integer, nullable=False)
    vendor_id = db.Column(db.Integer, nullable=False)
    listing_key = db.Column(db.String(120), nullable=False)
    posted_at = db.Column(db.DateTime, nullable=False)
    accepted = db.Column(db.Boolean, nullable=False)


class BSTVouch(db.Model):
    __tablename__ = 'bst_vouches'
    vendor_id = db.Column(db.Integer, db.ForeignKey('bst_vendors.id'), primary_key=True)
    voucher_id = db.Column(db.String(40), primary_key=True)
    state = db.Column(db.String(12), nullable=False)
    version = db.Column(db.Integer, nullable=False, default=1)


class BSTSellerReport(db.Model):
    __tablename__ = 'bst_seller_reports'
    __table_args__ = (db.UniqueConstraint('vendor_id', 'open_reporter_id', name='uq_bst_open_report'),)
    id = db.Column(db.Integer, primary_key=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey('bst_vendors.id'), nullable=False, index=True)
    reporter_id = db.Column(db.String(40), nullable=False)
    open_reporter_id = db.Column(db.String(40))
    description = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(24), nullable=False, default='other')
    evidence = db.Column(db.Text)
    state = db.Column(db.String(20), nullable=False, default='open')
    resolution = db.Column(db.String(24))
    information_request = db.Column(db.Text)
    information_response = db.Column(db.Text)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    closed_at = db.Column(db.DateTime)


class BSTSellerStrike(db.Model):
    __tablename__ = 'bst_seller_strikes'
    id = db.Column(db.Integer, primary_key=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey('bst_vendors.id'), nullable=False, index=True)
    kind = db.Column(db.String(12), nullable=False)
    reason = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(24), nullable=False, default='other')
    severity = db.Column(db.String(12), nullable=False, default='standard')
    expires_at = db.Column(db.DateTime)
    moderator_telegram_id = db.Column(db.String(40))
    moderator_gtm_id = db.Column(db.Integer)
    related_topic_id = db.Column(db.Integer, db.ForeignKey('bst_topics.id'))
    related_message_id = db.Column(db.String(40))
    evidence = db.Column(db.Text)
    public_summary = db.Column(db.String(300))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    removed_at = db.Column(db.DateTime)


class BSTSuspension(db.Model):
    __tablename__ = 'bst_suspensions'
    id = db.Column(db.Integer, primary_key=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey('bst_vendors.id'), nullable=False, index=True)
    reason = db.Column(db.Text, nullable=False)
    begins_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    ends_at = db.Column(db.DateTime)
    lifted_at = db.Column(db.DateTime)


class BSTEvent(db.Model):
    __tablename__ = 'bst_events'
    __table_args__ = (db.Index('ix_bst_event_actor_action_time', 'actor_telegram_id', 'action', 'created_at'),)
    id = db.Column(db.Integer, primary_key=True)
    topic_id = db.Column(db.Integer, db.ForeignKey('bst_topics.id'), nullable=False)
    vendor_id = db.Column(db.Integer, db.ForeignKey('bst_vendors.id'), nullable=True, index=True)
    action = db.Column(db.String(40), nullable=False)
    actor_telegram_id = db.Column(db.String(40), nullable=True)
    actor_gtm_id = db.Column(db.Integer, nullable=True)
    details = db.Column(db.JSON, default=dict, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class BSTNotice(db.Model):
    __tablename__ = 'bst_notices'
    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey('bst_events.id'), nullable=False)
    recipient = db.Column(db.String(80), nullable=False)
    subject = db.Column(db.String(160), nullable=False)
    body = db.Column(db.Text, nullable=False)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    next_attempt_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    started_at = db.Column(db.DateTime)
    delivery_error = db.Column(db.String(60))
    complete = db.Column(db.Boolean, default=False, nullable=False)
    __table_args__ = (db.UniqueConstraint('event_id', 'recipient', name='uq_bst_notice_event_recipient'),)


class BSTConversation(db.Model):
    __tablename__ = 'bst_conversations'
    telegram_user_id = db.Column(db.String(40), primary_key=True)
    state = db.Column(db.JSON, default=dict, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)


class BSTMessage(db.Model):
    """Album buffering, moderation retry, and temporary reminder cleanup."""
    __tablename__ = 'bst_messages'
    id = db.Column(db.Integer, primary_key=True)
    topic_id = db.Column(db.Integer, db.ForeignKey('bst_topics.id'), nullable=False, index=True)
    message_id = db.Column(db.String(80), nullable=False)
    telegram_user_id = db.Column(db.String(40), nullable=False)
    album_id = db.Column(db.String(100), nullable=True, index=True)
    payload = db.Column(db.JSON, default=dict, nullable=False)
    action = db.Column(db.String(20), nullable=False)
    due_at = db.Column(db.DateTime, nullable=False, index=True)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    __table_args__ = (db.UniqueConstraint('topic_id', 'message_id', name='uq_bst_message_location'),)


class TelegramInteraction(db.Model):
    """Durable ownership and expiry for COA prompts and public-results menus."""
    __tablename__ = 'telegram_interactions'

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False)
    chat_id = db.Column(db.String(120), nullable=False)
    thread_id = db.Column(db.String(80), nullable=True)
    telegram_user_id = db.Column(db.String(40), nullable=False)
    bot_message_id = db.Column(db.String(80), nullable=False)
    command_message_id = db.Column(db.String(80), nullable=True)
    is_ephemeral = db.Column(db.Boolean, nullable=False, default=False)
    command_is_ephemeral = db.Column(db.Boolean, nullable=False, default=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    closed_at = db.Column(db.DateTime, nullable=True)
    menu_deleted = db.Column(db.Boolean, nullable=False, default=False)
    command_deleted = db.Column(db.Boolean, nullable=False, default=False)
    cleanup_complete = db.Column(db.Boolean, nullable=False, default=False)
    cleanup_attempts = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=True)
    context_json = db.Column(db.JSON, nullable=True)


class TelegramStatusDigestEvent(db.Model):
    __tablename__ = 'telegram_status_digest_events'

    id = db.Column(db.Integer, primary_key=True)
    chat_id = db.Column(db.String(120), nullable=False, index=True)
    window_bucket = db.Column(db.String(32), nullable=False, index=True)
    event_key = db.Column(db.String(120), nullable=False, index=True)
    test_id = db.Column(db.Integer, nullable=False, index=True)
    test_title = db.Column(db.String(200), nullable=False)
    old_status = db.Column(db.String(20), nullable=False)
    new_status = db.Column(db.String(20), nullable=False)
    mention_usernames = db.Column(db.Text, nullable=True)
    mention_user_ids = db.Column(db.Text, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    due_at = db.Column(_QUEUE_DATETIME, nullable=True, index=True)
    delivery_key = db.Column(db.String(120), nullable=True, index=True)
    targets = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('chat_id', 'window_bucket', 'event_key', name='_tg_digest_chat_window_event_uc'),
    )


class UserDigestEvent(db.Model):
    __tablename__ = 'user_digest_events'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    test_id = db.Column(db.Integer, nullable=False, index=True)
    test_title = db.Column(db.String(200), nullable=False)
    old_status = db.Column(db.String(20), nullable=False)
    new_status = db.Column(db.String(20), nullable=False)
    sent_at = db.Column(db.DateTime, nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


class PaymentOption(db.Model):
    __tablename__ = 'payment_options'

    id = db.Column(db.Integer, primary_key=True)
    label = db.Column(db.String(120), nullable=False)
    method_type = db.Column(db.String(40), nullable=False, index=True)
    proof_image_enabled = db.Column(db.Boolean, default=False, nullable=False)
    proof_transaction_enabled = db.Column(db.Boolean, default=False, nullable=False)
    proof_requirement = db.Column(db.String(12), default='optional', nullable=False)
    recipient_name = db.Column(db.String(120), nullable=True)
    account_handle = db.Column(db.String(200), nullable=True)
    wallet_address = db.Column(db.String(255), nullable=True)
    network = db.Column(db.String(120), nullable=True)
    details = db.Column(db.Text, nullable=True)
    qr_payload_override = db.Column(db.String(500), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    def display_title(self):
        if self.recipient_name:
            return f"{self.label} ({self.recipient_name})"
        return self.label

    @staticmethod
    def _brand_for_method(method):
        method = (method or '').strip().lower()
        brands = {
            'venmo': {
                'provider_name': 'Venmo',
                'icon_class': 'bi bi-wallet2',
                'badge_class': 'text-bg-primary',
            },
            'cashapp': {
                'provider_name': 'Cash App',
                'icon_class': 'bi bi-cash-coin',
                'badge_class': 'text-bg-success',
            },
            'paypal': {
                'provider_name': 'PayPal',
                'icon_class': 'bi bi-paypal',
                'badge_class': 'text-bg-info',
            },
            'crypto': {
                'provider_name': 'Crypto Wallet',
                'icon_class': 'bi bi-currency-bitcoin',
                'badge_class': 'text-bg-warning',
            },
            'other': {
                'provider_name': 'Other',
                'icon_class': 'bi bi-credit-card-2-front',
                'badge_class': 'text-bg-secondary',
            },
        }
        return brands.get(method, brands['other'])

    @staticmethod
    def _crypto_scheme_for_network(network):
        network_key = str(network or '').strip().lower().replace('-', '').replace('_', '').replace(' ', '')
        mapping = {
            'btc': 'bitcoin',
            'bitcoin': 'bitcoin',
            'ltc': 'litecoin',
            'litecoin': 'litecoin',
            'bch': 'bitcoincash',
            'bitcoincash': 'bitcoincash',
            'eth': 'ethereum',
            'ethereum': 'ethereum',
            'erc20': 'ethereum',
            'arbitrum': 'ethereum',
            'optimism': 'ethereum',
            'base': 'ethereum',
            'polygon': 'ethereum',
            'matic': 'ethereum',
            'sol': 'solana',
            'solana': 'solana',
            'trx': 'tron',
            'tron': 'tron',
            'bnb': 'binance',
            'binance': 'binance',
        }
        return mapping.get(network_key, 'crypto')

    def to_payment_profile(self):
        method = (self.method_type or '').strip().lower()
        handle = (self.account_handle or '').strip()
        wallet = (self.wallet_address or '').strip()
        network = (self.network or '').strip()
        override = (self.qr_payload_override or '').strip()

        brand = self._brand_for_method(method)
        profile = {
            'provider_name': brand['provider_name'],
            'icon_class': brand['icon_class'],
            'badge_class': brand['badge_class'],
            'destination_label': 'Destination',
            'destination_value': '',
            'payment_link': '',
            'qr_payload': '',
            'link_type': 'none',
            'mobile_action_label': 'Open payment app',
            'desktop_action_label': 'Open payment page',
            'copy_value': '',
        }

        if method == 'venmo':
            normalized = handle.lstrip('@').strip()
            if normalized:
                encoded = quote(normalized, safe='._-')
                profile['destination_label'] = 'Venmo Handle'
                profile['destination_value'] = f"@{normalized}"
                profile['payment_link'] = f"https://venmo.com/{encoded}"
                profile['qr_payload'] = profile['payment_link']
                profile['link_type'] = 'web'

        elif method == 'cashapp':
            normalized = handle.lstrip('@$').strip()
            if normalized:
                encoded = quote(normalized, safe='._-')
                profile['destination_label'] = 'Cash App Cashtag'
                profile['destination_value'] = f"${normalized}"
                profile['payment_link'] = f"https://cash.app/${encoded}"
                profile['qr_payload'] = profile['payment_link']
                profile['link_type'] = 'web'

        elif method == 'paypal':
            normalized = handle.strip('/').strip()
            if normalized:
                encoded = quote(normalized, safe='._-')
                profile['destination_label'] = 'PayPal Username'
                profile['destination_value'] = normalized
                profile['payment_link'] = f"https://paypal.me/{encoded}"
                profile['qr_payload'] = profile['payment_link']
                profile['link_type'] = 'web'

        elif method == 'crypto':
            if wallet:
                scheme = self._crypto_scheme_for_network(network)
                profile['destination_label'] = 'Wallet Address'
                profile['destination_value'] = wallet
                if scheme == 'crypto':
                    profile['payment_link'] = f"crypto:{wallet}"
                else:
                    profile['payment_link'] = f"{scheme}:{wallet}"
                profile['qr_payload'] = profile['payment_link']
                profile['link_type'] = 'uri'
                profile['mobile_action_label'] = 'Open wallet'
                profile['desktop_action_label'] = 'Copy wallet URI'

        else:
            candidate = handle or wallet
            if candidate:
                profile['destination_label'] = 'Destination'
                profile['destination_value'] = candidate
                if candidate.lower().startswith(('http://', 'https://')):
                    profile['payment_link'] = candidate
                    profile['qr_payload'] = candidate
                    profile['link_type'] = 'web'
                else:
                    profile['qr_payload'] = candidate

        if override:
            profile['qr_payload'] = override
            if not profile['payment_link'] and override.lower().startswith(('http://', 'https://', 'bitcoin:', 'ethereum:', 'solana:', 'tron:', 'litecoin:', 'bitcoincash:', 'binance:', 'crypto:')):
                profile['payment_link'] = override
                profile['link_type'] = 'web' if override.lower().startswith(('http://', 'https://')) else 'uri'

        if not profile['destination_value']:
            profile['destination_value'] = handle or wallet
        profile['copy_value'] = profile['payment_link'] or profile['destination_value'] or profile['qr_payload']

        return profile

    def to_qr_payload(self):
        return self.to_payment_profile().get('qr_payload') or ''

    def __repr__(self):
        return f'<PaymentOption {self.id} {self.label}>'


class GroupTest(db.Model):
    __tablename__ = 'group_tests'
    
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    start_date = db.Column(db.Date, nullable=True)
    
    # Original spreadsheet fields
    vendor = db.Column(db.String(120), nullable=True)
    batch_number = db.Column(db.String(100), nullable=True)
    compound = db.Column(db.String(100), nullable=True)
    size = db.Column(db.String(50), nullable=True)  # e.g. "10x 10mg vials"
    
    status = db.Column(db.String(20), default='recruiting', nullable=False, index=True)
    # Allowed: recruiting, testing, ready_for_payment, closed
    costs_frozen = db.Column(db.Boolean, default=False, nullable=False)
    costs_frozen_at = db.Column(db.DateTime, nullable=True)
    costs_frozen_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    cost_snapshot = db.Column(db.JSON, nullable=True)
    late_buy_in_amount = db.Column(db.Numeric(12, 2), nullable=True)
    cost_revision = db.Column(db.Integer, default=1, nullable=False)
    __mapper_args__ = {'version_id_col': cost_revision}
    
    # Lab testing costs and provider details
    lab_name = db.Column(db.String(200), nullable=True)
    # Example: [{"name": "MASS, PURITY + ID", "price": 360.0, "vials_needed": 1}, {"name": "STERILITY", "price": 290.0, "vials_needed": 0}]
    lab_test_details = db.Column(db.JSON, nullable=True)
    total_lab_cost = db.Column(db.Float, default=0.0, nullable=False)
    shipping_cost = db.Column(db.Float, default=0.0, nullable=False)  # Shipment to lab
    donor_shipping_cost = db.Column(db.Float, default=0.0, nullable=False)  # Shipment from donor(s) to organizer
    donor_shipping_reimbursement = db.Column(db.String(40), default='credit', nullable=False)  # credit or participant
    donor_shipping_reimbursed_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    
    # Admin tracking
    order_number = db.Column(db.String(100), nullable=True)
    quote_number = db.Column(db.String(100), nullable=True)
    
    # Results - only shown to approved participants when status == 'closed'
    results_link = db.Column(db.String(500), nullable=True)
    results_image_key = db.Column(db.String(500), nullable=True)
    results_posted_at = db.Column(db.DateTime, nullable=True)
    
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    
    # Configurable refund (from original INPUTS row)
    refund_per_donor = db.Column(db.Float, default=20.0, nullable=False)
    
    # Relationships
    participations = db.relationship(
        'Participation', 
        backref='group_test', 
        lazy='dynamic',
        cascade='all, delete-orphan',
        order_by='Participation.requested_at'
    )
    tags = db.relationship(
        'Tag',
        secondary=group_test_tags,
        lazy='select',
        order_by='Tag.name',
    )
    payment_options = db.relationship(
        'PaymentOption',
        secondary=group_test_payment_options,
        lazy='select',
        order_by='PaymentOption.label',
    )

    def set_tags(self, tags):
        self.tags = tags

    def tag_names(self):
        return ', '.join(tag.name for tag in self.tags)

    def primary_tag(self):
        return self.tags[0].name if self.tags else ''
    
    @property
    def approved_participations(self):
        """Query helper for approved only."""
        return self.participations.filter_by(approved=True)
    
    @property
    def num_approved(self) -> int:
        return self.approved_participations.count()
    
    @property
    def num_donors(self) -> int:
        return self.approved_participations.filter_by(vial_donor=True).count()
    
    @property
    def num_non_donors(self) -> int:
        return self.num_approved - self.num_donors
    
    @property
    def costs_locked(self):
        return bool(self.costs_frozen or self.status != 'recruiting')

    @property
    def late_buy_in_price(self):
        from .costs import legacy_snapshot
        if self.late_buy_in_amount is not None:
            return self.late_buy_in_amount
        if self.costs_locked:
            snapshot = self.cost_snapshot or legacy_snapshot(self)
            if snapshot.get('total_non_donors', 0):
                price = snapshot.get('non_donor_pays')
                return price if price is not None and price >= 0 else None
        return None

    def calculate_costs(self):
        from .costs import legacy_snapshot
        snapshot = (self.cost_snapshot or legacy_snapshot(self)) if self.costs_locked else self.calculate_live_costs()
        result = {key: value for key, value in snapshot.items() if key != 'participant_ids'}
        result.update(costs_frozen=self.costs_locked,
                      late_buy_in_count=self.participations.filter_by(approved=True, is_late_buy_in=True).count(),
                      late_buy_in_amount=float(self.late_buy_in_price) if self.late_buy_in_price is not None else None)
        return result

    def calculate_live_costs(self):
        """
        Rigorous cost calculation logic matching & improving on original spreadsheet.
        
        Assumptions (documented for transparency & auditability):
        - Total fixed costs = lab + shipping.
        - Donors (vial providers) receive a fixed refund_per_donor credit (admin configurable, default $20).
        - To keep pool fair: non-donors pay a small uplift to fund the donor refunds.
        - Edge cases handled: 0 participants, 0 donors, 0 non-donors.
        
        Returns dict with all values for templates + admin views.
        """
        funding = self.participations.filter_by(approved=True, is_late_buy_in=False)
        n_part = funding.count()
        n_donors = funding.filter_by(vial_donor=True).count()
        n_non = n_part - n_donors
        
        total_fixed = (self.total_lab_cost or 0.0) + (self.shipping_cost or 0.0) + (self.donor_shipping_cost or 0.0)
        refund_per = self.refund_per_donor or 0.0
        total_refund_pool = refund_per * n_donors if n_donors > 0 else 0.0
        donor_shipping_cost = self.donor_shipping_cost or 0.0
        
        if n_part == 0:
            return {
                'total_participants': 0,
                'total_donors': 0,
                'total_non_donors': 0,
                'total_fixed_cost': round(total_fixed, 2),
                'total_refund_pool': round(total_refund_pool, 2),
                'donor_shipping_cost': round(self.donor_shipping_cost or 0.0, 2),
                'base_per_person': 0.0,
                'donor_pays': 0.0,
                'non_donor_pays': 0.0,
                'effective_donor_refund': round(refund_per, 2),
                'message': 'No approved participants yet.'
            }
        
        # Base share of fixed costs
        base_share = total_fixed / n_part
        
        if n_non == 0:
            # If there are no non-donors, the donor still receives the refund credit as a negative balance.
            donor_pays = round(base_share - refund_per, 2)
            non_donor_pays = 0.0
        else:
            # Non-donors fund the refund pool via uplift, and donors can end up with a negative balance
            # when the refund exceeds their base share.
            uplift_per_non = total_refund_pool / n_non if n_non > 0 else 0.0
            non_donor_pays = round(base_share + uplift_per_non, 2)
            donor_pays = round(base_share - refund_per, 2)

        if donor_shipping_cost > 0 and self.donor_shipping_reimbursement == 'credit' and n_donors > 0:
            donor_pays = round(donor_pays - donor_shipping_cost / n_donors, 2)
        
        return {
            'total_participants': n_part,
            'total_donors': n_donors,
            'total_non_donors': n_non,
            'total_fixed_cost': round(total_fixed, 2),
            'total_refund_pool': round(total_refund_pool, 2),
            'base_per_person': round(base_share, 2),
            'donor_pays': donor_pays,
            'non_donor_pays': non_donor_pays,
            'effective_donor_refund': round(refund_per, 2),
            'message': None
        }
    
    def can_user_see(self, user) -> bool:
        """Visibility rule exactly as specified."""
        if user.is_admin:
            return True
        if self.status == 'recruiting':
            return True
        # member-only phases: only approved participants
        if self.status in ('testing', 'ready_for_payment', 'closed'):
            return self.participations.filter_by(user_id=user.id, approved=True).first() is not None
        return False

    def is_hidden_for_user(self, user) -> bool:
        if not user or not getattr(user, 'is_authenticated', False):
            return False
        return DashboardHiddenGroupTest.query.filter_by(user_id=user.id, group_test_id=self.id).first() is not None
    
    def __repr__(self):
        return f'<GroupTest {self.id} {self.title} [{self.status}]>'


class Participation(db.Model):
    """
    Join/Participation record. Created on request (approved=False), promoted by admin.
    Captures all original spreadsheet columns + payment tracking.
    """
    __tablename__ = 'participations'
    __table_args__ = (
        db.UniqueConstraint('group_test_id', 'user_id', name='_group_test_user_uc'),
    )
    
    id = db.Column(db.Integer, primary_key=True)
    group_test_id = db.Column(db.Integer, db.ForeignKey('group_tests.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    
    # Core participant data (from request form + admin edits)
    name = db.Column(db.String(120), nullable=True)
    tg_username = db.Column(db.String(80), nullable=True)
    verified = db.Column(db.Boolean, default=False)
    active = db.Column(db.Boolean, default=True)
    order_status = db.Column(db.String(50), default='pending')  # pending, ordered, received, etc.
    us_based = db.Column(db.Boolean, default=True)
    vial_donor = db.Column(db.Boolean, default=False)
    state = db.Column(db.String(50), nullable=True)
    pay_vial_collector = db.Column(db.Boolean, default=False)
    pay_lab = db.Column(db.Boolean, default=False)
    paid_lab = db.Column(db.Boolean, default=False)          # Admin verification only

    # Financial tracking (admin or future auto)
    amount_owed = db.Column(db.Float, default=0.0)
    amount_paid = db.Column(db.Float, default=0.0)           # Self-reported by participant
    # Participant payment claims raise an Action Queue item; only an
    # administrator confirmation sets paid_lab.
    payment_claimed_at = db.Column(db.DateTime, nullable=True)
    payment_verified_at = db.Column(db.DateTime, nullable=True)
    payment_verified_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    preferred_payment_option_id = db.Column(db.Integer, db.ForeignKey('payment_options.id'), nullable=True)
    preferred_payment_snapshot = db.Column(db.Text, nullable=True)
    payment_revision = db.Column(db.Integer, default=0, nullable=False)
    is_late_buy_in = db.Column(db.Boolean, default=False, nullable=False)
    __mapper_args__ = {'version_id_col': payment_revision}
    notes = db.Column(db.Text, nullable=True)
    
    requested_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    approved = db.Column(db.Boolean, default=False, nullable=False, index=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    denied = db.Column(db.Boolean, default=False, nullable=False, index=True)
    denied_at = db.Column(db.DateTime, nullable=True)
    denied_reason = db.Column(db.Text, nullable=True)

    preferred_payment_option = db.relationship('PaymentOption', lazy='joined')
    payment_submissions = db.relationship(
        'PaymentSubmission', backref='participation', cascade='all, delete-orphan',
        order_by='PaymentSubmission.id.desc()', lazy='selectin',
    )
    
    def update_amount_owed(self, costs_dict):
        """Helper to sync individual owed based on role (donor vs non). Call after approve or recalc."""
        if self.vial_donor:
            self.amount_owed = costs_dict.get('donor_pays', 0.0)
        else:
            self.amount_owed = costs_dict.get('non_donor_pays', 0.0)

    @property
    def current_payment_submission(self):
        return next((report for report in self.payment_submissions if not report.archived_by_merge), None)

    @property
    def balance_due(self):
        return round(max((self.amount_owed or 0) - (self.amount_paid or 0), 0), 2)

    @property
    def payment_claim_pending(self):
        return bool(self.approved and not self.paid_lab and self.payment_claimed_at)

    def __repr__(self):
        return f'<Participation user={self.user_id} test={self.group_test_id} approved={self.approved}>'


class PaymentSubmission(db.Model):
    """An immutable report payload; decisions retain the evidence reviewed."""
    __tablename__ = 'payment_submissions'

    id = db.Column(db.Integer, primary_key=True)
    participation_id = db.Column(db.Integer, db.ForeignKey('participations.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    method_snapshot = db.Column(db.JSON, nullable=False)
    transaction_id = db.Column(db.String(255), nullable=True)
    image_key = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(16), default='pending', nullable=False)
    submitted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    denial_reason = db.Column(db.String(1000), nullable=True)
    archived_by_merge = db.Column(db.Boolean, default=False, nullable=False)


class BrandingState(db.Model):
    __tablename__ = 'branding_state'
    id = db.Column(db.Integer, primary_key=True)
    version = db.Column(db.Integer, nullable=False, default=1)
    draft = db.Column(db.JSON, nullable=False, default=dict)
    published = db.Column(db.JSON, nullable=False, default=dict)
    __mapper_args__ = {'version_id_col': version}


class BrandingRevision(db.Model):
    __tablename__ = 'branding_revisions'
    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, nullable=False)
    action = db.Column(db.String(20), nullable=False)
    settings = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class BrandingAsset(db.Model):
    __tablename__ = 'branding_assets'
    id = db.Column(db.String(32), primary_key=True)
    data = deferred(db.Column(db.LargeBinary(length=4194304), nullable=False))
    icon_data = deferred(db.Column(db.LargeBinary(length=4194304), nullable=False))
    width = db.Column(db.Integer, nullable=False)
    height = db.Column(db.Integer, nullable=False)
    published = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class AccountMergeAudit(db.Model):
    __tablename__ = 'account_merge_audits'
    id = db.Column(db.Integer, primary_key=True)
    performed_by_id = db.Column(db.Integer, nullable=False)
    primary_user_id = db.Column(db.Integer, nullable=False)
    duplicate_user_id = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    details = db.Column(db.JSON, nullable=False)


from .usernames import install_username_policy
install_username_policy(User)


class ProductIndex(db.Model):
    """Candidate accelerator only. Access and full matching always use live records."""
    __tablename__ = 'public_product_index'
    result_id = db.Column(db.Integer, db.ForeignKey('public_results.id', ondelete='CASCADE'), primary_key=True)
    version = db.Column(db.String(64), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    name = db.Column(db.String(150), nullable=False, index=True)


class PublicBotFact(db.Model):
    """Explicitly published, administrator-authored notes shared by both bots."""
    __tablename__ = 'public_bot_facts'
    __table_args__ = {'sqlite_autoincrement': True}
    id = db.Column(db.Integer, primary_key=True)
    body = db.Column(db.String(600), nullable=False)
    fingerprint = db.Column(db.String(64), nullable=False, unique=True)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class BotFactTerm(db.Model):
    """Search keys maintained transactionally with each public note."""
    __tablename__ = 'bot_fact_terms'
    term = db.Column(db.String(80), primary_key=True)
    fact_id = db.Column(db.Integer, db.ForeignKey('public_bot_facts.id', ondelete='CASCADE'),
                        primary_key=True, index=True)
