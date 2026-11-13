import type { UserInfo } from "@/types/auth";

export const ADMIN_USERNAME = "harish";

export function isPlatformAdmin(user: UserInfo | null | undefined): boolean {
  return (user?.username || "").trim().toLowerCase() === ADMIN_USERNAME;
}

export function canManageStrategies(user: UserInfo | null | undefined): boolean {
  if (isPlatformAdmin(user)) return true;
  return Boolean(user?.can_manage_strategies);
}
