import { useMemo } from "react";
import { Badge } from "@/components/ui/badge";
import { useTheme } from "@/contexts/ThemeContext";
import Plot from "@/components/charts/Plot";
import type { StrategyMonitorOi } from "@/api/strategy_module";
import { formatOi } from "./math";

export function OiPanel({ oi }: { oi: StrategyMonitorOi | null }) {
  const { theme } = useTheme();
  const isDark = theme === "dark";

  const plot = useMemo(() => {
    if (!oi?.chain?.length) return { data: [] as unknown[], layout: {} };
    const lot = oi.lot_size || 1;
    const x = oi.chain.map((_, i) => i);
    const labels = oi.chain.map((s) => String(s.strike));
    const ce = oi.chain.map((s) => Math.round(s.ce_oi / lot));
    const pe = oi.chain.map((s) => Math.round(s.pe_oi / lot));
    const step = Math.max(1, Math.floor(chainTickStep(oi.chain.length)));
    const tickVals = x.filter((_, i) => i % step === 0);
    const tickText = labels.filter((_, i) => i % step === 0);
    const atmIndex = oi.atm_strike
      ? oi.chain.findIndex((s) => s.strike === oi.atm_strike)
      : -1;
    const text = isDark ? "#e2e8f0" : "#334155";
    const grid = isDark ? "rgba(255,255,255,0.08)" : "rgba(0,0,0,0.06)";
    return {
      data: [
        {
          x,
          y: ce,
          type: "bar",
          name: "CE OI",
          marker: { color: "#ef4444" },
          hovertemplate: "Strike %{text}<br>CE: %{y:,} lots<extra></extra>",
          text: labels,
          textposition: "none",
        },
        {
          x,
          y: pe,
          type: "bar",
          name: "PE OI",
          marker: { color: "#22c55e" },
          hovertemplate: "Strike %{text}<br>PE: %{y:,} lots<extra></extra>",
          text: labels,
          textposition: "none",
        },
      ],
      layout: {
        paper_bgcolor: "rgba(0,0,0,0)",
        plot_bgcolor: "rgba(0,0,0,0)",
        font: { color: text, family: "system-ui, sans-serif", size: 11 },
        barmode: "group",
        bargap: 0.18,
        hovermode: "x unified",
        showlegend: true,
        legend: {
          orientation: "h",
          x: 0.5,
          xanchor: "center",
          y: 1.12,
          font: { size: 11 },
        },
        margin: { l: 48, r: 12, t: 28, b: 40 },
        xaxis: {
          tickmode: "array",
          tickvals: tickVals,
          ticktext: tickText,
          gridcolor: grid,
          zeroline: false,
        },
        yaxis: {
          title: { text: "OI (lots)", font: { size: 11 } },
          gridcolor: grid,
          zeroline: false,
        },
        shapes:
          atmIndex >= 0
            ? [
                {
                  type: "line",
                  x0: atmIndex,
                  x1: atmIndex,
                  y0: 0,
                  y1: 1,
                  yref: "paper",
                  line: { color: isDark ? "#94a3b8" : "#64748b", width: 1, dash: "dash" },
                },
              ]
            : [],
      },
    };
  }, [oi, isDark]);

  if (!oi) {
    return (
      <p className="py-8 text-center text-sm text-muted-foreground">
        Option OI will appear once the monthly expiry chain is available.
      </p>
    );
  }

  const lot = oi.lot_size || 1;

  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <OiStat label="Spot" value={oi.spot_price?.toFixed(2) ?? "—"} />
        <OiStat
          label="Futures"
          value={oi.futures_price != null ? oi.futures_price.toFixed(2) : "—"}
        />
        <OiStat label="PCR (OI)" value={oi.pcr_oi?.toFixed(2) ?? "—"} />
        <OiStat label="ATM" value={String(oi.atm_strike ?? "—")} />
      </div>
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <Badge variant="outline">Expiry {oi.expiry_date}</Badge>
        <span>CE OI {formatOi(oi.total_ce_oi)}</span>
        <span>PE OI {formatOi(oi.total_pe_oi)}</span>
        <span>lot {lot}</span>
      </div>
      <Plot
        data={plot.data}
        layout={plot.layout}
        config={{ displayModeBar: false, responsive: true }}
        useResizeHandler
        style={{ width: "100%", height: 280 }}
      />
    </div>
  );
}

function chainTickStep(n: number): number {
  return Math.max(1, Math.floor(n / 12));
}

function OiStat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-md border bg-muted/30 px-3 py-2">
      <p className="text-[10px] uppercase tracking-wider text-muted-foreground">
        {label}
      </p>
      <p className="mt-0.5 font-mono text-sm font-semibold">{value}</p>
    </div>
  );
}
