import logging
import mimetypes
import os

from flask import Flask, jsonify
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFError, CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import ROOT, load_config

mimetypes.add_type("text/javascript", ".mjs")  # pdf.js modules; some systems map .mjs to nothing
csrf = CSRFProtect()
limiter = Limiter(key_func=get_remote_address)

CSP = ("default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
       "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'")


def create_app(overrides=None):
    app = Flask(__name__, root_path=ROOT)
    app.config.update(load_config())
    if overrides:
        app.config.update(overrides)
    from flask.logging import default_handler
    default_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    app.logger.setLevel(app.config["LOG_LEVEL"])
    if not app.config.get("SECRET_KEY"):
        raise RuntimeError(
            "SECRET_KEY is not set. Put SECRET_KEY=... in /etc/simplecloud.env "
            "(or SIMPLECLOUD_ENV_FILE) or the SECRET_KEY environment variable.")
    if app.config["PROXY_COUNT"]:
        n = app.config["PROXY_COUNT"]
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=n, x_proto=n, x_host=n)

    # gunicorn's wsgi.file_wrapper can't seek, so Werkzeug answered a Range request (a resumed
    # download, a seek in a video) by reading the file from the start up to the offset: GBs per
    # retry. Without it Werkzeug's own wrapper seeks. (Nginx sends the files when X-Accel is on.)
    inner = app.wsgi_app
    app.wsgi_app = lambda environ, start_response: inner(
        {k: v for k, v in environ.items() if k != "wsgi.file_wrapper"}, start_response)

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    from . import admin, apps, auth, cli, db, devices, drive, files, i18n, jobs, shares, thumbs, trash, upload_links, uploads, zips
    schema_ok = {"value": db.init_db(app)}

    @app.before_request
    def require_current_schema():
        if not schema_ok["value"]:
            conn = db.connect(app.config["DATABASE"])
            schema_ok["value"] = db.schema_version(conn) == db.LATEST_VERSION
            conn.close()
            if not schema_ok["value"]:
                # Logged here, not at startup: `flask migrate` loads the app too, just before migrating.
                if not schema_ok.get("logged"):
                    app.logger.error("Database schema is out of date. Run `flask migrate --dry-run`, then `flask migrate`.")
                    schema_ok["logged"] = True
                return "Database upgrade required: run `flask migrate` on the server.", 503
        trash.maybe_housekeeping()

    app.teardown_appcontext(db.close_db)
    # CSRF runs in devices.authenticate_request instead: skipped for app (Bearer token) requests.
    app.config["WTF_CSRF_CHECK_DEFAULT"] = False
    csrf.init_app(app)
    app.before_request(devices.authenticate_request)
    limiter.init_app(app)
    auth.login_manager.init_app(app)
    app.register_blueprint(auth.bp)
    app.register_blueprint(files.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(uploads.bp)
    app.register_blueprint(jobs.bp)
    app.register_blueprint(shares.bp)
    app.register_blueprint(trash.bp)
    app.register_blueprint(zips.bp)
    app.register_blueprint(thumbs.bp)
    app.register_blueprint(upload_links.bp)
    app.register_blueprint(devices.bp)
    app.register_blueprint(apps.bp)
    app.register_blueprint(drive.bp)
    i18n.init_app(app)

    from markupsafe import Markup, escape
    from flask import url_for

    def icon(name, cls=""):
        href = url_for("static", filename="icons.svg") + "#" + name
        return Markup(f'<svg class="icon {escape(cls)}" aria-hidden="true" focusable="false"><use href="{escape(href)}"/></svg>')
    app.jinja_env.globals["icon"] = icon
    if schema_ok["value"]:
        with app.app_context():
            uploads.cleanup_abandoned(db.get_db(), app.config)
            jobs.fail_stale(db.get_db(), app.config)
            trash.housekeeping(db.get_db(), app.config)
    cli.register(app)

    @app.errorhandler(413)
    def too_large(_e):
        limit_mb = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        return jsonify(success=False, error=i18n.gettext("File is too large (max %(n)s MB).", n=limit_mb)), 413

    from .quota import QuotaError

    @app.errorhandler(QuotaError)
    def over_quota(e):
        return jsonify(success=False, error=str(e)), 507

    @app.errorhandler(CSRFError)
    def csrf_error(e):
        return jsonify(success=False, error="Security token missing or expired. Reload the page."), 400

    @app.errorhandler(429)
    def rate_limited(_e):
        return jsonify(success=False, error="Too many requests. Slow down."), 429

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("Content-Security-Policy", CSP)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        return resp

    return app
