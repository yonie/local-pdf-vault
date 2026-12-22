"""
Configuration, loaded from environment variables (or .env) with defaults.
"""

import os
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Web interface
    web_host: str = Field(default="0.0.0.0", alias="WEB_HOST")
    web_port: int = Field(default=4337, alias="WEB_PORT")
    debug: bool = Field(default=False, alias="DEBUG")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO", alias="LOG_LEVEL")

    # Ollama
    ollama_host: str = Field(default="localhost", alias="OLLAMA_HOST")
    ollama_port: int = Field(default=11434, alias="OLLAMA_PORT")
    ollama_model: str = Field(default="qwen3-vl:30b-a3b-instruct", alias="OLLAMA_MODEL")
    ollama_num_ctx: int = Field(default=196608, alias="OLLAMA_NUM_CTX")
    # Seconds of silence before a request counts as dead. This includes waiting
    # behind other users of the same Ollama server, so keep it generous.
    ollama_timeout: int = Field(default=900, alias="OLLAMA_TIMEOUT")

    # Reading documents
    scan_directory: str = Field(default="/data/pdfs", alias="SCAN_DIRECTORY")
    # Longer documents are read from both ends up to this many pages; 0 = no limit.
    max_pages: int = Field(default=100, ge=0, alias="MAX_PAGES")
    max_parallel_scanning: int = Field(default=16, ge=1, alias="MAX_PARALLEL_SCANNING")

    database_path: str = Field(default="pdfscanner.db", alias="DATABASE_PATH")

    # Automatic indexing of new and changed files
    watch_enabled: bool = Field(default=True, alias="WATCH_ENABLED")
    watch_poll_seconds: int = Field(default=60, ge=1, alias="WATCH_POLL_SECONDS")
    # A file younger than this may still be being written.
    watch_debounce_seconds: float = Field(default=5.0, alias="WATCH_DEBOUNCE_SECONDS")

    @property
    def ollama_url(self) -> str:
        return f"http://{self.ollama_host}:{self.ollama_port}"

    @property
    def vault_realpath(self) -> str:
        """The vault directory with symlinks resolved."""
        return os.path.realpath(self.scan_directory)


settings = Settings()
