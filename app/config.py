"""应用配置：全部可经环境变量覆盖，Docker Compose 注入 DATABASE_URL。"""

import os


class Config:
    # 形如 postgresql://user:pass@host:5432/dbname
    DATABASE_URL = os.environ.get(
        "DATABASE_URL",
        "postgresql://postgres@127.0.0.1:5439/release_duty",
    )
    HOST = os.environ.get("WEB_HOST", "0.0.0.0")
    PORT = int(os.environ.get("WEB_PORT", "8000"))
    JSON_ENSURE_ASCII = False
    # 补交 JSONL 文件上传上限（与 services.JSONL_MAX_BYTES 保持一致）
    MAX_CONTENT_LENGTH = 10 * 1024 * 1024
    # 演示/值班场景不需要密钥会话；如接入真实登录请替换为环境变量
    SECRET_KEY = os.environ.get("SECRET_KEY", "gsb-duty-page-dev-secret")
