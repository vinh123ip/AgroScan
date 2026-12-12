"""Workstation connection settings (D-028), persisted with QSettings.

Stored as an INI file in the user profile (``%APPDATA%/AgroScan/AgroScan.ini``
on Windows), so changing networks only needs a new IP on the Settings screen.
The database password is intentionally not stored in this phase.
"""

import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Optional, Union

from PySide6.QtCore import QSettings

from agroscan.models.user_models import AuthSession

UI_SCALE_OPTIONS: tuple[int, ...] = (90, 100, 110, 125)
THEME_OPTIONS: tuple[str, ...] = ("light", "dark")


def _read_dotenv_defaults() -> dict[str, str]:
    """Read optional .env defaults from the project root without external dependencies."""
    out: dict[str, str] = {}
    try:
        root = Path(__file__).resolve().parents[3]
        env_file = root / ".env"
        if env_file.is_file():
            for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    out[k] = v
    except OSError:
        pass
    for k, v in os.environ.items():
        if k.startswith("AGROSCAN_"):
            out[k] = v
    return out


def _env_default_settings() -> dict[str, object]:
    env = _read_dotenv_defaults()
    result: dict[str, object] = {}
    mapping = (
        ("AGROSCAN_DB_HOST", "db_host", str),
        ("AGROSCAN_DB_PORT", "db_port", int),
        ("AGROSCAN_DB_NAME", "db_name", str),
        ("AGROSCAN_DB_USER", "db_user", str),
        ("AGROSCAN_AI_URL", "ai_url", str),
        ("AGROSCAN_AI_TIMEOUT_S", "ai_timeout_s", int),
        ("AGROSCAN_AI_MODEL", "ai_model", str),
        ("AGROSCAN_STORAGE_PATH", "storage_path", str),
        ("AGROSCAN_STORAGE_BACKEND", "storage_backend", str),
        ("AGROSCAN_MINIO_ENDPOINT", "minio_endpoint", str),
        ("AGROSCAN_MINIO_BUCKET", "minio_bucket", str),
        ("AGROSCAN_MINIO_SECURE", "minio_secure", lambda s: _coerce_bool(s, False)),
        ("AGROSCAN_MINIO_REGION", "minio_region", str),
        ("AGROSCAN_STATION_NAME", "station_name", str),
        ("AGROSCAN_LANGUAGE", "language", str),
        ("AGROSCAN_UI_SCALE", "ui_scale", int),
        ("AGROSCAN_THEME", "theme", str),
    )
    for env_key, field_name, caster in mapping:
        raw = env.get(env_key, "").strip()
        if raw:
            try:
                result[field_name] = caster(raw)
            except ValueError:
                pass
    return result


@dataclass
class ConnectionSettings:
    db_host:      str = "127.0.0.1"
    db_port:      int = 5432
    db_name:      str = "agroscan"
    db_user:      str = "agroscan"
    ai_url:       str = "http://127.0.0.1:8000"
    ai_timeout_s: int = 10
    ai_model:     str = "auto"
    storage_path: str = r"\\SERVER_IP\AgroScan_Data"
    storage_backend: str = "local_smb"
    minio_endpoint: str = "127.0.0.1:9000"
    minio_bucket: str = "agroscan-evidence"
    minio_secure: bool = False
    minio_region: str = "us-east-1"
    camera_id:    str = ""            # Rỗng = camera mặc định của hệ thống
    station_name: str = "STATION-01"
    language:     str = "en"
    ui_scale:     int = 100
    theme:        str = "light"


@dataclass
class SessionState:
    """Non-sensitive workstation session metadata persisted in QSettings."""

    session_id:        str = ""
    username:          str = ""
    role:              str = ""
    station_name:      str = ""
    issued_at:         str = ""
    expires_at:        str = ""
    masked_token:      str = ""
    remember_username: bool = False
    last_username:     str = ""


def _coerce_bool(raw: object, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(raw, (int, float)):
        return bool(raw)
    return default


class AppSettings:
    """Đọc/ghi ``ConnectionSettings`` qua QSettings."""

    _GROUP = "connection"
    _SESSION_GROUP = "session"

    def __init__(self, store: Union[QSettings, Path, str, None] = None) -> None:
        if isinstance(store, (Path, str)):
            self._store = QSettings(str(store), QSettings.Format.IniFormat)
        elif store is not None:
            self._store = store
        else:
            self._store = QSettings(
                QSettings.Format.IniFormat, QSettings.Scope.UserScope, "AgroScan", "AgroScan"
            )

    @property
    def file_path(self) -> str:
        return self._store.fileName()

    def load(self) -> ConnectionSettings:
        defaults = ConnectionSettings()
        env_overrides = _env_default_settings()
        values = {}
        self._store.beginGroup(self._GROUP)
        for f in fields(ConnectionSettings):
            default = env_overrides.get(f.name, getattr(defaults, f.name))
            raw = self._store.value(f.name, default)
            field_default = getattr(defaults, f.name)
            try:
                if isinstance(field_default, bool):
                    values[f.name] = _coerce_bool(raw, bool(default))
                else:
                    values[f.name] = type(field_default)(raw)
            except (TypeError, ValueError):
                values[f.name] = default
        self._store.endGroup()
        backend = str(values.get("storage_backend", "local_smb")).strip().lower()
        values["storage_backend"] = "minio" if backend == "minio" else "local_smb"
        if values.get("ui_scale") not in UI_SCALE_OPTIONS:
            values["ui_scale"] = 100
        return ConnectionSettings(**values)

    def save(self, settings: ConnectionSettings) -> None:
        self._store.beginGroup(self._GROUP)
        for key, value in asdict(settings).items():
            self._store.setValue(key, value)
        self._store.endGroup()
        self._store.sync()

    def load_session_state(self) -> SessionState:
        """Load persisted session metadata and remembered username preference."""
        defaults = SessionState()
        values: dict[str, object] = {}
        self._store.beginGroup(self._SESSION_GROUP)
        for f in fields(SessionState):
            default = getattr(defaults, f.name)
            raw = self._store.value(f.name, default)
            if isinstance(default, bool):
                values[f.name] = _coerce_bool(raw, default)
            else:
                values[f.name] = str(raw) if raw is not None else default
        self._store.endGroup()
        return SessionState(**values)  # type: ignore[arg-type]

    def save_session_state(
        self,
        session: AuthSession,
        remember_username: Optional[bool] = None,
    ) -> SessionState:
        """Persist non-sensitive metadata for ``session`` (never raw password/secret)."""
        prior = self.load_session_state()
        remember = prior.remember_username if remember_username is None else remember_username
        state = SessionState(
            session_id=session.session_id,
            username=session.user.username,
            role=session.user.role.value,
            station_name=session.station_name,
            issued_at=session.issued_at.isoformat(timespec="seconds"),
            expires_at=session.expires_at.isoformat(timespec="seconds"),
            masked_token=session.masked_token,
            remember_username=remember,
            last_username=session.user.username if remember else "",
        )
        self._write_session_state(state)
        return state

    def clear_session_state(self) -> SessionState:
        """Clear active session fields on logout while preserving remember-username preference."""
        prior = self.load_session_state()
        cleared = SessionState(
            remember_username=prior.remember_username,
            last_username=prior.last_username if prior.remember_username else "",
        )
        self._write_session_state(cleared)
        return cleared

    def _write_session_state(self, state: SessionState) -> None:
        self._store.beginGroup(self._SESSION_GROUP)
        for key, value in asdict(state).items():
            self._store.setValue(key, value)
        self._store.endGroup()
        self._store.sync()
