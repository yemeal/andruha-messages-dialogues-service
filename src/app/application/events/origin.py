from uuid import UUID

from pydantic import BaseModel, ConfigDict


class CommandOrigin(BaseModel):
    """Причина и сквозной идентификатор будущих событий команды."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: UUID
    correlation_id: UUID
