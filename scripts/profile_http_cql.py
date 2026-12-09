"""Подключаемый плагин pytest для подсчёта CQL-запросов в HTTP-сценариях сервиса."""

from collections import Counter
from contextvars import ContextVar
from functools import wraps

import httpx2
import pytest


@pytest.fixture(autouse=True)
def count_http_cql(monkeypatch):
    from app.infrastructure.persistence.cassandra.driver.async_session import (
        AsyncCassandraSession,
    )

    active = ContextVar[Counter[str] | None]("http_cql_counts", default=None)
    execute = AsyncCassandraSession.execute
    send = httpx2.AsyncClient.send

    @wraps(execute)
    async def count_execute(session, query, *args, **kwargs):
        if (counts := active.get()) is not None:
            statement = getattr(query, "prepared_statement", query)
            cql = str(getattr(statement, "query_string", statement))
            if getattr(query, "serial_consistency_level", None) is not None:
                counts["lwt"] += 1
            elif cql.lstrip().upper().startswith("SELECT "):
                counts["reads"] += 1
            else:
                counts["other"] += 1
        return await execute(session, query, *args, **kwargs)

    @wraps(send)
    async def measure_request(client, request, *args, **kwargs):
        if request.url.host != "messages":
            return await send(client, request, *args, **kwargs)
        counts = Counter()
        token = active.set(counts)
        try:
            response = await send(client, request, *args, **kwargs)
            print(
                f"CQL {request.method} {request.url.path} {response.status_code} "
                f"reads={counts['reads']} lwt={counts['lwt']} "
                f"other={counts['other']} total={counts.total()}"
            )
            return response
        finally:
            active.reset(token)

    monkeypatch.setattr(AsyncCassandraSession, "execute", count_execute)
    monkeypatch.setattr(httpx2.AsyncClient, "send", measure_request)
