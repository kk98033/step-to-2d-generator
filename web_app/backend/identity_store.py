"""Persistent identity, ownership, and engineer-personalization storage.

The application uses SQLite for a zero-configuration workstation install and
PostgreSQL in company deployments.  SQLAlchemy Core keeps the schema and query
semantics identical in both environments while avoiding coupling CAD modules
to a specific database driver.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from web_app.backend.request_audit import audit_context, safe_details
from web_app.backend.stress_capacity_policy import CAD_CONCURRENCY_CEILING

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    and_,
    create_engine,
    delete,
    func,
    insert,
    or_,
    select,
    update,
)
from sqlalchemy.engine import Engine
from cryptography.fernet import Fernet, InvalidToken


UTC = timezone.utc
PASSWORD_ITERATIONS = 600_000
DEFAULT_SESSION_HOURS = 12


def company_email_domains() -> List[str]:
    raw = os.environ.get("CAD_COMPANY_EMAIL_DOMAINS", "forcecon.com.tw")
    domains = []
    for value in raw.split(","):
        domain = value.strip().lower().lstrip("@")
        if domain and domain not in domains:
            domains.append(domain)
    return domains or ["forcecon.com.tw"]


def canonical_company_email(
    identifier: str,
    domain: Optional[str] = None,
    allowed_domains: Optional[Iterable[str]] = None,
) -> str:
    value = str(identifier or "").strip().lower()
    allowed = [str(item).strip().lower().lstrip("@") for item in (
        allowed_domains if allowed_domains is not None else company_email_domains()
    ) if str(item).strip()]
    if not allowed:
        raise ValueError("At least one company email domain is required")
    if "@" in value:
        local, selected_domain = value.rsplit("@", 1)
    else:
        local = value
        selected_domain = str(domain or allowed[0]).strip().lower().lstrip("@")
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9._+\-]{0,63}", local)
        or local.endswith(".")
        or ".." in local
    ):
        raise ValueError("A valid email local-part is required")
    if selected_domain not in allowed:
        raise ValueError("Email domain is not allowed by company policy")
    email = f"{local}@{selected_domain}"
    if len(email) > 80:
        raise ValueError("Company email exceeds the account identifier limit")
    return email


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _ensure_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    elif isinstance(value, datetime):
        dt = value
    else:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _load_json(value: Optional[str], default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def _snapshot_row(row: Any) -> Dict[str, Any]:
    """Convert a SQLAlchemy row into a JSON-safe restoration snapshot."""
    mapping = row._mapping if hasattr(row, "_mapping") else row
    result: Dict[str, Any] = {}
    for key, value in dict(mapping).items():
        result[key] = value.isoformat() if isinstance(value, datetime) else value
    return result


def _restore_row(table: Table, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce ISO timestamps from a trash snapshot back to table values."""
    result: Dict[str, Any] = {}
    for column in table.columns:
        if column.name not in payload:
            continue
        value = payload[column.name]
        if value is not None and isinstance(column.type, DateTime) and isinstance(value, str):
            value = datetime.fromisoformat(value)
        result[column.name] = value
    return result


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    if len(password) < 10:
        raise ValueError("Password must contain at least 10 characters")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS
    )
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations),
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (TypeError, ValueError):
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CurrentUser:
    id: str
    username: str
    display_name: str
    email: Optional[str]
    role: str
    is_active: bool
    must_change_password: bool

    @property
    def is_admin(self) -> bool:
        return self.role == "ADMIN"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "display_name": self.display_name,
            "email": self.email,
            "role": self.role,
            "is_active": self.is_active,
            "must_change_password": self.must_change_password,
        }


metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("username", String(80), nullable=False, unique=True),
    Column("display_name", String(120), nullable=False),
    Column("email", String(255), nullable=True, unique=True),
    Column("role", String(20), nullable=False, default="ENGINEER"),
    Column("is_active", Boolean, nullable=False, default=True),
    Column("must_change_password", Boolean, nullable=False, default=True),
    Column("password_hash", String(255), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("last_login_at", DateTime(timezone=True), nullable=True),
)

sessions = Table(
    "sessions",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    Column("client_ip", String(64), nullable=True),
    Column("user_agent", String(500), nullable=True),
)

engineer_preferences = Table(
    "engineer_preferences",
    metadata,
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("recommendation_mode", String(32), nullable=False, default="BALANCED"),
    Column("personal_case_weight", Integer, nullable=False, default=35),
    Column("personal_case_min_similarity", Integer, nullable=False, default=82),
    Column("default_tolerance_json", Text, nullable=False, default="{}"),
    Column("dimension_placement_json", Text, nullable=False, default="{}"),
    Column("annotation_style_json", Text, nullable=False, default="{}"),
    Column("ui_settings_json", Text, nullable=False, default="{}"),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

owned_models = Table(
    "owned_models",
    metadata,
    Column("model_id", String(255), primary_key=True),
    Column("owner_user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("source_filename", String(500), nullable=True),
    Column("display_name", String(500), nullable=True),
    Column("file_sha256", String(64), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

annotation_artifacts = Table(
    "annotation_artifacts",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("owner_user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("model_id", String(255), nullable=False),
    Column("part_id", String(255), nullable=False),
    Column("title", String(255), nullable=False),
    Column("status", String(32), nullable=False, default="COMPLETED"),
    Column("input_snapshot_json", Text, nullable=False, default="{}"),
    Column("output_files_json", Text, nullable=False, default="{}"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

engineer_tolerance_cases = Table(
    "engineer_tolerance_cases",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("owner_user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("artifact_id", String(36), ForeignKey("annotation_artifacts.id", ondelete="CASCADE"), nullable=True),
    Column("case_id", String(160), nullable=False),
    Column("model_id", String(255), nullable=False),
    Column("part_id", String(255), nullable=False),
    Column("rule_id", String(255), nullable=False),
    Column("part_type", String(80), nullable=True),
    Column("product_family", String(80), nullable=True),
    Column("feature_type", String(80), nullable=False),
    Column("inferred_role", String(120), nullable=True),
    Column("nominal_json", Text, nullable=False),
    Column("tolerance_json", Text, nullable=False),
    Column("placement_json", Text, nullable=False, default="{}"),
    Column("geometry_json", Text, nullable=False, default="{}"),
    Column("is_enabled", Boolean, nullable=False, default=True),
    Column("use_count", Integer, nullable=False, default=0),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("owner_user_id", "case_id", name="uq_engineer_case_owner_case"),
)

engineer_templates = Table(
    "engineer_templates",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("owner_user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("name", String(160), nullable=False),
    Column("description", Text, nullable=True),
    Column("template_json", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

audit_events = Table(
    "audit_events",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("actor_user_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column("action", String(120), nullable=False),
    Column("target_type", String(80), nullable=True),
    Column("target_id", String(255), nullable=True),
    Column("details_json", Text, nullable=False, default="{}"),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

trash_records = Table(
    "trash_records",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("record_type", String(80), nullable=False),
    Column("record_id", String(255), nullable=False),
    Column("owner_user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("deleted_by_user_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column("snapshot_json", Text, nullable=False),
    Column("deleted_at", DateTime(timezone=True), nullable=False),
    Column("purge_after", DateTime(timezone=True), nullable=False),
    UniqueConstraint("record_type", "record_id", name="uq_trash_record_type_id"),
)

system_settings = Table(
    "system_settings",
    metadata,
    Column("key", String(120), primary_key=True),
    Column("value_json", Text, nullable=False),
    Column("updated_by_user_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

company_email_domain_records = Table(
    "company_email_domains",
    metadata,
    Column("domain", String(120), primary_key=True),
    Column("sort_order", Integer, nullable=False, default=0),
    Column("created_by_user_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

recommendation_tags = Table(
    "recommendation_tags",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("key", String(160), nullable=False, unique=True),
    Column("name", String(160), nullable=False),
    Column("dimension", String(40), nullable=False),
    Column("description", Text, nullable=True),
    Column("is_active", Boolean, nullable=False, default=True),
    Column("created_by_user_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

artifact_tag_assignments = Table(
    "artifact_tag_assignments",
    metadata,
    Column("artifact_id", String(36), ForeignKey("annotation_artifacts.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", String(36), ForeignKey("recommendation_tags.id", ondelete="CASCADE"), primary_key=True),
)

engineer_case_tag_assignments = Table(
    "engineer_case_tag_assignments",
    metadata,
    Column("case_record_id", String(36), ForeignKey("engineer_tolerance_cases.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", String(36), ForeignKey("recommendation_tags.id", ondelete="CASCADE"), primary_key=True),
)

company_case_tag_assignments = Table(
    "company_case_tag_assignments",
    metadata,
    Column("case_id", String(160), primary_key=True),
    Column("tag_id", String(36), ForeignKey("recommendation_tags.id", ondelete="CASCADE"), primary_key=True),
)

initial_credentials = Table(
    "initial_credentials",
    metadata,
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("encrypted_password", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=True),
)

credential_notifications = Table(
    "credential_notifications",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("recipient_email", String(255), nullable=False),
    Column("status", String(20), nullable=False, default="PENDING"),
    Column("attempt_count", Integer, nullable=False, default=0),
    Column("provider_message_id", String(255), nullable=True),
    Column("last_error", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

system_metrics_snapshots = Table(
    "system_metrics_snapshots",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("sampled_at", DateTime(timezone=True), index=True, nullable=False),
    Column("online_users", Integer, nullable=False, default=0),
    Column("idle_users", Integer, nullable=False, default=0),
    Column("active_cad_users", Integer, nullable=False, default=0),
    Column("queued_cad_users", Integer, nullable=False, default=0),
    Column("running_jobs", Integer, nullable=False, default=0),
    Column("queued_jobs", Integer, nullable=False, default=0),
    Column("cpu_percent", Float, nullable=True),
    Column("memory_percent", Float, nullable=True),
    Column("disk_free_gb", Float, nullable=True),
    Column("maintenance_mode", Boolean, nullable=False, default=False),
)


from web_app.backend.case_library_schema import define_case_library_tables
case_library_tables = define_case_library_tables(metadata)


class IdentityStore:
    def __init__(self, database_url: Optional[str] = None):
        default_db = Path(__file__).resolve().parent / "data" / "forcecon_identity.db"
        default_db.parent.mkdir(parents=True, exist_ok=True)
        self.database_url = database_url or os.environ.get(
            "CAD_DATABASE_URL", f"sqlite:///{default_db.as_posix()}"
        )
        connect_args = {"check_same_thread": False} if self.database_url.startswith("sqlite") else {}
        self.engine: Engine = create_engine(
            self.database_url,
            future=True,
            pool_pre_ping=True,
            connect_args=connect_args,
        )
        encryption_secret = os.environ.get("CAD_CREDENTIAL_ENCRYPTION_KEY", "").strip()
        if encryption_secret:
            try:
                self._credential_cipher = Fernet(encryption_secret.encode("ascii"))
            except (ValueError, TypeError) as exc:
                raise ValueError("CAD_CREDENTIAL_ENCRYPTION_KEY must be a valid Fernet key") from exc
        else:
            derived = hashlib.sha256(
                f"{self.database_url}|{os.environ.get('CAD_ADMIN_PASSWORD', 'ForceconAdmin!2026')}|credential-envelope".encode("utf-8")
            ).digest()
            self._credential_cipher = Fernet(urlsafe_b64encode(derived))
        self.metadata = metadata
        metadata.create_all(self.engine)
        self._migrate_owned_models_columns()
        self._bootstrap_company_email_domains()
        self._bootstrap_admin()
        self._migrate_email_identities()
        self._bootstrap_recommendation_tags()
        self.purge_expired_trash(actor_user_id=None)
        self._stress_capacity_provider: Optional[Any] = None

    def set_stress_capacity_provider(self, provider: Optional[Any]) -> None:
        """Register callable returning latest verified stress-test limits (or None if never tested)."""
        self._stress_capacity_provider = provider

    def close(self) -> None:
        """Release pooled database connections (primarily used by tests/tools)."""
        self.engine.dispose()

    @staticmethod
    def _normalize_domain(domain: str) -> str:
        normalized = str(domain or "").strip().lower().lstrip("@")
        if (
            len(normalized) > 120
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", normalized)
        ):
            raise ValueError("A valid company email domain is required")
        return normalized

    def _migrate_owned_models_columns(self) -> None:
        """Idempotently add display_name and file_sha256 columns to existing owned_models tables."""
        with self.engine.begin() as conn:
            cols = {
                row[1]
                for row in conn.exec_driver_sql("PRAGMA table_info(owned_models)").fetchall()
            }
            if "display_name" not in cols:
                conn.exec_driver_sql("ALTER TABLE owned_models ADD COLUMN display_name VARCHAR(500)")
            if "file_sha256" not in cols:
                conn.exec_driver_sql("ALTER TABLE owned_models ADD COLUMN file_sha256 VARCHAR(64)")

    def _bootstrap_company_email_domains(self) -> None:
        with self.engine.begin() as conn:
            if conn.execute(select(company_email_domain_records.c.domain).limit(1)).first():
                return
            now = _utcnow()
            for index, domain in enumerate(company_email_domains()):
                conn.execute(insert(company_email_domain_records).values(
                    domain=self._normalize_domain(domain),
                    sort_order=index,
                    created_by_user_id=None,
                    created_at=now,
                    updated_at=now,
                ))

    def list_company_email_domains(self) -> List[str]:
        with self.engine.connect() as conn:
            return list(conn.execute(
                select(company_email_domain_records.c.domain).order_by(
                    company_email_domain_records.c.sort_order,
                    company_email_domain_records.c.domain,
                )
            ).scalars().all())

    def canonical_company_email(self, identifier: str, domain: Optional[str] = None) -> str:
        return canonical_company_email(identifier, domain, self.list_company_email_domains())

    def create_company_email_domain(self, domain: str, actor_user_id: str) -> str:
        normalized = self._normalize_domain(domain)
        now = _utcnow()
        with self.engine.begin() as conn:
            if conn.execute(select(company_email_domain_records.c.domain).where(
                company_email_domain_records.c.domain == normalized
            )).first():
                raise ValueError("Company email domain already exists")
            next_order = len(conn.execute(select(company_email_domain_records.c.domain)).scalars().all())
            conn.execute(insert(company_email_domain_records).values(
                domain=normalized,
                sort_order=next_order,
                created_by_user_id=actor_user_id,
                created_at=now,
                updated_at=now,
            ))
            self._audit_conn(conn, actor_user_id, "COMPANY_EMAIL_DOMAIN_CREATED", "EMAIL_DOMAIN", normalized, {})
        return normalized

    def update_company_email_domain(self, current_domain: str, new_domain: str, actor_user_id: str) -> str:
        current = self._normalize_domain(current_domain)
        replacement = self._normalize_domain(new_domain)
        if current == replacement:
            return current
        now = _utcnow()
        with self.engine.begin() as conn:
            if not conn.execute(select(company_email_domain_records.c.domain).where(
                company_email_domain_records.c.domain == current
            )).first():
                raise KeyError("Company email domain not found")
            if conn.execute(select(company_email_domain_records.c.domain).where(
                company_email_domain_records.c.domain == replacement
            )).first():
                raise ValueError("Company email domain already exists")

            affected_users = conn.execute(select(users).where(users.c.email.like(f"%@{current}"))).all()
            replacement_emails = [
                f"{row._mapping['email'].rsplit('@', 1)[0]}@{replacement}" for row in affected_users
            ]
            if replacement_emails:
                conflicts = conn.execute(select(users.c.email).where(and_(
                    users.c.email.in_(replacement_emails),
                    ~users.c.id.in_([row._mapping["id"] for row in affected_users]),
                ))).scalars().all()
                if conflicts:
                    raise ValueError("Domain rename would create duplicate user emails")
            for row, email in zip(affected_users, replacement_emails):
                conn.execute(update(users).where(users.c.id == row._mapping["id"]).values(
                    email=email, username=email, updated_at=now,
                ))
                conn.execute(update(credential_notifications).where(
                    credential_notifications.c.user_id == row._mapping["id"]
                ).values(recipient_email=email, updated_at=now))

            conn.execute(update(company_email_domain_records).where(
                company_email_domain_records.c.domain == current
            ).values(domain=replacement, updated_at=now))
            self._audit_conn(conn, actor_user_id, "COMPANY_EMAIL_DOMAIN_UPDATED", "EMAIL_DOMAIN", current, {
                "new_domain": replacement, "updated_user_count": len(affected_users),
            })
        return replacement

    def delete_company_email_domain(self, domain: str, actor_user_id: str) -> None:
        normalized = self._normalize_domain(domain)
        with self.engine.begin() as conn:
            domain_count = conn.execute(select(company_email_domain_records.c.domain)).scalars().all()
            if normalized not in domain_count:
                raise KeyError("Company email domain not found")
            if len(domain_count) <= 1:
                raise ValueError("At least one company email domain must remain")
            if conn.execute(select(users.c.id).where(users.c.email.like(f"%@{normalized}")).limit(1)).first():
                raise ValueError("Company email domain is still used by an account")
            conn.execute(delete(company_email_domain_records).where(
                company_email_domain_records.c.domain == normalized
            ))
            self._audit_conn(conn, actor_user_id, "COMPANY_EMAIL_DOMAIN_DELETED", "EMAIL_DOMAIN", normalized, {})

    @staticmethod
    def _row_user(row: Any) -> CurrentUser:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        return CurrentUser(
            id=mapping["id"],
            username=mapping["username"],
            display_name=mapping["display_name"],
            email=mapping["email"],
            role=mapping["role"],
            is_active=bool(mapping["is_active"]),
            must_change_password=bool(mapping["must_change_password"]),
        )

    def _bootstrap_admin(self) -> None:
        username = self.canonical_company_email(
            os.environ.get("CAD_ADMIN_EMAIL") or os.environ.get("CAD_ADMIN_USERNAME", "admin")
        )
        password = os.environ.get("CAD_ADMIN_PASSWORD", "ForceconAdmin!2026")
        display_name = os.environ.get("CAD_ADMIN_DISPLAY_NAME", "System Administrator")
        with self.engine.begin() as conn:
            exists = conn.execute(select(users.c.id).limit(1)).first()
            if exists:
                return
            now = _utcnow()
            user_id = str(uuid.uuid4())
            conn.execute(insert(users).values(
                id=user_id,
                username=username,
                display_name=display_name,
                email=username,
                role="ADMIN",
                is_active=True,
                must_change_password=False,
                password_hash=hash_password(password),
                created_at=now,
                updated_at=now,
            ))
            self._insert_default_preferences(conn, user_id, now)

    def _migrate_email_identities(self) -> None:
        """Backfill legacy username accounts into the company-email identity model."""
        allowed_domains = self.list_company_email_domains()
        primary_domain = allowed_domains[0]
        with self.engine.begin() as conn:
            rows = conn.execute(select(users)).all()
            occupied = {str(row._mapping.get("email") or "").lower() for row in rows}
            for row in rows:
                mapping = row._mapping
                current_email = str(mapping.get("email") or "").strip().lower()
                local = str(mapping.get("username") or "user").split("@", 1)[0].strip().lower()
                try:
                    canonical = canonical_company_email(current_email or local, allowed_domains=allowed_domains)
                except ValueError:
                    safe_local = re.sub(r"[^a-z0-9._+\-]", "-", local).strip(".-")
                    safe_local = safe_local or f"user-{mapping['id'][:8]}"
                    canonical = canonical_company_email(safe_local[:64], primary_domain, allowed_domains)
                if canonical in occupied and canonical != current_email:
                    canonical_local = canonical.split("@", 1)[0]
                    canonical = canonical_company_email(
                        f"{canonical_local[:56]}-{mapping['id'][:6]}", primary_domain, allowed_domains
                    )
                occupied.add(canonical)
                if current_email != canonical or mapping["username"] != canonical:
                    conn.execute(update(users).where(users.c.id == mapping["id"]).values(
                        username=canonical,
                        email=canonical,
                        updated_at=_utcnow(),
                    ))
            conn.execute(update(users).where(and_(
                users.c.role == "ADMIN",
                users.c.must_change_password.is_(True),
            )).values(must_change_password=False, updated_at=_utcnow()))

    def _bootstrap_recommendation_tags(self) -> None:
        defaults = (
            ("company:global", "公司共用資料庫", "COMPANY_DATABASE"),
            ("type:general", "一般機械件", "PART_TYPE"),
            ("type:shaft", "軸類零件", "PART_TYPE"),
            ("type:hole", "孔／內徑", "PART_TYPE"),
            ("type:fan", "風扇／葉輪", "PART_TYPE"),
            ("type:housing", "殼體", "PART_TYPE"),
        )
        now = _utcnow()
        with self.engine.begin() as conn:
            for key, name, dimension in defaults:
                if conn.execute(select(recommendation_tags.c.id).where(
                    recommendation_tags.c.key == key
                )).first():
                    continue
                conn.execute(insert(recommendation_tags).values(
                    id=str(uuid.uuid4()), key=key, name=name, dimension=dimension,
                    description=None, is_active=True, created_by_user_id=None,
                    created_at=now, updated_at=now,
                ))

    @staticmethod
    def _insert_default_preferences(conn: Any, user_id: str, now: datetime) -> None:
        conn.execute(insert(engineer_preferences).values(
            user_id=user_id,
            recommendation_mode="BALANCED",
            personal_case_weight=35,
            personal_case_min_similarity=82,
            default_tolerance_json="{}",
            dimension_placement_json="{}",
            annotation_style_json="{}",
            ui_settings_json="{}",
            updated_at=now,
        ))

    def authenticate(self, username: str, password: str, domain: Optional[str] = None) -> Optional[CurrentUser]:
        try:
            normalized = self.canonical_company_email(username, domain)
        except ValueError:
            return None
        with self.engine.begin() as conn:
            row = conn.execute(select(users).where(or_(
                users.c.username == normalized,
                users.c.email == normalized,
            ))).first()
            encoded = row._mapping["password_hash"] if row else hash_password("invalid-password-value")
            valid = verify_password(password, encoded)
            if not row or not valid or not row._mapping["is_active"]:
                return None
            conn.execute(update(users).where(users.c.id == row._mapping["id"]).values(
                last_login_at=_utcnow(), updated_at=_utcnow()
            ))
            return self._row_user(row)

    def create_session(
        self,
        user_id: str,
        client_ip: Optional[str] = None,
        user_agent: Optional[str] = None,
        hours: int = DEFAULT_SESSION_HOURS,
    ) -> tuple[str, datetime]:
        token = secrets.token_urlsafe(48)
        now = _utcnow()
        expires = now + timedelta(hours=hours)
        with self.engine.begin() as conn:
            conn.execute(insert(sessions).values(
                id=str(uuid.uuid4()),
                user_id=user_id,
                token_hash=_token_hash(token),
                created_at=now,
                expires_at=expires,
                revoked_at=None,
                client_ip=client_ip,
                user_agent=(user_agent or "")[:500],
            ))
        return token, expires

    def user_for_token(self, token: Optional[str]) -> Optional[CurrentUser]:
        if not token:
            return None
        now = _utcnow()
        stmt = (
            select(users)
            .select_from(sessions.join(users, sessions.c.user_id == users.c.id))
            .where(and_(
                sessions.c.token_hash == _token_hash(token),
                sessions.c.revoked_at.is_(None),
                sessions.c.expires_at > now,
                users.c.is_active.is_(True),
            ))
        )
        with self.engine.connect() as conn:
            row = conn.execute(stmt).first()
        if row:
            return self._row_user(row)
        # Claim expiration once, including when several tabs discover it together.
        with self.engine.begin() as conn:
            expired = conn.execute(select(sessions, users.c.email, users.c.display_name, users.c.role)
                                  .select_from(sessions.join(users, sessions.c.user_id == users.c.id)).where(and_(
                sessions.c.token_hash == _token_hash(token),
                sessions.c.revoked_at.is_(None),
                sessions.c.expires_at <= now,
            ))).first()
            if expired:
                item = expired._mapping
                changed = conn.execute(update(sessions).where(and_(
                    sessions.c.id == item["id"], sessions.c.revoked_at.is_(None),
                )).values(revoked_at=now))
                if changed.rowcount:
                    self._audit_conn(conn, item["user_id"], "SESSION_EXPIRED", "SESSION", item["id"], {
                        "expires_at": item["expires_at"].isoformat(),
                        "login_ip": item["client_ip"],
                        "actor_email": item["email"],
                        "actor_display_name": item["display_name"],
                        "actor_role": item["role"],
                        "reason": "SESSION_LIFETIME_EXCEEDED",
                    })
        return None

    def revoke_session(self, token: Optional[str]) -> None:
        if not token:
            return
        with self.engine.begin() as conn:
            conn.execute(update(sessions).where(
                sessions.c.token_hash == _token_hash(token)
            ).values(revoked_at=_utcnow()))

    def change_password(self, user_id: str, current_password: str, new_password: str) -> None:
        with self.engine.begin() as conn:
            row = conn.execute(select(users).where(users.c.id == user_id)).first()
            if not row or not verify_password(current_password, row._mapping["password_hash"]):
                raise ValueError("Current password is incorrect")
            conn.execute(update(users).where(users.c.id == user_id).values(
                password_hash=hash_password(new_password),
                must_change_password=False,
                updated_at=_utcnow(),
            ))
            conn.execute(update(sessions).where(and_(
                sessions.c.user_id == user_id,
                sessions.c.revoked_at.is_(None),
            )).values(revoked_at=_utcnow()))
            conn.execute(delete(initial_credentials).where(initial_credentials.c.user_id == user_id))
            conn.execute(update(credential_notifications).where(and_(
                credential_notifications.c.user_id == user_id,
                credential_notifications.c.status.in_(["PENDING", "FAILED"]),
            )).values(status="CANCELLED", updated_at=_utcnow()))

    def list_users(self, include_initial_passwords: bool = False) -> List[Dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(users).order_by(users.c.username)).all()
            credentials = conn.execute(select(initial_credentials)).all() if include_initial_passwords else []
        passwords: Dict[str, str] = {}
        for credential in credentials:
            try:
                passwords[credential._mapping["user_id"]] = self._credential_cipher.decrypt(
                    credential._mapping["encrypted_password"].encode("ascii")
                ).decode("utf-8")
            except (InvalidToken, ValueError):
                passwords[credential._mapping["user_id"]] = ""
        result = [self._public_user_row(row) for row in rows]
        for value in result:
            value["initial_password"] = passwords.get(value["id"]) if include_initial_passwords else None
        return result

    def export_initial_password_rows(
        self,
        user_ids: Optional[List[str]],
        actor_user_id: str,
        export_format: str,
    ) -> List[Dict[str, Any]]:
        all_users = self.list_users(include_initial_passwords=True)
        eligible = [item for item in all_users if bool(item.get("initial_password"))]
        if user_ids is not None:
            requested = {str(uid).strip() for uid in user_ids if str(uid).strip()}
            if not requested:
                raise ValueError("At least one user must be selected for export")
            selected = [item for item in eligible if item["id"] in requested]
        else:
            selected = eligible
        if not selected:
            raise ValueError("No selected accounts have an active initial password")
        with self.engine.begin() as conn:
            self._audit_conn(
                conn,
                actor_user_id,
                "INITIAL_PASSWORDS_EXPORTED",
                "USER_EXPORT",
                None,
                {
                    "format": export_format,
                    "exported_count": len(selected),
                    "exported_user_ids": [item["id"] for item in selected],
                    "exported_emails": [item["email"] for item in selected],
                },
            )
        return selected

    @staticmethod
    def _public_user_row(row: Any) -> Dict[str, Any]:
        value = dict(row._mapping)
        value.pop("password_hash", None)
        for key in ("created_at", "updated_at", "last_login_at"):
            if value.get(key):
                value[key] = value[key].isoformat()
        return value

    @staticmethod
    def generate_initial_password(length: int = 16) -> str:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
        password = "".join(secrets.choice(alphabet) for _ in range(max(12, length - 3)))
        return f"{password}!7a"

    def _store_initial_credential_conn(
        self,
        conn: Any,
        user_id: str,
        email: str,
        password: str,
        now: Optional[datetime] = None,
    ) -> None:
        created_at = now or _utcnow()
        conn.execute(delete(initial_credentials).where(initial_credentials.c.user_id == user_id))
        conn.execute(update(credential_notifications).where(and_(
            credential_notifications.c.user_id == user_id,
            credential_notifications.c.status.in_(["PENDING", "FAILED"]),
        )).values(status="CANCELLED", updated_at=created_at))
        conn.execute(insert(initial_credentials).values(
            user_id=user_id,
            encrypted_password=self._credential_cipher.encrypt(password.encode("utf-8")).decode("ascii"),
            created_at=created_at,
            expires_at=None,
        ))
        conn.execute(insert(credential_notifications).values(
            id=str(uuid.uuid4()), user_id=user_id, recipient_email=email,
            status="PENDING", attempt_count=0, provider_message_id=None,
            last_error=None, created_at=created_at, updated_at=created_at,
        ))

    def create_user(self, payload: Dict[str, Any], actor_user_id: str) -> Dict[str, Any]:
        email_input = str(payload.get("email") or payload.get("username") or "").strip()
        email = self.canonical_company_email(email_input, payload.get("email_domain"))
        username = email
        role = str(payload.get("role") or "ENGINEER").upper()
        if role not in {"ADMIN", "ENGINEER"}:
            raise ValueError("Role must be ADMIN or ENGINEER")
        now = _utcnow()
        user_id = str(uuid.uuid4())
        initial_password = str(payload.get("password") or self.generate_initial_password())
        with self.engine.begin() as conn:
            conflict = conn.execute(select(users.c.id).where(or_(
                users.c.username == username,
                users.c.email == email,
            ))).first()
            if conflict:
                raise ValueError("Username or email already exists")
            conn.execute(insert(users).values(
                id=user_id,
                username=username,
                display_name=str(payload.get("display_name") or username).strip(),
                email=email,
                role=role,
                is_active=True,
                must_change_password=(role != "ADMIN"),
                password_hash=hash_password(initial_password),
                created_at=now,
                updated_at=now,
            ))
            self._insert_default_preferences(conn, user_id, now)
            self._store_initial_credential_conn(conn, user_id, email, initial_password, now)
            self._audit_conn(conn, actor_user_id, "USER_CREATED", "USER", user_id, {"username": username, "role": role})
            row = conn.execute(select(users).where(users.c.id == user_id)).first()
        result = self._public_user_row(row)
        result["initial_password"] = initial_password
        return result

    def bulk_create_users(self, rows: Iterable[Dict[str, Any]], actor_user_id: str) -> List[Dict[str, Any]]:
        prepared: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for index, row in enumerate(rows, start=2):
            email = self.canonical_company_email(
                str(row.get("email") or row.get("account") or ""), row.get("email_domain")
            )
            if email in seen:
                raise ValueError(f"Duplicate email in import at row {index}: {email}")
            seen.add(email)
            display_name = str(row.get("display_name") or row.get("name") or "").strip()
            if not display_name:
                raise ValueError(f"Display name is required at row {index}")
            role = str(row.get("role") or "ENGINEER").upper()
            if role not in {"ADMIN", "ENGINEER"}:
                raise ValueError(f"Invalid role at row {index}: {role}")
            prepared.append({"email": email, "display_name": display_name, "role": role})
        if not prepared:
            raise ValueError("The import file contains no account rows")
        with self.engine.connect() as conn:
            existing = set(conn.execute(select(users.c.email).where(
                users.c.email.in_([item["email"] for item in prepared])
            )).scalars().all())
        if existing:
            raise ValueError(f"Accounts already exist: {', '.join(sorted(existing))}")
        return [self.create_user(item, actor_user_id) for item in prepared]

    def pending_credential_notifications(self, limit: int = 100) -> List[Dict[str, Any]]:
        stmt = (
            select(credential_notifications, initial_credentials.c.encrypted_password)
            .select_from(credential_notifications.join(
                initial_credentials,
                credential_notifications.c.user_id == initial_credentials.c.user_id,
            ))
            .where(credential_notifications.c.status.in_(["PENDING", "FAILED"]))
            .order_by(credential_notifications.c.created_at)
            .limit(max(1, min(500, int(limit))))
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).all()
        result: List[Dict[str, Any]] = []
        for row in rows:
            value = dict(row._mapping)
            encrypted = value.pop("encrypted_password")
            try:
                value["initial_password"] = self._credential_cipher.decrypt(
                    encrypted.encode("ascii")
                ).decode("utf-8")
            except InvalidToken:
                continue
            for key in ("created_at", "updated_at"):
                value[key] = value[key].isoformat()
            result.append(value)
        return result

    def acknowledge_credential_notification(
        self,
        notification_id: str,
        status: str,
        provider_message_id: Optional[str] = None,
        error: Optional[str] = None,
    ) -> bool:
        normalized = str(status).upper()
        if normalized not in {"SENT", "FAILED"}:
            raise ValueError("Notification status must be SENT or FAILED")
        with self.engine.begin() as conn:
            result = conn.execute(update(credential_notifications).where(
                credential_notifications.c.id == notification_id
            ).values(
                status=normalized,
                attempt_count=credential_notifications.c.attempt_count + 1,
                provider_message_id=provider_message_id,
                last_error=error,
                updated_at=_utcnow(),
            ))
        return result.rowcount == 1

    def update_user(self, user_id: str, payload: Dict[str, Any], actor_user_id: str) -> Dict[str, Any]:
        allowed: Dict[str, Any] = {}
        if "display_name" in payload:
            allowed["display_name"] = str(payload["display_name"]).strip()
        if "email" in payload:
            email = self.canonical_company_email(str(payload["email"]))
            allowed["email"] = email
            allowed["username"] = email
        if "role" in payload:
            role = str(payload["role"]).upper()
            if role not in {"ADMIN", "ENGINEER"}:
                raise ValueError("Role must be ADMIN or ENGINEER")
            allowed["role"] = role
        if "is_active" in payload:
            allowed["is_active"] = bool(payload["is_active"])
        allowed["updated_at"] = _utcnow()
        with self.engine.begin() as conn:
            if "email" in allowed:
                conflict = conn.execute(select(users.c.id).where(and_(
                    users.c.email == allowed["email"],
                    users.c.id != user_id,
                ))).first()
                if conflict:
                    raise ValueError("Email already exists")
            result = conn.execute(update(users).where(users.c.id == user_id).values(**allowed))
            if result.rowcount != 1:
                raise KeyError("User not found")
            if payload.get("is_active") is False:
                conn.execute(update(sessions).where(sessions.c.user_id == user_id).values(revoked_at=_utcnow()))
            self._audit_conn(conn, actor_user_id, "USER_UPDATED", "USER", user_id, payload)
            row = conn.execute(select(users).where(users.c.id == user_id)).first()
        return self._public_user_row(row)

    def delete_users(self, user_ids: Iterable[str], actor_user_id: str) -> List[Dict[str, Any]]:
        target_ids = list(dict.fromkeys(str(user_id).strip() for user_id in user_ids if str(user_id).strip()))
        if not target_ids:
            raise ValueError("At least one user must be selected")
        if actor_user_id in target_ids:
            raise ValueError("Administrator cannot delete the active account")

        with self.engine.begin() as conn:
            target_rows = conn.execute(select(users).where(users.c.id.in_(target_ids))).all()
            found_ids = {row._mapping["id"] for row in target_rows}
            missing_ids = [user_id for user_id in target_ids if user_id not in found_ids]
            if missing_ids:
                raise KeyError(f"Users not found: {', '.join(missing_ids)}")

            active_admin_ids = set(conn.execute(select(users.c.id).where(and_(
                users.c.role == "ADMIN",
                users.c.is_active.is_(True),
            ))).scalars().all())
            if not (active_admin_ids - set(target_ids)):
                raise ValueError("At least one active administrator account must remain")

            deleted_users = [self._public_user_row(row) for row in target_rows]
            if conn.execute(select(case_library_tables.payloads.c.case_record_id).where(
                case_library_tables.payloads.c.owner_user_id.in_(target_ids)
            ).limit(1)).first():
                raise ValueError('此帳號保有新版案例來源證據，請改為停用帳號以保留追溯資料')
            conn.execute(update(case_library_tables.shares).where(
                case_library_tables.shares.c.reviewed_by.in_(target_ids)
            ).values(reviewed_by=None))
            artifact_ids = list(conn.execute(select(annotation_artifacts.c.id).where(
                annotation_artifacts.c.owner_user_id.in_(target_ids)
            )).scalars().all())
            case_condition = engineer_tolerance_cases.c.owner_user_id.in_(target_ids)
            if artifact_ids:
                case_condition = or_(
                    case_condition,
                    engineer_tolerance_cases.c.artifact_id.in_(artifact_ids),
                )
            case_ids = list(conn.execute(select(engineer_tolerance_cases.c.id).where(
                case_condition
            )).scalars().all())

            for user in deleted_users:
                self._audit_conn(conn, actor_user_id, "USER_DELETED", "USER", user["id"], {
                    "email": user.get("email"),
                    "display_name": user.get("display_name"),
                    "role": user.get("role"),
                })

            if case_ids:
                conn.execute(delete(engineer_case_tag_assignments).where(
                    engineer_case_tag_assignments.c.case_record_id.in_(case_ids)
                ))
            if artifact_ids:
                conn.execute(delete(artifact_tag_assignments).where(
                    artifact_tag_assignments.c.artifact_id.in_(artifact_ids)
                ))
            conn.execute(delete(engineer_tolerance_cases).where(case_condition))
            conn.execute(delete(trash_records).where(trash_records.c.owner_user_id.in_(target_ids)))
            conn.execute(update(trash_records).where(
                trash_records.c.deleted_by_user_id.in_(target_ids)
            ).values(deleted_by_user_id=None))
            conn.execute(delete(annotation_artifacts).where(
                annotation_artifacts.c.owner_user_id.in_(target_ids)
            ))
            conn.execute(delete(engineer_templates).where(engineer_templates.c.owner_user_id.in_(target_ids)))
            conn.execute(delete(owned_models).where(owned_models.c.owner_user_id.in_(target_ids)))
            conn.execute(delete(engineer_preferences).where(engineer_preferences.c.user_id.in_(target_ids)))
            conn.execute(delete(sessions).where(sessions.c.user_id.in_(target_ids)))
            conn.execute(delete(initial_credentials).where(initial_credentials.c.user_id.in_(target_ids)))
            conn.execute(delete(credential_notifications).where(
                credential_notifications.c.user_id.in_(target_ids)
            ))
            conn.execute(update(audit_events).where(
                audit_events.c.actor_user_id.in_(target_ids)
            ).values(actor_user_id=None))
            conn.execute(update(system_settings).where(
                system_settings.c.updated_by_user_id.in_(target_ids)
            ).values(updated_by_user_id=None))
            conn.execute(update(company_email_domain_records).where(
                company_email_domain_records.c.created_by_user_id.in_(target_ids)
            ).values(created_by_user_id=None))
            conn.execute(update(recommendation_tags).where(
                recommendation_tags.c.created_by_user_id.in_(target_ids)
            ).values(created_by_user_id=None))
            conn.execute(delete(users).where(users.c.id.in_(target_ids)))
        return deleted_users

    def reset_password(self, user_id: str, new_password: Optional[str], actor_user_id: str) -> str:
        replacement = str(new_password or self.generate_initial_password())
        with self.engine.begin() as conn:
            user_row = conn.execute(select(users).where(users.c.id == user_id)).first()
            if not user_row:
                raise KeyError("User not found")
            must_change_password = user_row._mapping["role"] != "ADMIN"
            result = conn.execute(update(users).where(users.c.id == user_id).values(
                password_hash=hash_password(replacement),
                must_change_password=must_change_password,
                updated_at=_utcnow(),
            ))
            if result.rowcount != 1:
                raise KeyError("User not found")
            conn.execute(update(sessions).where(sessions.c.user_id == user_id).values(revoked_at=_utcnow()))
            self._store_initial_credential_conn(
                conn, user_id, user_row._mapping["email"], replacement
            )
            self._audit_conn(conn, actor_user_id, "PASSWORD_RESET", "USER", user_id, {})
        return replacement

    def get_preferences(self, user_id: str) -> Dict[str, Any]:
        with self.engine.connect() as conn:
            row = conn.execute(select(engineer_preferences).where(
                engineer_preferences.c.user_id == user_id
            )).first()
        if not row:
            return {}
        value = dict(row._mapping)
        for column, default in (
            ("default_tolerance_json", {}),
            ("dimension_placement_json", {}),
            ("annotation_style_json", {}),
            ("ui_settings_json", {}),
        ):
            value[column.removesuffix("_json")] = _load_json(value.pop(column, None), default)
        value["personal_case_weight"] = value["personal_case_weight"] / 100.0
        value["personal_case_min_similarity"] = value["personal_case_min_similarity"] / 100.0
        if value.get("updated_at"):
            value["updated_at"] = value["updated_at"].isoformat()
        return value

    def update_preferences(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        mode = str(payload.get("recommendation_mode", "BALANCED")).upper()
        if mode not in {"BALANCED", "PERSONAL_FIRST", "COMPANY_ONLY"}:
            raise ValueError("Unsupported recommendation_mode")
        weight = max(0.0, min(1.0, float(payload.get("personal_case_weight", 0.35))))
        minimum = max(0.5, min(1.0, float(payload.get("personal_case_min_similarity", 0.82))))
        values = {
            "recommendation_mode": mode,
            "personal_case_weight": round(weight * 100),
            "personal_case_min_similarity": round(minimum * 100),
            "default_tolerance_json": _json(payload.get("default_tolerance", {})),
            "dimension_placement_json": _json(payload.get("dimension_placement", {})),
            "annotation_style_json": _json(payload.get("annotation_style", {})),
            "ui_settings_json": _json(payload.get("ui_settings", {})),
            "updated_at": _utcnow(),
        }
        with self.engine.begin() as conn:
            result = conn.execute(update(engineer_preferences).where(
                engineer_preferences.c.user_id == user_id
            ).values(**values))
            if result.rowcount == 0:
                conn.execute(insert(engineer_preferences).values(user_id=user_id, **values))
        return self.get_preferences(user_id)

    def reset_preferences(self, user_id: str) -> Dict[str, Any]:
        now = _utcnow()
        with self.engine.begin() as conn:
            conn.execute(delete(engineer_preferences).where(
                engineer_preferences.c.user_id == user_id
            ))
            self._insert_default_preferences(conn, user_id, now)
            self._audit_conn(
                conn, user_id, "ENGINEER_PREFERENCES_RESET", "USER", user_id, {}
            )
        return self.get_preferences(user_id)

    def claim_model(
        self,
        model_id: str,
        owner_user_id: str,
        source_filename: Optional[str] = None,
        display_name: Optional[str] = None,
        file_sha256: Optional[str] = None,
    ) -> None:
        clean_display = (display_name or "").strip()[:200] or None
        clean_hash = (file_sha256 or "").strip().lower()[:64] or None
        with self.engine.begin() as conn:
            row = conn.execute(select(owned_models).where(owned_models.c.model_id == model_id)).first()
            if row:
                updates: Dict[str, Any] = {}
                if clean_display and not row._mapping.get("display_name"):
                    updates["display_name"] = clean_display
                if clean_hash and not row._mapping.get("file_sha256"):
                    updates["file_sha256"] = clean_hash
                if updates:
                    conn.execute(
                        update(owned_models)
                        .where(owned_models.c.model_id == model_id)
                        .values(**updates)
                    )
                return
            conn.execute(insert(owned_models).values(
                model_id=model_id,
                owner_user_id=owner_user_id,
                source_filename=source_filename,
                display_name=clean_display,
                file_sha256=clean_hash,
                created_at=_utcnow(),
            ))

    def find_duplicate_model(
        self,
        owner_user_id: str,
        file_sha256: str,
        output_root: Path,
    ) -> Optional[Dict[str, Any]]:
        clean_hash = (file_sha256 or "").strip().lower()
        if not clean_hash:
            return None
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(owned_models)
                .where(
                    owned_models.c.owner_user_id == owner_user_id,
                    owned_models.c.file_sha256 == clean_hash,
                )
                .order_by(owned_models.c.created_at.desc())
            ).fetchall()
        for row in rows:
            m = dict(row._mapping)
            mid = str(m.get("model_id") or "")
            if mid and (output_root / mid).is_dir():
                if m.get("created_at"):
                    m["created_at"] = m["created_at"].isoformat()
                return m
        return None

    def list_model_metadata_map(self, user: CurrentUser) -> Dict[str, Dict[str, Any]]:
        with self.engine.connect() as conn:
            stmt = select(owned_models)
            if not user.is_admin:
                stmt = stmt.where(owned_models.c.owner_user_id == user.id)
            rows = conn.execute(stmt).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            m = dict(row._mapping)
            if m.get("created_at"):
                m["created_at"] = m["created_at"].isoformat()
            out[str(m["model_id"])] = m
        return out

    def rename_model(
        self,
        user: CurrentUser,
        model_id: str,
        display_name: str,
    ) -> Dict[str, Any]:
        if not self.can_access_model(user, model_id):
            raise PermissionError("無權限修改此模型名稱")
        clean_name = str(display_name or "").strip()
        if not clean_name:
            raise ValueError("模型名稱不可為空")
        if len(clean_name) > 200:
            raise ValueError("模型名稱過長（上限 200 字元）")
        with self.engine.begin() as conn:
            row = conn.execute(select(owned_models).where(owned_models.c.model_id == model_id)).first()
            if row is None:
                conn.execute(insert(owned_models).values(
                    model_id=model_id,
                    owner_user_id=user.id,
                    source_filename=None,
                    display_name=clean_name,
                    file_sha256=None,
                    created_at=_utcnow(),
                ))
            else:
                conn.execute(
                    update(owned_models)
                    .where(owned_models.c.model_id == model_id)
                    .values(display_name=clean_name)
                )
            self._audit_conn(
                conn,
                user.id,
                "MODEL_RENAMED",
                "MODEL",
                model_id,
                {"display_name": clean_name},
            )
        return {"model_id": model_id, "display_name": clean_name}

    def count_model_artifacts(self, user: CurrentUser, model_id: str) -> int:
        with self.engine.connect() as conn:
            stmt = select(func.count(annotation_artifacts.c.id)).where(
                annotation_artifacts.c.model_id == model_id
            )
            if not user.is_admin:
                stmt = stmt.where(annotation_artifacts.c.owner_user_id == user.id)
            return int(conn.execute(stmt).scalar() or 0)

    def delete_model_record(
        self,
        user: CurrentUser,
        model_id: str,
        *,
        delete_artifacts: bool = False,
    ) -> Dict[str, int]:
        if not self.can_access_model(user, model_id):
            raise PermissionError("無權限刪除此模型")
        deleted_artifacts = 0
        with self.engine.begin() as conn:
            if delete_artifacts:
                art_stmt = delete(annotation_artifacts).where(annotation_artifacts.c.model_id == model_id)
                if not user.is_admin:
                    art_stmt = art_stmt.where(annotation_artifacts.c.owner_user_id == user.id)
                deleted_artifacts = int(conn.execute(art_stmt).rowcount or 0)
            deleted_models = int(
                conn.execute(delete(owned_models).where(owned_models.c.model_id == model_id)).rowcount or 0
            )
            self._audit_conn(
                conn,
                user.id,
                "MODEL_DELETED",
                "MODEL",
                model_id,
                {"delete_artifacts": bool(delete_artifacts), "deleted_artifacts": deleted_artifacts},
            )
        return {"deleted_models": deleted_models, "deleted_artifacts": deleted_artifacts}

    def can_access_model(self, user: CurrentUser, model_id: str) -> bool:
        if user.is_admin:
            return True
        with self.engine.connect() as conn:
            owner = conn.execute(select(owned_models.c.owner_user_id).where(
                owned_models.c.model_id == model_id
            )).scalar_one_or_none()
        return owner == user.id

    def model_registration(self, model_id: str) -> Optional[Dict[str, Any]]:
        """Return the persisted owner/source metadata needed to replay a model analysis."""
        with self.engine.connect() as conn:
            row = conn.execute(select(owned_models).where(
                owned_models.c.model_id == model_id
            )).first()
        if row is None:
            return None
        value = dict(row._mapping)
        if value.get("created_at"):
            value["created_at"] = value["created_at"].isoformat()
        return value

    def accessible_model_ids(self, user: CurrentUser) -> Optional[set[str]]:
        if user.is_admin:
            return None
        with self.engine.connect() as conn:
            rows = conn.execute(select(owned_models.c.model_id).where(
                owned_models.c.owner_user_id == user.id
            )).scalars().all()
        return set(rows)

    @staticmethod
    def _tag_row(row: Any) -> Dict[str, Any]:
        value = dict(row._mapping)
        for key in ("created_at", "updated_at"):
            if value.get(key):
                value[key] = value[key].isoformat()
        return value

    def list_recommendation_tags(self, include_inactive: bool = False) -> List[Dict[str, Any]]:
        stmt = select(recommendation_tags).order_by(
            recommendation_tags.c.dimension, recommendation_tags.c.name
        )
        if not include_inactive:
            stmt = stmt.where(recommendation_tags.c.is_active.is_(True))
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).all()
        return [self._tag_row(row) for row in rows]

    def create_recommendation_tag(self, payload: Dict[str, Any], actor_user_id: str) -> Dict[str, Any]:
        dimension = str(payload.get("dimension") or "CUSTOM").strip().upper()
        allowed_dimensions = {
            "COMPANY_DATABASE", "CUSTOMER", "PART_TYPE", "ENGINEER",
            "PROJECT", "MATERIAL", "PROCESS", "CUSTOM",
        }
        if dimension not in allowed_dimensions:
            raise ValueError(f"Unsupported tag dimension: {dimension}")
        key = str(payload.get("key") or "").strip().lower()
        name = str(payload.get("name") or "").strip()
        if not key or not name:
            raise ValueError("Tag key and name are required")
        if any(character not in "abcdefghijklmnopqrstuvwxyz0123456789:_-." for character in key):
            raise ValueError("Tag key may contain lowercase letters, numbers, ':', '_', '-' and '.'")
        tag_id = str(uuid.uuid4())
        now = _utcnow()
        with self.engine.begin() as conn:
            if conn.execute(select(recommendation_tags.c.id).where(
                recommendation_tags.c.key == key
            )).first():
                raise ValueError("Tag key already exists")
            conn.execute(insert(recommendation_tags).values(
                id=tag_id, key=key, name=name[:160], dimension=dimension,
                description=str(payload.get("description") or "") or None,
                is_active=True, created_by_user_id=actor_user_id,
                created_at=now, updated_at=now,
            ))
            self._audit_conn(conn, actor_user_id, "RECOMMENDATION_TAG_CREATED", "TAG", tag_id, {
                "key": key, "dimension": dimension
            })
            row = conn.execute(select(recommendation_tags).where(
                recommendation_tags.c.id == tag_id
            )).first()
        return self._tag_row(row)

    def update_recommendation_tag(self, tag_id: str, payload: Dict[str, Any], actor_user_id: str) -> Dict[str, Any]:
        values: Dict[str, Any] = {"updated_at": _utcnow()}
        for key in ("name", "description"):
            if key in payload:
                values[key] = str(payload[key]).strip() or None
        if "is_active" in payload:
            values["is_active"] = bool(payload["is_active"])
        with self.engine.begin() as conn:
            result = conn.execute(update(recommendation_tags).where(
                recommendation_tags.c.id == tag_id
            ).values(**values))
            if result.rowcount != 1:
                raise KeyError("Tag not found")
            self._audit_conn(conn, actor_user_id, "RECOMMENDATION_TAG_UPDATED", "TAG", tag_id, payload)
            row = conn.execute(select(recommendation_tags).where(
                recommendation_tags.c.id == tag_id
            )).first()
        return self._tag_row(row)

    @staticmethod
    def _validate_tag_ids_conn(conn: Any, tag_ids: Iterable[str]) -> List[str]:
        normalized = list(dict.fromkeys(str(value) for value in tag_ids if value))
        if not normalized:
            return []
        existing = set(conn.execute(select(recommendation_tags.c.id).where(and_(
            recommendation_tags.c.id.in_(normalized),
            recommendation_tags.c.is_active.is_(True),
        ))).scalars().all())
        missing = [tag_id for tag_id in normalized if tag_id not in existing]
        if missing:
            raise ValueError(f"Unknown or inactive recommendation tags: {', '.join(missing)}")
        return normalized

    def validate_recommendation_tag_ids(self, tag_ids: Iterable[str]) -> List[str]:
        with self.engine.connect() as conn:
            return self._validate_tag_ids_conn(conn, tag_ids)

    def assign_company_case_tags(self, case_id: str, tag_ids: Iterable[str], actor_user_id: str) -> List[str]:
        with self.engine.begin() as conn:
            normalized = self._validate_tag_ids_conn(conn, tag_ids)
            conn.execute(delete(company_case_tag_assignments).where(
                company_case_tag_assignments.c.case_id == case_id
            ))
            for tag_id in normalized:
                conn.execute(insert(company_case_tag_assignments).values(case_id=case_id, tag_id=tag_id))
            self._audit_conn(conn, actor_user_id, "COMPANY_CASE_TAGS_UPDATED", "COMPANY_CASE", case_id, {
                "tag_ids": normalized
            })
        return normalized

    def company_case_tags(self, case_id: Optional[str] = None) -> Dict[str, List[str]]:
        stmt = select(company_case_tag_assignments)
        if case_id:
            stmt = stmt.where(company_case_tag_assignments.c.case_id == case_id)
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).all()
        result: Dict[str, List[str]] = {}
        for row in rows:
            result.setdefault(row._mapping["case_id"], []).append(row._mapping["tag_id"])
        return result

    def company_case_ids_for_tags(self, tag_ids: Iterable[str], match_mode: str = "ANY") -> Optional[set[str]]:
        selected = set(str(value) for value in tag_ids if value)
        if not selected:
            return None
        assignments = self.company_case_tags()
        use_all = str(match_mode).upper() == "ALL"
        return {
            case_id for case_id, assigned in assignments.items()
            if (selected.issubset(set(assigned)) if use_all else bool(selected & set(assigned)))
        }

    def record_artifact_and_cases(
        self,
        user: CurrentUser,
        model_id: str,
        part_id: str,
        feature_records: Iterable[Dict[str, Any]],
        output_files: Dict[str, Any],
        title: Optional[str] = None,
        part_type: Optional[str] = None,
        product_family: Optional[str] = None,
        tag_ids: Optional[Iterable[str]] = None,
        learn_cases: bool = True,
        source_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        artifact_id = str(uuid.uuid4())
        now = _utcnow()
        records = list(feature_records)
        learned = 0
        with self.engine.begin() as conn:
            normalized_tag_ids = self._validate_tag_ids_conn(conn, tag_ids or [])
            conn.execute(insert(annotation_artifacts).values(
                id=artifact_id,
                owner_user_id=user.id,
                model_id=model_id,
                part_id=part_id,
                title=title or f"{part_id} annotation",
                status="COMPLETED",
                input_snapshot_json=_json({"feature_records": records, "source_metadata": source_metadata or {}}),
                output_files_json=_json(output_files),
                created_at=now,
                updated_at=now,
            ))
            for tag_id in normalized_tag_ids:
                conn.execute(insert(artifact_tag_assignments).values(
                    artifact_id=artifact_id, tag_id=tag_id
            ))
            for record in records:
                if not learn_cases:
                    break
                if record.get("enabled") is False:
                    continue
                tolerance = record.get("tolerance_config") or {}
                mode = str(tolerance.get("mode") or "NONE").upper()
                if mode == "NONE" and not record.get("tolerance"):
                    continue
                rule_id = str(record.get("rule_id") or record.get("id") or uuid.uuid4().hex[:8])
                case_id = f"ENG_{user.id[:8]}_{artifact_id[:8]}_{rule_id}"[:160]
                nominal = record.get("nominal") or {
                    "value": record.get("nominal_value", record.get("value", 0.0))
                }
                placement = {
                    key: record.get(key)
                    for key in ("preferred_view", "views", "target_views", "side", "sides", "baseline", "offset", "rank")
                    if record.get(key) is not None
                }
                case_record_id = str(uuid.uuid4())
                conn.execute(insert(engineer_tolerance_cases).values(
                    id=case_record_id,
                    owner_user_id=user.id,
                    artifact_id=artifact_id,
                    case_id=case_id,
                    model_id=model_id,
                    part_id=part_id,
                    rule_id=rule_id,
                    part_type=part_type,
                    product_family=product_family,
                    feature_type=str(record.get("category") or record.get("feature_type") or record.get("type") or "unknown"),
                    inferred_role=record.get("inferred_role") or record.get("role"),
                    nominal_json=_json(nominal),
                    tolerance_json=_json(tolerance or {"text": record.get("tolerance")}),
                    placement_json=_json(placement),
                    geometry_json=_json(record.get("geometry_payload") or record.get("geometry") or {}),
                    is_enabled=True,
                    use_count=0,
                    created_at=now,
                    updated_at=now,
                ))
                for tag_id in normalized_tag_ids:
                    conn.execute(insert(engineer_case_tag_assignments).values(
                        case_record_id=case_record_id, tag_id=tag_id
                    ))
                learned += 1
            self._audit_conn(conn, user.id, "ANNOTATION_ARTIFACT_CREATED", "ARTIFACT", artifact_id, {
                "model_id": model_id, "part_id": part_id, "learned_case_count": learned
            })
        return {"artifact_id": artifact_id, "learned_case_count": learned, "tag_ids": normalized_tag_ids}

    def list_artifacts(self, user: CurrentUser, owner_user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        stmt = select(annotation_artifacts).order_by(annotation_artifacts.c.created_at.desc())
        if not user.is_admin:
            stmt = stmt.where(annotation_artifacts.c.owner_user_id == user.id)
        elif owner_user_id:
            stmt = stmt.where(annotation_artifacts.c.owner_user_id == owner_user_id)
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).all()
            artifact_ids = [row._mapping["id"] for row in rows]
            tag_rows = conn.execute(select(artifact_tag_assignments).where(
                artifact_tag_assignments.c.artifact_id.in_(artifact_ids)
            )).all() if artifact_ids else []
        tags_by_artifact: Dict[str, List[str]] = {}
        for tag_row in tag_rows:
            tags_by_artifact.setdefault(tag_row._mapping["artifact_id"], []).append(
                tag_row._mapping["tag_id"]
            )
        result = []
        for row in rows:
            value = dict(row._mapping)
            value["tag_ids"] = tags_by_artifact.get(value["id"], [])
            value["input_snapshot"] = _load_json(value.pop("input_snapshot_json"), {})
            value["output_files"] = _load_json(value.pop("output_files_json"), {})
            value["created_at"] = value["created_at"].isoformat()
            value["updated_at"] = value["updated_at"].isoformat()
            result.append(value)
        return result

    def trash_retention_days(self) -> int:
        default_days = max(1, int(os.environ.get("CAD_TRASH_RETENTION_DAYS", "30")))
        with self.engine.connect() as conn:
            raw = conn.execute(select(system_settings.c.value_json).where(
                system_settings.c.key == "trash_retention_days"
            )).scalar_one_or_none()
        value = _load_json(raw, default_days)
        try:
            return max(1, min(3650, int(value)))
        except (TypeError, ValueError):
            return default_days

    def set_trash_retention_days(self, days: int, actor_user_id: str) -> int:
        normalized = max(1, min(3650, int(days)))
        now = _utcnow()
        with self.engine.begin() as conn:
            existing = conn.execute(select(system_settings.c.key).where(
                system_settings.c.key == "trash_retention_days"
            )).first()
            values = {
                "value_json": _json(normalized),
                "updated_by_user_id": actor_user_id,
                "updated_at": now,
            }
            if existing:
                conn.execute(update(system_settings).where(
                    system_settings.c.key == "trash_retention_days"
                ).values(**values))
            else:
                conn.execute(insert(system_settings).values(
                    key="trash_retention_days", **values
                ))
            existing_trash = conn.execute(select(
                trash_records.c.id, trash_records.c.deleted_at
            )).all()
            for trash_row in existing_trash:
                conn.execute(update(trash_records).where(
                    trash_records.c.id == trash_row._mapping["id"]
                ).values(
                    purge_after=trash_row._mapping["deleted_at"] + timedelta(days=normalized)
                ))
            self._audit_conn(conn, actor_user_id, "TRASH_RETENTION_UPDATED", "SYSTEM", None, {
                "days": normalized
            })
        return normalized

    def log_retention_policy(self) -> Dict[str, int]:
        default_metrics = max(
            7, min(365, int(os.environ.get("CAD_METRICS_RETENTION_DAYS", "30") or 30))
        )
        default_audit = max(
            7, min(1825, int(os.environ.get("CAD_AUDIT_RETENTION_DAYS", "90") or 90))
        )
        with self.engine.connect() as conn:
            raw = conn.execute(
                select(system_settings.c.value_json).where(
                    system_settings.c.key == "log_retention_policy"
                )
            ).scalar_one_or_none()
        parsed = _load_json(raw, {})
        if not isinstance(parsed, dict):
            parsed = {}
        try:
            metrics_days = max(7, min(365, int(parsed.get("metrics_retention_days", default_metrics))))
        except (TypeError, ValueError):
            metrics_days = default_metrics
        try:
            audit_days = max(7, min(1825, int(parsed.get("audit_retention_days", default_audit))))
        except (TypeError, ValueError):
            audit_days = default_audit
        return {
            "metrics_retention_days": metrics_days,
            "audit_retention_days": audit_days,
        }

    def set_log_retention_policy(
        self,
        *,
        metrics_retention_days: int,
        audit_retention_days: int,
        actor_user_id: str,
    ) -> Dict[str, int]:
        policy = {
            "metrics_retention_days": max(7, min(365, int(metrics_retention_days))),
            "audit_retention_days": max(7, min(1825, int(audit_retention_days))),
        }
        now = _utcnow()
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(system_settings.c.key).where(
                    system_settings.c.key == "log_retention_policy"
                )
            ).first()
            values = {
                "value_json": _json(policy),
                "updated_by_user_id": actor_user_id,
                "updated_at": now,
            }
            if existing:
                conn.execute(
                    update(system_settings)
                    .where(system_settings.c.key == "log_retention_policy")
                    .values(**values)
                )
            else:
                conn.execute(insert(system_settings).values(key="log_retention_policy", **values))
            self._audit_conn(
                conn,
                actor_user_id,
                "LOG_RETENTION_UPDATED",
                "SYSTEM",
                None,
                policy,
            )
        return policy

    def cad_concurrency_limits(self) -> Dict[str, Any]:
        """Return limits bounded by stress-test verified capacity (defaults strictly to 1/1 when untested)."""
        stress_info: Optional[Dict[str, Any]] = None
        provider_registered = self._stress_capacity_provider is not None
        if provider_registered:
            try:
                stress_info = self._stress_capacity_provider()
            except Exception:
                stress_info = None

        has_stress_test = bool(stress_info and stress_info.get("has_stress_test"))
        stress_source_run_id = (stress_info or {}).get("source_run_id") if has_stress_test else None

        if provider_registered:
            if has_stress_test:
                analysis_hard_limit = max(
                    1,
                    min(CAD_CONCURRENCY_CEILING, int(stress_info.get("analysis_hard_limit") or 1)),
                )
                annotation_hard_limit = max(
                    1,
                    min(CAD_CONCURRENCY_CEILING, int(stress_info.get("annotation_hard_limit") or 1)),
                )
            else:
                analysis_hard_limit = 1
                annotation_hard_limit = 1
        else:
            try:
                fallback_hard = max(1, min(CAD_CONCURRENCY_CEILING, int(os.environ.get("CAD_CONCURRENCY_HARD_LIMIT", "8"))))
            except ValueError:
                fallback_hard = 8
            analysis_hard_limit = fallback_hard
            annotation_hard_limit = fallback_hard

        with self.engine.connect() as conn:
            raw = conn.execute(select(system_settings.c.value_json).where(
                system_settings.c.key == "cad_concurrency_limits"
            )).scalar_one_or_none()
        saved = _load_json(raw, {})
        if not isinstance(saved, dict):
            saved = {}

        if not provider_registered:
            try:
                saved_hard = min(CAD_CONCURRENCY_CEILING, int(saved.get("verified_hard_limit", 0)))
                analysis_hard_limit = max(analysis_hard_limit, saved_hard)
                annotation_hard_limit = max(annotation_hard_limit, saved_hard)
            except (ValueError, TypeError):
                pass

        hard_limit = max(analysis_hard_limit, annotation_hard_limit)

        def environment_default(name: str, limit: int) -> int:
            try:
                return max(1, min(limit, int(os.environ.get(name, "1"))))
            except ValueError:
                return 1

        defaults = {
            "analysis_max_concurrency": environment_default("CAD_ANALYSIS_MAX_WORKERS", analysis_hard_limit),
            "annotation_max_concurrency": environment_default("CAD_ANNOTATION_MAX_CONCURRENCY", annotation_hard_limit),
        }

        def bounded(key: str, limit: int) -> int:
            try:
                return max(1, min(limit, int(saved.get(key, defaults[key]))))
            except (TypeError, ValueError):
                return defaults[key]

        return {
            "analysis_max_concurrency": bounded("analysis_max_concurrency", analysis_hard_limit),
            "annotation_max_concurrency": bounded("annotation_max_concurrency", annotation_hard_limit),
            "analysis_hard_limit": analysis_hard_limit,
            "annotation_hard_limit": annotation_hard_limit,
            "hard_limit": hard_limit,
            "has_stress_test": has_stress_test,
            "stress_source_run_id": stress_source_run_id,
        }

    def set_cad_concurrency_limits(
        self,
        analysis_max_concurrency: int,
        annotation_max_concurrency: int,
        actor_user_id: str,
        *,
        verified_hard_limit: Optional[int] = None,
        verified_analysis_limit: Optional[int] = None,
        verified_annotation_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        current = self.cad_concurrency_limits()
        analysis_hard_limit = int(current["analysis_hard_limit"])
        annotation_hard_limit = int(current["annotation_hard_limit"])
        if verified_analysis_limit is not None:
            if not 1 <= int(verified_analysis_limit) <= CAD_CONCURRENCY_CEILING:
                raise ValueError("Verified analysis capacity exceeds the supported worker ceiling")
            analysis_hard_limit = max(analysis_hard_limit, int(verified_analysis_limit))
        if verified_annotation_limit is not None:
            if not 1 <= int(verified_annotation_limit) <= CAD_CONCURRENCY_CEILING:
                raise ValueError("Verified annotation capacity exceeds the supported worker ceiling")
            annotation_hard_limit = max(annotation_hard_limit, int(verified_annotation_limit))
        if verified_hard_limit is not None:
            if not 1 <= verified_hard_limit <= CAD_CONCURRENCY_CEILING:
                raise ValueError("Verified capacity exceeds the supported worker ceiling")
            if verified_analysis_limit is None:
                analysis_hard_limit = max(analysis_hard_limit, verified_hard_limit)
            if verified_annotation_limit is None:
                annotation_hard_limit = max(annotation_hard_limit, verified_hard_limit)
        hard_limit = max(analysis_hard_limit, annotation_hard_limit)
        analysis_limit = int(analysis_max_concurrency)
        annotation_limit = int(annotation_max_concurrency)
        if not 1 <= analysis_limit <= analysis_hard_limit:
            raise ValueError(f"Analysis concurrency must be between 1 and {analysis_hard_limit}")
        if not 1 <= annotation_limit <= annotation_hard_limit:
            raise ValueError(f"Annotation concurrency must be between 1 and {annotation_hard_limit}")
        stored = {
            "analysis_max_concurrency": analysis_limit,
            "annotation_max_concurrency": annotation_limit,
            "verified_analysis_limit": analysis_hard_limit,
            "verified_annotation_limit": annotation_hard_limit,
            "verified_hard_limit": hard_limit,
        }
        now = _utcnow()
        with self.engine.begin() as conn:
            existing = conn.execute(select(system_settings.c.key).where(
                system_settings.c.key == "cad_concurrency_limits"
            )).first()
            values = {
                "value_json": _json(stored),
                "updated_by_user_id": actor_user_id,
                "updated_at": now,
            }
            if existing:
                conn.execute(update(system_settings).where(
                    system_settings.c.key == "cad_concurrency_limits"
                ).values(**values))
            else:
                conn.execute(insert(system_settings).values(
                    key="cad_concurrency_limits", **values
                ))
            self._audit_conn(conn, actor_user_id, "CAD_CONCURRENCY_LIMITS_UPDATED", "SYSTEM", None, stored)
        return {
            "analysis_max_concurrency": analysis_limit,
            "annotation_max_concurrency": annotation_limit,
            "analysis_hard_limit": analysis_hard_limit,
            "annotation_hard_limit": annotation_hard_limit,
            "hard_limit": hard_limit,
            "has_stress_test": bool(current.get("has_stress_test")),
            "stress_source_run_id": current.get("stress_source_run_id"),
        }

    def db_backup_settings(self) -> Dict[str, Any]:
        defaults: Dict[str, Any] = {
            "enabled": True,
            "hourly_enabled": True,
            "hourly_minute": 5,
            "keep_hourly": 48,
            "daily_enabled": True,
            "daily_hour": 3,
            "daily_minute": 15,
            "keep_daily": 30,
            "include_historical_daily": True,
            "compress_historical": True,
            "mirror_saved_renders": True,
            "dr_enabled": True,
            "keep_dr": 7,
        }
        with self.engine.connect() as conn:
            raw = conn.execute(select(system_settings.c.value_json).where(
                system_settings.c.key == "db_backup_settings"
            )).scalar_one_or_none()
        loaded = _load_json(raw, {})
        if not isinstance(loaded, dict):
            return defaults
        out = dict(defaults)
        for k in ("enabled", "hourly_enabled", "daily_enabled", "include_historical_daily", "compress_historical", "mirror_saved_renders", "dr_enabled"):
            if k in loaded:
                out[k] = bool(loaded[k])
        for k, lo, hi in [
            ("hourly_minute", 0, 59),
            ("keep_hourly", 1, 720),
            ("daily_hour", 0, 23),
            ("daily_minute", 0, 59),
            ("keep_daily", 1, 365),
            ("keep_dr", 1, 90),
        ]:
            if k in loaded:
                try:
                    out[k] = max(lo, min(hi, int(loaded[k])))
                except (TypeError, ValueError):
                    pass
        return out

    def set_db_backup_settings(self, payload: Dict[str, Any], actor_user_id: str) -> Dict[str, Any]:
        current = self.db_backup_settings()
        updated = dict(current)
        for k in ("enabled", "hourly_enabled", "daily_enabled", "include_historical_daily", "compress_historical", "mirror_saved_renders", "dr_enabled"):
            if k in payload and payload[k] is not None:
                updated[k] = bool(payload[k])
        for k, lo, hi in [
            ("hourly_minute", 0, 59),
            ("keep_hourly", 1, 720),
            ("daily_hour", 0, 23),
            ("daily_minute", 0, 59),
            ("keep_daily", 1, 365),
            ("keep_dr", 1, 90),
        ]:
            if k in payload and payload[k] is not None:
                try:
                    v = int(payload[k])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{k} must be an integer") from exc
                if not lo <= v <= hi:
                    raise ValueError(f"{k} must be between {lo} and {hi}")
                updated[k] = v
        now = _utcnow()
        with self.engine.begin() as conn:
            existing = conn.execute(select(system_settings.c.key).where(
                system_settings.c.key == "db_backup_settings"
            )).first()
            values = {
                "value_json": _json(updated),
                "updated_by_user_id": actor_user_id,
                "updated_at": now,
            }
            if existing:
                conn.execute(update(system_settings).where(
                    system_settings.c.key == "db_backup_settings"
                ).values(**values))
            else:
                conn.execute(insert(system_settings).values(
                    key="db_backup_settings", **values
                ))
            self._audit_conn(conn, actor_user_id, "DB_BACKUP_SETTINGS_UPDATED", "SYSTEM", None, updated)
        return updated

    def _trash_conn(
        self,
        conn: Any,
        record_type: str,
        record_id: str,
        owner_user_id: str,
        deleted_by_user_id: str,
        snapshot: Dict[str, Any],
    ) -> str:
        trash_id = str(uuid.uuid4())
        now = _utcnow()
        default_days = max(1, int(os.environ.get("CAD_TRASH_RETENTION_DAYS", "30")))
        raw = conn.execute(select(system_settings.c.value_json).where(
            system_settings.c.key == "trash_retention_days"
        )).scalar_one_or_none()
        try:
            days = max(1, min(3650, int(_load_json(raw, default_days))))
        except (TypeError, ValueError):
            days = default_days
        conn.execute(insert(trash_records).values(
            id=trash_id,
            record_type=record_type,
            record_id=record_id,
            owner_user_id=owner_user_id,
            deleted_by_user_id=deleted_by_user_id,
            snapshot_json=_json(snapshot),
            deleted_at=now,
            purge_after=now + timedelta(days=days),
        ))
        return trash_id

    def delete_artifact(self, user: CurrentUser, artifact_id: str) -> bool:
        with self.engine.begin() as conn:
            row = conn.execute(select(annotation_artifacts).where(
                annotation_artifacts.c.id == artifact_id
            )).first()
            if not row:
                return False
            if not user.is_admin and row._mapping["owner_user_id"] != user.id:
                raise PermissionError("Artifact belongs to another engineer")
            if conn.execute(select(case_library_tables.payloads.c.case_record_id).where(
                case_library_tables.payloads.c.artifact_id == artifact_id)).first():
                raise ValueError('此成果是案例庫的來源證據，不能刪除；可先從推薦中移除案例，來源紀錄仍需保留')
            case_rows = conn.execute(select(engineer_tolerance_cases).where(
                engineer_tolerance_cases.c.artifact_id == artifact_id
            )).all()
            artifact_tag_ids = conn.execute(select(artifact_tag_assignments.c.tag_id).where(
                artifact_tag_assignments.c.artifact_id == artifact_id
            )).scalars().all()
            case_ids = [case_row._mapping["id"] for case_row in case_rows]
            case_tag_rows = conn.execute(select(engineer_case_tag_assignments).where(
                engineer_case_tag_assignments.c.case_record_id.in_(case_ids)
            )).all() if case_ids else []
            self._trash_conn(
                conn,
                "ANNOTATION_ARTIFACT",
                artifact_id,
                row._mapping["owner_user_id"],
                user.id,
                {
                    "artifact": _snapshot_row(row),
                    "cases": [_snapshot_row(case_row) for case_row in case_rows],
                    "artifact_tag_ids": list(artifact_tag_ids),
                    "case_tags": [_snapshot_row(case_tag_row) for case_tag_row in case_tag_rows],
                },
            )
            if case_ids:
                conn.execute(delete(engineer_case_tag_assignments).where(
                    engineer_case_tag_assignments.c.case_record_id.in_(case_ids)
                ))
            conn.execute(delete(artifact_tag_assignments).where(
                artifact_tag_assignments.c.artifact_id == artifact_id
            ))
            conn.execute(delete(engineer_tolerance_cases).where(
                engineer_tolerance_cases.c.artifact_id == artifact_id
            ))
            conn.execute(delete(annotation_artifacts).where(annotation_artifacts.c.id == artifact_id))
            self._audit_conn(conn, user.id, "ANNOTATION_ARTIFACT_TRASHED", "ARTIFACT", artifact_id, {})
        return True

    def personal_cases(
        self,
        user_id: str,
        tag_ids: Optional[Iterable[str]] = None,
        match_mode: str = "ANY",
    ) -> List[Dict[str, Any]]:
        source = engineer_tolerance_cases.outerjoin(
            annotation_artifacts,
            engineer_tolerance_cases.c.artifact_id == annotation_artifacts.c.id,
        )
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(
                    engineer_tolerance_cases,
                    annotation_artifacts.c.output_files_json.label("artifact_output_files_json"),
                )
                .select_from(source)
                .where(and_(
                    engineer_tolerance_cases.c.owner_user_id == user_id,
                    engineer_tolerance_cases.c.is_enabled.is_(True),
                ))
            ).all()
            assignment_rows = conn.execute(
                select(engineer_case_tag_assignments).select_from(
                    engineer_case_tag_assignments.join(
                        engineer_tolerance_cases,
                        engineer_case_tag_assignments.c.case_record_id == engineer_tolerance_cases.c.id,
                    )
                ).where(engineer_tolerance_cases.c.owner_user_id == user_id)
            ).all()
        tags_by_case: Dict[str, List[str]] = {}
        for assignment in assignment_rows:
            tags_by_case.setdefault(assignment._mapping["case_record_id"], []).append(
                assignment._mapping["tag_id"]
            )
        selected_tags = set(str(value) for value in (tag_ids or []) if value)
        require_all = str(match_mode).upper() == "ALL"
        result = []
        for row in rows:
            value = dict(row._mapping)
            value["tag_ids"] = tags_by_case.get(value["id"], [])
            if selected_tags:
                assigned = set(value["tag_ids"])
                matches = selected_tags.issubset(assigned) if require_all else bool(selected_tags & assigned)
                if not matches:
                    continue
            value["nominal"] = _load_json(value.pop("nominal_json"), {})
            value["tolerance_config"] = _load_json(value.pop("tolerance_json"), {})
            value["placement"] = _load_json(value.pop("placement_json"), {})
            value["geometry"] = _load_json(value.pop("geometry_json"), {})
            value["artifact_output_files"] = _load_json(
                value.pop("artifact_output_files_json", None), {}
            )
            result.append(value)
        return result

    def delete_personal_case(self, user_id: str, case_record_id: str) -> bool:
        with self.engine.begin() as conn:
            row = conn.execute(select(engineer_tolerance_cases).where(and_(
                engineer_tolerance_cases.c.id == case_record_id,
                engineer_tolerance_cases.c.owner_user_id == user_id,
            ))).first()
            if not row:
                return False
            assigned_tag_ids = conn.execute(select(engineer_case_tag_assignments.c.tag_id).where(
                engineer_case_tag_assignments.c.case_record_id == case_record_id
            )).scalars().all()
            self._trash_conn(
                conn,
                "ENGINEER_TOLERANCE_CASE",
                case_record_id,
                user_id,
                user_id,
                {"case": _snapshot_row(row), "tag_ids": list(assigned_tag_ids)},
            )
            conn.execute(delete(engineer_case_tag_assignments).where(
                engineer_case_tag_assignments.c.case_record_id == case_record_id
            ))
            conn.execute(delete(engineer_tolerance_cases).where(and_(
                engineer_tolerance_cases.c.id == case_record_id,
                engineer_tolerance_cases.c.owner_user_id == user_id,
            )))
            self._audit_conn(
                conn,
                user_id,
                "ENGINEER_TOLERANCE_CASE_TRASHED",
                "ENGINEER_TOLERANCE_CASE",
                case_record_id,
                {},
            )
        return True

    def clear_personal_cases(self, user_id: str) -> int:
        with self.engine.begin() as conn:
            rows = conn.execute(select(engineer_tolerance_cases).where(
                engineer_tolerance_cases.c.owner_user_id == user_id
            )).all()
            for row in rows:
                assigned_tag_ids = conn.execute(select(engineer_case_tag_assignments.c.tag_id).where(
                    engineer_case_tag_assignments.c.case_record_id == row._mapping["id"]
                )).scalars().all()
                self._trash_conn(
                    conn,
                    "ENGINEER_TOLERANCE_CASE",
                    row._mapping["id"],
                    user_id,
                    user_id,
                    {"case": _snapshot_row(row), "tag_ids": list(assigned_tag_ids)},
                )
            case_ids = [row._mapping["id"] for row in rows]
            if case_ids:
                conn.execute(delete(engineer_case_tag_assignments).where(
                    engineer_case_tag_assignments.c.case_record_id.in_(case_ids)
                ))
            result = conn.execute(delete(engineer_tolerance_cases).where(
                engineer_tolerance_cases.c.owner_user_id == user_id
            ))
            deleted_count = int(result.rowcount or 0)
            self._audit_conn(
                conn,
                user_id,
                "ENGINEER_TOLERANCE_CASES_CLEARED",
                "USER",
                user_id,
                {"deleted_count": deleted_count},
            )
        return deleted_count

    def list_trash(self, user: CurrentUser, owner_user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        self.purge_expired_trash(actor_user_id=None)
        stmt = select(trash_records).order_by(trash_records.c.deleted_at.desc())
        if not user.is_admin:
            stmt = stmt.where(trash_records.c.owner_user_id == user.id)
        elif owner_user_id:
            stmt = stmt.where(trash_records.c.owner_user_id == owner_user_id)
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).all()
        result: List[Dict[str, Any]] = []
        for row in rows:
            value = dict(row._mapping)
            value.pop("snapshot_json", None)
            for key in ("deleted_at", "purge_after"):
                value[key] = value[key].isoformat()
            result.append(value)
        return result

    def restore_trash(self, user: CurrentUser, trash_id: str) -> Dict[str, Any]:
        with self.engine.begin() as conn:
            row = conn.execute(select(trash_records).where(trash_records.c.id == trash_id)).first()
            if not row:
                raise KeyError("Trash record not found")
            item = row._mapping
            if not user.is_admin and item["owner_user_id"] != user.id:
                raise PermissionError("Trash record belongs to another engineer")
            snapshot = _load_json(item["snapshot_json"], {})
            if item["record_type"] == "ANNOTATION_ARTIFACT":
                conn.execute(insert(annotation_artifacts).values(
                    **_restore_row(annotation_artifacts, snapshot["artifact"])
                ))
                for case in snapshot.get("cases", []):
                    conn.execute(insert(engineer_tolerance_cases).values(
                        **_restore_row(engineer_tolerance_cases, case)
                    ))
                for tag_id in snapshot.get("artifact_tag_ids", []):
                    conn.execute(insert(artifact_tag_assignments).values(
                        artifact_id=item["record_id"], tag_id=tag_id
                    ))
                for assignment in snapshot.get("case_tags", []):
                    conn.execute(insert(engineer_case_tag_assignments).values(
                        **_restore_row(engineer_case_tag_assignments, assignment)
                    ))
            elif item["record_type"] == "ENGINEER_TOLERANCE_CASE":
                conn.execute(insert(engineer_tolerance_cases).values(
                    **_restore_row(engineer_tolerance_cases, snapshot["case"])
                ))
                for tag_id in snapshot.get("tag_ids", []):
                    conn.execute(insert(engineer_case_tag_assignments).values(
                        case_record_id=item["record_id"], tag_id=tag_id
                    ))
            else:
                raise ValueError("Unsupported trash record type")
            conn.execute(delete(trash_records).where(trash_records.c.id == trash_id))
            self._audit_conn(conn, user.id, "TRASH_RECORD_RESTORED", item["record_type"], item["record_id"], {
                "trash_id": trash_id
            })
        return {"restored": True, "record_type": item["record_type"], "record_id": item["record_id"]}

    def purge_trash(self, user: CurrentUser, trash_id: str) -> bool:
        if not user.is_admin:
            raise PermissionError("Only administrators may permanently delete trash")
        with self.engine.begin() as conn:
            row = conn.execute(select(trash_records).where(trash_records.c.id == trash_id)).first()
            if not row:
                return False
            conn.execute(delete(trash_records).where(trash_records.c.id == trash_id))
            self._audit_conn(conn, user.id, "TRASH_RECORD_PURGED", row._mapping["record_type"], row._mapping["record_id"], {
                "trash_id": trash_id
            })
        return True

    def purge_expired_trash(self, actor_user_id: Optional[str]) -> int:
        now = _utcnow()
        with self.engine.begin() as conn:
            result = conn.execute(delete(trash_records).where(trash_records.c.purge_after <= now))
            count = int(result.rowcount or 0)
            if count and actor_user_id:
                self._audit_conn(conn, actor_user_id, "EXPIRED_TRASH_PURGED", "SYSTEM", None, {"count": count})
        return count

    def list_templates(self, user_id: str) -> List[Dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(engineer_templates).where(
                engineer_templates.c.owner_user_id == user_id
            ).order_by(engineer_templates.c.updated_at.desc())).all()
        result = []
        for row in rows:
            value = dict(row._mapping)
            payload = _load_json(value.pop("template_json"), {})
            payload.update({
                "id": value["id"],
                "name": value["name"],
                "description": value["description"],
                "scope": "PERSONAL",
                "owner_user_id": value["owner_user_id"],
            })
            result.append(payload)
        return result

    def save_template(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        template_id = str(payload.get("id") or uuid.uuid4())
        now = _utcnow()
        values = {
            "owner_user_id": user_id,
            "name": str(payload.get("name") or "Personal template")[:160],
            "description": str(payload.get("description") or ""),
            "template_json": _json({key: value for key, value in payload.items() if key not in {"id", "owner_user_id"}}),
            "updated_at": now,
        }
        with self.engine.begin() as conn:
            row = conn.execute(select(engineer_templates).where(
                engineer_templates.c.id == template_id
            )).first()
            if row and row._mapping["owner_user_id"] != user_id:
                raise PermissionError("Template belongs to another engineer")
            if row:
                conn.execute(update(engineer_templates).where(
                    engineer_templates.c.id == template_id
                ).values(**values))
            else:
                conn.execute(insert(engineer_templates).values(id=template_id, created_at=now, **values))
        return next(item for item in self.list_templates(user_id) if item["id"] == template_id)

    def delete_template(self, user: CurrentUser, template_id: str) -> bool:
        with self.engine.begin() as conn:
            row = conn.execute(select(engineer_templates).where(
                engineer_templates.c.id == template_id
            )).first()
            if not row:
                return False
            if not user.is_admin and row._mapping["owner_user_id"] != user.id:
                raise PermissionError("Template belongs to another engineer")
            conn.execute(delete(engineer_templates).where(engineer_templates.c.id == template_id))
        return True

    def list_audit_events(self, limit: int = 200) -> List[Dict[str, Any]]:
        stmt = (
            select(
                audit_events,
                users.c.display_name.label("actor_display_name"),
                users.c.email.label("actor_email"),
            )
            .select_from(audit_events.outerjoin(users, audit_events.c.actor_user_id == users.c.id))
            .order_by(audit_events.c.created_at.desc())
            .limit(max(1, min(limit, 1000)))
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).all()
        result = []
        for row in rows:
            value = dict(row._mapping)
            value["details"] = _load_json(value.pop("details_json"), {})
            created = value["created_at"]
            value["created_at"] = (created.replace(tzinfo=UTC) if created.tzinfo is None else created).isoformat()
            result.append(value)
        return result

    def record_request_event(self, user: Optional[CurrentUser], action: str, details: Dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            self._audit_conn(conn, user.id if user else None, action, "REQUEST",
                             details.get("request_id"), details)

    def record_audit_event(
        self,
        actor_user_id: Optional[str],
        action: str,
        target_type: Optional[str],
        target_id: Optional[str],
        details: Dict[str, Any],
    ) -> None:
        with self.engine.begin() as conn:
            self._audit_conn(conn, actor_user_id, action, target_type, target_id, details)

    @staticmethod
    def _audit_conn(
        conn: Any,
        actor_user_id: Optional[str],
        action: str,
        target_type: Optional[str],
        target_id: Optional[str],
        details: Dict[str, Any],
    ) -> None:
        context = dict(audit_context.get() or {})
        if context:
            details = {**details, "request": context}
        conn.execute(insert(audit_events).values(
            id=str(uuid.uuid4()),
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details_json=_json(safe_details(details)),
            created_at=_utcnow(),
        ))

    def record_system_metrics_snapshot(
        self,
        *,
        online_users: int,
        idle_users: int,
        active_cad_users: int,
        queued_cad_users: int,
        running_jobs: int,
        queued_jobs: int,
        cpu_percent: Optional[float] = None,
        memory_percent: Optional[float] = None,
        disk_free_gb: Optional[float] = None,
        maintenance_mode: bool = False,
        sampled_at: Optional[datetime] = None,
    ) -> None:
        ts = _ensure_utc(sampled_at) or _utcnow()

        def _clean_float(val: Optional[float]) -> Optional[float]:
            if val is None:
                return None
            try:
                f = float(val)
            except (TypeError, ValueError):
                return None
            if f != f or f in (float("inf"), float("-inf")):
                return None
            return round(f, 2)

        with self.engine.begin() as conn:
            conn.execute(
                insert(system_metrics_snapshots).values(
                    sampled_at=ts,
                    online_users=max(0, int(online_users or 0)),
                    idle_users=max(0, int(idle_users or 0)),
                    active_cad_users=max(0, int(active_cad_users or 0)),
                    queued_cad_users=max(0, int(queued_cad_users or 0)),
                    running_jobs=max(0, int(running_jobs or 0)),
                    queued_jobs=max(0, int(queued_jobs or 0)),
                    cpu_percent=_clean_float(cpu_percent),
                    memory_percent=_clean_float(memory_percent),
                    disk_free_gb=_clean_float(disk_free_gb),
                    maintenance_mode=bool(maintenance_mode),
                )
            )

    def prune_system_metrics_snapshots(self, *, retention_days: int = 30) -> int:
        days = max(1, int(retention_days))
        cutoff = _utcnow() - timedelta(days=days)
        with self.engine.begin() as conn:
            res = conn.execute(
                delete(system_metrics_snapshots).where(
                    system_metrics_snapshots.c.sampled_at < cutoff
                )
            )
            return int(res.rowcount or 0)

    def prune_audit_events(self, *, retention_days: int = 90) -> int:
        days = max(1, int(retention_days))
        cutoff = _utcnow() - timedelta(days=days)
        with self.engine.begin() as conn:
            res = conn.execute(
                delete(audit_events).where(audit_events.c.created_at < cutoff)
            )
            return int(res.rowcount or 0)

    def log_storage_stats(self) -> Dict[str, Any]:
        policy = self.log_retention_policy()
        with self.engine.connect() as conn:
            m_row = conn.execute(
                select(
                    func.count(system_metrics_snapshots.c.id).label("cnt"),
                    func.min(system_metrics_snapshots.c.sampled_at).label("oldest"),
                    func.max(system_metrics_snapshots.c.sampled_at).label("newest"),
                )
            ).first()
            a_row = conn.execute(
                select(
                    func.count(audit_events.c.id).label("cnt"),
                    func.min(audit_events.c.created_at).label("oldest"),
                    func.max(audit_events.c.created_at).label("newest"),
                )
            ).first()

        def _fmt_ts(val: Any) -> Optional[str]:
            if val is None:
                return None
            if isinstance(val, datetime):
                dt = val if val.tzinfo else val.replace(tzinfo=UTC)
                return dt.astimezone(UTC).isoformat()
            return str(val)

        db_size_bytes: Optional[int] = None
        try:
            db_path = getattr(self.engine.url, "database", None)
            if db_path and db_path != ":memory:" and os.path.isfile(db_path):
                total = os.path.getsize(db_path)
                for suffix in ("-wal", "-shm"):
                    if os.path.isfile(db_path + suffix):
                        total += os.path.getsize(db_path + suffix)
                db_size_bytes = int(total)
        except OSError:
            db_size_bytes = None

        return {
            **policy,
            "metrics_snapshot_count": int(m_row._mapping["cnt"] or 0) if m_row else 0,
            "metrics_oldest_at": _fmt_ts(m_row._mapping["oldest"]) if m_row else None,
            "metrics_newest_at": _fmt_ts(m_row._mapping["newest"]) if m_row else None,
            "audit_event_count": int(a_row._mapping["cnt"] or 0) if a_row else 0,
            "audit_oldest_at": _fmt_ts(a_row._mapping["oldest"]) if a_row else None,
            "audit_newest_at": _fmt_ts(a_row._mapping["newest"]) if a_row else None,
            "db_size_bytes": db_size_bytes,
            "db_size_mb": round(db_size_bytes / (1024 * 1024), 2) if db_size_bytes is not None else None,
            "auto_cleanup_interval_minutes": 60,
        }

    def run_log_retention_cleanup(
        self,
        *,
        actor_user_id: Optional[str] = None,
        metrics_retention_days: Optional[int] = None,
        audit_retention_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        policy = self.log_retention_policy()
        m_days = (
            max(7, min(365, int(metrics_retention_days)))
            if metrics_retention_days is not None
            else policy["metrics_retention_days"]
        )
        a_days = (
            max(7, min(1825, int(audit_retention_days)))
            if audit_retention_days is not None
            else policy["audit_retention_days"]
        )
        metrics_deleted = self.prune_system_metrics_snapshots(retention_days=m_days)
        audit_deleted = self.prune_audit_events(retention_days=a_days)
        # Reclaim WAL pages gently without blocking concurrent readers/writers
        if (metrics_deleted > 0 or audit_deleted > 0) and self.engine.dialect.name == "sqlite":
            try:
                with self.engine.connect() as conn:
                    conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)")
                    conn.exec_driver_sql("PRAGMA optimize")
            except Exception:
                pass
        if actor_user_id:
            with self.engine.begin() as conn:
                self._audit_conn(
                    conn,
                    actor_user_id,
                    "LOG_RETENTION_PRUNED",
                    "SYSTEM",
                    None,
                    {
                        "metrics_retention_days": m_days,
                        "audit_retention_days": a_days,
                        "metrics_deleted": metrics_deleted,
                        "audit_deleted": audit_deleted,
                    },
                )
        return {
            "metrics_deleted": metrics_deleted,
            "audit_deleted": audit_deleted,
            "policy": {
                "metrics_retention_days": m_days,
                "audit_retention_days": a_days,
            },
            "storage": self.log_storage_stats(),
        }

    def get_system_monitoring_history(
        self,
        *,
        range_key: str = "24h",
        tz_offset_hours: int = 8,
    ) -> Dict[str, Any]:
        range_specs: Dict[str, tuple[timedelta, int]] = {
            "24h": (timedelta(days=1), 5 * 60),
            "7d": (timedelta(days=7), 30 * 60),
            "30d": (timedelta(days=30), 2 * 3600),
        }
        norm_range = str(range_key or "24h").strip().lower()
        if norm_range not in range_specs:
            norm_range = "24h"
        duration, bucket_sec = range_specs[norm_range]

        now = _utcnow()
        cutoff = now - duration
        local_tz = timezone(timedelta(hours=int(tz_offset_hours)))
        now_local = now.astimezone(local_tz)
        cutoff_local = cutoff.astimezone(local_tz)

        # 1. Load & aggregate 24/7 system_metrics_snapshots
        snap_stmt = (
            select(system_metrics_snapshots)
            .where(system_metrics_snapshots.c.sampled_at >= cutoff)
            .order_by(system_metrics_snapshots.c.sampled_at.asc())
        )
        with self.engine.connect() as conn:
            snap_rows = conn.execute(snap_stmt).all()

        buckets: Dict[int, Dict[str, Any]] = {}
        hourly_snap: List[Dict[str, Any]] = [
            {
                "online_sum": 0,
                "sample_count": 0,
                "max_online_users": 0,
                "max_active_cad_users": 0,
                "cad_ops": 0,
            }
            for _ in range(24)
        ]

        peak_online_users = 0
        peak_online_at: Optional[str] = None
        peak_active_cad_users = 0
        peak_active_cad_at: Optional[str] = None
        peak_queued_cad_users = 0
        peak_queued_cad_at: Optional[str] = None
        peak_running_jobs = 0
        peak_running_jobs_at: Optional[str] = None
        peak_cpu_percent: Optional[float] = None
        peak_cpu_at: Optional[str] = None
        peak_memory_percent: Optional[float] = None
        peak_memory_at: Optional[str] = None
        oldest_sample_at: Optional[str] = None
        newest_sample_at: Optional[str] = None
        sample_count = 0

        for row in snap_rows:
            m = row._mapping
            ts = _ensure_utc(m["sampled_at"])
            if ts is None or ts < cutoff:
                continue
            ts_iso = ts.isoformat()
            sample_count += 1
            if oldest_sample_at is None:
                oldest_sample_at = ts_iso
            newest_sample_at = ts_iso

            online_u = max(0, int(m["online_users"] or 0))
            idle_u = max(0, int(m["idle_users"] or 0))
            active_cad_u = max(0, int(m["active_cad_users"] or 0))
            queued_cad_u = max(0, int(m["queued_cad_users"] or 0))
            running_j = max(0, int(m["running_jobs"] or 0))
            queued_j = max(0, int(m["queued_jobs"] or 0))
            cpu_p = float(m["cpu_percent"]) if m["cpu_percent"] is not None else None
            mem_p = float(m["memory_percent"]) if m["memory_percent"] is not None else None
            disk_gb = float(m["disk_free_gb"]) if m["disk_free_gb"] is not None else None
            maint = bool(m["maintenance_mode"])

            if online_u > peak_online_users:
                peak_online_users = online_u
                peak_online_at = ts_iso
            if active_cad_u > peak_active_cad_users:
                peak_active_cad_users = active_cad_u
                peak_active_cad_at = ts_iso
            if queued_cad_u > peak_queued_cad_users:
                peak_queued_cad_users = queued_cad_u
                peak_queued_cad_at = ts_iso
            if running_j > peak_running_jobs:
                peak_running_jobs = running_j
                peak_running_jobs_at = ts_iso
            if cpu_p is not None and (peak_cpu_percent is None or cpu_p > peak_cpu_percent):
                peak_cpu_percent = round(cpu_p, 2)
                peak_cpu_at = ts_iso
            if mem_p is not None and (peak_memory_percent is None or mem_p > peak_memory_percent):
                peak_memory_percent = round(mem_p, 2)
                peak_memory_at = ts_iso

            local_hour = ts.astimezone(local_tz).hour
            hs = hourly_snap[local_hour]
            hs["online_sum"] += online_u
            hs["sample_count"] += 1
            if online_u > hs["max_online_users"]:
                hs["max_online_users"] = online_u
            if active_cad_u > hs["max_active_cad_users"]:
                hs["max_active_cad_users"] = active_cad_u

            bucket_epoch = int(ts.timestamp() // bucket_sec) * bucket_sec
            b = buckets.get(bucket_epoch)
            if b is None:
                b = {
                    "online_vals": [],
                    "idle_vals": [],
                    "active_cad_max": 0,
                    "queued_cad_max": 0,
                    "running_jobs_max": 0,
                    "queued_jobs_max": 0,
                    "cpu_vals": [],
                    "mem_vals": [],
                    "disk_vals": [],
                    "maintenance_active": False,
                }
                buckets[bucket_epoch] = b
            b["online_vals"].append(online_u)
            b["idle_vals"].append(idle_u)
            if active_cad_u > b["active_cad_max"]:
                b["active_cad_max"] = active_cad_u
            if queued_cad_u > b["queued_cad_max"]:
                b["queued_cad_max"] = queued_cad_u
            if running_j > b["running_jobs_max"]:
                b["running_jobs_max"] = running_j
            if queued_j > b["queued_jobs_max"]:
                b["queued_jobs_max"] = queued_j
            if cpu_p is not None:
                b["cpu_vals"].append(cpu_p)
            if mem_p is not None:
                b["mem_vals"].append(mem_p)
            if disk_gb is not None:
                b["disk_vals"].append(disk_gb)
            if maint:
                b["maintenance_active"] = True

        series: List[Dict[str, Any]] = []
        for bucket_epoch in sorted(buckets):
            b = buckets[bucket_epoch]
            n = len(b["online_vals"])
            series.append({
                "at": datetime.fromtimestamp(bucket_epoch, tz=UTC).isoformat(),
                "sample_count": n,
                "online_max": max(b["online_vals"]),
                "online_avg": round(sum(b["online_vals"]) / n, 2),
                "idle_avg": round(sum(b["idle_vals"]) / n, 2),
                "active_cad_max": b["active_cad_max"],
                "queued_cad_max": b["queued_cad_max"],
                "running_jobs_max": b["running_jobs_max"],
                "queued_jobs_max": b["queued_jobs_max"],
                "cpu_avg": round(sum(b["cpu_vals"]) / len(b["cpu_vals"]), 2) if b["cpu_vals"] else None,
                "cpu_max": round(max(b["cpu_vals"]), 2) if b["cpu_vals"] else None,
                "memory_avg": round(sum(b["mem_vals"]) / len(b["mem_vals"]), 2) if b["mem_vals"] else None,
                "memory_max": round(max(b["mem_vals"]), 2) if b["mem_vals"] else None,
                "disk_free_gb_min": round(min(b["disk_vals"]), 2) if b["disk_vals"] else None,
                "maintenance_active": b["maintenance_active"],
            })

        peaks = {
            "peak_online_users": peak_online_users,
            "peak_online_at": peak_online_at,
            "peak_active_cad_users": peak_active_cad_users,
            "peak_active_cad_at": peak_active_cad_at,
            "peak_queued_cad_users": peak_queued_cad_users,
            "peak_queued_cad_at": peak_queued_cad_at,
            "peak_running_jobs": peak_running_jobs,
            "peak_running_jobs_at": peak_running_jobs_at,
            "peak_cpu_percent": peak_cpu_percent,
            "peak_cpu_at": peak_cpu_at,
            "peak_memory_percent": peak_memory_percent,
            "peak_memory_at": peak_memory_at,
            "sample_count": sample_count,
            "oldest_sample_at": oldest_sample_at,
            "newest_sample_at": newest_sample_at,
        }

        # 2. Aggregate historical CAD & user activity directly from audit_events
        audit_stmt = (
            select(
                audit_events.c.actor_user_id,
                audit_events.c.action,
                audit_events.c.details_json,
                audit_events.c.created_at,
                users.c.display_name.label("actor_display_name"),
                users.c.email.label("actor_email"),
            )
            .select_from(
                audit_events.outerjoin(users, audit_events.c.actor_user_id == users.c.id)
            )
            .where(audit_events.c.created_at >= cutoff)
            .order_by(audit_events.c.created_at.asc())
            .limit(100_000)
        )
        with self.engine.connect() as conn:
            audit_rows = conn.execute(audit_stmt).all()

        # Pre-seed continuous calendar date buckets in local timezone
        daily_map: Dict[str, Dict[str, Any]] = {}
        cur_date = cutoff_local.date()
        end_date = now_local.date()
        while cur_date <= end_date:
            key = cur_date.isoformat()
            daily_map[key] = {
                "date": key,
                "renders": 0,
                "analyses": 0,
                "uploads": 0,
                "errors": 0,
                "_users": set(),
            }
            cur_date += timedelta(days=1)

        parsed_events: List[Dict[str, Any]] = []
        days_with_render_telemetry: set[str] = set()
        days_with_analyse_telemetry: set[str] = set()

        for row in audit_rows:
            m = row._mapping
            created_utc = _ensure_utc(m["created_at"])
            if created_utc is None or created_utc < cutoff:
                continue
            local_dt = created_utc.astimezone(local_tz)
            day_key = local_dt.date().isoformat()
            action = str(m["action"] or "").strip()
            details = _load_json(m["details_json"], {})
            if not isinstance(details, dict):
                details = {}

            if action in {"V3_RENDER_COMPLETED", "V3_RENDER_FAILED"}:
                days_with_render_telemetry.add(day_key)
            if action in {"V3_ANALYSE_COMPLETED", "V3_ANALYSE_FAILED"}:
                days_with_analyse_telemetry.add(day_key)

            parsed_events.append({
                "actor_user_id": str(m["actor_user_id"] or "").strip() or None,
                "actor_display_name": str(m["actor_display_name"] or "").strip(),
                "actor_email": str(m["actor_email"] or "").strip(),
                "action": action,
                "details": details,
                "day_key": day_key,
                "local_hour": local_dt.hour,
            })

        other_cad_success_actions = {
            "V3_APPLY_COMPANY_COMPLETED",
            "V3_REFERENCE_SAVED",
            "V3_SAVE_REFERENCE_DB",
            "V3_TOLERANCE_RECOMMENDED",
            "V3_FACES_MEASURED",
            "MODEL_DIFF_COMPARED",
            "model_diff.complete",
            "BOM_EXPORTED",
            "ANNOTATION_ARTIFACT_CREATED",
        }
        explicit_cad_error_actions = {
            "V3_RENDER_FAILED",
            "V3_ANALYSE_FAILED",
            "V3_APPLY_COMPANY_FAILED",
        }
        ignored_auth_error_actions = {
            "AUTH_REJECTED",
            "ACCESS_DENIED",
            "LOGIN_FAILED",
            "LOGOUT_FAILED",
            "PASSWORD_CHANGE_FAILED",
        }

        active_users_all: set[str] = set()
        total_v3_renders = 0
        total_v3_analyses = 0
        total_uploads = 0
        total_other_cad_success = 0
        total_errors = 0
        watchdog_releases = 0
        user_stats: Dict[str, Dict[str, Any]] = {}

        def _ensure_user_stat(ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            uid = ev["actor_user_id"]
            if not uid:
                return None
            stat = user_stats.get(uid)
            if stat is None:
                req = ev["details"].get("request") if isinstance(ev["details"].get("request"), dict) else {}
                email = ev["actor_email"] or str(req.get("actor_email") or "").strip()
                display_name = (
                    ev["actor_display_name"]
                    or str(req.get("actor_display_name") or "").strip()
                    or email
                    or uid
                )
                stat = {
                    "user_id": uid,
                    "display_name": display_name,
                    "email": email,
                    "cad_ops": 0,
                    "renders": 0,
                    "errors": 0,
                }
                user_stats[uid] = stat
            return stat

        for ev in parsed_events:
            action = ev["action"]
            details = ev["details"]
            day_key = ev["day_key"]
            local_hour = ev["local_hour"]
            uid = ev["actor_user_id"]

            if day_key not in daily_map:
                daily_map[day_key] = {
                    "date": day_key,
                    "renders": 0,
                    "analyses": 0,
                    "uploads": 0,
                    "errors": 0,
                    "_users": set(),
                }
            drec = daily_map[day_key]

            if uid and action != "SESSION_EXPIRED":
                active_users_all.add(uid)
                drec["_users"].add(uid)

            status_code = details.get("status_code")
            raw_status = str(details.get("status") or "").strip().lower()
            raw_result = str(details.get("result") or "").strip().upper()
            is_http_5xx = isinstance(status_code, (int, float)) and int(status_code) >= 500
            is_http_4xx_plus = isinstance(status_code, (int, float)) and int(status_code) >= 400
            is_watchdog = action == "CAD_JOB_WATCHDOG_RELEASED" or bool(details.get("watchdog_released"))

            if is_watchdog:
                watchdog_releases += 1
                if action == "CAD_JOB_WATCHDOG_RELEASED":
                    # Watchdog sweeps are counted distinctly (and usually paired with V3_*_FAILED)
                    continue

            if action == "V3_E2E_TIMING":
                # Client-side echo of server operations; do not double-count ops
                continue

            is_error = False
            if action in explicit_cad_error_actions:
                is_error = True
            elif action == "MODEL_UPLOAD" and (is_http_4xx_plus or raw_result == "FAILURE" or raw_status in {"failed", "error", "timeout"}):
                is_error = True
            elif action not in ignored_auth_error_actions and (
                is_http_5xx
                or raw_result == "FAILURE"
                or raw_status in {"failed", "error", "timeout"}
            ):
                is_error = True

            if is_error:
                total_errors += 1
                drec["errors"] += 1
                hourly_snap[local_hour]["cad_ops"] += 1
                ustat = _ensure_user_stat(ev)
                if ustat is not None:
                    ustat["errors"] += 1
                    ustat["cad_ops"] += 1
                continue

            # Classify successful CAD actions without double-counting SUBMITTED + COMPLETED
            if action == "V3_RENDER_COMPLETED" or (
                action == "V3_RENDER_SUBMITTED" and day_key not in days_with_render_telemetry
            ):
                total_v3_renders += 1
                drec["renders"] += 1
                hourly_snap[local_hour]["cad_ops"] += 1
                ustat = _ensure_user_stat(ev)
                if ustat is not None:
                    ustat["renders"] += 1
                    ustat["cad_ops"] += 1
            elif action == "V3_ANALYSE_COMPLETED" or (
                action == "V3_ANALYSIS_SUBMITTED" and day_key not in days_with_analyse_telemetry
            ):
                total_v3_analyses += 1
                drec["analyses"] += 1
                hourly_snap[local_hour]["cad_ops"] += 1
                ustat = _ensure_user_stat(ev)
                if ustat is not None:
                    ustat["cad_ops"] += 1
            elif action == "MODEL_UPLOAD":
                total_uploads += 1
                drec["uploads"] += 1
                hourly_snap[local_hour]["cad_ops"] += 1
                ustat = _ensure_user_stat(ev)
                if ustat is not None:
                    ustat["cad_ops"] += 1
            elif action in other_cad_success_actions:
                total_other_cad_success += 1
                hourly_snap[local_hour]["cad_ops"] += 1
                ustat = _ensure_user_stat(ev)
                if ustat is not None:
                    ustat["cad_ops"] += 1

        # Build 24-hour profile & busiest_hour
        hourly_profile: List[Dict[str, Any]] = []
        best_hour_idx: Optional[int] = None
        best_hour_score = (0, 0, 0, 0.0)
        for h in range(24):
            hs = hourly_snap[h]
            sc = hs["sample_count"]
            avg_on = round(hs["online_sum"] / sc, 2) if sc else 0.0
            entry = {
                "hour": h,
                "label": f"{h:02d}:00",
                "online_max": hs["max_online_users"],
                "online_avg": avg_on,
                "active_cad_max": hs["max_active_cad_users"],
                "avg_online_users": avg_on,
                "max_online_users": hs["max_online_users"],
                "max_active_cad_users": hs["max_active_cad_users"],
                "cad_ops": hs["cad_ops"],
                "sample_count": sc,
            }
            hourly_profile.append(entry)
            score = (hs["cad_ops"], hs["max_active_cad_users"], hs["max_online_users"], avg_on)
            if score > best_hour_score:
                best_hour_score = score
                best_hour_idx = h

        busiest_hour = (
            f"{best_hour_idx:02d}:00-{best_hour_idx + 1:02d}:00"
            if best_hour_idx is not None
            else None
        )

        success_ops = total_v3_renders + total_v3_analyses + total_uploads + total_other_cad_success
        total_ops = success_ops + total_errors
        success_rate_pct = round(100.0 * success_ops / total_ops, 2) if total_ops > 0 else 100.0

        usage_summary = {
            "unique_active_users": len(active_users_all),
            "total_v3_renders": total_v3_renders,
            "total_v3_analyses": total_v3_analyses,
            "total_uploads": total_uploads,
            "total_errors": total_errors,
            "watchdog_releases": watchdog_releases,
            "success_rate_pct": success_rate_pct,
        }

        daily_usage = [
            {
                "date": drec["date"],
                "renders": drec["renders"],
                "analyses": drec["analyses"],
                "uploads": drec["uploads"],
                "errors": drec["errors"],
                "unique_users": len(drec["_users"]),
            }
            for _, drec in sorted(daily_map.items())
        ]

        top_users = sorted(
            (
                u for u in user_stats.values()
                if u["cad_ops"] > 0 or u["renders"] > 0 or u["errors"] > 0
            ),
            key=lambda u: (-u["cad_ops"], -u["renders"], -u["errors"], u["email"], u["user_id"]),
        )[:8]

        return {
            "range": norm_range,
            "bucket_seconds": bucket_sec,
            "tz_offset_hours": int(tz_offset_hours),
            "generated_at": now.isoformat(),
            "cutoff_at": cutoff.isoformat(),
            "series": series,
            "peaks": peaks,
            "hourly_profile": hourly_profile,
            "busiest_hour": busiest_hour,
            "usage_summary": usage_summary,
            "daily_usage": daily_usage,
            "top_users": top_users,
        }
