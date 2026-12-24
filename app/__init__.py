"""NutriSync Flask application package."""

import os
from dotenv import load_dotenv
from flask import Flask


def create_app() -> Flask:
    """Create and configure the NutriSync Flask application."""
    load_dotenv()

    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-key")
    app.config["SUPABASE_URL"] = os.getenv("SUPABASE_URL", "")
    app.config["SUPABASE_KEY"] = os.getenv("SUPABASE_KEY", "")
    app.config["SESSION_COOKIE_NAME"] = "nutrisync_newui_session"
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 3600

    from app.routes import main_bp

    app.register_blueprint(main_bp)

    return app
