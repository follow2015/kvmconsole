"""基础日志与应用配置；数据库和身份配置随 P1 接入。"""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="KVM_", env_file=".env", extra="ignore")
    app_name: str = "KVM Console Control Plane"
    debug: bool = False
    database_url: SecretStr | None = None
    jwt_signing_key: SecretStr | None = None


settings = Settings()
