import ipaddress
import os
import ssl
from typing import Any


def load_broker_options() -> dict[str, Any]:
    """Загружает параметры SASL_SSL или изолированного локального брокера."""
    servers = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "").strip()
    if not servers:
        raise ValueError("KAFKA_BOOTSTRAP_SERVERS is required")
    if os.environ.get("KAFKA_ALLOW_LOCAL_PLAINTEXT") == "1":
        for server in servers.split(","):
            host, separator, port = server.strip().rpartition(":")
            if (
                not separator
                or not port.isascii()
                or not port.isdecimal()
                or not 0 < int(port) < 65_536
                or not ipaddress.ip_address(host.strip("[]")).is_loopback
            ):
                raise ValueError("Isolated PLAINTEXT broker must listen on loopback")
        return {"bootstrap_servers": servers}
    username = os.environ.get("KAFKA_SASL_USERNAME", "").strip()
    password = os.environ.get("KAFKA_SASL_PASSWORD", "")
    mechanism = os.environ.get("KAFKA_SASL_MECHANISM", "SCRAM-SHA-512")
    if (
        not username
        or not password
        or mechanism not in {"SCRAM-SHA-256", "SCRAM-SHA-512"}
    ):
        raise ValueError("Kafka requires SASL_SSL with SCRAM credentials")
    return {
        "bootstrap_servers": servers,
        "security_protocol": "SASL_SSL",
        "ssl_context": ssl.create_default_context(
            cafile=os.environ.get("KAFKA_SSL_CA_FILE")
        ),
        "sasl_mechanism": mechanism,
        "sasl_plain_username": username,
        "sasl_plain_password": password,
    }
