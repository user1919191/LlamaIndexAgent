from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator


class Settings(BaseSettings):
    max_pdf_pages: int = 500
    min_pdf_text_chars: int = 100
    app_env: str = "dev"
    database_url: str = "mysql+pymysql://root:root123@127.0.0.1:3306/literature_agent?charset=utf8mb4"


    jwt_secret: str = "change-me"
    jwt_algorithm: str = "HS256"
    jwt_expire_days: int = 7
    cors_origins: str = "http://localhost:5174,http://127.0.0.1:5174"
    dashscope_api_key: str = ""
    llm_model_extract: str = "qwen3.8-flash"
    llm_max_tokens: int = Field(default=8192, ge=1)
    llm_context_window: int = Field(default=131072, ge=1)
    embedding_model: str = "qwen3.7-text-embedding-flash"
    embedding_model_ref: str = ''
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ai_timeout_seconds: float = Field(default=90, gt=0)
    embedding_dim: int = Field(default=1024, ge=1)
    embedding_batch_size: int = Field(default=10, ge=1, le=10)
    chroma_dir: str = "./storage/chroma"
    chroma_collection: str = "paper_chunks_v1"
    storage_root: str = "./storage"
    max_upload_mb: int = 50
    max_files_per_upload: int = 10
    llm_concurrency: int = 3
    pdf_parse_mode: Literal['AUTO', 'PYMUPDF', 'OCR'] | None = None
    ocr_model_ref: str = ''
    pdf_evaluation_model_ref: str = ''
    max_ocr_pages: int = Field(default=60, ge=1)
    deepseek_api_key: str = ''
    deepseek_base_url: str = ''
    hunyuan_api_key: str = ''
    hunyuan_base_url: str = ''
    mimo_api_key: str = ''
    mimo_base_url: str = ''
    glm_api_key: str = ''
    glm_base_url: str = ''
    kimi_api_key: str = ''
    kimi_base_url: str = ''
    model_refs: str = ''
    text_fallback_refs: str = ''

    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[1] / '.env', extra="ignore")

    @field_validator('storage_root', 'chroma_dir')
    @classmethod
    def local_directory(cls, value: str) -> str:
        path = Path(value).expanduser()
        return str(path if path.is_absolute() else (Path(__file__).resolve().parents[1] / path).resolve())

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def embedding_identity(self) -> str:
        return self.embedding_model_ref or self.embedding_model


@lru_cache
def get_settings() -> Settings:
    return Settings()
