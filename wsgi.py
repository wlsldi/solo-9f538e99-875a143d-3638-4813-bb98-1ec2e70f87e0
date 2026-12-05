"""Gunicorn / flask 入口：gunicorn -b 0.0.0.0:8000 wsgi:app"""

from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=False)
