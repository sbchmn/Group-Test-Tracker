"""GTM administration for the same BST policies and decisions used by the bot."""
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort
from flask_login import login_required, current_user
from flask_wtf import FlaskForm
from wtforms import StringField, IntegerField, BooleanField, TextAreaField, SelectField, HiddenField
from wtforms.validators import DataRequired, Length, NumberRange, Email, Optional
from sqlalchemy.exc import IntegrityError

from . import db
from .models import (BSTCooldownOverride, BSTCooldownPool, BSTGroupDelegate, BSTSellerReport, BSTSellerStrike,
                     BSTTopic, BSTVendor, BSTEvent, BSTVouch)
from .routes import admin_required, enforce_managed_tenant_contract
from . import bst_service as bst
from . import bst_reputation as reputation
from . import bst_cooldowns as cooldowns
from . import bst_seller_moderation as seller_moderation

bst_bp = Blueprint('bst', __name__)
bst_bp.before_request(enforce_managed_tenant_contract)


class TopicForm(FlaskForm):
    name = StringField('Topic label', validators=[DataRequired(), Length(max=160)])
    chat_id = StringField('Telegram group Chat ID', validators=[DataRequired(), Length(max=80)])
    thread_id = IntegerField('Topic ID', validators=[DataRequired(), NumberRange(min=1)])
    enabled = BooleanField('Enable vendor-only posting enforcement')
    version = HiddenField()


for _key, (_label, _default) in bst.OPTIONS.items():
    setattr(TopicForm, _key, BooleanField(_label, default=_default))


class VendorForm(FlaskForm):
    topic_id = SelectField('BST topic', coerce=int, validators=[DataRequired()])
    telegram_user_id = StringField('Numeric Telegram user ID', validators=[DataRequired(), Length(max=20)])
    vendor_name = StringField('Vendor name', validators=[Optional(), Length(max=160)])
    email = StringField('Email', validators=[Optional(), Email(), Length(max=254)])
    guarantees = TextAreaField('Vendor guarantees', validators=[Optional(), Length(max=3000)])
    dispute_contact = TextAreaField('Dispute resolution contact', validators=[Optional(), Length(max=3000)])
    dispute_process = TextAreaField('Dispute resolution process', validators=[Optional(), Length(max=3000)])


@bst_bp.route('/admin/bst')
@login_required
@admin_required
def index():
    topics = BSTTopic.query.order_by(BSTTopic.name).all()
    query = BSTVendor.query.join(BSTTopic)
    selected_topic = request.args.get('topic', type=int)
    status = request.args.get('status', 'all')
    search = request.args.get('q', '').strip()
    if selected_topic:
        group_id = db.session.query(BSTTopic.group_id).filter_by(id=selected_topic).scalar_subquery()
        query = query.filter(BSTVendor.group_id == group_id)
    if status == 'approved':
        query = query.filter(BSTVendor.is_approved.is_(True))
    elif status in {'pending', 'draft', 'changes', 'denied', 'revoked'}:
        query = query.filter(BSTVendor.status == status)
    if search:
        from sqlalchemy import or_, cast, String
        query = query.filter(or_(BSTVendor.telegram_user_id.ilike(f'%{search}%'), cast(BSTVendor.draft, String).ilike(f'%{search}%')))
    vendors = query.order_by(BSTVendor.created_at.desc(), BSTVendor.id.desc()).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=25, error_out=False)
    return render_template('admin/bst/index.html', topics=topics, vendors=vendors, selected_topic=selected_topic, status=status, search=search, bst=bst)


@bst_bp.route('/admin/bst/topics/new', methods=['GET', 'POST'])
@bst_bp.route('/admin/bst/topics/<int:topic_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def topic_settings(topic_id=None):
    topic = db.get_or_404(BSTTopic, topic_id) if topic_id else None
    form = TopicForm()
    if form.validate_on_submit():
        try:
            topic = bst.save_topic(form.chat_id.data, form.thread_id.data, form.name.data,
                                   {key: getattr(form, key).data for key in bst.OPTIONS}, form.enabled.data,
                                   topic, int(form.version.data or 0), web_user=current_user)
            flash('BST topic settings saved.', 'success')
            return redirect(url_for('bst.topic_settings', topic_id=topic.id))
        except (bst.BSTError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
    if not form.is_submitted() and topic:
        form.name.data, form.chat_id.data, form.thread_id.data = topic.name, topic.chat_id, topic.thread_id
        form.enabled.data, form.version.data = topic.enabled, str(topic.version)
        for key, value in bst.options(topic).items():
            getattr(form, key).data = value
    pools = BSTCooldownPool.query.filter_by(group_id=topic.group_id).order_by(BSTCooldownPool.name).all() if topic else []
    assignments = BSTTopic.query.filter_by(group_id=topic.group_id).order_by(BSTTopic.name).all() if topic else []
    delegates = BSTGroupDelegate.query.filter_by(group_id=topic.group_id).order_by(
        BSTGroupDelegate.telegram_user_id).limit(100).all() if topic else []
    levels = '\n'.join(' | '.join(map(str, level)) for level in reputation.levels(topic.group)) if topic else ''
    pool = next((entry for entry in pools if entry.id == topic.cooldown_pool_id), None) if topic else None
    benefits = '\n'.join(f'{threshold} | {allowance} | {minutes}'
                         for threshold, (allowance, minutes) in (pool.rank_benefits or {}).items()) if pool else ''
    return render_template('admin/bst/topic.html', form=form, topic=topic, bst=bst,
                           pools=pools, assignments=assignments, delegates=delegates, reputation_levels=levels,
                           rank_benefits=benefits)


@bst_bp.post('/admin/bst/topics/<int:topic_id>/approval-mode')
@login_required
@admin_required
def approval_mode(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    try:
        bst.set_approval_mode(topic, request.form.get('approval_mode'), web_user=current_user)
        flash('Group approval mode saved.', 'success')
    except bst.BSTError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


@bst_bp.post('/admin/bst/topics/<int:topic_id>/cooldown')
@login_required
@admin_required
def cooldown(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    try:
        pool_id = int(request.form.get('pool_id') or 0)
        cooldowns.configure(topic, pool_id, request.form.get('name'), request.form.get('minutes', type=int),
                            request.form.get('allowance', type=int), web_user=current_user)
        flash('Cooldown settings saved.', 'success')
    except bst.BSTError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except (ValueError, IntegrityError):
        db.session.rollback()
        flash('Choose a valid pool and a name unique to this group.', 'danger')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


@bst_bp.post('/admin/bst/topics/<int:topic_id>/delegates')
@login_required
@admin_required
def delegate(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    try:
        bst.set_delegate(topic, request.form.get('telegram_user_id'), request.form.getlist('permission'),
                         web_user=current_user)
        flash('Group permissions saved.', 'success')
    except (bst.BSTError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, bst.BSTError) else 'The grant changed. Reload and try again.', 'danger')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


@bst_bp.post('/admin/bst/topics/<int:topic_id>/rank-benefits')
@login_required
@admin_required
def rank_benefits(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    try:
        cooldowns.configure_rank_benefits(topic, request.form.get('benefits', ''), web_user=current_user)
        flash('Rank benefits saved for the shared cooldown pool.', 'success')
    except bst.BSTError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


@bst_bp.post('/admin/bst/topics/<int:topic_id>/reputation')
@login_required
@admin_required
def configure_reputation(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    try:
        reputation.configure(topic, request.form.get('levels', ''), request.form.get('sync_tags') == '1',
                             daily_limit=request.form.get('vouch_daily_limit', 0, type=int),
                             gap_minutes=request.form.get('vouch_gap_minutes', 0, type=int),
                             web_user=current_user)
        flash('Group reputation settings saved.', 'success')
    except bst.BSTError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


@bst_bp.post('/admin/bst/topics/<int:topic_id>/marketplace')
@login_required
@admin_required
def marketplace_visibility(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    reputation.configure_marketplace(topic, request.form.get('directory') == '1',
                                     request.form.get('leaderboard') == '1',
                                     show_strike_count=request.form.get('strike_count') == '1', web_user=current_user)
    flash('Group marketplace visibility saved.', 'success')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


@bst_bp.route('/admin/bst/vendors/new', methods=['GET', 'POST'])
@login_required
@admin_required
def create_vendor():
    form = VendorForm()
    form.topic_id.choices = [(t.id, t.name) for t in BSTTopic.query.order_by(BSTTopic.name).all()]
    if form.validate_on_submit():
        try:
            topic = db.get_or_404(BSTTopic, form.topic_id.data)
            vendor = bst.preapprove(topic, form.telegram_user_id.data,
                                    {field: getattr(form, field).data for field in bst.FIELDS}, web_user=current_user)
            flash('Vendor created and approved. Required email verification still applies before posting.', 'success')
            return redirect(url_for('bst.vendor_detail', vendor_id=vendor.id))
        except bst.BSTError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
    return render_template('admin/bst/create_vendor.html', form=form)


@bst_bp.route('/admin/bst/vendors/<int:vendor_id>')
@login_required
@admin_required
def vendor_detail(vendor_id):
    vendor = db.get_or_404(BSTVendor, vendor_id)
    history = BSTEvent.query.filter_by(vendor_id=vendor.id).order_by(BSTEvent.created_at.desc(), BSTEvent.id.desc()).limit(100).all()
    snapshots = BSTEvent.query.filter_by(vendor_id=vendor.id, action='migration_snapshot').order_by(BSTEvent.id).all()
    reports = BSTSellerReport.query.filter_by(vendor_id=vendor.id).order_by(
        BSTSellerReport.closed_at.is_not(None), BSTSellerReport.id.desc()).paginate(
            page=max(1, request.args.get('report_page', 1, type=int)), per_page=20, error_out=False)
    strikes = BSTSellerStrike.query.filter_by(vendor_id=vendor.id).order_by(BSTSellerStrike.id.desc()).paginate(
        page=max(1, request.args.get('strike_page', 1, type=int)), per_page=20, error_out=False)
    pools = BSTCooldownPool.query.filter_by(group_id=vendor.group_id).order_by(BSTCooldownPool.name).all()
    overrides = {row.pool_id: row for row in BSTCooldownOverride.query.filter_by(vendor_id=vendor.id)}
    vouches = BSTVouch.query.filter_by(vendor_id=vendor.id, state='active').order_by(BSTVouch.voucher_id).paginate(
        page=max(1, request.args.get('vouch_page', 1, type=int)), per_page=25, error_out=False)
    return render_template('admin/bst/vendor.html', vendor=vendor, history=history, bst=bst, vouches=vouches,
                           snapshots=snapshots, reports=reports, strikes=strikes, pools=pools, overrides=overrides,
                           reputation=reputation.reputation(vendor),
                           queue=request.args.get('return_to') == 'queue')


@bst_bp.route('/admin/bst/vendors/<int:vendor_id>/decision', methods=['POST'])
@login_required
@admin_required
def decision(vendor_id):
    vendor = db.get_or_404(BSTVendor, vendor_id)
    try:
        hours = request.form.get('suspension_hours', '').strip()
        bst.decide(vendor, request.form.get('action'), int(request.form.get('version', 0)),
                   request.form.get('reason', ''), web_user=current_user,
                   suspension_hours=int(hours) if hours else None)
        flash('BST decision saved. The applicant notification is queued.', 'success')
        if request.form.get('return_to') == 'queue':
            return redirect(url_for('main.action_queue', **{key: request.form.get(key, '') for key in ('q', 'status', 'page', 'type')}))
    except (bst.BSTError, ValueError) as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('bst.vendor_detail', vendor_id=vendor.id,
                            **{key: request.form.get(key, '') for key in ('return_to', 'q', 'status', 'page', 'type')}))


@bst_bp.post('/admin/bst/vendors/<int:vendor_id>/vouches/<voucher_id>/invalidate')
@login_required
@admin_required
def invalidate_vouch(vendor_id, voucher_id):
    vendor = db.get_or_404(BSTVendor, vendor_id)
    try:
        reputation.record_vouch(vendor, voucher_id, 'invalidate', request.form.get('reason', ''),
                                web_user=current_user, expected_version=request.form.get('version', type=int))
        flash('Vouch invalidated.', 'success')
    except bst.BSTError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('bst.vendor_detail', vendor_id=vendor_id))


@bst_bp.post('/admin/bst/vendors/<int:vendor_id>/moderation')
@login_required
@admin_required
def seller_discipline(vendor_id):
    vendor = db.get_or_404(BSTVendor, vendor_id)
    action = request.form.get('action')
    reason = request.form.get('moderation_reason', '')
    record_id = request.form.get('record_id', type=int)
    try:
        if action == 'close_report':
            seller_moderation.close_report(vendor, record_id, reason, web_user=current_user)
        else:
            seller_moderation.discipline(vendor, action, reason, web_user=current_user, strike_id=record_id)
        flash('Seller moderation record saved.', 'success')
    except bst.BSTError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('bst.vendor_detail', vendor_id=vendor_id))


@bst_bp.post('/admin/bst/vendors/<int:vendor_id>/allowance')
@login_required
@admin_required
def seller_allowance(vendor_id):
    vendor = db.get_or_404(BSTVendor, vendor_id)
    try:
        cooldowns.change_seller_allowance(
            vendor, request.form.get('pool_id', type=int), request.form.get('action'), request.form.get('reason'),
            request.form.get('allowance', type=int), request.form.get('minutes', type=int),
            request.form.get('hours', type=int), web_user=current_user,
        )
        flash('Seller cooldown adjustment saved.', 'success')
    except bst.BSTError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('bst.vendor_detail', vendor_id=vendor_id))
