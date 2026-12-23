"""GTM administration for the same BST policies and decisions used by the bot."""
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort
from flask_login import login_required, current_user
from flask_wtf import FlaskForm
from wtforms import StringField, IntegerField, BooleanField, TextAreaField, SelectField, HiddenField
from wtforms.validators import DataRequired, InputRequired, Length, NumberRange, Email, Optional
from sqlalchemy.exc import IntegrityError

from . import db
from .models import (BSTCooldownOverride, BSTCooldownPool, BSTGroupDelegate, BSTSellerReport, BSTSellerStrike,
                     BSTTopic, BSTVendor, BSTEvent, BSTVouch)
from .routes import admin_required, enforce_managed_tenant_contract
from . import bst_service as bst
from . import bst_reputation as reputation
from . import bst_cooldowns as cooldowns
from . import bst_seller_moderation as seller_moderation
from . import bst_applications as applications
from . import bst_tags
from . import bst_health
from .admin_queue import pending_vendors

bst_bp = Blueprint('bst', __name__)
bst_bp.before_request(enforce_managed_tenant_contract)


class TopicForm(FlaskForm):
    name = StringField('Topic label', validators=[DataRequired(), Length(max=160)])
    chat_id = StringField('Telegram group Chat ID', validators=[DataRequired(), Length(max=80)])
    thread_id = IntegerField('Topic ID (0 for ordinary groups, 1 for General)', validators=[InputRequired(), NumberRange(min=0)])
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


def marketplace_location(code):
    return BSTTopic.query.filter_by(code=code, enabled=True).first_or_404()


@bst_bp.get('/bst/market/<code>')
@login_required
def marketplace(code):
    topic = marketplace_location(code)
    if not (topic.group.show_directory or topic.group.show_leaderboard):
        abort(404)
    default_view = 'directory' if topic.group.show_directory else 'leaderboard'
    view = request.args.get('view', default_view)
    page = request.args.get('page', 1, type=int)
    if not 1 <= page <= 10001:
        abort(404)
    search = request.args.get('q', '').strip()[:80] if view != 'leaderboard' else ''
    try:
        sellers = reputation.marketplace_sellers(topic, current_user.telegram_user_id, view, page - 1, search)
    except bst.BSTError:
        abort(404)
    entries = [(vendor.id, vendor.approved.get('vendor_name') or 'Seller',
                reputation.current_level(vendor, count)[1], count) for vendor, count in sellers[:8]]
    return render_template('bst/marketplace.html', topic=topic, entries=entries, view=view, page=page,
                           search=search, has_next=len(sellers) > 8, telegram_url=bst.start_link(topic, 'bsm'))


@bst_bp.get('/bst/market/<code>/sellers/<int:vendor_id>')
@login_required
def seller_profile(code, vendor_id):
    topic = marketplace_location(code)
    try:
        profile = reputation.seller_profile(topic, vendor_id, current_user.telegram_user_id)
    except bst.BSTError:
        abort(404)
    vouch = bst.start_link(topic, 'bsv')
    report = bst.start_link(topic, 'bsp')
    return render_template('bst/seller_profile.html', topic=topic, profile=profile,
                           vouch_url=f'{vouch}_{vendor_id}' if vouch else None,
                           report_url=f'{report}_{vendor_id}' if report else None)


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
            enabled = bool(topic and topic.enabled and form.enabled.data)
            topic = bst.save_topic(form.chat_id.data, form.thread_id.data, form.name.data,
                                   {key: getattr(form, key).data for key in bst.OPTIONS}, enabled,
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
    app_config = applications.definition(topic.group) if topic else None
    app_questions = '\n'.join(f'{key} | {"required" if required else "optional"} | {label}'
                              for key, label, required in app_config['questions']) if app_config else ''
    return render_template('admin/bst/topic.html', form=form, topic=topic, bst=bst,
                           pool=pool, pools=pools, assignments=assignments, delegates=delegates, reputation_levels=levels,
                           rank_benefits=benefits, app_config=app_config, app_questions=app_questions)


@bst_bp.post('/admin/bst/topics/<int:topic_id>/activate')
@login_required
@admin_required
def activate_topic(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    if not topic.enabled:
        try:
            bst.save_topic(topic.chat_id, topic.thread_id, topic.name, bst.options(topic), True,
                           topic, request.form.get('version', type=int), web_user=current_user)
            flash('B/S/T moderation is active for this location.', 'success')
        except bst.BSTError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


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


@bst_bp.post('/admin/bst/topics/<int:topic_id>/application')
@login_required
@admin_required
def application_definition(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    try:
        applications.configure(topic, request.form.get('questions', ''), request.form.get('rules', ''),
                               request.form.get('verify_application_email') == '1',
                               request.form.get('revision', 0, type=int), web_user=current_user)
        flash('Application questions saved.', 'success')
    except bst.BSTError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


@bst_bp.post('/admin/bst/topics/<int:topic_id>/tag-sync')
@login_required
@admin_required
def tag_sync(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    bst_tags.configure(topic, conflict=request.form.get('conflict') or None, force=True, web_user=current_user)
    flash('Member-tag synchronization queued.', 'success')
    return redirect(url_for('bst.topic_settings', topic_id=topic.id))


@bst_bp.route('/admin/bst/topics/<int:topic_id>/health', methods=['GET', 'POST'])
@login_required
@admin_required
def integration_health(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    if request.method == 'POST':
        try:
            count = bst_health.retry_deletions(topic, web_user=current_user)
            flash(f'{count} deletion retries queued.', 'success')
        except bst.BSTError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
        return redirect(url_for('bst.integration_health', topic_id=topic.id))
    verification, counters = bst_health.diagnostics(topic)
    return render_template('admin/bst/health.html', topic=topic, verification=verification, counters=counters)


@bst_bp.post('/admin/bst/topics/<int:topic_id>/cooldown')
@login_required
@admin_required
def cooldown(topic_id):
    topic = db.get_or_404(BSTTopic, topic_id)
    try:
        pool_id = int(request.form.get('pool_id') or 0)
        name = request.form.get('name', '').strip()
        minutes = int(request.form['minutes']) if request.form.get('minutes') else None
        allowance = int(request.form['allowance']) if request.form.get('allowance') else None
        if request.form.get('action') != 'confirm':
            change = cooldowns.preview(topic, pool_id, name, minutes, allowance, web_user=current_user)
            return render_template('admin/bst/cooldown_preview.html', topic=topic, change=change, pool_id=pool_id)
        expected = request.form.get('expected', '')
        if len(expected) != 64:
            raise bst.BSTError('Preview the cooldown change before confirming it.')
        cooldowns.configure(topic, pool_id, name, minutes, allowance, web_user=current_user, expected=expected)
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
                             observed_days=request.form.get('vouch_observed_days', type=int),
                             allow_unknown=request.form.get('vouch_allow_unknown') == '1',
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
                                     show_strike_count=request.form.get('strike_count') == '1',
                                     show_strike_summaries=request.form.get('strike_summaries') == '1', web_user=current_user)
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
            data = {field: getattr(form, field).data for field in bst.FIELDS}
            for key in applications.questions(topic.group).keys() - bst.FIELDS.keys():
                data[key] = request.form.get(f'answer_{topic.id}_{key}')
            vendor = bst.preapprove(topic, form.telegram_user_id.data, data, web_user=current_user)
            flash('Vendor created and approved. Required email verification still applies before posting.', 'success')
            return redirect(url_for('bst.vendor_detail', vendor_id=vendor.id))
        except bst.BSTError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
    custom = {topic.id: {key: label for key, label in applications.questions(topic.group).items() if key not in bst.FIELDS}
              for topic in BSTTopic.query.order_by(BSTTopic.id)}
    return render_template('admin/bst/create_vendor.html', form=form, custom=custom)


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
                           suspensions=bst.active_suspensions(vendor).all(),
                           review=applications.review(vendor),
                           indicators=reputation.review_indicators(vendor),
                           reputation=reputation.reputation(vendor),
                           queue=request.args.get('return_to') == 'queue')


@bst_bp.route('/admin/bst/vendors/<int:vendor_id>/decision', methods=['POST'])
@login_required
@admin_required
def decision(vendor_id):
    vendor = db.get_or_404(BSTVendor, vendor_id)
    queue_params = {key: request.form.get(key, '') for key in ('q', 'status', 'page', 'type', 'bst_group')}
    return_to = request.form.get('return_to', '')
    back = url_for('bst.vendor_detail', vendor_id=vendor.id, return_to=return_to, **queue_params)
    action = request.form.get('preview') or request.form.get('action')
    reason = request.form.get('reason', '').strip()
    fields = request.form.getlist('requested_fields') if action == 'changes' else []
    try:
        version = int(request.form.get('version', 0))
        if request.form.get('preview'):
            if action not in {'approve', 'changes', 'deny'} or vendor.status != 'pending' or vendor.version != version:
                raise bst.BSTError('This application changed. Reopen it before reviewing.')
            if len(reason) > 2000 or (action != 'approve' and not reason):
                raise bst.BSTError('Provide an applicant-visible reason (maximum 2000 characters).')
            return render_template('admin/bst/review_preview.html', vendor=vendor, action=action, back=back,
                                   message=bst.seller_notice_body(vendor, bst.review_message(vendor, action, reason, fields)),
                                   reason=reason, fields=fields, queue_params=queue_params, return_to=return_to)
        hours = request.form.get('suspension_hours', '').strip()
        bst.decide(vendor, action, version, reason, web_user=current_user,
                   suspension_hours=int(hours) if hours else None,
                   suspension_id=request.form.get('suspension_id', type=int), requested_fields=fields)
        flash('BST decision saved. The applicant notification is queued.', 'success')
        if request.form.get('next_pending') and action in {'approve', 'deny', 'changes'}:
            next_vendor = applications.next_pending(vendor, pending_vendors(queue_params['q'], vendor.group_id))
            if next_vendor:
                return redirect(url_for('bst.vendor_detail', vendor_id=next_vendor.id, return_to=return_to, **queue_params))
            flash('No matching pending applications in this group.', 'info')
        if return_to == 'queue':
            return redirect(url_for('main.action_queue', **queue_params))
    except (bst.BSTError, ValueError) as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(back)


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
            seller_moderation.close_report(vendor, record_id, reason, web_user=current_user,
                                           resolution=request.form.get('resolution', 'resolved'),
                                           strike_id=request.form.get('strike_id', type=int))
        elif action == 'request_information':
            seller_moderation.request_information(vendor, record_id, reason, web_user=current_user)
        else:
            seller_moderation.discipline(vendor, action, reason, web_user=current_user, strike_id=record_id,
                                         category=request.form.get('category', 'other'),
                                         severity=request.form.get('severity', 'standard'),
                                         expiry_days=request.form.get('expiry_days', type=int),
                                         topic_id=request.form.get('related_topic_id', type=int),
                                         message_id=request.form.get('related_message_id') or None,
                                         evidence=request.form.get('evidence') or None,
                                         public_summary=request.form.get('public_summary') or None)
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
