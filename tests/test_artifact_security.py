from __future__ import annotations

import socket

import pytest

from application import ArtifactScanStatus, ClamAVArtifactSecurityScanner


class _FakeClamdSocket:
    response: bytes
    sent: list[bytes]

    def __init__(self, response: bytes) -> None:
        self.response = response
        self.sent = []

    def __enter__(self) -> _FakeClamdSocket:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb

    def sendall(self, payload: bytes) -> None:
        self.sent.append(payload)

    def recv(self, size: int) -> bytes:
        del size
        return self.response


def test_clamav_scanner_reports_infected_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sockets: list[_FakeClamdSocket] = []

    def fake_create_connection(address: tuple[str, int], timeout: float) -> _FakeClamdSocket:
        assert address == ("clamav.internal", 3310)
        assert timeout == 2
        client = _FakeClamdSocket(b"stream: Eicar-Test-Signature FOUND")
        sockets.append(client)
        return client

    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    scanner = ClamAVArtifactSecurityScanner(
        host="clamav.internal",
        port=3310,
        timeout_seconds=2,
    )

    result = scanner.scan(artifact_id="artifact-1", content=b"synthetic export")

    assert result.status is ArtifactScanStatus.INFECTED
    assert result.error_code == "MALWARE_DETECTED"
    assert sockets[0].sent[0] == b"zINSTREAM\0"
    assert sockets[0].sent[-1] == b"\0\0\0\0"


def test_clamav_scanner_maps_timeout_to_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_create_connection(address: tuple[str, int], timeout: float) -> _FakeClamdSocket:
        del address, timeout
        raise TimeoutError("timed out connecting to internal path /private/socket")

    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    scanner = ClamAVArtifactSecurityScanner()

    result = scanner.scan(artifact_id="artifact-1", content=b"synthetic export")

    assert result.status is ArtifactScanStatus.SCAN_UNAVAILABLE
    assert result.error_code == "SCANNER_UNAVAILABLE"


def test_clamav_scanner_size_limit_fails_without_opening_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_create_connection(address: tuple[str, int], timeout: float) -> _FakeClamdSocket:
        del address, timeout
        raise AssertionError("scanner should not connect for oversized content")

    monkeypatch.setattr(socket, "create_connection", fail_create_connection)
    scanner = ClamAVArtifactSecurityScanner(max_scan_bytes=4)

    result = scanner.scan(artifact_id="artifact-1", content=b"too large")

    assert result.status is ArtifactScanStatus.SCAN_FAILED
    assert result.error_code == "SCANNER_SIZE_LIMIT_EXCEEDED"
