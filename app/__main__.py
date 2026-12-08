"""本地开发入口：python -m app （生产用 gunicorn，见 Dockerfile/Compose）。"""

from . import create_app

if __name__ == "__main__":
    app = create_app()
    port = int(__import__("os").environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)
