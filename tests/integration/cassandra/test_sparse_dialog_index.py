import json
from datetime import UTC, datetime
from uuid import uuid7

import pytest

from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.value_objects.direct_participants import DirectParticipants
from app.infrastructure.persistence.cassandra.projections.views import (
    CassandraMessageViews,
)


@pytest.mark.asyncio
async def test_two_dialogs_separated_by_a_million_events_fit_on_one_page(
    cassandra_session,
):
    views = CassandraMessageViews(cassandra_session)
    owner = uuid7()
    first, second = (
        DirectDialog.create(
            participants=DirectParticipants.from_user_ids(owner, uuid7()),
            now=datetime.now(UTC),
        )
        for _ in range(2)
    )
    await views.ensure_for_user(owner, first)
    # Seed the journal high-water mark without writing a million unrelated events.
    row = cassandra_session.execute(
        "SELECT payload FROM user_projection_state WHERE user_id=%s", (owner,)
    ).one()
    state = json.loads(row["payload"])
    state.update(last_sequence=1000000, published_sequence=1000000)
    cassandra_session.execute(
        "UPDATE user_projection_state SET payload=%s WHERE user_id=%s",
        (json.dumps(state), owner),
    )
    await views.ensure_for_user(owner, second)
    page = await views.dialogs(owner, after=0, through=None, limit=50)
    assert [card.id for card in page.items] == [first.id, second.id]
    assert page.through == page.upper
    continued = await views.dialogs(owner, after=1, through=page.upper, limit=50)
    assert [card.id for card in continued.items] == [second.id]
