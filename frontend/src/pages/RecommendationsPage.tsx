import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { PaperSchema } from "../api/client";
import { paperModelsQuery, recommendationsQuery } from "../api/queries";
import DefaultModelSignals, { defaultModels } from "../components/DefaultModelSignals";
import RecommendationWorkbench from "../components/RecommendationWorkbench";
import { Empty, PageHeading, Panel, QueryNotice, Segmented } from "../components/ui";
import { useAssetScope } from "../state";
import { text } from "../utils/format";
import UniversePage from "./UniversePage";

export default function RecommendationsPage({selected}: {selected: string | null}) {
  const {scope} = useAssetScope();
  const [tab, setTab] = useState<"picks" | "matrix">("picks");
  const [modelKey, setModelKey] = useState<PaperSchema["PaperModel"]["key"]>("E4M");
  const models = useQuery({...paperModelsQuery, enabled: tab === "picks" && scope !== "cn_future"});
  const suite = defaultModels(models.data);
  const model = suite.find(item => item.key === modelKey) ?? suite[0];
  const showRecommendations = scope === "cn_future" || !model || model.key === "E4M";
  const query = useQuery({...recommendationsQuery(scope), enabled: tab === "picks" && showRecommendations});
  return <div className="page personal-page">
    <PageHeading title="模型推荐" description="按优先级查看候选、因子差异和账户手数测算。"
      actions={<span className="mono workbench-asof">{text(showRecommendations ? query.data?.as_of : model?.latest_signal_day)}</span>} />
    <Segmented label="推荐视图" options={[["picks", "精选推荐"], ["matrix", "全市场矩阵"]]} value={tab} onChange={setTab} />
    {tab === "picks" ? <>
      {scope !== "cn_future" && <QueryNotice query={models} />}
      {scope !== "cn_future" && model && <DefaultModelSignals models={suite} selected={model} onSelect={setModelKey} />}
      {showRecommendations && <><QueryNotice query={query} />
        {query.data && <RecommendationWorkbench key={scope} data={query.data} />}</>}
    </>
      : scope === "cn_future" ? <Panel title="全市场矩阵"><Empty label="期货行情因子尚未接入。" /></Panel>
        : <UniversePage selected={selected} embedded />}
  </div>;
}
