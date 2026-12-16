from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, ForeignKey, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB

from backend.database import Base


class BrokerConfig(Base):
    __tablename__ = "broker_configs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    broker_name = Column(String(50), nullable=False)
    api_key = Column(Text, nullable=False)  # Fernet encrypted
    api_secret = Column(Text, nullable=False)  # Fernet encrypted
    redirect_url = Column(String(500), nullable=False)
    is_active = Column(Boolean, default=False, index=True)
    # Per-user Upstox TOTP auto-login (multi-user: each user opts in and
    # supplies their own credentials in Broker Configuration). PIN, TOTP
    # secret and optional static-IP proxy URL are Fernet-encrypted exactly
    # like api_key/api_secret and are never returned by the API.
    auto_login_enabled = Column(Boolean, default=False, server_default="false", index=True)
    encrypted_pin = Column(Text, nullable=True)
    encrypted_totp_secret = Column(Text, nullable=True)
    encrypted_proxy_url = Column(Text, nullable=True)
    extra_config = Column(JSONB, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", "broker_name", name="uq_broker_config_user_broker"),
    )
