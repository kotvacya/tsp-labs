from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/tspy_db"
    TEST_DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/tspy_test_db"

    SECRET_KEY: str = "super-secret-key-change-in-production-benchmark-2026"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24

    # gRPC Compute Service (Lab 3)
    GRPC_COMPUTE_HOST: str = "localhost"
    GRPC_COMPUTE_PORT: int = 50051

    # RabbitMQ & Notification Service (Lab 4)
    RABBITMQ_URL: str = "amqp://guest:guest@localhost:5672/"
    RABBITMQ_EVENTS_EXCHANGE: str = "mdebench.events"
    RABBITMQ_BENCHMARK_QUEUE: str = "tasks.benchmark"
    RABBITMQ_NOTIFICATIONS_QUEUE: str = "notifications.events"
    NOTIFICATION_HOST: str = "0.0.0.0"
    NOTIFICATION_PORT: int = 8001

    APP_TITLE: str = "MDE-Bench Platform REST API"
    APP_VERSION: str = "0.2.0"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
