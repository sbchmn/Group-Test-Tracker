"""
Group Test Manager - Flask Application Factory
This follows the official Flask application factory pattern for better testability,
configuration management, and deployment (especially DigitalOcean App Platform + gunicorn).
All extensions initialized here without circular imports.
"""

import os
from flask import Flask, jsonify, request
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_wtf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_migrate import Migrate
from dotenv import load_dotenv
from .version import APP_NAME, APP_VERSION
from .links import http_link_for_template
from .saas import (
    managed_admin_docs_url,
    managed_mode_enabled,
    managed_public_url,
    managed_user_docs_url,
    instance_status_payload,
    report_instance_event,
    subscription_status,
)

# Extensions (initialized in create_app to support factory)
db = SQLAlchemy()
login_manager = LoginManager()
csrf = CSRFProtect()
limiter = Limiter(key_func=get_remote_address)
migrate = Migrate()

# Load .env early for config
load_dotenv()


def create_app(config_overrides=None):
    app = Flask(__name__, 
                template_folder='templates',
                static_folder='static')
    app.config['APP_VERSION'] = APP_VERSION
    app.config['LEGAL_OPERATOR_NAME'] = os.environ.get('LEGAL_OPERATOR_NAME', '').strip()
    app.config['LEGAL_CONTACT_EMAIL'] = os.environ.get('LEGAL_CONTACT_EMAIL', '').strip()
    app.config['LEGAL_MAILING_ADDRESS'] = os.environ.get('LEGAL_MAILING_ADDRESS', '').strip()
    app.config['LEGAL_GOVERNING_LAW'] = os.environ.get('LEGAL_GOVERNING_LAW', '').strip()
    app.config['LEGAL_EFFECTIVE_DATE'] = os.environ.get('LEGAL_EFFECTIVE_DATE', 'September 12, 2026').strip()
    app.jinja_env.filters['http_link'] = http_link_for_template

    @app.context_processor
    def inject_app_version():
        return {
            'app_version': app.config['APP_VERSION'],
            'legal_operator_name': app.config.get('LEGAL_OPERATOR_NAME') or f'{APP_NAME} operator',
            'legal_contact_email': app.config.get('LEGAL_CONTACT_EMAIL'),
            'legal_mailing_address': app.config.get('LEGAL_MAILING_ADDRESS'),
            'legal_governing_law': app.config.get('LEGAL_GOVERNING_LAW'),
            'legal_effective_date': app.config.get('LEGAL_EFFECTIVE_DATE') or 'September 12, 2026',
            'managed_mode': managed_mode_enabled(),
            'managed_public_url': managed_public_url(),
            'managed_user_docs_url': managed_user_docs_url(),
            'managed_admin_docs_url': managed_admin_docs_url(),
            'subscription_status': subscription_status(),
        }

    @app.get('/health/ready')
    def readiness_probe():
        return jsonify({'status': 'ready'}), 200
    
    # === Configuration ===
    # SECRET_KEY required for sessions, CSRF, Flask-Login
    testing_mode = bool(config_overrides and config_overrides.get('TESTING'))
    secret_key = os.environ.get('SECRET_KEY')
    if not secret_key:
        if testing_mode:
            secret_key = 'test-secret-key'
        else:
            raise RuntimeError('SECRET_KEY environment variable is required for this application.')
    app.config['SECRET_KEY'] = secret_key
    
    # Database URL handling - supports PostgreSQL, MySQL 8+, and SQLite
    database_url = os.environ.get('DATABASE_URL')

    if database_url:
        # Normalize common cloud provider URL schemes for SQLAlchemy
        if database_url.startswith(('postgres://', 'postgresql://')):
            database_url = 'postgresql+psycopg2://' + database_url.split('://', 1)[1]
        elif database_url.startswith('mysql://'):
            database_url = database_url.replace('mysql://', 'mysql+pymysql://', 1)
            # DigitalOcean MySQL often uses ssl-mode=REQUIRED → convert to ssl_mode
            database_url = database_url.replace('ssl-mode=', 'ssl_mode=')
        app.config['SQLALCHEMY_DATABASE_URI'] = database_url
    else:
        # Fallback for local development
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///group_tests.db'
        print("WARNING: DATABASE_URL not found. Using SQLite fallback.")

    # Safety check to catch bad URLs early (common with passwords containing # or special chars)
    try:
        from sqlalchemy.engine import make_url
        make_url(app.config.get('SQLALCHEMY_DATABASE_URI', ''))
    except Exception as e:
        print(f"ERROR parsing DATABASE_URL: {e}")
        raw_url = app.config.get('SQLALCHEMY_DATABASE_URI', '')
        preview = raw_url[:80] + "..." if len(raw_url) > 80 else raw_url
        print(f"Received URL preview: {preview}")
        print("Check that DATABASE_URL is correctly set in your Heroku config (no extra spaces/quotes).")
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///group_tests.db'

    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_pre_ping': True,
        'pool_recycle': 300,
    }
    
    # WTF/CSRF settings
    app.config['WTF_CSRF_ENABLED'] = True
    app.config['WTF_CSRF_TIME_LIMIT'] = 3600  # 1 hour forms
    app.config['MAX_CONTENT_LENGTH'] = int(os.environ.get('MAX_CONTENT_LENGTH_MB', '12')) * 1024 * 1024
    app.config['RATELIMIT_ENABLED'] = not testing_mode
    app.config['RATELIMIT_STORAGE_URI'] = os.environ.get('RATELIMIT_STORAGE_URI')
    app.config['RATELIMIT_KEY_PREFIX'] = os.environ.get('RATELIMIT_KEY_PREFIX', '')
    app.config['RATELIMIT_HEADERS_ENABLED'] = True
    app.config['TRUSTED_PROXY_HOPS'] = int(os.environ.get('TRUSTED_PROXY_HOPS', '1'))
    app.config['TURNSTILE_ENABLED'] = os.environ.get('TURNSTILE_ENABLED', '').lower() in {'true', '1', 'yes'}
    app.config['TURNSTILE_FORCE_DISABLED'] = os.environ.get('TURNSTILE_FORCE_DISABLED', '').lower() in {'true', '1', 'yes'}
    app.config['TURNSTILE_SITE_KEY'] = os.environ.get('TURNSTILE_SITE_KEY', '').strip()
    app.config['TURNSTILE_SECRET_KEY'] = os.environ.get('TURNSTILE_SECRET_KEY', '').strip()
    app.config['TURNSTILE_HOSTNAME'] = os.environ.get('TURNSTILE_HOSTNAME', '').strip().lower()
    app.config['CERTIFICATE_GRANT_MINUTES'] = 15
    app.config['CERTIFICATE_CACHE_DIR'] = os.environ.get('CERTIFICATE_CACHE_DIR', '').strip()
    app.config['PUBLIC_CERTIFICATE_RATE_LIMIT'] = os.environ.get('PUBLIC_CERTIFICATE_RATE_LIMIT', '120 per minute')
    app.config['PUBLIC_RESULTS_RATE_LIMIT'] = os.environ.get('PUBLIC_RESULTS_RATE_LIMIT', '60 per minute')

    # Ensure csrf_token() is always available in Jinja2 templates
    @app.context_processor
    def inject_csrf_token():
        from flask_wtf.csrf import generate_csrf
        return dict(csrf_token=lambda: generate_csrf())
    
    # Apply any test overrides
    if config_overrides:
        app.config.update(config_overrides)
    if not app.config['RATELIMIT_STORAGE_URI']:
        db_scheme = make_url(app.config['SQLALCHEMY_DATABASE_URI']).get_backend_name()
        app.config['RATELIMIT_STORAGE_URI'] = 'gtm-db://' if db_scheme in {'postgresql', 'mysql'} else 'memory://'
    if app.config['TURNSTILE_ENABLED'] and not app.testing:
        app.config['SESSION_COOKIE_SECURE'] = True

    from . import rate_limit_storage  # Registers gtm-db:// with Flask-Limiter.
    from .abuse_protection import HTTPSCookieSessionInterface, certificate_granted, turnstile_site_key
    from .public_certificates import check_public_certificates

    proxy_hops = app.config['TRUSTED_PROXY_HOPS']
    if proxy_hops < 0:
        raise RuntimeError('TRUSTED_PROXY_HOPS must be non-negative.')
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxy_hops, x_proto=proxy_hops, x_host=proxy_hops)
    app.session_interface = HTTPSCookieSessionInterface()
    app.jinja_env.globals['certificate_granted'] = certificate_granted
    app.jinja_env.globals['turnstile_site_key'] = turnstile_site_key
    app.cli.add_command(check_public_certificates)
    from .product_index import peptide_catalog
    app.cli.add_command(peptide_catalog)

    # === Initialize Extensions ===
    # Keep migration history intact when changing database schema: prefer adding a new
    # Alembic revision on top of the existing chain rather than rewriting earlier ones.
    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)
    migrate.init_app(app, db)

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        if request.is_secure:
            response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000')
        return response
    
    # Flask-Login config
    login_manager.login_view = 'main.login'
    login_manager.login_message_category = 'info'
    login_manager.session_protection = 'strong'
    
    @login_manager.user_loader
    def load_user(user_id):
        from .models import User
        # get_id() embeds the session epoch as "<id>:<epoch>"; a mismatch (e.g. after a
        # support-account disable/rotate) must invalidate the session immediately.
        try:
            raw_id, _, raw_epoch = str(user_id).partition(':')
            user = User.query.get(int(raw_id))
        except (TypeError, ValueError):
            return None
        if user is None:
            return None
        if raw_epoch and str(user.session_epoch) != raw_epoch:
            return None
        if not raw_epoch and user.session_epoch != 0:
            return None
        if not user.is_active:
            return None
        if user.is_reserved_support_account and not user.support_access_active:
            return None
        return user
    
    # === Register Blueprints ===
    from .routes import main_bp
    app.register_blueprint(main_bp)
    from .bst_web import bst_bp
    app.register_blueprint(bst_bp)
    from .payments import payment_bp
    app.register_blueprint(payment_bp)
    from .control_plane_routes import control_plane_bp
    app.register_blueprint(control_plane_bp)
    from .root_routes import root_bp
    app.register_blueprint(root_bp)
    from .branding_routes import branding_bp
    app.register_blueprint(branding_bp)
    from .branding import context as branding_context
    app.context_processor(branding_context)

    # === Notification defaults ===
    with app.app_context():
        from .models import NotificationTemplate
        try:
            if not NotificationTemplate.query.filter_by(is_default_password_reset=True).first():
                default_template = NotificationTemplate(
                    name='Default Password Reset',
                    description='Default password reset message',
                    email_subject='Your password has been reset',
                    email_body='<p>Hello {{ username }},</p><p>Choose a new password within 30 minutes: {{ reset_link }}</p>',
                    telegram_body='Hello {{ username }}, choose a new password within 30 minutes: {{ reset_link }}',
                    is_default_password_reset=True,
                    is_active=True,
                )
                db.session.add(default_template)
                db.session.commit()
            if not NotificationTemplate.query.filter_by(is_default_payment_review=True).first():
                payment_review_template = NotificationTemplate(
                    name='Default Payment Review Request',
                    description='Sent to administrators when a participant reports a lab-fee payment for verification',
                    email_subject='Payment confirmation needed: {{ test_title }}',
                    email_body=(
                        '<p>{{ username }} reported paying ${{ amount_paid }} toward "{{ test_title }}" '
                        '({{ amount_owed }} owed). Review and confirm or reject the claim in the Admin Action Queue.</p>'
                        '<p>{{ test_link }}</p>'
                    ),
                    telegram_body=(
                        '{{ username }} reported paying ${{ amount_paid }} toward {{ test_title }} '
                        '({{ amount_owed }} owed). Confirm or reject in the Admin Action Queue: {{ test_link }}'
                    ),
                    hide_from_participant_notifications=True,
                    is_default_payment_review=True,
                    is_active=True,
                )
                db.session.add(payment_review_template)
                db.session.commit()
        except Exception:
            # The table may not exist yet when the app boots in a fresh test/database context.
            # The normal create_all() path will populate it afterward.
            db.session.rollback()
    
    # === CLI Commands (for admin bootstrap on DO) ===
    from .models import User
    import click
    
    @app.cli.command('create-admin')
    @click.option('--username', prompt=True, help='Username of user to promote (or create)')
    @click.option('--email', prompt=True, help='Email (required only when creating a new user)')
    @click.option('--password', prompt=False, hide_input=True, default=None, help='Password (only needed when creating a new user)')
    def create_admin(username, email, password):
        """Promote an existing user to admin, or create a new admin user."""
        with app.app_context():
            user = User.query.filter_by(username=username).first()

            if not user:
                # Creating new user
                from .usernames import check_username
                try:
                    check_username(username)
                except ValueError as error:
                    raise click.ClickException(str(error))
                if not password:
                    click.echo("Error: --password is required when creating a new user.")
                    return
                user = User(username=username, email=email, is_admin=True)
                user.set_password(password)
                db.session.add(user)
                click.echo(f"Created new admin user: {username}")
            else:
                # Promoting existing user (no password needed)
                user.is_admin = True
                click.echo(f"Promoted existing user to admin: {username}")

            db.session.commit()
            click.echo("Admin privileges set successfully.")

    @app.cli.command('demote-admin')
    @click.option('--username', prompt=True, help='Username of admin to demote')
    def demote_admin(username):
        """Remove admin privileges from a user."""
        with app.app_context():
            user = User.query.filter_by(username=username).first()
            if not user:
                click.echo(f"User '{username}' not found.")
                return
            if not user.is_admin:
                click.echo(f"User '{username}' is not an admin.")
                return

            user.is_admin = False
            db.session.commit()
            click.echo(f"Successfully demoted '{username}' from admin.")
    
    @app.cli.command('init-db')
    def init_db():
        """Create all tables for development environments."""
        with app.app_context():
            db.create_all()
            click.echo("Development tables created/verified.")

    @app.cli.command('preview-bst-migration')
    def preview_bst_migration():
        """List legacy B/S/T seller records that would merge or need review."""
        from pathlib import Path
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        from sqlalchemy import inspect

        config = Config()
        config.set_main_option('script_location', str(Path(__file__).resolve().parents[1] / 'migrations'))
        migration = ScriptDirectory.from_config(config).get_revision('8bc2d49e1f30')
        with db.engine.connect() as connection:
            inspector = inspect(connection)
            if inspector.has_table('bst_groups'):
                click.echo('This database already uses group-wide B/S/T seller records.')
                return
            if not inspector.has_table('bst_vendors'):
                click.echo('This database has no legacy B/S/T sellers.')
                return
            merged = conflicts = 0
            for ids, conflict in migration.module.preview(connection):
                merged += 1
                conflicts += int(conflict)
                status = 'review' if conflict else 'merge'
                click.echo(f'{status}: legacy seller records {", ".join(map(str, ids))}')
            click.echo(f'{merged} duplicate identities and {conflicts} conflicts.')

    @app.cli.command('send-user-digests')
    def send_user_digests():
        """Send due hourly/daily digest emails for users who opted in via profile settings."""
        from .notifications import send_due_user_digests

        with app.app_context():
            result = send_due_user_digests()
            click.echo(f"Digest delivery complete: users={result.get('users', 0)} events={result.get('events', 0)}")

    @app.cli.command('run-worker')
    @click.option('--once', is_flag=True, help='Run one polling cycle without connecting a Discord gateway.')
    @click.option('--poll-seconds', type=click.IntRange(1, 60), default=5, show_default=True)
    def general_worker(once, poll_seconds):
        """Run the tenant's supervised background services."""
        from .worker import run_worker

        run_worker(app, once=once, poll_seconds=poll_seconds)

    @app.cli.command('result-analysis-worker')
    @click.option('--once', is_flag=True, help='Poll each Telegram queue and process at most one analysis run, then exit.')
    @click.option('--poll-seconds', type=click.IntRange(1, 60), default=5, show_default=True)
    def result_analysis_worker(once, poll_seconds):
        """Process durable laboratory result-analysis jobs."""
        import time
        from threading import Event, Thread
        from sqlalchemy.exc import SQLAlchemyError
        from .abuse_protection import purge_expired_grants
        from .rate_limit_storage import purge_expired_rate_limits
        from .result_analysis.jobs import process_next_run
        from .telegram_worker import poll_callbacks, poll_deliveries, poll_inbox, poll_interactions, poll_responses, run_queue
        from .result_attachments import purge_removed_attachments
        from .storage import StorageConfigurationError

        stopped = Event()
        threads = []
        polls = (poll_inbox, poll_responses, poll_deliveries, poll_interactions)
        if not once:
            for poll in (*polls, poll_callbacks):
                for index in range(3 if poll is poll_inbox else 1):
                    thread = Thread(target=run_queue, args=(app, poll, stopped),
                                    kwargs={'maintains': index == 0, 'interval': 1 if poll is poll_interactions else 0.25},
                                    name=f'{poll.__name__}-{index}', daemon=True)
                    thread.start()
                    threads.append(thread)
        try:
            if once:
                for poll in polls:
                    with app.app_context():
                        poll(maintenance=True)
            with app.app_context():
                report_instance_event('status', {
                    **instance_status_payload(component='result-analysis-worker', ready=True),
                })
                click.echo(f'Result analysis worker started; polling every {poll_seconds} seconds.')
                while True:
                    try:
                        try:
                            purge_removed_attachments()
                            purge_expired_grants()
                            purge_expired_rate_limits()
                        except (SQLAlchemyError, StorageConfigurationError):
                            db.session.rollback()
                            app.logger.exception('Certificate cleanup failed; retrying on the next analysis poll')
                        run = process_next_run()
                        if run:
                            click.echo(f'Result analysis run {run.id}: {run.status}')
                    finally:
                        db.session.remove()
                    if once:
                        return
                    if not run:
                        time.sleep(poll_seconds)
        finally:
            stopped.set()
            for thread in threads:
                thread.join(timeout=2)

    # Alias matching the SaaS control plane's provisioned run_command exactly.
    app.cli.add_command(result_analysis_worker, name='run-result-analysis-worker')

    @app.cli.command('report-control-plane-status')
    def report_control_plane_status():
        """Report the current managed tenant status to the control plane."""
        from .version import APP_VERSION
        result = report_instance_event('status', {
            **instance_status_payload(component='control-plane-status', ready=True),
        })
        click.echo('Control-plane status reported.' if result is not False else 'Control-plane status report failed.')

    @app.cli.command('run-discord-bot')
    def run_discord_bot():
        """Start the Discord gateway worker (control-plane managed deployments)."""
        from . import discord_bot

        report_instance_event('status', {
            **instance_status_payload(component='discord-bot-worker', ready=True),
        })
        discord_bot.main(app)

    # === Shell context for easy debugging ===
    @app.shell_context_processor
    def make_shell_context():
        from .models import User, GroupTest, Participation
        return {'db': db, 'User': User, 'GroupTest': GroupTest, 'Participation': Participation, 'app': app}
    
    return app


# For direct `python run.py` or some gunicorn setups
if __name__ == '__main__':
    app = create_app()
    app.run(debug=os.environ.get('FLASK_ENV') == 'development')
