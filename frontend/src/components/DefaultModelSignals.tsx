import type {PaperSchema} from "../api/client";
import {useKline} from "../state";
import {pct} from "../utils/format";
import {DataTable, Empty, Panel, Segmented} from "./ui";

type Model = PaperSchema["PaperModel"];
type ModelKey = Model["key"];

export function defaultModels(data?: PaperSchema["PaperModels"]) {
  return (data?.default_comparison_models ?? []).flatMap(key => {
    const model = data?.items.find(item => item.key === key);
    return model ? [model] : [];
  });
}

export default function DefaultModelSignals({models, selected, onSelect}: {
  models: Model[]; selected: Model; onSelect: (key: ModelKey) => void;
}) {
  const openKline = useKline();
  const targets = [...selected.target_positions].sort((a, b) => b.target_weight_pct - a.target_weight_pct);
  return <Panel title="主模型信号" className="main-model-signals">
    <Segmented label="主模型" options={models.map(model => [model.key, model.name])}
      value={selected.key} onChange={onSelect} />
    <div className="main-model-summary">
      <strong>{selected.name}</strong><span className="mono muted">{selected.key}</span>
      <span className="muted">{selected.description}</span>
      {selected.latest_signal_day && <span>信号日 <b className="mono">{selected.latest_signal_day}</b></span>}
      {selected.next_open_day && <span>对应开盘日 <b className="mono">{selected.next_open_day}</b></span>}
      {selected.weak_bond_active && <span className="badge paper-bond">弱市切债</span>}
    </div>
    {!selected.available ? <Empty label={selected.unavailable_reason ?? "暂无可核验的本地信号"} />
      : <DataTable label="模型目标持仓" rows={targets} rowKey={target => target.code} empty="当前目标为现金。"
        columns={[
          {title: "标的", render: target => <button type="button" className="button compact"
            onClick={() => openKline(target.code)}>{target.name} <span className="mono">{target.code}</span></button>},
          {title: "资产", render: target => target.asset_class === "etf" ? "ETF" : "股票"},
          {title: "目标权重", numeric: true, render: target => pct(target.target_weight_pct)},
        ]} />}
  </Panel>;
}
