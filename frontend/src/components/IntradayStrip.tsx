import { useQuery } from "@tanstack/react-query";
import { Activity, RefreshCw } from "lucide-react";
import { useState } from "react";
import { api } from "../api/client";
import { healthQuery } from "../api/queries";
import { useCapital } from "../state";
import { changeClass, decimal, pct, rmb, timestamp } from "../utils/format";

export function useIntraday(automatic = true) {
  const capital = useCapital();
  const enabled = useQuery(healthQuery).data?.live_quotes_enabled === true;
  const query = useQuery({queryKey: ["live", "snapshot", capital],
    queryFn: ({signal}) => api.liveSnapshot({capital_rmb: capital}, signal),
    enabled, staleTime: 20_000, refetchInterval: enabled && automatic ? 20_000 : false,
    refetchOnWindowFocus: automatic, refetchIntervalInBackground: false});
  return {enabled, query, data: enabled ? query.data : undefined};
}

export default function IntradayStrip() {
  const [automatic, setAutomatic] = useState(true);
  const {enabled, query, data} = useIntraday(automatic);
  const index = data?.quotes.find((quote) => quote.code === "000300.SH");
  const main = data?.e4m_intraday;
  const wallet = data?.wallet_intraday;
  let status = enabled ? "正在读取盘中报价" : "盘中行情已停用 · 显示正式收盘账本";
  if (data?.status === "market_closed") status = "休市 · 已停在最新收盘价";
  if (data?.status === "degraded" || query.isError) status = data?.reason ?? "盘中报价暂不可用 · 显示最近收盘价";
  if (data?.status === "live") status = `更新 ${timestamp(data.updated_at_cn)}`;
  return <section className="intraday-strip" aria-labelledby="intraday-title">
    <div className="intraday-heading">
      <div><Activity size={16} aria-hidden="true" /><h2 id="intraday-title">盘中实时估盈</h2></div>
      {enabled && <div className="intraday-controls">
        <button className="button compact" type="button" onClick={() => void query.refetch()} disabled={query.isFetching}>
          <RefreshCw size={14} aria-hidden="true" />立即刷新行情
        </button>
        <button className="button compact" type="button" aria-pressed={automatic} onClick={() => setAutomatic(!automatic)}>
          {automatic ? "暂停自动刷新" : "开启自动刷新"}
        </button>
      </div>}
    </div>
    <p className="muted intraday-status">{status}</p>
    {data?.status === "live" && <>
      <dl className="intraday-values">
        <div><dt>沪深 300</dt><dd>{decimal(index?.last_rmb)} <span className={changeClass(index?.change_pct)}>{pct(index?.change_pct, true)}</span></dd></div>
        <div><dt>E4M 盘中估算净值</dt><dd>{rmb(main?.nav_rmb)}</dd></div>
        <div><dt>E4M 今日估算浮盈</dt><dd className={changeClass(main?.pnl_rmb)}>{rmb(main?.pnl_rmb)} · {pct(main?.pnl_pct, true)}</dd></div>
        <div><dt>实盘钱包今日估算浮盈</dt><dd className={changeClass(wallet?.pnl_rmb)}>{rmb(wallet?.pnl_rmb)} · {pct(wallet?.pnl_pct, true)}</dd></div>
      </dl>
      <span className="intraday-note">盘中估算 · 收盘后以正式结算为准
        {main && main.quoted_holdings < main.total_holdings && ` · ${main.total_holdings - main.quoted_holdings} 只持仓沿用收盘价`}</span>
    </>}
  </section>;
}
