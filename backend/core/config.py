from functools import lru_cache
from pathlib import Path
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # 应用配置
    APP_NAME: str = "EduAI Platform"
    DEBUG: bool = True
    API_PREFIX: str = "/api/v1"
    FRONTEND_BASE_URL: str = "http://localhost:5173"
    SECRET_KEY: str = "change-this-in-production"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24小时

    # 数据库
    DATABASE_URL: str = "postgresql+asyncpg://eduai:eduai123@localhost:5432/eduai"
    DATABASE_SYNC_URL: str = "postgresql://eduai:eduai123@localhost:5432/eduai"

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"

    # MinIO
    MINIO_ENDPOINT: str = "localhost:9000"
    MINIO_ACCESS_KEY: str = "minioadmin"
    MINIO_SECRET_KEY: str = "minioadmin"
    MINIO_BUCKET: str = "eduai"

    # 文件处理
    EMBEDDING_BATCH_SIZE: int = 10
    PDF_OCR_MAX_PAGES: int = 5
    PDF_TEXT_MIN_LENGTH: int = 120
    PDF_TEXT_MIN_MEANINGFUL_RATIO: float = 0.3

    # LLM - 通义千问
    DASHSCOPE_API_KEY: str = ""
    QWEN_MODEL: str = "qwen-max"
    QWEN_VL_MODEL: str = "qwen-vl-max"
    QWEN_EMBEDDING_MODEL: str = "text-embedding-v3"

    # LLM - 智谱
    ZHIPU_API_KEY: str = ""
    ZHIPU_MODEL: str = "glm-4"

    # LLM - DeepSeek
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_MODEL: str = "deepseek-flash"

    DASHSCOPE_BASE_URL: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ZHIPU_BASE_URL: str = "https://open.bigmodel.cn/api/paas/v4/"
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
    LLM_REQUEST_TIMEOUT_SECONDS: float = Field(default=60, gt=0, le=180)

    # LLM 默认提供者
    DEFAULT_LLM_PROVIDER: str = "dashscope"  # dashscope | zhipu | deepseek

    # Celery
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"

    # CORS
    CORS_ORIGINS: list[str] = ["http://localhost:5173", "http://localhost:3000"]

    model_config = {
        "env_file": Path(__file__).resolve().parents[1] / ".env",
        "env_file_encoding": "utf-8",
    }

    @field_validator("DEBUG", mode="before")
    @classmethod
    def normalize_debug(cls, value):
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"release", "prod", "production"}:
                return False
            if normalized in {"debug", "dev", "development"}:
                return True
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
