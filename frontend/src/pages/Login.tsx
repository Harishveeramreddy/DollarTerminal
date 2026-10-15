import { useState, useEffect } from "react";
import type { FormEvent } from "react";
import { useNavigate, useLocation, Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from "@/components/ui/card";
import { useAuth } from "@/contexts/AuthContext";
import { checkSetup } from "@/api/auth";

export default function Login() {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [needsSetup, setNeedsSetup] = useState(false);
  const { login, user } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const justRegistered = Boolean(
    (location.state as { registered?: boolean } | null)?.registered,
  );

  useEffect(() => {
    if (user && !justRegistered) {
      navigate(user.broker_authenticated ? "/dashboard" : "/broker/select");
    }
  }, [user, justRegistered, navigate]);

  useEffect(() => {
    checkSetup()
      .then((res) => setNeedsSetup(res.needs_setup))
      .catch(() => {});
  }, []);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError("");
    setSubmitting(true);

    try {
      const userInfo = await login({ username, password });
      if (userInfo.broker_authenticated) {
        navigate("/dashboard");
      } else {
        navigate("/broker/select");
      }
    } catch (err: unknown) {
      const axiosErr = err as { response?: { data?: { detail?: string } } };
      setError(axiosErr.response?.data?.detail ?? "Login failed. Please try again.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <main className="relative isolate flex min-h-screen items-center justify-center overflow-hidden bg-[#07111f] px-4 py-8 text-slate-900">
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_58%_48%_at_50%_23%,rgba(40,68,197,0.52),transparent_72%),radial-gradient(ellipse_70%_55%_at_50%_100%,rgba(16,35,68,0.28),transparent_75%)]"
      />
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0 opacity-35 [background-image:linear-gradient(rgba(80,113,188,0.035)_1px,transparent_1px),linear-gradient(90deg,rgba(80,113,188,0.035)_1px,transparent_1px)] [background-size:72px_72px] [mask-image:linear-gradient(to_bottom,black,transparent_82%)]"
      />

      <Card className="relative z-10 w-full max-w-[510px] rounded-2xl border border-white/50 bg-[#f1f1f3] px-5 py-6 shadow-[0_18px_60px_rgba(0,0,0,0.2)] sm:px-6 sm:py-7">
        <CardHeader className="space-y-1.5 p-0 text-center">
          <CardTitle className="text-[25px] font-extrabold tracking-[-0.045em] text-[#121214]">
            Dollar&apos;s Terminal
          </CardTitle>
          <CardDescription className="text-[15px] font-medium text-slate-500">
            Level-2 Security Required
          </CardDescription>
        </CardHeader>
        <CardContent className="p-0 pt-5">
          <form onSubmit={handleSubmit} className="space-y-4">
            {justRegistered && !error && (
              <div className="rounded-md bg-emerald-100 p-3 text-sm text-emerald-800">
                Account created. Sign in with your new username.
              </div>
            )}

            {error && (
              <div className="rounded-md bg-red-100 p-3 text-sm text-red-700">
                {error}
              </div>
            )}

            <div className="space-y-2">
              <Label className="text-[15px] font-bold text-[#202024]" htmlFor="username">
                Username
              </Label>
              <Input
                id="username"
                type="text"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="Enter your username"
                required
                autoComplete="username"
                className="h-11 rounded-xl border-slate-300 bg-white px-3 text-[15px] text-slate-800 shadow-none placeholder:text-slate-400 focus-visible:border-slate-400 focus-visible:ring-slate-300"
              />
            </div>

            <div className="space-y-2">
              <Label className="text-[15px] font-bold text-[#202024]" htmlFor="password">
                Password
              </Label>
              <Input
                id="password"
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Enter your password"
                required
                autoComplete="current-password"
                className="h-11 rounded-xl border-slate-300 bg-white px-3 text-[15px] text-slate-800 shadow-none placeholder:text-slate-400 focus-visible:border-slate-400 focus-visible:ring-slate-300"
              />
            </div>

            <Button
              type="submit"
              className="h-11 w-full rounded-xl bg-[#0d0d0e] text-[15px] font-bold text-white shadow-none hover:bg-[#242426]"
              disabled={submitting}
            >
              {submitting ? "Signing in..." : "Sign In"}
            </Button>

            {needsSetup ? (
              <p className="text-center text-sm text-slate-500">
                First time?{" "}
                <Link to="/setup" className="font-semibold text-slate-800 underline underline-offset-4">
                  Set up your account
                </Link>
              </p>
            ) : (
              <p className="text-center text-sm text-slate-500">
                New here?{" "}
                <Link to="/userRegister" className="font-semibold text-slate-800 underline underline-offset-4">
                  Create an account
                </Link>
              </p>
            )}
          </form>
        </CardContent>
      </Card>
    </main>
  );
}
