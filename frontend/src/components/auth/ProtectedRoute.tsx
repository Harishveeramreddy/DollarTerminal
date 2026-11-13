import { Navigate } from "react-router-dom";
import type { ReactNode } from "react";
import { useAuth } from "@/contexts/AuthContext";
import { canManageStrategies, isPlatformAdmin } from "@/lib/admin";

interface ProtectedRouteProps {
  children: ReactNode;
  requiresBroker?: boolean;
  requiresPlatformAdmin?: boolean;
  requiresStrategyManage?: boolean;
}

export function ProtectedRoute({
  children,
  requiresBroker = false,
  requiresPlatformAdmin = false,
  requiresStrategyManage = false,
}: ProtectedRouteProps) {
  const { user, loading } = useAuth();

  if (loading) {
    return (
      <div className="flex h-screen w-full items-center justify-center">
        <div className="flex flex-col items-center gap-4">
          <div className="h-8 w-8 animate-spin rounded-full border-4 border-muted border-t-primary" />
          <p className="text-sm text-muted-foreground">Loading...</p>
        </div>
      </div>
    );
  }

  if (!user) {
    return <Navigate to="/login" replace />;
  }

  if (requiresBroker && !user.broker_authenticated) {
    return <Navigate to="/broker/select" replace />;
  }

  if (requiresPlatformAdmin && !isPlatformAdmin(user)) {
    return <Navigate to="/dashboard" replace />;
  }

  if (requiresStrategyManage && !canManageStrategies(user)) {
    return <Navigate to="/strategy" replace />;
  }

  return <>{children}</>;
}
