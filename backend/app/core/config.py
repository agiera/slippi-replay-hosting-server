from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "fastapi-react-auth-boilerplate"
    API_V1_PREFIX: str = "/api/v1"
    DATABASE_URL: str = "postgresql+psycopg://postgres:postgres@db:5432/app"
    SECRET_KEY: str = "change-me"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    CORS_ORIGINS: str = "http://localhost:5173,http://localhost:4173"
    # Root logger level. TRACE-ish per-command FTP logging is emitted at DEBUG,
    # so set to DEBUG to see it; INFO (default) keeps prod output to events/errors.
    LOG_LEVEL: str = "INFO"

    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/google/callback"

    FRONTEND_URL: str = "http://localhost:5173"

    SUPERUSER_USERNAME: str = ""
    SUPERUSER_EMAIL: str = ""
    SUPERUSER_PASSWORD: str = ""
    START_GG_TOKEN: str = ""
    PARRY_GG_TOKEN: str = ""
    REPLAY_STORAGE_DIR: str = "/app/uploads"
    # Streams the client cut off before the SLP footer are kept here, out of the
    # library, for forensics.
    REPLAY_TRUNCATED_DIR: str = "/app/uploads/truncated"
    REPLAY_VIEW_CACHE_DIR: str = "/tmp/slippi-replay-view-cache"
    REPLAY_VIEW_ARCHIVE_DIR: str = "/app/uploads-view-archive"
    REPLAY_VIEW_CACHE_TTL_SECONDS: int = 86400
    REPLAY_VIEW_CACHE_PRUNE_INTERVAL_SECONDS: int = 600
    SIGNED_DOWNLOAD_TTL_SECONDS: int = 21600  # 6 hours; lifetime of signed private replay download links
    FTP_HOST: str = "0.0.0.0"
    FTP_PORT: int = 2121
    FTP_MASQUERADE_ADDRESS: str = ""
    FTP_PASSIVE_PORTS: str = ""
    # Must be a volume shared by the ftp and backend containers: the API serves
    # in-progress replays straight from here.
    FTP_STAGING_DIR: str = "/app/ftp-staging"
    FTP_MAX_CONNECTIONS: int = 128
    FTP_MAX_CONNECTIONS_PER_IP: int = 8
    FTP_ACK_REPEATER_ENABLED: bool = True
    # Data-channel stall watchdog: check every FTP_DATA_CHECK_INTERVAL_SECONDS
    # and kick a transfer once FTP_DATA_STALL_LIMIT_SECONDS pass with zero
    # bytes. The limit must stay above the Wii client's own 30 s no-progress
    # give-up so recoverable venue Wi-Fi stalls are not cut short.
    FTP_DATA_CHECK_INTERVAL_SECONDS: float = 15.0
    FTP_DATA_STALL_LIMIT_SECONDS: float = 75.0

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]


settings = Settings()
