"""Pluggable security scanning for generated artifacts."""

from __future__ import annotations

import socket
from dataclasses import dataclass
from enum import StrEnum

CLAMAV_MAX_SCAN_BYTES_DEFAULT = 100 * 1024 * 1024


class ArtifactScanStatus(StrEnum):
    NOT_SCANNED = "NOT_SCANNED"
    SCANNING = "SCANNING"
    CLEAN = "CLEAN"
    INFECTED = "INFECTED"
    SCAN_FAILED = "SCAN_FAILED"
    SCAN_UNAVAILABLE = "SCAN_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class ArtifactScanResult:
    status: ArtifactScanStatus
    scanner_name: str
    scanner_version: str
    error_code: str | None = None


class ArtifactSecurityScanner:
    def scan(self, *, artifact_id: str, content: bytes) -> ArtifactScanResult:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class NoopArtifactSecurityScanner(ArtifactSecurityScanner):
    """Explicitly safe only for development/test synthetic artifacts."""

    def scan(self, *, artifact_id: str, content: bytes) -> ArtifactScanResult:
        del artifact_id, content
        return ArtifactScanResult(ArtifactScanStatus.CLEAN, "noop", "1")


@dataclass(frozen=True, slots=True)
class ClamAVArtifactSecurityScanner(ArtifactSecurityScanner):
    host: str = "127.0.0.1"
    port: int = 3310
    timeout_seconds: float = 5.0
    max_scan_bytes: int = CLAMAV_MAX_SCAN_BYTES_DEFAULT
    scanner_name: str = "clamav"
    scanner_version: str = "clamd"

    def __post_init__(self) -> None:
        host = self.host.strip()
        if not host:
            raise ValueError("ClamAV host must not be blank")
        if self.port < 1 or self.port > 65535:
            raise ValueError("ClamAV port must be between 1 and 65535")
        if self.timeout_seconds <= 0:
            raise ValueError("ClamAV timeout_seconds must be positive")
        if self.max_scan_bytes <= 0:
            raise ValueError("ClamAV max_scan_bytes must be positive")
        object.__setattr__(self, "host", host)

    def scan(self, *, artifact_id: str, content: bytes) -> ArtifactScanResult:
        del artifact_id
        if len(content) > self.max_scan_bytes:
            return ArtifactScanResult(
                ArtifactScanStatus.SCAN_FAILED,
                self.scanner_name,
                self.scanner_version,
                "SCANNER_SIZE_LIMIT_EXCEEDED",
            )
        try:
            with socket.create_connection((self.host, self.port), self.timeout_seconds) as client:
                client.sendall(b"zINSTREAM\0")
                for offset in range(0, len(content), 1024 * 1024):
                    chunk = content[offset : offset + 1024 * 1024]
                    client.sendall(len(chunk).to_bytes(4, "big") + chunk)
                client.sendall(b"\0\0\0\0")
                response = client.recv(4096).decode("utf-8", errors="replace").strip()
        except (OSError, TimeoutError):
            return ArtifactScanResult(
                ArtifactScanStatus.SCAN_UNAVAILABLE,
                self.scanner_name,
                self.scanner_version,
                "SCANNER_UNAVAILABLE",
            )
        if response.endswith("OK"):
            return ArtifactScanResult(
                ArtifactScanStatus.CLEAN,
                self.scanner_name,
                self.scanner_version,
            )
        if "FOUND" in response:
            return ArtifactScanResult(
                ArtifactScanStatus.INFECTED,
                self.scanner_name,
                self.scanner_version,
                "MALWARE_DETECTED",
            )
        return ArtifactScanResult(
            ArtifactScanStatus.SCAN_FAILED,
            self.scanner_name,
            self.scanner_version,
            "SCANNER_INVALID_RESPONSE",
        )
