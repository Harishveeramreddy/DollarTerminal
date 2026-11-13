import api from "@/config/api";

export interface AdminUserRow {
  id: number;
  username: string;
  email: string;
  is_admin: boolean;
  is_platform_admin: boolean;
  is_active: boolean;
  created_at: string | null;
  strategy_count: number;
  running_count: number;
  active_sessions: number;
  last_login_at: string | null;
}

export interface AdminSettings {
  strategy_manage_allowed: boolean;
  admin_username: string;
}

export interface UserAnalytics {
  user: {
    id: number;
    username: string;
    email: string;
    is_active: boolean;
    created_at: string | null;
  };
  generated_at: string;
  strategy_count: number;
  running_count: number;
  run_count: number;
  order_count: number;
  realized_pnl: number;
  login_success_count: number;
  login_failed_count: number;
  last_login_at: string | null;
  last_seen_at: string | null;
  strategies: Array<{
    id: number;
    name: string;
    status: string;
    kind: string;
    underlying: string;
    live_enabled: boolean;
    updated_at: string | null;
  }>;
}

export async function getAdminSettings(): Promise<AdminSettings> {
  const response = await api.get<AdminSettings>("/web/admin/settings");
  return response.data;
}

export async function setStrategyManageAllowed(allowed: boolean): Promise<AdminSettings> {
  const response = await api.put<{ strategy_manage_allowed: boolean }>(
    "/web/admin/settings/strategy-manage",
    { allowed },
  );
  return {
    strategy_manage_allowed: response.data.strategy_manage_allowed,
    admin_username: "harish",
  };
}

export async function listAdminUsers(): Promise<AdminUserRow[]> {
  const response = await api.get<{ users: AdminUserRow[] }>("/web/admin/users");
  return response.data.users;
}

export async function setUserActive(userId: number, isActive: boolean): Promise<void> {
  await api.patch(`/web/admin/users/${userId}/active`, { is_active: isActive });
}

export async function setUserPassword(userId: number, password: string): Promise<void> {
  await api.put(`/web/admin/users/${userId}/password`, { password });
}

export async function deleteAdminUser(userId: number): Promise<void> {
  await api.delete(`/web/admin/users/${userId}`);
}

export async function getUserAnalytics(userId: number): Promise<UserAnalytics> {
  const response = await api.get<UserAnalytics>(`/web/admin/users/${userId}/analytics`);
  return response.data;
}
