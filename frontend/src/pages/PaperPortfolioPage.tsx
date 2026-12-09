import {useMutation, useQuery} from "@tanstack/react-query";
import {Check, Ellipsis, Plus, RefreshCw, X} from "lucide-react";
import {useEffect, useRef, useState, type FormEvent, type ReactNode} from "react";
import {api, errorMessage, type PaperSchema} from "../api/client";
import {paperCompareQuery, paperModelsQuery, paperPortfoliosQuery, useRefreshPaper} from "../api/queries";
import DefaultModelSignals, {defaultModels} from "../components/DefaultModelSignals";
import EChartBox, {type ChartOption} from "../components/EChartBox";
import {Empty, PageHeading, Panel, QueryNotice, Segmented, Select} from "../components/ui";
import {useWritable} from "../state";
import PaperPortfolioDetails, {money, pct, decimal} from "./PaperPortfolioDetails";

type Portfolio = PaperSchema["PaperPortfolio"];
type Model = PaperSchema["PaperModel"];
type Compare = PaperSchema["PaperCompare"];
type Metric = PaperSchema["PaperMetrics"];
type BootstrapRequest = PaperSchema["Phase26BootstrapDefaultRequest"];
type BootstrapResult = PaperSchema["Phase26BootstrapDefaultResponse"];
type DialogState = {mode: "create"} | {mode: "bootstrap"} | {mode: "edit" | "delete"; portfolio: Portfolio};
const slipOptions = [["l3_2bp", "标准 L3 · 2bp，至少 1 跳"], ["stress_7bp", "重压 · 7bp，至少 1 跳"]] as const;
const filters = [["active", "活跃"], ["archived", "已归档"], ["all", "全部"]] as const;
const alignments = [["common", "公共起点对齐"], ["inception", "各自建仓日归一"]] as const;
const startModes = [["latest", "最新交易日前瞻"], ["backfill", "本地历史回溯起跑"]] as const;
const backfillNote = "历史回溯将重放区间内模型信号，后续是否自动跟单由自动调仓开关决定。";
const compareSorts = [["default", "默认顺序"], ["calmar", "Calmar"], ["total_return_pct", "累计收益"],
  ["max_drawdown_pct", "最大回撤"]] as const;
const readOnly = "后端处于只读保护模式";

function Modal({title, close, children}: {title: string; close: () => void; children: ReactNode}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = dialog.current;
    if (node && typeof node.showModal === "function") node.showModal();
    else node?.setAttribute("open", "");
    return () => {if (node?.open && typeof node.close === "function") node.close();};
  }, []);
  return <dialog ref={dialog} className="snapshot-modal" aria-label={title} onCancel={(e) => {e.preventDefault(); close();}}>
    <header className="drawer-heading"><h2>{title}</h2>
      <button type="button" className="icon-button" aria-label="关闭" onClick={close}><X size={18} /></button>
    </header>
    {children}
  </dialog>;
}

function PortfolioForm({portfolio, models, writable, close, select}: {
  portfolio?: Portfolio; models: Model[]; writable: boolean; close: () => void; select: (id: string) => void;
}) {
  const [name, setName] = useState(portfolio?.name ?? "");
  const [capital, setCapital] = useState("450000");
  const [modelKey, setModel] = useState(portfolio?.model_key ?? models.find(m => m.recommended && m.available)?.key
    ?? models.find(m => m.available)?.key ?? "");
  const [startMode, setStartMode] = useState<"latest" | "backfill">("latest");
  const [day, setDay] = useState("");
  const [auto, setAuto] = useState(portfolio?.auto_rebalance ?? false);
  const [immediate, setImmediate] = useState(false);
  const [slip, setSlip] = useState(portfolio?.slippage_mode ?? "l3_2bp");
  const [notes, setNotes] = useState(portfolio?.notes ?? "");
  const model = models.find(m => m.key === modelKey);
  const anchor = model?.anchors.OOS ?? model?.anchors.IS ?? model?.anchors.W1;
  const refresh = useRefreshPaper();
  const mutation = useMutation({
    mutationFn: () => {
      const fields = {name: name.trim(), auto_rebalance: auto, slippage_mode: slip, notes};
      if (portfolio) return api.patchPaperPortfolio(portfolio.id, fields);
      if (!model?.available) throw new Error("请选择可用模型");
      return api.createPaperPortfolio({...fields, model_key: model.key, benchmark_key: "CSI300_Index",
        initial_cash_cents: Math.round(Number(capital) * 100),
        start_mode: startMode, start_day: startMode === "backfill" ? day : null,
        execute_immediately: startMode === "latest" && auto && immediate});
    },
    onSuccess: async ({portfolio: saved}) => {await refresh(); select(saved.id); close();},
  });
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (writable && name.trim() && (portfolio || model?.available)) mutation.mutate();
  }
  return <form className="snapshot-form" onSubmit={submit}>
    <fieldset disabled={!writable || mutation.isPending}>
      <label className="field">仓位名称<input required autoFocus maxLength={80} value={name}
        onChange={e => setName(e.currentTarget.value)} /></label>
      {!portfolio && <>
        <label className="field">绑定模型<select required value={modelKey} onChange={e => {
          const key = models.find(m => m.key === e.currentTarget.value)?.key;
          if (key) {setModel(key); setDay("");}
        }}>
          <option value="" disabled>选择本地可用模型</option>
          {models.map(m => <option key={m.key} value={m.key} disabled={!m.available}>
            {m.name}{m.recommended ? " · 推荐" : ""}{m.available ? "" : " · 暂不可用"}
          </option>)}
        </select></label>
        {model && <p className="muted">{model.description} 最新信号 {model.latest_signal_day ?? "—"} · 签发参考 Calmar {decimal(anchor?.calmar)}</p>}
        {models.some(m => !m.available) && <details className="muted"><summary>查看暂不可用的模型</summary>
          <ul>{models.filter(m => !m.available).map(m => <li key={m.key}>{m.name} · {m.unavailable_reason}</li>)}</ul>
        </details>}
        <label className="field">初始资金（元）<input type="number" min="0.01" max="1000000000" step="0.01"
          required value={capital} onChange={e => setCapital(e.currentTarget.value)} /></label>
        <div className="paper-control-row">{[10, 30, 45, 100, 200].map(v =>
          <button type="button" className="button compact" key={v} onClick={() => setCapital(String(v * 10000))}>{v} 万</button>)}</div>
        <Select label="起跑模式" value={startMode} options={[["latest", "最新交易日前瞻"], ["backfill", "历史日期回溯试跑"]]}
          onChange={setStartMode} />
        {startMode === "backfill" && <label className="field">历史起跑交易日<input type="date" required value={day}
          min={model?.history_start_day ?? undefined} max={model?.history_end_day ?? undefined}
          onChange={e => setDay(e.currentTarget.value)} />
          <small>{model?.history_start_day ?? "—"} 至 {model?.history_end_day ?? "—"}</small>
          <small>{backfillNote}</small></label>}
      </>}
      <Select label="摩擦口径" value={slip} options={slipOptions} onChange={setSlip} />
      <label className="paper-check"><input type="checkbox" checked={auto} onChange={e => setAuto(e.currentTarget.checked)} />
        每日自动跟随信号调仓</label>
      {!portfolio && auto && startMode === "latest" && <label className="paper-check">
        <input type="checkbox" checked={immediate} onChange={e => setImmediate(e.currentTarget.checked)} />
        创建时按最新可执行信号建仓</label>}
      <label className="field">备注<textarea maxLength={2000} value={notes} onChange={e => setNotes(e.currentTarget.value)} /></label>
    </fieldset>
    {mutation.error && <p role="alert" className="notice error-notice">{errorMessage(mutation.error)}</p>}
    <div className="paper-control-row">
      <button type="button" className="button" onClick={close}>取消</button>
      <button className="button workbench-primary" type="submit"
        disabled={!writable || mutation.isPending || (!portfolio && !model?.available)}>
        {mutation.isPending ? "正在保存…" : portfolio ? "保存配置" : "创建仓位"}
      </button>
    </div>
  </form>;
}

function BootstrapForm({writable, close, done}: {
  writable: boolean; close: () => void; done: (result: BootstrapResult) => Promise<void>;
}) {
  const [capital, setCapital] = useState("450000");
  const [startMode, setStartMode] = useState<BootstrapRequest["start_mode"]>("backfill");
  const [day, setDay] = useState("");
  const [auto, setAuto] = useState(true);
  const [slip, setSlip] = useState<BootstrapRequest["slippage_mode"]>("l3_2bp");
  const mutation = useMutation({mutationFn: api.bootstrapDefaultPaperPortfolios, onSuccess: done});
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (writable && !mutation.isPending) mutation.mutate({
      initial_cash_rmb: Number(capital), start_mode: startMode, start_day: startMode === "backfill" && day ? day : null,
      slippage_mode: slip, auto_rebalance: auto,
    });
  }
  return <form className="snapshot-form" onSubmit={submit}>
    <p className="muted">仅为缺失的模型创建默认仓。已存在的活跃默认仓保留原配置。</p>
    <fieldset disabled={!writable || mutation.isPending}>
      <label className="field">每仓初始资金（元）<input required autoFocus type="number" min="1" max="1000000000"
        step="1" value={capital} onChange={e => setCapital(e.currentTarget.value)} /></label>
      <Select label="起跑模式" value={startMode} options={startModes} onChange={setStartMode} />
      {startMode === "backfill" && <label className="field">历史起跑交易日（可选）
        <input type="date" value={day} onChange={e => setDay(e.currentTarget.value)} />
        <small>留空时按可用模型选取共同最早起跑日。</small>
        <small>{backfillNote}</small>
      </label>}
      <Select label="摩擦口径" value={slip} options={slipOptions} onChange={setSlip} />
      <label className="paper-check"><input type="checkbox" checked={auto} onChange={e => setAuto(e.currentTarget.checked)} />
        每日自动跟随信号调仓</label>
    </fieldset>
    {mutation.error && <p role="alert" className="notice error-notice">{errorMessage(mutation.error)}</p>}
    <div className="paper-control-row">
      <button type="button" className="button" onClick={close}>取消</button>
      <button type="submit" className="button workbench-primary" disabled={!writable || mutation.isPending}>
        {mutation.isPending ? "正在初始化…" : "确认初始化"}
      </button>
    </div>
  </form>;
}

const bootstrapStatuses = {created: "已创建", existing: "已存在", skipped_unavailable: "已跳过"};

function BootstrapReceipt({result}: {result: BootstrapResult}) {
  return <Panel title="默认对比库初始化结果">
    <p role="status">创建 {result.created_count} 仓 · 已存在 {result.existing_count} 仓 · 跳过 {result.skipped_count} 仓
      {result.start_day && ` · 本次起跑日 ${result.start_day}`}</p>
    <ul className="paper-bootstrap-items">{result.items.map(item =>
      <li key={item.model_key}>{item.model_key} · {bootstrapStatuses[item.status]}{item.reason && ` · ${item.reason}`}</li>)}</ul>
  </Panel>;
}

const ranking: {label: string; value: (m: Metric, gap: number | null) => number | null; format: typeof pct; lower?: boolean}[] = [
  {label: "累计收益", value: m => m.total_return_pct, format: pct},
  {label: "CAGR", value: m => m.cagr_pct, format: pct},
  {label: "最大回撤", value: m => m.max_drawdown_pct, format: pct},
  {label: "Calmar", value: m => m.calmar, format: decimal},
  {label: "Sharpe", value: m => m.sharpe, format: decimal},
  {label: "IR", value: m => m.information_ratio, format: decimal},
  {label: "年化单边换手", value: m => m.annual_oneway_turnover_pct, format: pct, lower: true},
  {label: "费用 / 日均净值", value: m => m.fee_average_nav_pct, format: pct, lower: true},
  {label: "偏离官方模型", value: (_, gap) => gap == null ? null : Math.abs(gap),
    format: v => v == null ? "—" : decimal(v) + " bp", lower: true},
];

function compareOption(data: Compare, drawdown: boolean, models: Model[]): ChartOption {
  const common = data.align === "common";
  const palettes = ["#50d4a2", "#7ea4ff", "#ffc061", "#cb98ff", "#ff8097", "#43d6ef"];
  const baseName = (portfolio: Portfolio) => portfolio.is_default_suite
    ? models.find(model => model.key === portfolio.model_key)?.name ?? portfolio.model_key : portfolio.name;
  const idsByName = new Map<string, string[]>();
  for (const {portfolio} of data.items) {
    const name = baseName(portfolio);
    idsByName.set(name, [...(idsByName.get(name) ?? []), portfolio.id]);
  }
  const legendName = (portfolio: Portfolio) => {
    const name = baseName(portfolio);
    const ids = idsByName.get(name) ?? [];
    if (ids.length < 2) return name;
    let length = 8;
    while (length < portfolio.id.length && ids.some(id => id !== portfolio.id && id.startsWith(portfolio.id.slice(0, length)))) {
      length += 1;
    }
    return name + " · " + portfolio.id.slice(0, length);
  };
  const series: NonNullable<ChartOption["series"]> = data.items.map((item, index) => ({
    type: "line", name: legendName(item.portfolio), showSymbol: false, color: palettes[index % palettes.length],
    data: item.curve.map((p, i) => [common ? p.day : i + 1, drawdown ? p.drawdown_pct : p.nav_norm]),
  }));
  if (!drawdown) {
    const longestByStart = new Map<string, Compare["items"][number]>();
    for (const item of data.items) {
      const first = item.curve[0]?.day;
      if (first && item.curve.length > (longestByStart.get(first)?.curve.length ?? 0)) longestByStart.set(first, item);
    }
    for (const item of longestByStart.values()) {
      series.push({type: "line", name: common ? "沪深 300" : "沪深 300（" + legendName(item.portfolio) + "）", showSymbol: false,
        lineStyle: {type: "dashed", color: "#a4b0c1"}, color: "#a4b0c1",
        data: item.curve.map((p, i) => [common ? p.day : i + 1, p.benchmark_nav_norm]),
      });
    }
  }
  return {
    tooltip: {trigger: "axis"}, legend: {type: "scroll", top: 4, left: 9, right: 9, itemGap: 14,
      itemWidth: 18, pageIconColor: "#b3c4dc", pageTextStyle: {color: "#c3cddd"}, textStyle: {color: "#c3cddd"}},
    grid: {left: 12, right: 22, top: 56, bottom: 12, containLabel: true},
    xAxis: common ? {type: "category", data: [...new Set(data.items.flatMap(i => i.curve.map(p => p.day)))].sort()}
      : {type: "value", min: 1, minInterval: 1, axisLabel: {formatter: "{value} 日"}},
    yAxis: {type: "value", scale: true, axisLabel: {formatter: drawdown ? "{value}%" : "{value}"}},
    series,
  };
}

function Comparison({ids, models}: {ids: string[]; models: Model[]}) {
  const [align, setAlign] = useState<Compare["align"]>("common");
  const [sort, setSort] = useState<(typeof compareSorts)[number][0]>("default");
  const query = useQuery(paperCompareQuery(ids, align));
  const data = query.data;
  const items = sort === "default" ? data?.items ?? [] : [...(data?.items ?? [])].sort((a, b) =>
    (b.metrics[sort] ?? -Infinity) - (a.metrics[sort] ?? -Infinity));
  return <Panel title="多仓同台 PK" actions={<Segmented label="净值对齐方式" value={align} options={alignments} onChange={setAlign} />}>
    <QueryNotice query={query} />
    {data && (data.items.some(item => item.curve.length) ? <>
      <p className="muted">{data.align === "common" ? data.common_start_day + " 至 " + data.common_end_day : "横轴为各仓位起跑后的交易日序号"}</p>
      <div className="paper-charts">
        <div><h3>归一化净值</h3><EChartBox label="多仓归一净值" option={compareOption(data, false, models)} /></div>
        <div><h3>动态回撤</h3><EChartBox label="多仓动态回撤" option={compareOption(data, true, models)} /></div>
      </div>
      <div className="paper-control-row"><Select label="对比表排序" value={sort} options={compareSorts} onChange={setSort} /></div>
      <div className="table-scroll" tabIndex={0}><table className="data-table" aria-label="量化能力对比">
        <thead><tr><th scope="col">量化指标</th>{items.map(i => <th className="numeric" scope="col" key={i.portfolio.id}>
          {i.portfolio.name}{i.metrics.short_sample && <small className="paper-subtext">{i.metrics.sessions} 日 · 样本短</small>}
        </th>)}</tr></thead>
        <tbody>{ranking.map(row => {
          const values = items.map(i => row.value(i.metrics, i.official_gap_bp));
          const known = values.filter((v): v is number => v != null);
          const best = row.lower ? Math.min(...known) : Math.max(...known);
          return <tr key={row.label}><th scope="row">{row.label}</th>{values.map((v, i) =>
            <td className={"numeric " + (v === best && known.some(x => x !== best) ? "paper-best" : "")}
              key={items[i].portfolio.id}>{row.format(v)}</td>)}</tr>;
        })}</tbody>
      </table></div>
    </> : <Empty label="所选仓位暂无公共净值区间。可切换对齐方式。" />)}
  </Panel>;
}

export default function PaperPortfolioPage() {
  const writable = useWritable();
  const portfolios = useQuery(paperPortfoliosQuery);
  const models = useQuery(paperModelsQuery);
  const [filter, setFilter] = useState<(typeof filters)[number][0]>("active");
  const [selected, select] = useState<string>();
  const [signalKey, setSignalKey] = useState<Model["key"]>();
  const [checks, setChecks] = useState<string[] | null>(null);
  const [menu, setMenu] = useState<string>();
  const [dialog, setDialog] = useState<DialogState>();
  const [bootstrapResult, setBootstrapResult] = useState<BootstrapResult>();
  const [previewEpoch, setPreviewEpoch] = useState(0);
  const refresh = useRefreshPaper();
  const sync = useMutation({mutationFn: api.syncPaperPortfolios, onSuccess: refresh});
  const manage = useMutation({
    mutationFn: async ({portfolio, remove}: {portfolio: Portfolio; remove?: boolean}) => {
      if (remove) await api.deletePaperPortfolio(portfolio.id);
      else await api.patchPaperPortfolio(portfolio.id, {status: portfolio.status === "active" ? "archived" : "active"});
    },
    onSuccess: async (_, {portfolio, remove}) => {
      if (remove) {
        setChecks(ids => ids?.filter(id => id !== portfolio.id) ?? null);
        setDialog(undefined);
      }
      setMenu(undefined);
      await refresh();
    },
  });
  const list = portfolios.data ?? [];
  const catalog = models.data?.items ?? [];
  const defaultKeys = models.data?.default_comparison_models ?? [];
  const suite = defaultModels(models.data);
  const signalModel = suite.find(model => model.key === signalKey) ?? suite[0];
  const defaultIds = defaultKeys.flatMap(key => {
    const match = list.find(p => p.is_default_suite && p.status === "active" && p.model_key === key);
    return match ? [match.id] : [];
  });
  const missing = defaultKeys.length - defaultIds.length;
  const visible = list.filter(p => filter === "all" || p.status === filter);
  const active = visible.find(p => p.id === selected) ?? visible[0];
  const ids = (checks ?? defaultIds).filter(id => list.some(p => p.id === id));
  const bootstrapButton = defaultKeys.length > 0 && <button className={"button " + (missing ? "workbench-primary" : "")}
    type="button" disabled={!writable || !portfolios.data} title={!writable ? readOnly : undefined}
    onClick={() => setDialog({mode: "bootstrap"})}>
    一键初始化 {defaultKeys.length} 模型默认对比库
    <span className="badge">{missing ? `缺 ${missing}/${defaultKeys.length}` : "已齐备"}</span>
  </button>;
  return <div className="paper-page">
    <PageHeading title="模拟持仓" description="用本地模型信号模拟成交、盯市与复盘口径。"
      actions={<>
        {bootstrapButton}
        <button className="button" type="button" disabled={!writable || sync.isPending}
          title={!writable ? readOnly : undefined} onClick={() => {setPreviewEpoch(value => value + 1); sync.mutate();}}>
          <RefreshCw size={16} className={sync.isPending ? "animate-spin" : ""} aria-hidden="true" />立即同步盯市
        </button>
        <button className="button workbench-primary" type="button" disabled={!writable || !models.data}
          onClick={() => setDialog({mode: "create"})}><Plus size={16} aria-hidden="true" />新建模拟仓位</button>
      </>} />
    {!writable && <p className="notice" role="status">{readOnly}，仓位与流水可查询。</p>}
    <QueryNotice query={models} /><QueryNotice query={portfolios} />
    {(manage.error || sync.error) && <p className="notice error-notice" role="alert">{errorMessage((manage.error ?? sync.error)!)}</p>}
    {sync.data && <p className="notice" role="status"><Check size={15} />补算 {sync.data.nav_days_written} 条净值，新增 {sync.data.fills_written} 笔成交。
      {Object.entries(sync.data.skipped).map(([id, reason]) => <span key={id}>{list.find(p => p.id === id)?.name ?? id} · {reason}</span>)}
    </p>}
    {bootstrapResult && <BootstrapReceipt result={bootstrapResult} />}
    <div className="paper-control-row paper-toolbar">
      <Segmented label="仓位状态" options={filters} value={filter} onChange={setFilter} />
      <div className="paper-control-row">
        {defaultKeys.length > 0 && <button type="button" className="button compact" disabled={!defaultIds.length}
          onClick={() => setChecks(null)}>默认 {defaultKeys.length} 模型 PK</button>}
        <button type="button" className="button compact" disabled={!ids.length} onClick={() => setChecks([])}>清空选择</button>
        <span className="muted">{ids.length ? `已选 ${ids.length} 仓参与 PK` : "勾选两个或更多仓位进行比较"}</span>
      </div>
    </div>
    <div className="paper-cards">
      {visible.map(p => <article className="panel paper-card" key={p.id} data-current={p.id === active?.id}>
        <div className="paper-card-title">
          <button type="button" className="paper-card-select" aria-pressed={p.id === active?.id} onClick={() => select(p.id)}>{p.name}</button>
          <button type="button" className="icon-button" aria-label={p.name + " 仓位操作"} aria-expanded={menu === p.id}
            onClick={() => setMenu(menu === p.id ? undefined : p.id)}><Ellipsis size={17} /></button>
        </div>
        {menu === p.id && <div className="paper-card-menu">
          <button className="button compact" type="button" disabled={!writable || manage.isPending}
            onClick={() => {setMenu(undefined); setDialog({mode: "edit", portfolio: p});}}>编辑配置</button>
          <button className="button compact" type="button" disabled={!writable || manage.isPending}
            onClick={() => manage.mutate({portfolio: p})}>{p.status === "active" ? "归档" : "恢复"}</button>
          <button className="button compact" type="button" disabled={!writable || manage.isPending}
            onClick={() => {setMenu(undefined); setDialog({mode: "delete", portfolio: p});}}>删除仓位</button>
        </div>}
        <div className="paper-control-row">
          <span className="badge">{p.model_key}</span><span className="badge">{p.auto_rebalance ? "自动跟随" : "手动调仓"}</span>
          {p.is_default_suite && <span className="badge paper-bond">默认对比</span>}
          {p.weak_bond_active && <span className="badge paper-bond">弱市切债</span>}
          {p.valuation_status === "cash" && <span className="badge">全现金</span>}
          {p.valuation_status === "stale" && <span className="badge paper-pending">沿用旧价暂估</span>}
          {p.valuation_status === "unpriceable" && <span className="badge paper-pending">持仓缺价，净值待补</span>}
          {p.pending_rebalance && <span className="badge paper-pending">有新信号待调仓</span>}
          {p.qdii_premium_notice && <span className="badge paper-pending" title={p.qdii_premium_notice}>纳指溢价核对</span>}
        </div>
        <dl className="paper-card-kpis"><div><dt>初始资金</dt><dd>{money(p.initial_cash_cents)}</dd></div>
          <div><dt>最新净值</dt><dd>{money(p.nav_cents)}</dd></div>
          <div><dt>累计收益</dt><dd>{pct(p.total_return_pct)}</dd></div>
          <div><dt>最大回撤</dt><dd>{pct(p.max_drawdown_pct)}</dd></div>
        </dl>
        <label className="paper-check"><input type="checkbox" checked={ids.includes(p.id)} aria-label={p.name + " 参与 PK"}
          disabled={ids.length >= 12 && !ids.includes(p.id)} onChange={e => {
            const checked = e.currentTarget.checked;
            setChecks(checked ? [...ids, p.id] : ids.filter(id => id !== p.id));
          }} />参与 PK</label>
      </article>)}
    </div>
    {portfolios.data && !visible.length && <div className="paper-empty">
      <Empty label={filter === "archived" ? "暂无已归档仓位" : filter === "all" ? "暂无模拟仓位" : "暂无活跃模拟仓位"} />
      {filter !== "archived" && bootstrapButton}
    </div>}
    {portfolios.data && !list.length && filter !== "archived" && signalModel &&
      <DefaultModelSignals models={suite} selected={signalModel} onSelect={setSignalKey} />}
    {ids.length >= 2 && <Comparison ids={ids} models={catalog} />}
    {active && <PaperPortfolioDetails key={active.id} portfolio={active} model={catalog.find(m => m.key === active.model_key)}
      previewEpoch={previewEpoch} syncing={sync.isPending} />}
    {dialog && (dialog.mode === "bootstrap"
      ? <Modal title="初始化默认对比库" close={() => setDialog(undefined)}>
          <BootstrapForm writable={writable} close={() => setDialog(undefined)} done={async result => {
            setBootstrapResult(result);
            setChecks(null);
            setFilter("active");
            await refresh();
            setDialog(undefined);
          }} />
        </Modal>
      : dialog.mode === "delete"
      ? <Modal title="删除模拟仓位" close={() => setDialog(undefined)}>
          <p>确认永久删除「{dialog.portfolio.name}」及其持仓、流水和净值？</p>
          <div className="paper-control-row"><button className="button" type="button" onClick={() => setDialog(undefined)}>取消</button>
            <button className="button workbench-primary" type="button" disabled={!writable || manage.isPending}
              onClick={() => manage.mutate({portfolio: dialog.portfolio, remove: true})}>确认删除</button></div>
        </Modal>
      : <Modal title={dialog.mode === "create" ? "新建模拟仓位" : "编辑仓位配置"} close={() => setDialog(undefined)}>
          <PortfolioForm portfolio={dialog.mode === "edit" ? dialog.portfolio : undefined} models={catalog}
            writable={writable} close={() => setDialog(undefined)} select={select} />
        </Modal>)}
  </div>;
}
