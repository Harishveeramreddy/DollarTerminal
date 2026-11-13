import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { toast } from "sonner";
import { cn } from "@/lib/utils";
import {
  deleteAdminUser,
  getAdminSettings,
  getUserAnalytics,
  listAdminUsers,
  setStrategyManageAllowed,
  setUserActive,
  setUserPassword,
  type AdminUserRow,
  type UserAnalytics,
} from "@/api/admin";

const INR = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 2,
});

function formatIst(iso: string | null): string {
  if (!iso) return "—";
  try {
    return (
      new Date(iso).toLocaleString("en-IN", {
        day: "2-digit",
        month: "short",
        year: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
        timeZone: "Asia/Kolkata",
      }) + " IST"
    );
  } catch {
    return iso;
  }
}

function pnlClass(value: number): string {
  if (value > 0) return "text-emerald-600 dark:text-emerald-400";
  if (value < 0) return "text-rose-600 dark:text-rose-400";
  return "text-muted-foreground";
}

export default function AdminPanel() {
  const queryClient = useQueryClient();
  const [query, setQuery] = useState("");
  const [passwordUser, setPasswordUser] = useState<AdminUserRow | null>(null);
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [deleteUser, setDeleteUser] = useState<AdminUserRow | null>(null);
  const [analyticsUser, setAnalyticsUser] = useState<AdminUserRow | null>(null);

  const { data: settings } = useQuery({
    queryKey: ["admin", "settings"],
    queryFn: getAdminSettings,
  });

  const { data: users = [], isLoading } = useQuery({
    queryKey: ["admin", "users"],
    queryFn: listAdminUsers,
  });

  const { data: analytics, isLoading: analyticsLoading } = useQuery({
    queryKey: ["admin", "analytics", analyticsUser?.id],
    queryFn: () => getUserAnalytics(analyticsUser!.id),
    enabled: analyticsUser != null,
  });

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return users;
    return users.filter(
      (u) =>
        u.username.toLowerCase().includes(q) ||
        u.email.toLowerCase().includes(q),
    );
  }, [users, query]);

  const activeCount = users.filter((u) => u.is_active).length;

  const toggleManage = useMutation({
    mutationFn: (allowed: boolean) => setStrategyManageAllowed(allowed),
    onSuccess: (data) => {
      queryClient.setQueryData(["admin", "settings"], (prev: unknown) => ({
        ...(typeof prev === "object" && prev ? prev : {}),
        strategy_manage_allowed: data.strategy_manage_allowed,
      }));
      queryClient.invalidateQueries({ queryKey: ["auth", "me"] });
      toast.success(
        data.strategy_manage_allowed
          ? "Other users can add, edit, delete, and see Logs / Setup"
          : "Strategy add, edit, delete, Logs, and Setup are hidden for other users",
      );
    },
    onError: () => toast.error("Could not update the strategy visibility toggle"),
  });

  const toggleActive = useMutation({
    mutationFn: ({ id, is_active }: { id: number; is_active: boolean }) =>
      setUserActive(id, is_active),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "users"] });
      toast.success("Account status updated");
    },
    onError: (err: unknown) => {
      toast.error(
        (err as { response?: { data?: { detail?: string } } }).response?.data
          ?.detail ?? "Could not update account",
      );
    },
  });

  const passwordMutation = useMutation({
    mutationFn: () => setUserPassword(passwordUser!.id, password),
    onSuccess: () => {
      toast.success(`Password updated for ${passwordUser?.username}`);
      setPasswordUser(null);
      setPassword("");
      setConfirmPassword("");
    },
    onError: (err: unknown) => {
      toast.error(
        (err as { response?: { data?: { detail?: string } } }).response?.data
          ?.detail ?? "Could not update password",
      );
    },
  });

  const deleteMutation = useMutation({
    mutationFn: () => deleteAdminUser(deleteUser!.id),
    onSuccess: () => {
      toast.success(`Deleted ${deleteUser?.username}`);
      queryClient.invalidateQueries({ queryKey: ["admin", "users"] });
      setDeleteUser(null);
    },
    onError: (err: unknown) => {
      toast.error(
        (err as { response?: { data?: { detail?: string } } }).response?.data
          ?.detail ?? "Could not delete user",
      );
    },
  });

  const strategyManageOn = settings?.strategy_manage_allowed ?? true;

  return (
    <div className="mx-auto max-w-6xl space-y-6">
      <div className="flex flex-col gap-1">
        <p className="text-[11px] font-semibold uppercase tracking-[0.16em] text-muted-foreground">
          Restricted
        </p>
        <h1 className="text-2xl font-bold tracking-tight">Admin Panel</h1>
        <p className="max-w-2xl text-sm text-muted-foreground">
          Visible only to harish. Manage accounts, reset passwords, and control
          whether other users can add, edit, or delete strategies.
        </p>
      </div>

      <div className="grid gap-4 sm:grid-cols-3">
        <Card className="border-border/80">
          <CardHeader className="pb-2">
            <CardDescription>Accounts</CardDescription>
            <CardTitle className="text-3xl tabular-nums">{users.length}</CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            {activeCount} active · {users.length - activeCount} inactive
          </CardContent>
        </Card>
        <Card className="border-border/80">
          <CardHeader className="pb-2">
            <CardDescription>Strategies</CardDescription>
            <CardTitle className="text-3xl tabular-nums">
              {users.reduce((sum, u) => sum + u.strategy_count, 0)}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            {users.reduce((sum, u) => sum + u.running_count, 0)} running now
          </CardContent>
        </Card>
        <Card className="border-border/80 sm:col-span-1">
          <CardHeader className="flex flex-row items-start justify-between gap-3 pb-2">
            <div>
              <CardDescription>Strategy tools for others</CardDescription>
              <CardTitle className="mt-1 text-lg">
                {strategyManageOn ? "Visible" : "Hidden"}
              </CardTitle>
            </div>
            <Switch
              checked={strategyManageOn}
              disabled={toggleManage.isPending}
              onCheckedChange={(checked) => toggleManage.mutate(checked)}
            />
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            Hide Add, Edit, Delete, Logs, and Setup for every account except
            harish.
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
          <div>
            <CardTitle>Users</CardTitle>
            <CardDescription>
              Toggle access, reset passwords, inspect analytics, or remove an
              account. The harish account cannot be changed from here.
            </CardDescription>
          </div>
          <Input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search username or email"
            className="sm:max-w-xs"
          />
        </CardHeader>
        <CardContent>
          {isLoading ? (
            <p className="py-10 text-center text-sm text-muted-foreground">Loading users…</p>
          ) : filtered.length === 0 ? (
            <p className="py-10 text-center text-sm text-muted-foreground">No users match.</p>
          ) : (
            <div className="overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>User</TableHead>
                    <TableHead>Status</TableHead>
                    <TableHead className="text-right">Strategies</TableHead>
                    <TableHead>Last login</TableHead>
                    <TableHead className="text-right">Actions</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {filtered.map((user) => (
                    <TableRow key={user.id}>
                      <TableCell>
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-semibold">{user.username}</span>
                            {user.is_platform_admin && (
                              <Badge>Admin</Badge>
                            )}
                          </div>
                          <p className="truncate text-xs text-muted-foreground">
                            {user.email}
                          </p>
                        </div>
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-2">
                          <Switch
                            checked={user.is_active}
                            disabled={user.is_platform_admin || toggleActive.isPending}
                            onCheckedChange={(checked) =>
                              toggleActive.mutate({ id: user.id, is_active: checked })
                            }
                          />
                          <span
                            className={cn(
                              "text-xs font-medium",
                              user.is_active ? "text-emerald-600" : "text-muted-foreground",
                            )}
                          >
                            {user.is_active ? "Active" : "Inactive"}
                          </span>
                        </div>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {user.strategy_count}
                        {user.running_count > 0 && (
                          <span className="ml-1 text-xs text-muted-foreground">
                            ({user.running_count} live)
                          </span>
                        )}
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                        {formatIst(user.last_login_at)}
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-wrap justify-end gap-2">
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => setAnalyticsUser(user)}
                          >
                            Analytics
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={user.is_platform_admin}
                            onClick={() => {
                              setPassword("");
                              setConfirmPassword("");
                              setPasswordUser(user);
                            }}
                          >
                            Password
                          </Button>
                          <Button
                            size="sm"
                            variant="destructive"
                            disabled={user.is_platform_admin}
                            onClick={() => setDeleteUser(user)}
                          >
                            Delete
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </CardContent>
      </Card>

      <Dialog
        open={passwordUser != null}
        onOpenChange={(open) => {
          if (!open) setPasswordUser(null);
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>Update password</DialogTitle>
            <DialogDescription>
              Set a new password for {passwordUser?.username}. Their other
              sessions will be signed out.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label htmlFor="admin-new-password">New password</Label>
              <Input
                id="admin-new-password"
                type="password"
                autoComplete="new-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="admin-confirm-password">Confirm password</Label>
              <Input
                id="admin-confirm-password"
                type="password"
                autoComplete="new-password"
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setPasswordUser(null)}>
              Cancel
            </Button>
            <Button
              disabled={
                password.length < 8 ||
                password !== confirmPassword ||
                passwordMutation.isPending
              }
              onClick={() => passwordMutation.mutate()}
            >
              {passwordMutation.isPending ? "Saving…" : "Save password"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={analyticsUser != null}
        onOpenChange={(open) => {
          if (!open) setAnalyticsUser(null);
        }}
      >
        <DialogContent className="sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>{analyticsUser?.username} · analytics</DialogTitle>
            <DialogDescription>
              Strategy activity, P&amp;L, and login history for this account.
            </DialogDescription>
          </DialogHeader>
          {analyticsLoading || !analytics ? (
            <p className="py-8 text-center text-sm text-muted-foreground">Loading…</p>
          ) : (
            <AnalyticsBody analytics={analytics} />
          )}
        </DialogContent>
      </Dialog>

      <ConfirmDialog
        open={deleteUser != null}
        onOpenChange={(open) => !open && setDeleteUser(null)}
        title={`Delete ${deleteUser?.username}?`}
        description="This removes the account, sessions, broker links, and their strategies. This cannot be undone."
        confirmLabel="Delete user"
        variant="destructive"
        loading={deleteMutation.isPending}
        onConfirm={() => deleteMutation.mutate()}
      />
    </div>
  );
}

function AnalyticsBody({ analytics }: { analytics: UserAnalytics }) {
  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-4">
        <Stat label="Strategies" value={String(analytics.strategy_count)} />
        <Stat label="Runs" value={String(analytics.run_count)} />
        <Stat label="Orders" value={String(analytics.order_count)} />
        <Stat
          label="Realized P&L"
          value={INR.format(analytics.realized_pnl)}
          className={pnlClass(analytics.realized_pnl)}
        />
      </div>
      <div className="grid gap-3 text-sm sm:grid-cols-2">
        <p className="text-muted-foreground">
          Last login{" "}
          <span className="font-medium text-foreground">
            {formatIst(analytics.last_login_at)}
          </span>
        </p>
        <p className="text-muted-foreground">
          Last seen{" "}
          <span className="font-medium text-foreground">
            {formatIst(analytics.last_seen_at)}
          </span>
        </p>
        <p className="text-muted-foreground">
          Successful logins{" "}
          <span className="font-medium text-foreground">
            {analytics.login_success_count}
          </span>
        </p>
        <p className="text-muted-foreground">
          Failed logins{" "}
          <span className="font-medium text-foreground">
            {analytics.login_failed_count}
          </span>
        </p>
      </div>
      <div className="overflow-x-auto rounded-lg border">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Strategy</TableHead>
              <TableHead>Status</TableHead>
              <TableHead>Underlying</TableHead>
              <TableHead>Updated</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {analytics.strategies.length === 0 ? (
              <TableRow>
                <TableCell colSpan={4} className="text-center text-muted-foreground">
                  No strategies
                </TableCell>
              </TableRow>
            ) : (
              analytics.strategies.map((s) => (
                <TableRow key={s.id}>
                  <TableCell className="font-medium">{s.name}</TableCell>
                  <TableCell>
                    <Badge variant="outline">{s.status}</Badge>
                  </TableCell>
                  <TableCell>{s.underlying}</TableCell>
                  <TableCell className="text-xs text-muted-foreground">
                    {formatIst(s.updated_at)}
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </div>
    </div>
  );
}

function Stat({
  label,
  value,
  className,
}: {
  label: string;
  value: string;
  className?: string;
}) {
  return (
    <div className="rounded-xl border bg-muted/30 p-3">
      <p className="text-[11px] font-medium uppercase tracking-[0.12em] text-muted-foreground">
        {label}
      </p>
      <p className={cn("mt-1 text-lg font-semibold tabular-nums", className)}>{value}</p>
    </div>
  );
}
