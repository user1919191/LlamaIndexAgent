from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    max_pdf_pages: int = 500
    min_pdf_text_chars: int = 100
    app_env: str = "dev"
    database_url: str = "mysql+pymysql://root:root123@127.0.0.1:3306/literature_agent?charset=utf8mb4"


    jwt_secret: str = "change-me"
    jwt_algorithm: str = "HS256"
    jwt_expire_days: int = 7
    cors_origins: str = "http://localhost:5173"
    dashscope_api_key: str = ""
    llm_model_extract: str = "qwen-plus"
    embedding_model: str = "text-embedding-v3"
    embedding_dim: int = 1024
    embedding_batch_size: int = 10
    chroma_dir: str = "./storage/chroma"
    chroma_collection: str = "paper_chunks_v1"
    storage_root: str = "./storage"
    max_upload_mb: int = 50
    max_files_per_upload: int = 10
    llm_concurrency: int = 3

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
