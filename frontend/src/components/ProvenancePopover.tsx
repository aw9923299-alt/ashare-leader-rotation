import { useQuery } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { useState } from "react";
import { useLocation } from "react-router-dom";
import { collectionQuery, overviewQuery, workbenchOverviewQuery } from "../api/queries";
import type { Schema } from "../api/client";
import { useAssetScope } from "../state";
import ProvenanceBanner from "./ProvenanceBanner";

export default function ProvenancePopover({health, failed}: {health?: Schema["Health"]; failed: boolean}) {
  const [open, setOpen] = useState(false);
  const {scope} = useAssetScope();
  const overview = useQuery({...overviewQuery, enabled: open});
  const {pathname} = useLocation();
  const personal = ["/", "/positions", "/recommendations", "/plans"].includes(pathname);
  const markets = useQuery({...workbenchOverviewQuery(scope), enabled: personal});
  const equitySession = markets.data?.sessions.find(({asset_class}) => asset_class === "cn_equity");
  const collection = useQuery({...collectionQuery, enabled: open});
  const apiLabel = failed ? "API 暂不可用" : health ? "API 正常" : "API 连接中";
  const label = scope === "cn_future"
    ? markets.data?.futures_adapter_mode === "manual_reference" ? "期货 · 手工快照" : "期货 · 行情未接入"
    : equitySession?.state === "open" ? "A 股 · 交易中" : health?.latest_session ? "A 股 · 已收盘" : "A 股 · 待入账";
  return <div className="provenance-popover" onKeyDown={(event) => {
    if (event.key === "Escape" && open) {
      setOpen(false);
      event.currentTarget.querySelector("button")?.focus();
    }
  }}>
    <button type="button" className="market-capsule" aria-expanded={open} aria-controls="market-provenance" onClick={() => setOpen(!open)}>
      <span title={apiLabel} className={"status-dot " + (failed ? "api-dot-error" : health ? "api-dot-ok" : "")} />
      <span>{label}</span>
      {scope !== "cn_future" && health?.latest_session && <span className="mono capsule-date">{health.latest_session}</span>}
      <ChevronDown size={13} aria-hidden="true" />
    </button>
    {open && <div className="panel provenance-details" id="market-provenance">
      <p>{apiLabel}{health?.api_read_only ? " · 只读" : ""}</p>
      <ProvenanceBanner overview={overview.data} latest={collection.data?.[0]} />
      {collection.data?.[0]?.reason && <p>{collection.data[0].reason}</p>}
      {(overview.isError || collection.isError) && <p>暂时无法读取采集或核验明细。</p>}
    </div>}
  </div>;
}
