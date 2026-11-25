from pydantic import BaseModel, ConfigDict


class BaseQuery[ResultT](BaseModel):
    """Неизменяемый запрос с явным типом результата чтения."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)
