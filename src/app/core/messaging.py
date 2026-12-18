from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class MessagingSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MESSAGING_", env_file=".env", extra="ignore", frozen=True
    )

    enabled: bool = Field(default=False)
    message_delete_enabled: bool = Field(default=False)
    receipt_writes_enabled: bool = Field(default=False)
    group_lifecycle_events_enabled: bool = Field(default=False)
    send_rejection_sync_enabled: bool = Field(default=False)
    command_result_publish_enabled: bool = Field(default=False)
    cassandra_config: Path = Field(default=Path("cqltrack.yml"))
    profile_url: str = Field(default="http://user-profile-service:8002")
    identity_url: str = Field(default="http://identity-service:8001")
    identity_service_token: SecretStr = Field(default=SecretStr(""))
    object_storage_url: str = Field(default="")
    link_preview_url: str = Field(default="")
    link_preview_service_token: SecretStr = Field(default=SecretStr(""))
    object_storage_service_token: SecretStr = Field(default=SecretStr(""))
    cursor_key_file: Path | None = Field(default=None)
    repair_interval_seconds: float = Field(default=1, gt=0, le=60)
