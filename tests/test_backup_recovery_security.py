"""Backup path and restore-target security tests."""
import os

import pytest

from backup_recovery import BackupRecord, BackupService


class _Query:
    def __init__(self, record):
        self.record = record

    def filter(self, *_conditions):
        return self

    def first(self):
        return self.record


class _DB:
    def __init__(self, record):
        self.record = record

    def query(self, _model):
        return _Query(self.record)


def test_backup_path_resolver_rejects_path_traversal(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    monkeypatch.setattr(BackupService, "BACKUP_DIR", root)

    with pytest.raises(ValueError, match="outside the configured backup directory"):
        BackupService._resolve_backup_path("../outside.sql")


def test_backup_path_resolver_accepts_only_files_inside_backup_root(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    path = root / "valid.sql"
    path.write_text("SELECT 1;")
    monkeypatch.setattr(BackupService, "BACKUP_DIR", root)

    assert BackupService._resolve_backup_path(str(path)) == path.resolve()


def test_restore_fails_closed_without_isolated_target(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    backup_path = root / "restore.sql"
    backup_path.write_text("SELECT 1;")
    monkeypatch.setattr(BackupService, "BACKUP_DIR", root)
    monkeypatch.delenv("BACKUP_RESTORE_TARGET_DATABASE_URL", raising=False)

    record = BackupRecord(
        id=7,
        backup_name="test",
        backup_type="FULL",
        backup_path=str(backup_path),
        status="COMPLETED",
        sha256_checksum=BackupService._sha256_file(backup_path),
    )

    with pytest.raises(RuntimeError, match="isolated BACKUP_RESTORE_TARGET_DATABASE_URL"):
        BackupService.restore_backup(_DB(record), 7)


def test_backup_path_resolver_rejects_symlink_escape(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    outside = tmp_path / "outside.sql"
    outside.write_text("SELECT 1;")
    link = root / "escape.sql"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are unavailable in this test environment")

    monkeypatch.setattr(BackupService, "BACKUP_DIR", root)
    with pytest.raises(ValueError, match="outside the configured backup directory"):
        BackupService._resolve_backup_path(str(link))


def test_restore_refuses_legacy_backup_without_integrity_checksum(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    backup_path = root / "legacy.sql"
    backup_path.write_text("SELECT 1;")
    monkeypatch.setattr(BackupService, "BACKUP_DIR", root)

    record = BackupRecord(
        id=8,
        backup_name="legacy",
        backup_type="FULL",
        backup_path=str(backup_path),
        status="COMPLETED",
        sha256_checksum=None,
    )

    with pytest.raises(ValueError, match="integrity checksum is missing or invalid"):
        BackupService.restore_backup(
            _DB(record),
            8,
            target_db_url="postgresql://recovery_user:password@localhost/recovery_db",
        )


def test_backup_verification_fails_closed_without_integrity_checksum(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    backup_path = root / "legacy.sql"
    backup_path.write_text("SELECT 1;")
    monkeypatch.setattr(BackupService, "BACKUP_DIR", root)

    record = BackupRecord(
        id=9,
        backup_name="legacy",
        backup_type="FULL",
        backup_path=str(backup_path),
        status="COMPLETED",
        sha256_checksum=None,
    )

    result = BackupService.verify_backup(_DB(record), 9)
    assert result["verified"] is False
    assert result["reason"] == "Backup has no valid recorded SHA-256 checksum"
