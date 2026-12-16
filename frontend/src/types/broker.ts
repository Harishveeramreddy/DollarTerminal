export interface BrokerListItem {
  name: string;
  display_name: string;
  supported_exchanges: string[];
  is_configured: boolean;
  is_active: boolean;
  oauth_type: string;
  auto_login_enabled?: boolean;
}

export interface BrokerConfigData {
  broker: string;
  api_key: string;
  api_secret: string;
  redirect_url: string;
  client_id?: string;
  // Upstox auto-login (write-only; never returned by the API).
  pin?: string;
  totp_secret?: string;
  auto_login_enabled?: boolean;
  clear_pin?: boolean;
  clear_totp_secret?: boolean;
}

export interface BrokerCredentialsResponse {
  broker_name: string;
  api_key_masked: string;
  api_secret_masked: string;
  redirect_url: string;
  is_active: boolean;
  client_id?: string | null;
  auto_login_enabled: boolean;
  has_pin: boolean;
  has_totp_secret: boolean;
}

export interface BrokerConfigResponse {
  status: string;
  message: string;
}

export interface BrokerRedirectResponse {
  url: string;
  kind?: "internal" | "external";
}

export interface AngelLoginPayload {
  clientcode: string;
  broker_pin: string;
  totp_code: string;
}
