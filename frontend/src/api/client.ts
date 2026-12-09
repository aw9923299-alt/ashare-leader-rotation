import createClient from "openapi-fetch";
import type { components, operations, paths } from "./schema";
import type { components as Phase24Components, paths as Phase24Paths } from "./phase24-schema";
import type { components as Phase26Components, operations as Phase26Operations, paths as Phase26Paths } from "./phase26-schema";
import type { components as CatalogComponents, paths as CatalogPaths } from "./catalog-overview-schema";

export type Schema = components["schemas"];
export type DataCenterOverview = CatalogComponents["schemas"]["DataCenterOverview"];
export type PaperSchema = Phase26Components["schemas"];
export type PaperQueryOf<Id extends keyof Phase26Operations> = NonNullable<Phase26Operations[Id]["parameters"]["query"]>;
export type QueryOf<Id extends keyof operations> = NonNullable<operations[Id]["parameters"]["query"]>;

type LivePaths = Omit<paths, keyof CatalogPaths> & CatalogPaths;
const http = createClient<LivePaths>({
  baseUrl: window.location.origin,
  fetch: (request) => globalThis.fetch(request),
});
const http24 = createClient<Phase24Paths>({
  baseUrl: window.location.origin,
  fetch: (request) => globalThis.fetch(request),
});
const http26 = createClient<Phase26Paths>({
  baseUrl: window.location.origin,
  fetch: (request) => globalThis.fetch(request),
});
const paperHeader = {"x-shadow-ops": "1"};

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly detail?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }

  static from(status: number, body: unknown) {
    if (body && typeof body === "object") {
      const fields = body as Partial<Schema["Error"]> & {error_code?: unknown; detail?: unknown};
      const code = typeof fields.code === "string" ? fields.code
        : typeof fields.error_code === "string" ? fields.error_code : "http_error";
      const message = typeof fields.message === "string" ? fields.message
        : typeof fields.detail === "string" ? fields.detail : `请求失败（HTTP ${status}）`;
      return new ApiError(status, code, message, fields.detail);
    }
    return new ApiError(status, "http_error", `请求失败（HTTP ${status}）`);
  }
}

export function errorMessage(error: Error) {
  return error instanceof ApiError ? error.message : "无法连接本地 API，请检查服务后重试。";
}

async function read<T>(request: Promise<{data?: T; error?: unknown; response: Response}>): Promise<T> {
  const {data, error, response} = await request;
  if (!response.ok || data === undefined) throw ApiError.from(response.status, error);
  return data;
}

export type DataCenterRunRequest = NonNullable<operations["startDataCenterRun"]["requestBody"]>["content"]["application/json"]
  | Phase24Components["schemas"]["Phase24FuturesRequest"];
export type DataCenterRun = Schema["DataCenterRun"] | Phase24Components["schemas"]["Phase24FuturesRun"];

export const api = {
  paperModels: (signal?: AbortSignal) => read(http26.GET("/api/v1/paper/models", {signal})),
  bootstrapDefaultPaperPortfolios: (body: PaperSchema["Phase26BootstrapDefaultRequest"]) =>
    read(http26.POST("/api/v1/paper/portfolios/bootstrap-default", {params: {header: paperHeader}, body})),
  paperPortfolios: (query: PaperQueryOf<"getPaperPortfolios">, signal?: AbortSignal) =>
    read(http26.GET("/api/v1/paper/portfolios", {params: {query}, signal})),
  createPaperPortfolio: (body: PaperSchema["PaperCreate"]) =>
    read(http26.POST("/api/v1/paper/portfolios", {params: {header: paperHeader}, body})),
  patchPaperPortfolio: (portfolio_id: string, body: PaperSchema["PaperPatch"]) =>
    read(http26.PATCH("/api/v1/paper/portfolios/{portfolio_id}", {params: {path: {portfolio_id}, header: paperHeader}, body})),
  deletePaperPortfolio: (portfolio_id: string) =>
    read(http26.DELETE("/api/v1/paper/portfolios/{portfolio_id}", {params: {path: {portfolio_id}, header: paperHeader}})),
  previewPaperRebalance: (portfolio_id: string, body: PaperSchema["PaperRebalanceRequest"]) =>
    read(http26.POST("/api/v1/paper/portfolios/{portfolio_id}/rebalance-preview", {
      params: {path: {portfolio_id}, header: paperHeader}, body,
    })),
  executePaperRebalance: (portfolio_id: string, body: PaperSchema["PaperRebalanceRequest"]) =>
    read(http26.POST("/api/v1/paper/portfolios/{portfolio_id}/rebalance", {
      params: {path: {portfolio_id}, header: paperHeader}, body,
    })),
  syncPaperPortfolios: () => read(http26.POST("/api/v1/paper/sync", {params: {header: paperHeader}})),
  paperAnalytics: (portfolio_id: string, signal?: AbortSignal) =>
    read(http26.GET("/api/v1/paper/portfolios/{portfolio_id}/analytics", {params: {path: {portfolio_id}}, signal})),
  paperFills: async (portfolio_id: string, offset: number, limit: number, signal?: AbortSignal) => {
    const result = await read(http26.GET("/api/v1/paper/portfolios/{portfolio_id}/fills", {
      params: {path: {portfolio_id}, query: {offset, limit, format: "json"}}, signal,
    }));
    if (typeof result === "string") throw new ApiError(502, "invalid_paper_fills", "成交流水响应格式有误");
    return result;
  },
  paperFillsExport: (portfolio_id: string) => "/api/v1/paper/portfolios/" + encodeURIComponent(portfolio_id) + "/fills?format=csv",
  paperCompare: (query: PaperQueryOf<"comparePaperPortfolios">, signal?: AbortSignal) =>
    read(http26.GET("/api/v1/paper/compare", {params: {query}, signal})),
  dataCenterOverview: (signal?: AbortSignal) => read(http.GET("/api/v1/data-center/overview", {signal})),
  dataCenterRuns: (signal?: AbortSignal) => read(http24.GET("/api/v1/data-center/phase24/runs", {signal})),
  dataCenterRun: (run_id: string, signal?: AbortSignal) =>
    read(http24.GET("/api/v1/data-center/phase24/runs/{run_id}", {params: {path: {run_id}}, signal})),
  dataCenterLogs: (run_id: string, signal?: AbortSignal) =>
    read(http.GET("/api/v1/data-center/runs/{run_id}/logs", {params: {path: {run_id}}, signal})),
  startDataCenterRun: (body: DataCenterRunRequest): Promise<DataCenterRun> =>
    body.task_type === "lake_futures_sync_phase24"
      ? read(http24.POST("/api/v1/data-center/phase24/runs", {body, headers: {"X-Shadow-Ops": "1"}}))
      : read(http.POST("/api/v1/data-center/runs", {body, headers: {"X-Shadow-Ops": "1"}})),
  cancelDataCenterRun: (run_id: string) =>
    read(http24.POST("/api/v1/data-center/phase24/runs/{run_id}/cancel", {params: {path: {run_id}}, headers: {"X-Shadow-Ops": "1"}})),

  health: (signal?: AbortSignal) => read(http.GET("/api/v1/health", {signal})),
  integrity: (signal?: AbortSignal) => read(http.GET("/api/v1/health/integrity", {signal})),
  overview: (signal?: AbortSignal) => read(http.GET("/api/v1/shadow/overview", {signal})),
  risk: (signal?: AbortSignal) => read(http.GET("/api/v1/shadow/risk", {signal})),
  dailyBrief: (query: QueryOf<"getDailyBrief">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/shadow/daily-brief", {params: {query}, signal})),
  observerSummary: (query: QueryOf<"getObserverSummary">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/observer/summary", {params: {query}, signal})),
  observerNav: (query: QueryOf<"getObserverNav">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/observer/nav", {params: {query}, signal})),
  nav: (query: QueryOf<"getShadowNav">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/shadow/nav", {params: {query}, signal})),
  holdings: (query: QueryOf<"getShadowHoldings">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/shadow/holdings", {params: {query}, signal})),
  fills: (query: QueryOf<"getShadowFills">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/shadow/fills", {params: {query}, signal})),
  corporateActions: (query: QueryOf<"getShadowCorporateActions">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/shadow/corporate-actions", {params: {query}, signal})),
  tickets: (query: QueryOf<"getNextOpenTickets">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/tickets/next-open", {params: {query}, signal})),
  ticketFile: (format: "csv" | "md") => read(http.GET(
    format === "csv" ? "/api/v1/tickets/next-open.csv" : "/api/v1/tickets/next-open.md",
    {parseAs: "blob"},
  )),
  portfolios: (query: QueryOf<"getResearchPortfolios">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/research/portfolios", {params: {query}, signal})),
  yearly: (query: QueryOf<"getResearchYearlyReturns">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/research/yearly-returns", {params: {query}, signal})),
  drawdowns: (query: QueryOf<"getResearchDrawdowns">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/research/drawdowns", {params: {query}, signal})),
  factors: (query: QueryOf<"getResearchFactorCourt">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/research/factor-court", {params: {query}, signal})),
  placebos: (query: QueryOf<"getResearchPlacebos">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/research/placebos", {params: {query}, signal})),
  coverage: (signal?: AbortSignal) => read(http.GET("/api/v1/research/coverage", {signal})),
  collection: (signal?: AbortSignal) => read(http.GET("/api/v1/ops/collection-status", {signal})),
  executionGuard: (signal?: AbortSignal) => read(http.GET("/api/v1/workbench/execution-guard", {signal})),
  sidecarSync: (signal?: AbortSignal) => read(http.GET("/api/v1/ops/sidecar-status", {signal})),
  jobs: (signal?: AbortSignal) => read(http.GET("/api/v1/ops/jobs", {signal})),
  submitJob: (body: Schema["JobRequest"]) => read(http.POST("/api/v1/ops/jobs", {
    params: {header: {"x-shadow-ops": "1"}},
    body,
  })),
  job: (job_id: string, signal?: AbortSignal) =>
    read(http.GET("/api/v1/ops/jobs/{job_id}", {params: {path: {job_id}}, signal})),
  jobLog: (job_id: string, signal?: AbortSignal) =>
    read(http.GET("/api/v1/ops/jobs/{job_id}/logs", {params: {path: {job_id}}, signal})),
  universe: (query: QueryOf<"getMarketUniverse">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/market/universe", {params: {query}, signal})),
  kline: (code: string, query: QueryOf<"getMarketKline">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/market/kline/{code}", {params: {path: {code}, query}, signal})),
  radar: (signal?: AbortSignal) => read(http.GET("/api/v1/market/radar", {signal})),
  correlation: (query: QueryOf<"getMarketCorrelation">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/market/correlation", {params: {query}, signal})),
  wallet: (query: QueryOf<"getWalletSummary">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/wallet/summary", {params: {query}, signal})),
  walletDiagnosis: (query: QueryOf<"getWalletDiagnosis">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/wallet/diagnosis", {params: {query}, signal})),
  saveWallet: (body: Schema["WalletSnapshotInput"]) => read(http.POST("/api/v1/wallet/snapshot", {
    params: {header: {"x-shadow-ops": "1"}}, body,
  })),
  deleteWallet: (day: string) => read(http.DELETE("/api/v1/wallet/snapshot/{day}", {
    params: {path: {day}, header: {"x-shadow-ops": "1"}},
  })),
  multialpha: (signal?: AbortSignal) => read(http.GET("/api/v1/research/multialpha", {signal})),
  accuracy: (query: QueryOf<"getForecastAccuracy">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/audit/accuracy", {params: {query}, signal})),
  liveSnapshot: (query: QueryOf<"getLiveSnapshot">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/live/snapshot", {params: {query}, signal})),
  workbenchOverview: (query: QueryOf<"getWorkbenchOverview">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/workbench/overview", {params: {query}, signal})),
  workbenchPositions: (query: QueryOf<"getWorkbenchPositions">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/workbench/positions", {params: {query}, signal})),
  hardData: (signal?: AbortSignal) => read(http.GET("/api/v1/workbench/hard-data", {signal})),
  extremesScan: (signal?: AbortSignal) => read(http.GET("/api/v1/workbench/extremes-scan", {signal})),
  csi800Observer: (signal?: AbortSignal) => read(http.GET("/api/v1/workbench/observers/csi800-lvv", {signal})),
  positionAnalysis: (symbol: string, direction: Schema["WorkbenchPosition"]["direction"], signal?: AbortSignal) =>
    read(http.GET("/api/v1/workbench/positions/{symbol}/analysis", {params: {path: {symbol}, query: {direction}}, signal})),
  whatIf: (body: Schema["WhatIfRequest"], signal?: AbortSignal) =>
    read(http.POST("/api/v1/workbench/positions/what-if", {body, signal})),
  updatePositionCost: (symbol: string, body: Schema["PatchPositionCostInput"]) =>
    read(http.PATCH("/api/v1/workbench/positions/{symbol}/cost", {
      params: {path: {symbol}, header: {"x-shadow-ops": "1"}}, body,
    })),
  saveFuturesSnapshot: (body: Schema["FuturesSnapshotInput"]) =>
    read(http.POST("/api/v1/workbench/futures/snapshot", {params: {header: {"x-shadow-ops": "1"}}, body})),
  recommendations: (query: QueryOf<"getModelRecommendations">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/workbench/recommendations", {params: {query}, signal})),
  tradePlans: (query: QueryOf<"listTradePlans">, signal?: AbortSignal) =>
    read(http.GET("/api/v1/workbench/plans", {params: {query}, signal})),
  createTradePlan: (body: Schema["TradePlanCreate"]) =>
    read(http.POST("/api/v1/workbench/plans", {params: {header: {"x-shadow-ops": "1"}}, body})),
  updateTradePlan: (plan_id: string, body: Schema["TradePlanUpdate"]) =>
    read(http.PATCH("/api/v1/workbench/plans/{plan_id}", {params: {path: {plan_id}, header: {"x-shadow-ops": "1"}}, body})),
  executeTradePlan: (plan_id: string, body: Schema["TradePlanExecute"]) =>
    read(http.POST("/api/v1/workbench/plans/{plan_id}/execute", {
      params: {path: {plan_id}, header: {"x-shadow-ops": "1"}}, body,
    })),
};
