import { Link } from "react-router-dom";
import { useAuth } from "@/contexts/AuthContext";

export default function Home() {
  const { user, loading } = useAuth();
  const destination = user ? "/dashboard" : "/login";

  return (
    <main className="relative isolate flex min-h-screen flex-col overflow-hidden bg-[#07111f] text-white">
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_55%_42%_at_50%_24%,rgba(40,68,197,0.52),transparent_72%),radial-gradient(ellipse_70%_55%_at_50%_100%,rgba(16,35,68,0.28),transparent_75%)]"
      />
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0 opacity-40 [background-image:linear-gradient(rgba(80,113,188,0.035)_1px,transparent_1px),linear-gradient(90deg,rgba(80,113,188,0.035)_1px,transparent_1px)] [background-size:72px_72px] [mask-image:linear-gradient(to_bottom,black,transparent_82%)]"
      />

      <header className="relative z-10 flex w-full items-start justify-between px-6 py-7 sm:px-10 sm:py-8 lg:px-[3.1vw]">
        <Link
          to="/"
          className="group inline-flex items-center gap-2.5 text-[25px] font-extrabold leading-none tracking-[-0.055em] text-slate-100 sm:text-[29px]"
        >
          <span className="h-3 w-3 rounded-full bg-cyan-400 shadow-[0_0_16px_rgba(34,211,238,0.9)] transition-shadow group-hover:shadow-[0_0_24px_rgba(34,211,238,1)]" />
          Dollar&apos;s Terminal
        </Link>
        <span className="rounded-full border border-white/[0.1] bg-white/[0.045] px-3 py-1.5 font-mono text-[11px] font-semibold tracking-wide text-slate-400 shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] sm:px-3.5 sm:text-xs">
          v1.0
        </span>
      </header>

      <section className="relative z-10 mx-auto flex w-full max-w-[1120px] flex-1 flex-col items-center px-6 pb-20 pt-[11vh] text-center sm:pt-[12vh] lg:pt-[10.5vh]">
        <p className="inline-flex items-center gap-2 rounded-full border border-indigo-300/[0.12] bg-indigo-300/[0.08] px-4 py-2 font-mono text-[10px] font-bold uppercase tracking-[0.18em] text-slate-400 shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] sm:text-[11px]">
          <span className="h-2 w-2 rounded-full bg-emerald-400 shadow-[0_0_10px_rgba(52,211,153,0.85)]" />
          Welcome back Mr.Harry
        </p>

        <h1 className="mt-11 max-w-4xl text-[clamp(2.25rem,4.3vw,4.25rem)] font-extrabold leading-[1.05] tracking-[-0.055em] text-slate-100 [text-shadow:0_0_42px_rgba(151,169,255,0.16)] sm:mt-12">
          Have a wonderful day...!
        </h1>
        <p className="mt-6 max-w-4xl text-[15px] font-medium leading-7 text-slate-300/80 sm:text-lg sm:leading-8">
          A powerful algo terminal for Indian futures and options trading — built
          for execution, analytics, and precision in live markets.
        </p>

        <Link
          to={destination}
          aria-disabled={loading}
          className={`mt-10 inline-flex min-w-[215px] items-center justify-center rounded-full border border-blue-300/25 bg-blue-950/30 px-7 py-3 text-base font-bold text-slate-100 shadow-[0_0_22px_rgba(54,83,214,0.14),inset_0_1px_0_rgba(255,255,255,0.08)] transition-all hover:border-cyan-300/45 hover:bg-blue-900/35 hover:shadow-[0_0_30px_rgba(70,113,255,0.3)] ${loading ? "pointer-events-none opacity-60" : ""}`}
        >
          Access the Terminal
        </Link>
      </section>
    </main>
  );
}
