"""
Backup & Recovery System
Automatic daily backups, restore functionality, point-in-time recovery
"""

import os
import json
import gzip
import shutil
import hashlib
import hmac
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from sqlalchemy.orm import Session
from sqlalchemy import Column, Integer, String, DateTime, Float, Boolean, Text
from sqlalchemy.engine import make_url
from sqlalchemy.sql import func
from db import Base, engine
import subprocess
import logging

logger = logging.getLogger(__name__)


class BackupRecord(Base):
    """Model to track backups"""
    __tablename__ = "backup_records"
    
    id = Column(Integer, primary_key=True)
    backup_name = Column(String(255), nullable=False, unique=True)
    backup_type = Column(String(50), default="FULL")  # FULL, INCREMENTAL
    backup_path = Column(String(500), nullable=False)
    backup_size_mb = Column(Float)
    total_records = Column(Integer)
    is_compressed = Column(Boolean, default=True)
    status = Column(String(50), default="COMPLETED")  # COMPLETED, FAILED, PENDING
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    expires_at = Column(DateTime)
    sha256_checksum = Column(String(64), nullable=True)
    
    def to_dict(self):
        return {
            "id": self.id,
            "name": self.backup_name,
            "type": self.backup_type,
            "size_mb": self.backup_size_mb,
            "records": self.total_records,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


class BackupService:
    """Service for managing backups"""
    
    BACKUP_DIR = Path(os.getenv("BACKUP_DIR", "./backups"))
    RETENTION_DAYS = int(os.getenv("BACKUP_RETENTION_DAYS", "30"))
    ENABLE_COMPRESSION = os.getenv("ENABLE_BACKUP_COMPRESSION", "true").lower() == "true"
    
    @classmethod
    def ensure_backup_dir(cls):
        """Create backup directory if it doesn't exist."""
        cls.BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    @classmethod
    def _resolve_backup_path(cls, stored_path: str) -> Path:
        """Resolve a stored backup path and reject traversal/symlink escape."""
        root = cls.BACKUP_DIR.expanduser().resolve()
        candidate = Path(str(stored_path or "")).expanduser()
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("Backup path is outside the configured backup directory.") from exc
        if resolved == root:
            raise ValueError("Backup path must identify a file inside the backup directory.")
        return resolved

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @classmethod
    def create_backup(
        cls,
        db: Session,
        backup_name: str = None,
        backup_type: str = "FULL"
    ) -> BackupRecord:
        """
        Create a database backup
        
        Args:
            db: Database session
            backup_name: Custom name for backup
            backup_type: FULL or INCREMENTAL
            
        Returns:
            BackupRecord with backup details
        """
        cls.ensure_backup_dir()
        
        try:
            # Generate backup name if not provided
            if not backup_name:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                backup_name = f"backup_{backup_type.lower()}_{timestamp}"
            if (
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", str(backup_name))
                or ".." in str(backup_name)
            ):
                raise ValueError("Backup name must contain only letters, digits, hyphens, and underscores.")

            backup_path = cls.BACKUP_DIR.expanduser().resolve() / f"{backup_name}.sql"
            
            # Get database connection string from engine
            db_url = str(engine.url)
            
            # Backup using pg_dump (for PostgreSQL)
            if "postgresql" in db_url:
                backup_path = cls._backup_postgresql(db_url, backup_path)
            else:
                # SQLite fallback
                backup_path = cls._backup_sqlite(db, backup_path)
            
            # Compress if enabled
            if cls.ENABLE_COMPRESSION:
                compressed_path = cls._compress_backup(backup_path)
                backup_path.unlink()  # Remove original
                backup_path = compressed_path
            
            # Get backup file size
            backup_size_mb = backup_path.stat().st_size / (1024 * 1024)
            
            # Count records (rough estimate)
            total_records = cls._estimate_record_count(db)
            
            # Create backup record
            backup_record = BackupRecord(
                backup_name=backup_name,
                backup_type=backup_type,
                backup_path=str(backup_path.resolve()),
                backup_size_mb=round(backup_size_mb, 2),
                sha256_checksum=cls._sha256_file(backup_path),
                total_records=total_records,
                is_compressed=cls.ENABLE_COMPRESSION,
                status="COMPLETED",
                expires_at=datetime.now() + timedelta(days=cls.RETENTION_DAYS)
            )
            
            db.add(backup_record)
            db.flush()

            verification = cls.verify_backup(db, backup_record.id)
            if not verification.get("verified"):
                backup_record.status = "FAILED"
                backup_record.error_message = verification.get("reason")
                db.commit()
                raise RuntimeError(
                    f"Backup verification failed: {verification.get('reason')}"
                )

            db.commit()

            try:
                from audit_logging import AuditAction, AuditService
                AuditService.log_action(
                    db=db,
                    action=AuditAction.BACKUP,
                    table_name="backup_records",
                    record_id=backup_record.id,
                    new_values={
                        "backup_name": backup_record.backup_name,
                        "size_mb": backup_record.backup_size_mb,
                        "records": backup_record.total_records,
                        "file_integrity_verified": True,
                        "restore_tested": False,
                        "sha256_checksum": backup_record.sha256_checksum,
                    },
                    description=f"Backup archive integrity verified (restore test pending): {backup_record.backup_name}",
                )
            except Exception as audit_error:
                logger.warning("Backup audit logging failed: %s", audit_error)

            logger.info(
                "Backup archive integrity verified; isolated restore test is still required "
                "for backup_name=%s size_mb=%.2f",
                backup_name,
                backup_size_mb,
            )
            return backup_record
        
        except Exception as e:
            logger.error(f"Backup failed: {e}")
            
            # Record failed backup attempt
            backup_record = BackupRecord(
                backup_name=backup_name or "failed_backup",
                backup_type=backup_type,
                backup_path="",
                status="FAILED",
                error_message=str(e)
            )
            db.add(backup_record)
            db.commit()
            
            raise
    
    @classmethod
    def _backup_postgresql(cls, db_url: str, output_path: Path) -> Path:
        """Backup PostgreSQL database"""
        # Parse connection string
        import urllib.parse
        url = urllib.parse.urlparse(db_url)
        
        cmd = [
            "pg_dump",
            f"--host={url.hostname}",
            f"--port={url.port or 5432}",
            f"--username={url.username}",
            f"--dbname={url.path.lstrip('/')}",
            f"--file={output_path}",
            "--verbose"
        ]
        
        env = os.environ.copy()
        if url.password:
            env["PGPASSWORD"] = url.password
        
        subprocess.run(cmd, env=env, check=True)
        return output_path
    
    @classmethod
    def _backup_sqlite(cls, db: Session, output_path: Path) -> Path:
        """Backup SQLite database"""
        db_file = "./grocery_analytics.db"
        if os.path.exists(db_file):
            shutil.copy2(db_file, output_path)
        return output_path
    
    @classmethod
    def _compress_backup(cls, backup_path: Path) -> Path:
        """Compress backup file"""
        compressed_path = backup_path.with_suffix(backup_path.suffix + ".gz")
        
        with open(backup_path, 'rb') as f_in:
            with gzip.open(compressed_path, 'wb') as f_out:
                shutil.copyfileobj(f_in, f_out)
        
        return compressed_path
    
    @classmethod
    def restore_backup(
        cls,
        db: Session,
        backup_id: int,
        target_db_url: str = None,
    ) -> bool:
        """Restore only into an explicitly configured isolated recovery target.

        The application database is never selected implicitly. A restore target
        must be supplied by an operator or BACKUP_RESTORE_TARGET_DATABASE_URL.
        """
        temp_path = None
        try:
            backup = db.query(BackupRecord).filter(
                BackupRecord.id == backup_id
            ).first()
            if not backup:
                raise ValueError(f"Backup {backup_id} not found")
            if str(backup.status or "").upper() != "COMPLETED":
                raise ValueError("Only completed backups can be restored.")

            backup_path = cls._resolve_backup_path(backup.backup_path)
            if not backup_path.is_file() or backup_path.stat().st_size <= 0:
                raise FileNotFoundError("Backup file is missing or empty.")

            if not isinstance(backup.sha256_checksum, str) or not re.fullmatch(
                r"[0-9a-f]{64}", backup.sha256_checksum
            ):
                raise ValueError(
                    "Backup integrity checksum is missing or invalid; create a new verified backup before restoring."
                )
            actual_checksum = cls._sha256_file(backup_path)
            if not hmac.compare_digest(actual_checksum, backup.sha256_checksum):
                raise ValueError("Backup checksum verification failed.")

            # A PostgreSQL restore target is deliberately separate from the
            # application database; never run psql against the production URL
            # merely because a backup ID was supplied.
            configured_target = (
                target_db_url
                or os.getenv("BACKUP_RESTORE_TARGET_DATABASE_URL")
                or ""
            ).strip()
            if not configured_target:
                raise RuntimeError(
                    "Restore is disabled until an isolated BACKUP_RESTORE_TARGET_DATABASE_URL is configured."
                )

            if backup_path.suffix == ".gz":
                fd, temp_name = tempfile.mkstemp(
                    prefix="restore_", suffix=".sql", dir=cls.BACKUP_DIR.expanduser().resolve()
                )
                temp_path = Path(temp_name)
                with os.fdopen(fd, "wb") as target:
                    with gzip.open(backup_path, "rb") as source:
                        shutil.copyfileobj(source, target)
                restore_path = temp_path
            else:
                restore_path = backup_path

            source_url = make_url(str(engine.url))
            if source_url.drivername.startswith("postgresql"):
                destination_url = make_url(configured_target)
                if not destination_url.drivername.startswith("postgresql"):
                    raise ValueError("A PostgreSQL backup requires a PostgreSQL recovery target.")
                same_database = (
                    source_url.host == destination_url.host
                    and source_url.port == destination_url.port
                    and source_url.database == destination_url.database
                    and source_url.username == destination_url.username
                )
                if same_database:
                    raise ValueError("Refusing to restore into the application database.")
                cls._restore_postgresql(configured_target, restore_path)
            else:
                # For SQLite, the explicit target is a filesystem path, not a
                # database URL. It must still be outside the active source file.
                source_file = Path(str(engine.url.database)).resolve()
                target_file = Path(configured_target).expanduser().resolve()
                if source_file == target_file:
                    raise ValueError("Refusing to overwrite the active SQLite database.")
                cls._restore_sqlite(restore_path, target_file)

            logger.warning(
                "Backup restored into the configured recovery target; operator validation is required. backup_id=%s",
                backup_id,
            )
            return True
        except Exception:
            logger.exception("Backup restore failed.")
            raise
        finally:
            if temp_path and temp_path.exists():
                try:
                    temp_path.unlink()
                except Exception:
                    logger.warning("Unable to remove temporary restore file.")

    
    @classmethod
    def _restore_postgresql(cls, db_url: str, backup_path: Path):
        """Restore PostgreSQL backup into the supplied recovery database."""
        import urllib.parse
        url = urllib.parse.urlparse(db_url)
        
        cmd = [
            "psql",
            f"--host={url.hostname}",
            f"--port={url.port or 5432}",
            f"--username={url.username}",
            f"--dbname={url.path.lstrip('/')}",
            "--no-psqlrc",
            "--set=ON_ERROR_STOP=1",
            "--single-transaction",
            f"--file={backup_path}",
        ]
        
        env = os.environ.copy()
        if url.password:
            env["PGPASSWORD"] = url.password
        
        subprocess.run(cmd, env=env, check=True)
    
    @classmethod
    def _restore_sqlite(cls, backup_path: Path, target_path: Path):
        """Copy a verified SQLite backup to an explicit recovery target."""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_path, target_path)
    
    @classmethod
    def _estimate_record_count(cls, db: Session) -> int:
        """Estimate total records in database"""
        try:
            from models import User, Product, sales, Invoice
            
            count = 0
            count += db.query(User).count()
            count += db.query(Product).count()
            count += db.query(sales).count()
            count += db.query(Invoice).count()
            
            return count
        except:
            return 0
    
    @classmethod
    def verify_backup(cls, db: Session, backup_id: int) -> dict:
        """Verify that a backup file exists and is structurally readable without restoring it."""
        backup = db.query(BackupRecord).filter(BackupRecord.id == backup_id).first()
        if not backup:
            raise ValueError(f"Backup {backup_id} not found")

        try:
            backup_path = cls._resolve_backup_path(backup.backup_path)
        except (OSError, ValueError) as exc:
            return {
                "verified": False,
                "backup_id": backup_id,
                "name": backup.backup_name,
                "reason": str(exc),
            }

        if not backup_path.is_file() or backup_path.stat().st_size <= 0:
            return {
                "verified": False,
                "backup_id": backup_id,
                "name": backup.backup_name,
                "reason": "Backup file is missing or empty",
            }

        if not isinstance(backup.sha256_checksum, str) or not re.fullmatch(
            r"[0-9a-f]{64}", backup.sha256_checksum
        ):
            return {
                "verified": False,
                "backup_id": backup_id,
                "name": backup.backup_name,
                "reason": "Backup has no valid recorded SHA-256 checksum",
            }

        temp_path = None
        try:
            actual_checksum = cls._sha256_file(backup_path)
            if not hmac.compare_digest(actual_checksum, backup.sha256_checksum):
                return {
                    "verified": False,
                    "backup_id": backup_id,
                    "name": backup.backup_name,
                    "reason": "Backup checksum does not match the recorded checksum",
                }

            candidate = backup_path
            if backup_path.suffix == ".gz":
                fd, temp_name = tempfile.mkstemp(
                    prefix="verify_", suffix=".sql", dir=cls.BACKUP_DIR.expanduser().resolve()
                )
                temp_path = Path(temp_name)
                with os.fdopen(fd, "wb") as target:
                    with gzip.open(backup_path, "rb") as source:
                        shutil.copyfileobj(source, target)
                candidate = temp_path

            with open(candidate, "rb") as handle:
                sample = handle.read(4096)

            if not sample:
                return {
                    "verified": False,
                    "backup_id": backup_id,
                    "name": backup.backup_name,
                    "reason": "Backup payload is empty",
                }

            # Current PostgreSQL backups are plain SQL dumps. Accept valid
            # PostgreSQL headers or generic SQL content; SQLite backups only
            # need a non-empty file at this layer.
            if "postgresql" in str(engine.url).lower():
                text_sample = sample.decode("utf-8", errors="ignore").lower()
                recognizable = (
                    "postgresql database dump" in text_sample
                    or "create table" in text_sample
                    or "set " in text_sample
                )
                if not recognizable:
                    return {
                        "verified": False,
                        "backup_id": backup_id,
                        "name": backup.backup_name,
                        "reason": "Backup does not look like a readable PostgreSQL dump",
                    }

            return {
                "verified": True,
                "verification_level": (
                    "checksum_and_readable_archive"
                    if backup.sha256_checksum
                    else "readable_archive_legacy_without_checksum"
                ),
                "restore_tested": False,
                "backup_id": backup_id,
                "name": backup.backup_name,
                "sha256_checksum": backup.sha256_checksum, 
                "size_mb": backup.backup_size_mb,
                "created_at": backup.created_at.isoformat() if backup.created_at else None,
                "records": backup.total_records,
            }
        finally:
            if temp_path and temp_path.exists():
                try:
                    temp_path.unlink()
                except Exception:
                    logger.warning("Unable to remove temporary backup verification file.")

    @classmethod
    def cleanup_old_backups(cls, db: Session):
        """Remove backups older than retention period"""
        try:
            expired_backups = db.query(BackupRecord).filter(
                BackupRecord.expires_at < datetime.now()
            ).all()
            
            for backup in expired_backups:
                # Delete only paths contained in the configured backup directory.
                # An invalid/malicious path is retained for operator review.
                try:
                    backup_path = cls._resolve_backup_path(backup.backup_path)
                except (OSError, ValueError):
                    logger.error("Skipping cleanup of backup record with unsafe path: id=%s", backup.id)
                    continue
                if backup_path.exists():
                    backup_path.unlink()
                db.delete(backup)
            
            db.commit()
            logger.info(f"Cleaned up {len(expired_backups)} old backups")
        
        except Exception as e:
            logger.error(f"Backup cleanup failed: {e}")
    
    @classmethod
    def get_all_backups(cls, db: Session) -> list:
        """Get list of all backups"""
        return db.query(BackupRecord).order_by(
            BackupRecord.created_at.desc()
        ).all()
    
    @classmethod
    def get_backup_status(cls, db: Session) -> dict:
        """Get backup system status"""
        backups = cls.get_all_backups(db)
        
        total_size = sum(b.backup_size_mb for b in backups if b.backup_size_mb)
        
        return {
            "total_backups": len(backups),
            "total_size_mb": round(total_size, 2),
            "latest_backup": backups[0].created_at.isoformat() if backups else None,
            "retention_days": cls.RETENTION_DAYS,
            "compression_enabled": cls.ENABLE_COMPRESSION
        }


# ====================== BACKUP SCHEDULER ======================

from apscheduler.schedulers.background import BackgroundScheduler

scheduler = BackgroundScheduler()

def scheduled_backup():
    """Run scheduled backup"""
    from main import sessionLocal
    db = sessionLocal()
    try:
        BackupService.create_backup(db, backup_type="FULL")
        BackupService.cleanup_old_backups(db)
    except Exception as e:
        logger.error(f"Scheduled backup failed: {e}")
    finally:
        db.close()

def start_backup_scheduler():
    """Start background backup scheduler"""
    try:
        scheduler.add_job(
            scheduled_backup,
            'cron',
            hour=2,  # 2 AM daily
            id='daily_backup'
        )
        scheduler.start()
        logger.info("Backup scheduler started (daily at 2 AM)")
    except Exception as e:
        logger.warning(f"Backup scheduler start failed: {e}")
