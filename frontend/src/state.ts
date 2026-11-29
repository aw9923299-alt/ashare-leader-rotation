import { createContext, useContext } from "react";
import type { AssetScope } from "./api/queries";
import type { Schema } from "./api/client";

export const CapitalContext = createContext<Schema["Capital"]>("450000");
export const useCapital = () => useContext(CapitalContext);
export const KlineContext = createContext<(code: string) => void>(() => undefined);
export const useKline = () => useContext(KlineContext);

export const AssetScopeContext = createContext<{scope: AssetScope; setScope: (scope: AssetScope) => void}>({
  scope: "all", setScope: () => undefined,
});
export const useAssetScope = () => useContext(AssetScopeContext);
export const WritableContext = createContext(false);
export const useWritable = () => useContext(WritableContext);

export const assetScopes = [["all", "全部资产"], ["cn_equity", "A 股·ETF"], ["cn_future", "国内期货"]] as const;
export const assetLabels = {cn_equity: "A 股", cn_etf: "ETF", cn_future: "国内期货"} as const;

export function chinaToday() {
  return new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit"})
    .format(new Date());
}
