"""基础日志与应用配置；数据库和身份配置随 P1 接入。"""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="KVM_", env_file=".env", extra="ignore")
    app_name: str = "KVM Console Control Plane"
    debug: bool = False
    database_url: SecretStr | None = None
    jwt_signing_key: SecretStr | None = None
    image_store_dir: str = "/var/lib/kvmconsole/images"
    image_require_registered: bool = False
    image_max_bytes: int = 200 * 1024**3
    aria2c_path: str = "aria2c"
    image_public_base_url: str | None = None


settings = Settings()
