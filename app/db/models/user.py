from sqlalchemy import Column, String
from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.models.base import Base

class User(Base):
    __tablename__ = "users"
    username = Column(String, nullable=True)
    preferred_os: Mapped[str] = mapped_column(String(32), default="android", nullable=False)

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    vless_uuid: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sub_end_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    traffic_total_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    traffic_last_live_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    # Тот, кто пригласил этого пользователя
    referrer_telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)

    # Per-device credentials: [{'uuid': ..., 'label': ...}] (the primary user.vless_uuid is device #1).
    extra_devices: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    # Per-user category switches: {'ads_blocked': bool, 'torrents_blocked': bool, 'ai_proxy': bool}.
    route_prefs: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # uuid -> hashed client fingerprint bound on first subscription activation.
    device_bindings: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    device_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    payments: Mapped[list["Payment"]] = relationship(back_populates="user")
