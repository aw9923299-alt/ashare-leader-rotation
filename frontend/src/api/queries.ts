import { queryOptions, useQueryClient } from "@tanstack/react-query";
import { api } from "./client";
import type { DataCenterRun, PaperQueryOf, QueryOf, Schema } from "./client";

export const paperModelsQuery = queryOptions({
  queryKey: ["paper", "models"],
  queryFn: ({signal}) => api.paperModels(signal),
});
export const paperPortfoliosQuery = queryOptions({
  queryKey: ["paper", "portfolios"],
  queryFn: ({signal}) => api.paperPortfolios({status: "all"}, signal),
});
export const paperAnalyticsQuery = (id: string) => queryOptions({
  queryKey: ["paper", "analytics", id],
  queryFn: ({signal}) => api.paperAnalytics(id, signal),
});
export const paperFillsQuery = (id: string, offset: number, limit: number) => queryOptions({
  queryKey: ["paper", "fills", id, offset, limit],
  queryFn: ({signal}) => api.paperFills(id, offset, limit, signal),
});
export const paperCompareQuery = (ids: string[], align: PaperQueryOf<"comparePaperPortfolios">["align"]) => queryOptions({
  queryKey: ["paper", "compare", ids, align],
  queryFn: ({signal}) => api.paperCompare({ids: ids.join(","), align}, signal),
  enabled: ids.length >= 2,
});
export function useRefreshPaper() {
  const client = useQueryClient();
  return () => client.invalidateQueries({queryKey: ["paper"]});
}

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

export const dataCenterOverviewQuery = queryOptions({
  queryKey: ["data-center", "overview"],
  queryFn: ({signal}) => api.dataCenterOverview(signal),
  refetchInterval: 15_000,
});

export function isActiveDataRun(run: DataCenterRun | undefined) {
  return run?.state === "queued" || run?.state === "running";
}

export const dataCenterRunsQuery = queryOptions({
  queryKey: ["data-center", "runs"],
  queryFn: ({signal}) => api.dataCenterRuns(signal),
  refetchInterval: (query) => query.state.data?.some(isActiveDataRun) ? 1500 : 5000,
});

export const dataCenterRunQuery = (id: string) => queryOptions({
  queryKey: ["data-center", "run", id],
  queryFn: ({signal}) => api.dataCenterRun(id, signal),
  enabled: !!id,
  refetchInterval: (query) => isActiveDataRun(query.state.data) ? 1500 : false,
});

export const dataCenterLogQuery = (id: string, active: boolean) => queryOptions({
  queryKey: ["data-center", "logs", id],
  queryFn: ({signal}) => api.dataCenterLogs(id, signal),
  enabled: !!id,
  refetchInterval: active ? 1500 : false,
});
