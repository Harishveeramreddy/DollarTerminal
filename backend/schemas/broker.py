from typing import Optional

from pydantic import BaseModel, Field


class BrokerConfigCreate(BaseModel):
    broker_name: str
    api_key: str = ""
    api_secret: str = ""
    redirect_url: str = ""
    client_id: Optional[str] = None
    # Upstox-only, write-only auto-login fields. Empty/None on update means
    # "keep existing"; use the clear_* flags to remove a stored value.
    # These are never echoed back in any response.
    pin: Optional[str] = Field(default=None, repr=False)
    totp_secret: Optional[str] = Field(default=None, repr=False)
    proxy_url: Optional[str] = Field(default=None, repr=False)
    auto_login_enabled: Optional[bool] = None
    clear_pin: bool = False
    clear_totp_secret: bool = False
    clear_proxy_url: bool = False


class BrokerConfigResponse(BaseModel):
    broker_name: str
    api_key_masked: str
    api_secret_masked: str
    redirect_url: str
    is_active: bool
    client_id: Optional[str] = None
    # Auto-login status only — never the PIN/TOTP secret/proxy credentials.
    auto_login_enabled: bool = False
    has_pin: bool = False
    has_totp_secret: bool = False
    has_proxy_url: bool = False


class BrokerListItem(BaseModel):
    name: str
    display_name: str
    supported_exchanges: list[str]
    is_configured: bool = False
    is_active: bool = False
    oauth_type: str = ""
    auto_login_enabled: bool = False


class AngelLoginPayload(BaseModel):
    clientcode: str
    broker_pin: str
    totp_code: str
