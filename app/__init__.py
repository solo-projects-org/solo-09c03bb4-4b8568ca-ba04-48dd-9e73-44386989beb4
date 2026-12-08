"""展馆值班员在场人数峰值核查应用（Flask）。"""

from __future__ import annotations

import os

from flask import Flask

from .db import close_conn, init_db

__version__ = "1.0.0"


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    default_db = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data",
        "venue.db",
    )
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "venue-peak-check-demo-secret"),
        VENUE_DB=os.environ.get("VENUE_DB", default_db),
        MAX_MINUTE=180,
        SAMPLE_DIR=os.environ.get(
            "SAMPLE_DIR",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample"),
        ),
    )
    if config:
        app.config.update(config)

    init_db(app.config["VENUE_DB"])
    app.teardown_appcontext(close_conn)

    from .routes import bp

    app.register_blueprint(bp)
    return app
