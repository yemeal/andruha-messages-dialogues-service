import json
from datetime import UTC, datetime
from uuid import uuid7

import pytest

from app.application.dto.dialogues import DialogSummary
from app.infrastructure.persistence.cassandra.projections.views import (
    CassandraMessageViews,
)


@pytest.mark.asyncio
async def test_existing_cards_and_issued_cursor_survive_index_backfill(
    cassandra_session,
):
    user = uuid7()
    cards = []
    for ordinal in (1, 2049):
        card = DialogSummary(
            id=uuid7(),
            kind="DIRECT",
            participant_ids=(user, uuid7()),
            created_at=datetime.now(UTC),
        )
        cards.append(card)
        cassandra_session.execute(
            "INSERT INTO user_dialogs (user_id, bucket, ordinal, last_position, payload) "
            "VALUES (%s, %s, %s, 0, %s)",
            (user, (ordinal - 1) // 256, ordinal, card.model_dump_json()),
        )
    cassandra_session.execute(
        "INSERT INTO user_projection_state (user_id, revision, payload) VALUES (%s, 12, %s)",
        (
            user,
            json.dumps(
                {"last_sequence": 4096, "published_sequence": 4096, "pending": []}
            ),
        ),
    )
    views = CassandraMessageViews(cassandra_session)
    first = await views.dialogs(user, after=0, through=None, limit=1)
    assert first.items == (cards[0],)
    assert first.upper == 4096
    assert await views.journal.index_existing_cards(user)
    assert await views.journal.index_existing_cards(user)
    rest = await views.dialogs(user, after=first.through, through=first.upper, limit=50)
    assert rest.items == (cards[1],)
    assert rest.through == first.upper
    fresh = await views.dialogs(user, after=0, through=None, limit=50)
    assert fresh.items == tuple(cards)
    assert fresh.upper == 2049
