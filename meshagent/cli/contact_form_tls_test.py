from __future__ import annotations

import asyncio
import json
import smtplib
import socket
import ssl
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from meshagent.api import RoomClient

ROOT = Path(__file__).resolve().parents[4]
CLI_TEMPLATE = (
    ROOT
    / "meshagent-sdk/meshagent-cli/meshagent/cli/create_project_templates/python/contact-form/server.py"
)
BUILDER_TEMPLATE = (
    ROOT
    / "meshagent-builder/assets/create_project_templates/python/contact-form/server.py"
)
BUNDLE = ROOT / "meshagent-builder/assets/create_project_templates_bundle.json"
REFERENCE = (
    ROOT
    / "meshagent-sdk/meshagent-skills/skills/meshagent-webapp-builder/references/contact_form_example.py"
)


def _load_source(kind: str) -> ModuleType:
    if kind == "bundle":
        entries = json.loads(BUNDLE.read_text())["entries"]
        source = next(
            entry["content"]
            for entry in entries
            if entry["path"] == "python/contact-form/server.py"
        )
    else:
        source = {
            "cli": CLI_TEMPLATE,
            "builder": BUILDER_TEMPLATE,
            "reference": REFERENCE,
        }[kind].read_text()
    module = ModuleType(f"contact_tls_{kind}")
    exec(compile(source, f"<{kind} contact form>", "exec"), module.__dict__)
    return module


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    directory = tmp_path_factory.mktemp("contact-smtp-certificates")
    now = datetime.now(timezone.utc)

    def make_cert(name, key, issuer_name, issuer_key, *, ca=False, hostname=None):
        builder = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(issuer_name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(
                x509.BasicConstraints(ca=ca, path_length=None), critical=True
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    issuer_key.public_key()
                ),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=ca,
                    crl_sign=ca,
                    encipher_only=None,
                    decipher_only=None,
                ),
                critical=True,
            )
        )
        if hostname:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False
            )
        return builder.sign(issuer_key, hashes.SHA256())

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic contact test CA")]
    )
    ca_cert = make_cert(ca_name, ca_key, ca_name, ca_key, ca=True)
    ca_path = directory / "ca.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    other_key = ec.generate_private_key(ec.SECP256R1())
    other_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Unrelated synthetic CA")]
    )
    other_path = directory / "other-ca.pem"
    other_path.write_bytes(
        make_cert(other_name, other_key, other_name, other_key, ca=True).public_bytes(
            serialization.Encoding.PEM
        )
    )
    servers = {}
    for hostname in ("localhost", "wrong.example.invalid"):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = make_cert(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)]),
            key,
            ca_name,
            ca_key,
            hostname=hostname,
        )
        cert_path, key_path = (
            directory / f"{hostname}.pem",
            directory / f"{hostname}.key",
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        servers[hostname] = context
    return ca_path, other_path, servers


@contextmanager
def _smtp_peer(tls_context, *, reject_data=False):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(5)
    port = listener.getsockname()[1]
    conversations: list[list[str]] = []
    errors: list[Exception] = []

    def serve():
        try:
            for _ in range(1):
                connection, _ = listener.accept()
                connection.settimeout(5)
                commands: list[str] = []
                conversations.append(commands)
                reader = connection.makefile("rb")
                try:
                    connection.sendall(b"220 localhost synthetic SMTP\r\n")
                    while line := reader.readline():
                        verb = line.split(b" ", 1)[0].strip().decode("ascii").upper()
                        commands.append(verb)
                        if verb == "EHLO":
                            connection.sendall(
                                b"250-localhost\r\n250-STARTTLS\r\n250 AUTH PLAIN\r\n"
                            )
                        elif verb == "STARTTLS":
                            connection.sendall(b"220 Begin TLS\r\n")
                            reader.close()
                            connection = tls_context.wrap_socket(
                                connection, server_side=True
                            )
                            reader = connection.makefile("rb")
                        elif verb == "AUTH":
                            connection.sendall(b"235 Authenticated\r\n")
                        elif verb == "DATA":
                            connection.sendall(b"354 Send message\r\n")
                            while reader.readline() not in (b".\r\n", b""):
                                pass
                            response = (
                                b"550 5.7.1 Permission denied\r\n"
                                if reject_data
                                else b"250 Sent\r\n"
                            )
                            connection.sendall(response)
                        elif verb == "QUIT":
                            connection.sendall(b"221 Goodbye\r\n")
                            break
                        else:
                            connection.sendall(b"250 OK\r\n")
                except (ssl.SSLError, ConnectionResetError, BrokenPipeError):
                    pass  # The rejection tests intentionally abort the TLS handshake.
                finally:
                    reader.close()
                    connection.close()
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield port, conversations
    finally:
        thread.join(timeout=7)
        listener.close()
        assert not thread.is_alive(), "Synthetic SMTP peer did not stop"
        assert not errors, errors


def _configure(monkeypatch, port, ca_path):
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    monkeypatch.setenv("SMTP_HOSTNAME", "localhost")
    monkeypatch.setenv("SMTP_PORT", str(port))
    monkeypatch.setenv("SMTP_STARTTLS", "true")
    monkeypatch.setenv("SMTP_USERNAME", "synthetic-user")
    monkeypatch.setenv("SMTP_PASSWORD", "synthetic-password")
    monkeypatch.setenv("CONTACT_FORM_FROM", "sender@example.invalid")
    monkeypatch.setenv("CONTACT_FORM_TO", "recipient@example.invalid")


def _send(module, kind):
    if kind == "reference":
        module.MAILBOX_SENDER = "sender@example.invalid"
        module.RECIPIENT = "recipient@example.invalid"
        request = Mock(spec=web.Request)
        request.method = "POST"
        request.post = AsyncMock(
            return_value={
                "name": "Synthetic sender",
                "email": "sender@example.invalid",
                "phone": "",
                "message": "Synthetic message",
            }
        )
        return asyncio.run(module.handler(room=Mock(spec=RoomClient), req=request))
    message = EmailMessage()
    message["From"] = "sender@example.invalid"
    message["To"] = "recipient@example.invalid"
    message["Subject"] = "Synthetic TLS control"
    message.set_content("Synthetic message")
    module._send_email(message, submission_id="synthetic-tls-test")
    return None


@pytest.mark.parametrize("kind", ["cli", "builder", "bundle", "reference"])
@pytest.mark.parametrize("peer", ["untrusted", "wrong-hostname", "trusted"])
def test_contact_form_verifies_smtp_before_authentication(
    kind, peer, certificates, monkeypatch
):
    module = _load_source(kind)
    ca_path, other_ca_path, servers = certificates
    tls_context = servers[
        "wrong.example.invalid" if peer == "wrong-hostname" else "localhost"
    ]
    with _smtp_peer(tls_context) as (port, conversations):
        _configure(monkeypatch, port, other_ca_path if peer == "untrusted" else ca_path)
        if peer == "trusted":
            response = _send(module, kind)
            if kind == "reference":
                assert response.status == 200
        elif kind == "reference":
            assert _send(module, kind).status == 500
        else:
            with pytest.raises(ssl.SSLCertVerificationError):
                _send(module, kind)
    assert len(conversations) == 1
    assert "STARTTLS" in conversations[0]
    assert ("AUTH" in conversations[0]) == (peer == "trusted")
    assert ("DATA" in conversations[0]) == (peer == "trusted")


@pytest.mark.parametrize("kind", ["cli", "builder", "bundle"])
def test_contact_form_does_not_retry_permanent_rejection(
    kind, certificates, monkeypatch
):
    module = _load_source(kind)
    ca_path, _, servers = certificates
    with _smtp_peer(servers["localhost"], reject_data=True) as (port, conversations):
        _configure(monkeypatch, port, ca_path)
        with pytest.raises(smtplib.SMTPDataError):
            _send(module, kind)
    assert len(conversations) == 1
    for commands in conversations:
        assert (
            commands.index("STARTTLS") < commands.index("AUTH") < commands.index("DATA")
        )
