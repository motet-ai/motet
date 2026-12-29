"""
Motet - Device relay tests: devices and broker seats meet, per tenant

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    A real ``DeviceRuntime`` and a stand-in broker seat both dial a relay
    on localhost, devices on its device port and the broker on its broker
    port. The relay splices them; a call goes end to end inside their
    Noise session. A device stays connected while its broker is away and
    attaches again when it returns. A bad token or lease is refused, a
    device of one tenant never reaches another tenant's broker, a device
    that names another relay protocol is told to update while a broker seat
    naming the one a seat on an older guest sends still attaches, the relay
    records which devices are connected, and a device runtime that stops
    closes its relay connection. Listen addresses are ``host:port`` or
    refused. A relay waits for its certificate before it listens and
    serves a renewed one to new connections.

Dependencies:
    - motet.core.device_relay.server: the relay (authenticators faked)
    - motet_sdk.link.relay: device and broker clients
    - motet_device.runtime: the device
    - tests/unit/device/conftest.py: relay, device and auth fixtures

Usage:
    pytest tests/unit/device/test_device_relay.py -q

Notes:
    - Plain TCP on 127.0.0.1; TLS is the listener's, not the protocol's
      (the certificate test makes its own self-signed ones).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from motet.core.device_relay.server import BrokerIdentity, DeviceRelay, RelayConfig
from motet.core.devices.registry import DeviceIdentity
from motet_device.config import DeviceConfig
from motet_sdk.link import noise, session
from motet_sdk.link.peer import SIDE_BROKER, LinkPeer
from motet_sdk.link import relay as proto
from motet_sdk.link.relay import RelayBrokerClient, RelayError, parse_host_port

BROKER_KEYS = noise.KeyPair.generate()
DEVICE_KEYS = noise.KeyPair.generate()


@pytest.fixture(autouse=True)
def tables(relay_auth: Any) -> None:
    relay_auth.devices.update({
        "ld_alice": DeviceIdentity(device_id="dev_alice", tenant_id="acme", principal_id="alice"),
        "ld_bob": DeviceIdentity(device_id="dev_bob", tenant_id="globex", principal_id="bob"),
    })
    relay_auth.brokers.update({
        "sl_acme": BrokerIdentity(seat_id="broker_acme", tenant_id="acme"),
        "sl_acme_2": BrokerIdentity(seat_id="broker_acme2", tenant_id="acme"),
    })


class Broker:
    """A stand-in broker seat behind the relay: accepts each device's link and serves ready."""

    def __init__(self, relay: DeviceRelay, lease: str, seat_id: str) -> None:
        self.client = RelayBrokerClient(lambda: asyncio.open_connection("127.0.0.1", relay.broker_port), lease=lease,
                                        seat_id=seat_id)
        self.peers: Dict[str, LinkPeer] = {}
        self.attached = asyncio.Event()
        self.task: Optional[asyncio.Task] = None

    async def _ready(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"accepted": True, "protocol_version": 1, "interface_version": 1}

    async def _serve_channel(self, channel: Any) -> None:
        link = await session.accept(channel.reader, channel.writer, keys=BROKER_KEYS, device_id=channel.device_id,
                                    check_static=lambda key: key == DEVICE_KEYS.public)
        peer = LinkPeer(link, side=SIDE_BROKER, handlers={"ready": self._ready})
        self.peers[channel.device_id] = peer
        self.attached.set()
        await peer.run()

    async def run(self) -> None:
        async for channel in self.client.channels():
            asyncio.ensure_future(self._serve_channel(channel))

    def start(self) -> "Broker":
        self.task = asyncio.ensure_future(self.run())
        return self


@pytest.fixture()
async def relay(start_relay: Any) -> DeviceRelay:
    return await start_relay(ping_interval_seconds=0.2)


@pytest.fixture()
def device(start_device: Any, relay: DeviceRelay, tmp_path: Path) -> Any:
    def start(token: str = "ld_alice", device_id: str = "dev_alice", *, forever: bool = False) -> Any:
        return start_device(relay, device_id, token=token, keys=DEVICE_KEYS, broker_public=BROKER_KEYS.public,
                            config=DeviceConfig(folders=(tmp_path,)), forever=forever)

    return start


async def test_a_call_goes_end_to_end_through_the_relay(relay: DeviceRelay, device: Any, relay_auth: Any,
                                                        until: Any, tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("hello through the relay", encoding="utf-8")
    broker = Broker(relay, "sl_acme", "broker_acme").start()
    device()
    await asyncio.wait_for(broker.attached.wait(), 5)
    await until(lambda: "dev_alice" in broker.peers)
    peer = broker.peers["dev_alice"]
    answer = await peer.request("call", {"call": "c1", "tool": "device_file_read", "args": {"path": str(tmp_path / "notes.md")},
                                         "principal_id": "alice"})
    assert answer["content"] == b"hello through the relay"
    assert relay.snapshot() == {"devices": 1, "brokers": 1, "attached": 1}
    assert ("dev_alice", True) in relay_auth.recorded


async def test_a_device_waits_while_its_broker_is_away_and_attaches_when_it_returns(
        relay: DeviceRelay, device: Any, until: Any) -> None:
    device(forever=True)
    await until(lambda: relay.snapshot()["devices"] == 1)
    assert relay.snapshot()["attached"] == 0  # no broker yet: connected, waiting
    first = Broker(relay, "sl_acme", "broker_acme").start()
    await asyncio.wait_for(first.attached.wait(), 5)
    # The broker parks: its connection goes; the device stays connected.
    first.task.cancel()
    await until(lambda: relay.snapshot()["brokers"] == 0)
    assert relay.snapshot()["devices"] == 1
    second = Broker(relay, "sl_acme_2", "broker_acme2").start()
    await asyncio.wait_for(second.attached.wait(), 5)
    await until(lambda: "dev_alice" in second.peers)
    assert await second.peers["dev_alice"].request("ping", {}) == {"pong": True}


async def test_a_stopped_device_closes_its_relay_connection(relay: DeviceRelay, device: Any, until: Any) -> None:
    runtime = device(forever=True)
    await until(lambda: relay.snapshot()["devices"] == 1)
    runtime.stop()
    await until(lambda: relay.snapshot()["devices"] == 0)


async def test_bad_tokens_and_leases_are_refused(relay: DeviceRelay, dial_device: Any) -> None:
    with pytest.raises(RelayError, match="not valid"):
        await dial_device(relay, "dev_alice", "ld_forged").attached()
    with pytest.raises(RelayError):
        await dial_device(relay, "dev_bob", "ld_alice").attached()  # alice's token claiming bob's device
    broker = RelayBrokerClient(lambda: asyncio.open_connection("127.0.0.1", relay.broker_port), lease="sl_forged",
                               seat_id="broker_acme")
    with pytest.raises(RelayError, match="device broker"):
        async for _ in broker.channels():
            pass


async def _hello(port: int, kind: int, body: Dict[str, Any]) -> Any:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        await proto.FrameWriter(writer).send_json(kind, body)
        return await proto.read_frame(reader)
    finally:
        writer.close()


async def test_a_device_must_speak_the_relay_protocol_and_a_broker_seat_may_name_the_older_one(
        relay: DeviceRelay) -> None:
    older = "org.motet.device-relay/1"
    assert older in proto.SEAT_PROTOCOLS and older != proto.PROTOCOL
    answer = await _hello(relay.port, proto.HELLO_DEVICE, {"token": "ld_alice", "device_id": "dev_alice", "protocol": older})
    assert answer.kind == proto.REFUSED and "update the motet CLI" in answer.json()["reason"]
    answer = await _hello(relay.broker_port, proto.HELLO_BROKER,
                          {"lease": "sl_acme", "seat_id": "broker_acme", "protocol": older})
    assert answer.kind == proto.WELCOME
    answer = await _hello(relay.broker_port, proto.HELLO_BROKER,
                          {"lease": "sl_acme", "seat_id": "broker_acme", "protocol": "something-else/1"})
    assert answer.kind == proto.REFUSED


async def test_a_device_must_speak_the_device_protocol(relay: DeviceRelay) -> None:
    answer = await _hello(relay.port, proto.HELLO_DEVICE,
                          {"token": "ld_alice", "device_id": "dev_alice", "protocol": proto.PROTOCOL})
    assert answer.kind == proto.REFUSED and proto.DEVICE_PROTOCOL in answer.json()["reason"]
    answer = await _hello(relay.port, proto.HELLO_DEVICE,
                          {"token": "ld_alice", "device_id": "dev_alice", "protocol": proto.DEVICE_PROTOCOL})
    assert answer.kind == proto.WELCOME and answer.json()["token"].startswith("ld_next_")


async def test_the_device_keeps_the_token_its_welcome_hands_out_and_connects_with_it(
        relay: DeviceRelay, relay_auth: Any) -> None:
    kept: List[str] = []
    sent: List[str] = []
    real = relay_auth.device

    async def watching(token: str, device_id: str) -> Any:
        sent.append(token)
        return await real(token, device_id)

    relay._auth_device = watching
    open_relay = lambda: asyncio.open_connection("127.0.0.1", relay.port)  # noqa: E731
    welcomed: List[bool] = []
    client = proto.RelayDeviceClient(open_relay, token="ld_alice", device_id="dev_alice", on_token=kept.append,
                                     on_connected=lambda: welcomed.append(client.connected))
    assert not client.connected
    await client._connect()
    client.close()
    assert not client.connected
    await client._connect()
    client.close()
    assert welcomed == [True, True]  # told at each welcome, with the connection held
    assert kept == relay_auth.handed == ["ld_next_1", "ld_next_2"]
    assert sent == ["ld_alice", "ld_next_1"]


async def test_a_device_never_reaches_another_tenants_broker(relay: DeviceRelay, device: Any, until: Any) -> None:
    acme_broker = Broker(relay, "sl_acme", "broker_acme").start()
    device("ld_bob", "dev_bob")
    await until(lambda: relay.snapshot()["devices"] == 1)
    await asyncio.sleep(0.2)
    assert acme_broker.peers == {} and relay.snapshot()["attached"] == 0


async def test_too_many_failures_from_one_address_are_refused_without_checking(
        relay: DeviceRelay, dial_device: Any) -> None:
    for _ in range(relay.config.failed_auth_per_minute):
        with pytest.raises(RelayError):
            await dial_device(relay, "dev_alice", "ld_forged").attached()
    with pytest.raises(RelayError, match="too many"):
        await dial_device(relay, "dev_alice", "ld_alice").attached()  # a good token, now refused


def test_listen_addresses_are_host_and_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DEVICE_RELAY_LISTEN", "0.0.0.0:7000")
    monkeypatch.setenv("MOTET_DEVICE_RELAY_BROKER_LISTEN", "[::1]:7001")
    config = RelayConfig.from_env()
    assert (config.host, config.port, config.broker_host, config.broker_port) == ("0.0.0.0", 7000, "::1", 7001)
    monkeypatch.setenv("MOTET_DEVICE_RELAY_BROKER_LISTEN", "6394")
    with pytest.raises(ValueError, match="MOTET_DEVICE_RELAY_BROKER_LISTEN '6394' is not host:port"):
        RelayConfig.from_env()
    for bad in ("relay", "relay:", ":6393", "relay:port", "relay:70000"):
        with pytest.raises(ValueError, match="is not host:port"):
            parse_host_port(bad, what="relay address")


def _write_certificate(directory: Path, name: str) -> None:
    """A self-signed certificate for ``name`` as ``fullchain.pem`` / ``privkey.pem`` (what certbot writes)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=1))
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "privkey.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                              serialization.NoEncryption()))
    (directory / "fullchain.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))


async def _served_name(port: int) -> str:
    """The common name of the certificate the relay's device port presents."""
    import ssl

    from cryptography import x509
    from cryptography.x509.oid import NameOID

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    _reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=ctx)
    der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    writer.close()
    return x509.load_der_x509_certificate(der).subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value


async def test_the_relay_waits_for_its_certificate_and_loads_a_renewed_one(tmp_path: Path, relay_auth: Any) -> None:
    live = tmp_path / "live"
    relay = DeviceRelay(RelayConfig(host="127.0.0.1", port=0, broker_host="127.0.0.1", broker_port=0,
                                    tls_cert=str(live / "fullchain.pem"), tls_key=str(live / "privkey.pem"),
                                    ping_interval_seconds=0.1, certificate_wait_seconds=0.05),
                        authenticate_device=relay_auth.device, authenticate_broker=relay_auth.broker)
    starting = asyncio.ensure_future(relay.start())
    await asyncio.sleep(0.2)
    assert not starting.done()  # no certificate yet: not listening
    _write_certificate(live, "first")
    await asyncio.wait_for(starting, 5)
    try:
        assert await _served_name(relay.port) == "first"
        _write_certificate(live, "renewed")  # certbot renewing under a running relay
        served = "first"
        for _ in range(50):
            served = await _served_name(relay.port)
            if served == "renewed":
                break
            await asyncio.sleep(0.05)
        assert served == "renewed"
    finally:
        await relay.close()
