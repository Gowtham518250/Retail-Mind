import hashlib
from pathlib import Path

from ops.backup_postgres import sha256_file as backup_sha256
from ops.restore_postgres import sha256_file as restore_sha256


def test_backup_and_restore_checksum_helpers_match(tmp_path: Path):
    artifact = tmp_path / "retailmind.dump"
    artifact.write_bytes(b"portable-postgres-backup\x00payload")
    expected = hashlib.sha256(artifact.read_bytes()).hexdigest()

    assert backup_sha256(artifact) == expected
    assert restore_sha256(artifact) == expected


def test_checksum_changes_when_backup_changes(tmp_path: Path):
    artifact = tmp_path / "retailmind.dump"
    artifact.write_bytes(b"first snapshot")
    first = backup_sha256(artifact)
    artifact.write_bytes(b"tampered snapshot")

    assert backup_sha256(artifact) != first
