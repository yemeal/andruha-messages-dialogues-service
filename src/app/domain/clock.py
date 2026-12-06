from datetime import UTC, datetime

from app.domain.exceptions.base import InvalidDomainTimestampError


def utc_now() -> datetime:
    """Возвращает текущее время в UTC."""
    return datetime.now(UTC)


def ensure_utc(dt: datetime | None = None) -> datetime:
    """
    Приводит время к UTC или берёт текущее при `None`.

    Время без часового пояса вызывает `InvalidDomainTimestampError`.
    """
    if dt is None:
        return utc_now()
    if dt.utcoffset() is None:
        raise InvalidDomainTimestampError()
    return dt.astimezone(UTC)
