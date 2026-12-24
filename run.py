"""Application entry point for NutriSync."""

import os
from app import create_app

app = create_app()

if __name__ == "__main__":
    debug = os.getenv("FLASK_ENV") == "development"
    app.run(host="127.0.0.1", port=5000, debug=debug)
