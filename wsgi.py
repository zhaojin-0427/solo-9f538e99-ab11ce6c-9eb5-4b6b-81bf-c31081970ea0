"""生产/容器入口：gunicorn 使用 ``wsgi:app``；本地也可 ``python wsgi.py``。"""

import os

from app import create_app

app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
