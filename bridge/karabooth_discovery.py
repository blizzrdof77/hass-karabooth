"""Advertise a local HTTPS listener without advertising its credentials."""

from collections.abc import Iterator
from contextlib import contextmanager
from hmac import digest
from ipaddress import IPv4Address
from urllib.parse import urlsplit

SERVICE_TYPE = "_karabooth._tcp.local."


def listener_endpoint(
    value: str | None, address: IPv4Address, port: int, tls: bool
) -> str | None:
    """Return the actual HTTP loopback origin or the configured TLS origin."""
    if value is None:
        return None if tls else f"http://{address}:{port}"
    if (
        not tls
        or len(value) > 240
        or not value.isascii()
        or any(
            c.isspace() or ord(c) < 33 or ord(c) == 127 or c in "\\%@?#" for c in value
        )
    ):
        raise ValueError("Use the bridge's HTTPS origin and certificate hostname.")
    try:
        url = urlsplit(value)
        host, url_port = url.hostname, url.port
    except ValueError:
        raise ValueError(
            "Use the bridge's HTTPS origin and actual listener port."
        ) from None
    if (
        url.scheme != "https"
        or not host
        or url.path not in ("", "/")
        or ":" in host
        or (url_port if url_port is not None else 443) != port
    ):
        raise ValueError("Use the bridge's HTTPS origin and actual listener port.")
    try:
        literal = IPv4Address(host)
    except ValueError:
        if not _is_hostname(host):
            raise ValueError(
                "Use the certificate hostname or the listener address."
            ) from None
    else:
        if literal != address:
            raise ValueError("Use the certificate hostname or the listener address.")
    return f"https://{host}" if port == 443 else f"https://{host}:{port}"


def _is_hostname(host: str) -> bool:
    return all(
        0 < len(part) <= 63
        and part[0].isalnum()
        and part[-1].isalnum()
        and all(c.isalnum() or c == "-" for c in part)
        for part in host.split(".")
    )


@contextmanager
def advertise(
    address: IPv4Address, port: int, device_id: str, endpoint: str, token: str
) -> Iterator[None]:
    """Publish the public device ID and URL only, on the selected LAN interface."""
    from zeroconf import IPVersion, ServiceInfo, Zeroconf

    proof = digest(
        token.encode("ascii"),
        f"karabooth/https-discovery/v1\n{device_id}\n{endpoint}".encode("ascii"),
        "sha256",
    ).hex()
    info = ServiceInfo(
        SERVICE_TYPE,
        f"KaraBooth {device_id}.{SERVICE_TYPE}",
        port=port,
        properties={
            "api": "1",
            "device_id": device_id,
            "endpoint": endpoint,
            "proof": proof,
        },
        server=f"karabooth-{device_id}.local.",
        addresses=[address.packed],
        host_ttl=30,
        other_ttl=30,
    )
    publisher = Zeroconf(interfaces=[str(address)], ip_version=IPVersion.V4Only)
    try:
        publisher.register_service(info)
        try:
            yield
        finally:
            publisher.unregister_service(info)
    finally:
        publisher.close()
