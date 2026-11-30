import { queryOptions, useQueryClient } from "@tanstack/react-query";
import { api } from "./client";
import type { QueryOf, Schema } from "./client";

export const healthQuery = queryOptions({
  queryKey: ["health"],
  queryFn: ({signal}) => api.health(signal),
  refetchInterval: 60_000,
});

export const overviewQuery = queryOptions({
  queryKey: ["shadow", "overview"],
  queryFn: ({signal}) => api.overview(signal),
});

export const collectionQuery = queryOptions({
  queryKey: ["ops", "collection"],
  queryFn: ({signal}) => api.collection(signal),
});

export const walletQuery = (benchmark: "E4M" | "DEF50", capital: Schema["Capital"]) =>
  queryOptions({queryKey: ["wallet", benchmark, capital],
    queryFn: ({signal}) => api.wallet({benchmark_account: benchmark, capital_rmb: capital}, signal)});

export const walletDiagnosisQuery = (benchmark: "E4M" | "DEF50", capital: Schema["Capital"]) =>
  queryOptions({queryKey: ["wallet-diagnosis", benchmark, capital],
    queryFn: ({signal}) => api.walletDiagnosis({benchmark_account: benchmark, capital_rmb: capital}, signal)});

export type AssetScope = Schema["WorkbenchOverview"]["scope"];
export type PositionSort = NonNullable<QueryOf<"getWorkbenchPositions">["sort_by"]>;

export const workbenchOverviewQuery = (scope: AssetScope) => queryOptions({
  queryKey: ["workbench", "overview", scope],
  queryFn: ({signal}) => api.workbenchOverview({scope}, signal),
});

export const workbenchPositionsQuery = (scope: AssetScope, sort_by: PositionSort = "market_value_rmb") => queryOptions({
  queryKey: ["workbench", "positions", scope, sort_by],
  queryFn: ({signal}) => api.workbenchPositions({scope, sort_by}, signal),
});

export const positionAnalysisQuery = (symbol: string, direction: Schema["WorkbenchPosition"]["direction"]) => queryOptions({
  queryKey: ["workbench", "analysis", symbol, direction],
  queryFn: ({signal}) => api.positionAnalysis(symbol, direction, signal),
});

export const recommendationsQuery = (scope: AssetScope) => queryOptions({
  queryKey: ["workbench", "recommendations", scope],
  queryFn: ({signal}) => api.recommendations({scope}, signal),
});

export const plansQuery = (scope: AssetScope, status?: Schema["TradePlanItem"]["status"]) => queryOptions({
  queryKey: ["workbench", "plans", scope, status],
  queryFn: ({signal}) => api.tradePlans({scope, status}, signal),
});

export const executionGuardQuery = queryOptions({
  queryKey: ["workbench", "execution-guard"],
  queryFn: ({signal}) => api.executionGuard(signal),
  refetchInterval: 30_000,
  retry: false,
});

export function useRefreshWallet() {
  const client = useQueryClient();
  return () => client.invalidateQueries({
    predicate: ({queryKey: [root]}) => root === "workbench" || root === "wallet" || root === "wallet-diagnosis",
  });
}
