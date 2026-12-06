/** Trading controls: status chip, pause/resume, stop all buying, and flatten-all (typed confirmation). */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../../api/client";
import { useTradingStatus } from "../../hooks/useTradingStatus";
import { useLiveStore } from "../../store/liveStore";
import type { FlattenResult, FlattenResultItem, Trade, TradingStatus } from "../../types/api";
import { ConfirmDialog } from "../common/ConfirmDialog";

// TradingState.entry_halt() reports this when Redis can't be read; it clears when Redis recovers.
const HALT_UNREADABLE = "Redis unreachable";

function summarize(s: TradingStatus): { headline: string; detail: string; dot: string } {
  if (!s.broker_connected)
    return { headline: "Not trading", detail: "The bot can't reach your broker. It will reconnect on its own.", dot: "bg-red-500" };
  if (s.circuit_breaker_halted)
    return { headline: "Stopped for today", detail: "The daily loss limit was hit, so the bot stops to protect your money. It resumes tomorrow.", dot: "bg-red-500" };
  if (s.entry_halt === HALT_UNREADABLE)
    return { headline: "Not opening new trades", detail: "The bot can't read its settings store (Redis), so it opens no new trades until that recovers. Open trades are still managed and can be closed.", dot: "bg-red-500" };
  if (s.entry_halt)
    return { headline: "All buying stopped", detail: `No new trades open, not even your own buys (${s.entry_halt}). Open trades are still managed and can be closed. Press "Allow buying again" to undo.`, dot: "bg-red-500" };
  if (s.entries_blocked_reasons.length > 0)
    return { headline: "Not opening new trades", detail: `A safety check failed (${s.entries_blocked_reasons.join("; ")}). Open trades are still managed and can be closed. New trades resume once it clears.`, dot: "bg-amber-500" };
  if (s.paused)
    return { headline: "Paused", detail: "The bot won't open or sell trades from its strategies until you resume. Stops still work, and you can still buy or sell by hand.", dot: "bg-amber-500" };
  if (!s.market_open)
    return { headline: "Waiting for the market to open", detail: "Trading starts automatically when the market opens.", dot: "bg-gray-500" };
  return { headline: "Trading automatically", detail: "The bot finds trades, sizes them and manages exits for you.", dot: "bg-emerald-500" };
}

function describeFlatten(results: FlattenResultItem[]): string {
  let sold = 0;
  let cancelled = 0;
  let failed = 0;
  let inFlight = false;
  for (const item of results) {
    if ("trade_id" in item) {
      if (item.outcome === "CLOSED" || item.outcome === "PENDING_EXIT") sold++;
      else if (item.outcome === "ENTRY_CANCELLED") cancelled++;
      else if (
        item.outcome === "ENTRY_CANCEL_FAILED" ||
        item.outcome === "FAILED" ||
        item.outcome === "MARKET_CLOSED" ||
        item.outcome === "NOT_LEADER"
      )
        failed++;
    } else if (item.outcome === "ENTRIES_STILL_IN_FLIGHT") {
      inFlight = true;
    }
  }
  const parts = [`Selling ${sold} position${sold !== 1 ? "s" : ""}.`];
  if (cancelled > 0)
    parts.push(`Cancelled ${cancelled} buy order${cancelled !== 1 ? "s" : ""} that had not filled.`);
  if (failed > 0) parts.push(`${failed} could not be handled. Check the Trades page.`);
  if (inFlight)
    parts.push("Some buy orders were still being sent and may still open. Check the Trades page.");
  parts.push("All buying is stopped and the bot is paused.");
  return parts.join(" ");
}

export function TradingControlsPanel() {
  const queryClient = useQueryClient();
  const [flattenOpen, setFlattenOpen] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  const { data: status } = useTradingStatus();

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["trading-status"] });
    queryClient.invalidateQueries({ queryKey: ["trades"] });
  };

  const pauseMutation = useMutation({
    mutationFn: async (pause: boolean) => {
      const res = await api.post(pause ? "/trading/pause" : "/trading/resume", pause ? {} : undefined);
      if (res.error) throw new Error(res.error.message);
    },
    onSuccess: refresh,
  });

  const haltMutation = useMutation({
    mutationFn: async (halt: boolean) => {
      const res = await api.post(halt ? "/trading/halt" : "/trading/unhalt", halt ? {} : undefined);
      if (res.error) throw new Error(res.error.message);
    },
    onSuccess: refresh,
  });

  const flattenMutation = useMutation({
    mutationFn: async () => {
      const res = await api.post<FlattenResult>("/trading/flatten", { confirm: "FLATTEN" });
      if (res.error) throw new Error(`${res.error.code}: ${res.error.message}`);
      return res.data;
    },
    onSuccess: (data) => {
      setMessage(describeFlatten(data?.results ?? []));
      setFlattenOpen(false);
      refresh();
    },
  });

  const prices = useLiveStore((s) => s.prices);
  const { data: trades = [] } = useQuery({
    queryKey: ["trades", "active"],
    queryFn: async () => {
      const res = await api.get<Trade[]>("/trades/active");
      return res.data ?? [];
    },
    refetchInterval: 60_000,
  });
  const open = trades.filter((t) => t.status === "OPEN");
  let pnl = 0;
  let missing = 0;
  for (const t of open) {
    const last = prices[t.symbol.toUpperCase()]?.price;
    if (last === undefined) {
      missing++;
      continue;
    }
    const entry = Number(t.entry_fill_price ?? t.entry_price);
    const qty = Number(t.filled_quantity ?? t.quantity);
    pnl += (last - entry) * qty * (t.direction === "BUY" ? 1 : -1);
  }
  const n = open.length;
  const plural = n !== 1 ? "s" : "";
  const pnlText = `${pnl >= 0 ? "+" : "-"}$${Math.abs(pnl).toFixed(2)}`;
  const impact =
    n === 0
      ? "You have no open positions, so there is nothing to sell. This still stops all buying and pauses the bot until you allow buying again and resume."
      : missing === n
        ? `Sells ${n} position${plural} at the current price (live prices unavailable, so the profit or loss is unknown), stops all buying and pauses the bot.`
        : `Sells ${n} position${plural} at the current price (now about ${pnlText} in total${missing ? `, not counting ${missing} with no live price` : ""}), stops all buying and pauses the bot. Nothing is bought again until you allow buying again and resume.`;

  const c = status ? summarize(status) : null;

  return (
    <div className="rounded-lg border border-gray-800 bg-gray-900 p-5 flex flex-wrap items-center gap-4">
      {c ? (
        <div className="flex items-center gap-3 min-w-0">
          <span className={`w-3 h-3 rounded-full shrink-0 ${c.dot}`} />
          <div>
            <p className="text-lg font-semibold text-white leading-tight">{c.headline}</p>
            <p className="text-sm text-gray-300">{c.detail}</p>
          </div>
        </div>
      ) : (
        <span className="text-sm text-gray-400">Loading…</span>
      )}

      <div className="ml-auto flex items-center gap-3">
        {status && (
          <button
            onClick={() => pauseMutation.mutate(!status.paused)}
            disabled={pauseMutation.isPending}
            className={`px-4 py-2 text-sm font-medium rounded text-white disabled:opacity-40 ${
              status.paused ? "bg-emerald-600 hover:bg-emerald-700" : "bg-gray-700 hover:bg-gray-600"
            }`}
          >
            {status.paused ? "Resume trading" : "Pause trading"}
          </button>
        )}
        {status && status.entry_halt !== HALT_UNREADABLE && (
          <button
            onClick={() => haltMutation.mutate(!status.entry_halt)}
            disabled={haltMutation.isPending}
            className={`px-4 py-2 text-sm font-medium rounded text-white disabled:opacity-40 ${
              status.entry_halt ? "bg-emerald-600 hover:bg-emerald-700" : "bg-gray-700 hover:bg-gray-600"
            }`}
          >
            {status.entry_halt ? "Allow buying again" : "Stop all buying"}
          </button>
        )}
        <button
          onClick={() => setFlattenOpen(true)}
          className="px-3 py-2 text-sm font-medium rounded border border-red-800 text-red-300 hover:bg-red-950"
        >
          Sell everything
        </button>
      </div>

      {(message || pauseMutation.error || haltMutation.error) && (
        <p className="basis-full text-sm text-gray-300" role="status">
          {pauseMutation.error?.message ?? haltMutation.error?.message ?? message}
        </p>
      )}

      {flattenOpen && (
        <ConfirmDialog
          title="Sell everything now?"
          confirmLabel="Sell everything"
          busy={flattenMutation.isPending}
          error={flattenMutation.error?.message ?? null}
          onConfirm={() => flattenMutation.mutate()}
          onCancel={() => {
            flattenMutation.reset();
            setFlattenOpen(false);
          }}
        >
          {impact}
        </ConfirmDialog>
      )}
    </div>
  );
}
