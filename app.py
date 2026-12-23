import os
import secrets

from flask import Flask, abort, request
from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect

from db import init_db, get_db, close_db
from models import User
from auth import auth_bp, LISTHUB_PUBLIC_URL
from ideaflow_auth import ideaflow_bp, enabled as ideaflow_enabled
from api import api_bp
from views import views_bp
from git_backend import git_bp

csrf = CSRFProtect()


def create_app():
    app = Flask(__name__)
    app.secret_key = os.environ.get('LISTHUB_SECRET', secrets.token_hex(32))
    app.config['REMEMBER_COOKIE_DURATION'] = 30 * 24 * 60 * 60  # 30 days

    # CSRF protection (exempts API and git blueprints)
    csrf.init_app(app)
    csrf.exempt(api_bp)
    csrf.exempt(git_bp)

    # Login manager
    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'

    @login_manager.user_loader
    def load_user(user_id):
        db = get_db()
        return User.get(db, user_id)

    # Register blueprints
    app.register_blueprint(auth_bp)
    app.register_blueprint(ideaflow_bp)
    app.context_processor(lambda: {"ideaflow_enabled": ideaflow_enabled(),
                                   "public_url": LISTHUB_PUBLIC_URL.rstrip("/")})
    app.register_blueprint(api_bp)
    app.register_blueprint(views_bp)
    app.register_blueprint(git_bp)

    if os.environ.get('LISTHUB_STAGING_ONLY') == '1':
        @app.before_request
        def staging_entry_points():
            # Use only the staging issuer. Git hooks and shared repository writes need a separate rehearsal.
            if request.blueprint == 'git' or request.endpoint in {
                'auth.noos_login', 'auth.noos_callback', 'auth.login_local', 'auth.register', 'api.register_account'
            } or request.path == '/api/v1/auth/register':
                abort(404)

    # Custom error pages
    @app.errorhandler(404)
    def page_not_found(e):
        from flask import render_template as _rt
        return _rt('404.html'), 404

    # Teardown
    app.teardown_appcontext(close_db)

    # Initialize database
    with app.app_context():
        init_db()

    return app


app = create_app()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=3200, debug=True)
