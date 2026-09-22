import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { getStrategy, listStrategies } from "@/api/strategy_module";
import { BacktestPanel } from "@/components/backtest/BacktestPanel";
import { UNIVERSE_TAB_LABELS } from "@/types/strategy_module";

export default function Backtest() {
  const navigate = useNavigate();
  const [selectedId, setSelectedId] = useState<number | null>(null);

  const listQuery = useQuery({
    queryKey: ["strategies"],
    queryFn: () => listStrategies({}),
  });

  const codeStrategies = useMemo(
    () => (listQuery.data ?? []).filter((s) => s.strategy_kind === "code"),
    [listQuery.data],
  );

  useEffect(() => {
    if (selectedId == null && codeStrategies.length > 0) {
      setSelectedId(codeStrategies[0].id);
    }
  }, [codeStrategies, selectedId]);

  const detailQuery = useQuery({
    queryKey: ["strategy", selectedId],
    queryFn: () => getStrategy(selectedId as number),
    enabled: selectedId != null,
  });

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Backtest</h1>
        <p className="text-sm text-muted-foreground">
          Replay a Python strategy on historical bars. Live and sandbox runs stay
          on the strategy page.
        </p>
      </div>

      <div className="grid gap-6 lg:grid-cols-[320px_minmax(0,1fr)]">
        <Card className="h-fit">
          <CardHeader>
            <CardTitle className="text-base">Strategies</CardTitle>
            <CardDescription>
              Only Python (code) strategies can be replayed.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-2">
            {listQuery.isLoading && (
              <p className="text-sm text-muted-foreground">Loading…</p>
            )}
            {listQuery.error && (
              <p className="text-sm text-rose-600">
                Could not load strategies.
              </p>
            )}
            {!listQuery.isLoading && codeStrategies.length === 0 && (
              <div className="space-y-3">
                <p className="text-sm text-muted-foreground">
                  No Python strategies yet.
                </p>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => navigate("/strategy/new")}
                >
                  Create one
                </Button>
              </div>
            )}
            {codeStrategies.map((s) => (
              <button
                key={s.id}
                type="button"
                onClick={() => setSelectedId(s.id)}
                className={cn(
                  "w-full rounded-md border p-3 text-left transition-colors",
                  s.id === selectedId
                    ? "border-primary bg-primary/5"
                    : "hover:bg-muted/50",
                )}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate text-sm font-medium">{s.name}</span>
                  <Badge variant="outline" className="shrink-0">
                    {s.underlying}
                  </Badge>
                </div>
                <p className="mt-1 text-xs text-muted-foreground">
                  {UNIVERSE_TAB_LABELS[s.universe_tab] ?? s.universe_tab}
                </p>
              </button>
            ))}
          </CardContent>
        </Card>

        <div>
          {selectedId == null ? (
            <Card>
              <CardContent className="py-10 text-center text-sm text-muted-foreground">
                Select a strategy to run a backtest.
              </CardContent>
            </Card>
          ) : detailQuery.isLoading ? (
            <Card>
              <CardContent className="py-10 text-center text-sm text-muted-foreground">
                Loading strategy…
              </CardContent>
            </Card>
          ) : detailQuery.data ? (
            <BacktestPanel strategy={detailQuery.data} />
          ) : (
            <Card>
              <CardContent className="py-10 text-center text-sm text-rose-600">
                Could not load that strategy.
              </CardContent>
            </Card>
          )}
        </div>
      </div>
    </div>
  );
}
