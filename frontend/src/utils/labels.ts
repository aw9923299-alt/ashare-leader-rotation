import type { Schema } from "../api/client";
import { glossary } from "./glossary";

export const accountOrder = ["DEF50", "E4M", "V5", "C3", "PIT300_ex688_EW_PROP", "CSI300_Index"] as const satisfies readonly Schema["Account"][];

export const accountLabel: Record<Schema["Account"], string> = {
  DEF50: glossary.DEF50[0], E4M: glossary.E4M[0], V5: glossary.V5[0], C3: glossary.C3[0],
  PIT300_ex688_EW_PROP: glossary.PIT300_ex688_EW_PROP[0], CSI300_Index: glossary.CSI300_Index[0],
};

export const accountColor: Record<Schema["Account"], string> = {
  DEF50: "#7caaff", E4M: "#e9af65", V5: "#54e2bf", C3: "#c4a0f5",
  PIT300_ex688_EW_PROP: "#ed86a0", CSI300_Index: "#abb9c7",
};

export const provenanceLabel: Record<Schema["Provenance"], string> = {
  live_timely_verified: glossary.live_timely_verified[0],
  post_hoc_catchup: glossary.post_hoc_catchup[0],
  historical_validation: "历史验收",
};

export const collectionLabel: Record<string, string> = {
  pending_upstream_publication: glossary.pending_upstream_publication[0], collected: "已采集",
  already_collected: "已采集", no_trading_session: "休市",
};

export const assetLabel: Record<Schema["Holding"]["asset"], string> = {
  stock: "股票", etf: "ETF", index: "指数",
};

export const sideLabel: Record<Schema["Fill"]["side"], string> = {buy: "买入", sell: "卖出"};
