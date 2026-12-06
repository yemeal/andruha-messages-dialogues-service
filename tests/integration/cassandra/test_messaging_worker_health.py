import asyncio
import os
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid7

import pytest
from aiokafka import AIOKafkaConsumer

BROKER = os.environ.get("MESSAGES_TEST_KAFKA_BOOTSTRAP")


async def start_at_topic_tail(bootstrap: str, group: str) -> None:
    async with AIOKafkaConsumer(
        "messaging.commands.v1",
        bootstrap_servers=bootstrap,
        group_id=group,
        enable_auto_commit=False,
        auto_offset_reset="latest",
    ) as observer:
        partitions = observer.assignment()
        assert partitions
        await observer.commit(await observer.end_offsets(partitions))


@pytest.mark.skipif(BROKER is None, reason="Requires an isolated Kafka broker")
@pytest.mark.parametrize("role", ["consumer", "publisher"])
def test_kafka_worker_probe_requires_running_role_and_schema(
    cassandra_session, tmp_path, role
):
    environment = os.environ | {
        "PYTHONPATH": "src",
        "CQLTRACK_CONTACT_POINTS": os.environ["MESSAGES_TEST_CASSANDRA_HOST"],
        "CQLTRACK_PORT": os.environ["MESSAGES_TEST_CASSANDRA_PORT"],
        "CQLTRACK_KEYSPACE": cassandra_session.keyspace,
        "KAFKA_BOOTSTRAP_SERVERS": BROKER,
        "KAFKA_ALLOW_LOCAL_PLAINTEXT": "1",
        "KAFKA_COMMAND_GROUP_ID": f"messages-health-test-{uuid7()}",
        "MESSAGING_WORKER_HEALTH_FILE": str(tmp_path / "role.ready"),
    }
    probe = [sys.executable, "-m", "app.entrypoints.messaging.health", role]

    def ready():
        return (
            subprocess.run(
                probe, env=environment, capture_output=True, timeout=5
            ).returncode
            == 0
        )

    def wait_for_readiness(expected, worker):
        deadline = monotonic() + 20
        while monotonic() < deadline:
            if ready() is expected:
                return
            assert worker.poll() is None, f"{role} exited before readiness was reached"
            sleep(0.1)
        pytest.fail(f"{role} did not report readiness={expected}")

    assert not ready()
    if role == "consumer":
        asyncio.run(
            start_at_topic_tail(
                environment["KAFKA_BOOTSTRAP_SERVERS"],
                environment["KAFKA_COMMAND_GROUP_ID"],
            )
        )
    with subprocess.Popen(
        [sys.executable, "-m", f"app.entrypoints.messaging.{role}"],
        env=environment,
    ) as worker:
        try:
            wait_for_readiness(True, worker)
            # The Cassandra fixture creates a unique keyspace for this test.
            cassandra_session.execute("DROP TABLE message_outbox")
            wait_for_readiness(False, worker)
        finally:
            if worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=10)
