import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, errorMessage } from "../api/client";
import type { DataCenterOverview as Overview, DataCenterRun as Run, DataCenterRunRequest, Schema } from "../api/client";
import {
  dataCenterLogQuery, dataCenterOverviewQuery, dataCenterRunQuery, dataCenterRunsQuery, isActiveDataRun,
} from "../api/queries";
import ReadOnlyNotice from "../components/ReadOnlyNotice";
import { DataTable, Empty, PageHeading, Panel, QueryNotice, Select } from "../components/ui";
import { integer, text, timestamp } from "../utils/format";
import DataCenterResults, {sidecarLabel} from "./DataCenterResults";

const lakeLabels: Record<Overview["lake_status"], string> = {
  ready: "就绪", busy: "目录被占用", degraded: "目录读取异常", uninitialized: "待建库", deps_missing: "缺少依赖",
};
const sectionLabels: Record<string, string> = {
  catalog: "目录连接", sync_watermarks: "同步水位", v_cn_futures_inventory_signals: "期货信号视图",
};
type Provider = NonNullable<Schema["DataCenterUsSyncRequest"]["provider"]>;
type Frequency = NonNullable<Schema["DataCenterUsSyncRequest"]["frequency"]>;

const taskLabels: Record<Run["task_type"], string> = {
  ashare_sync: "A 股日更追平", lake_us_sync: "美股同步", lake_us_study: "美股离线回测",
  lake_futures_sync: "国内期货同步",
  lake_futures_sync_phase24: "国内期货同步",
};
const classicFutures = "CU,AL,AU,AG,RB,LH,LC,IF";
const macroFutures = "CU,AL,SN,NI,RB,I,FG,LC,PS,SC,MA,EC,AU,AG,LH,M,P";
const supportedFutures = new Set((macroFutures + ",IF").split(","));
const states: Record<Run["state"], string> = {
  queued: "排队中", running: "执行中", succeeded: "已完成", failed: "失败",
  interrupted: "已中断", cancelled: "已中止",
};
const resultLabels: Record<string, string> = {
  latest_session: "最新交易日", updated_count: "更新会话", observations: "回测会话", verdict: "裁决",
  execution_granularity: "执行粒度", raw_bars_1d: "日线", raw_bars_1m: "分钟线", splits: "拆合股",
  dividends: "分红", daily_pit_factors: "复权因子", contracts: "合约", daily_bars: "日线",
  dominant_map: "主力映射", warehouse_receipts: "仓单",
};
const sourceLabels = {
  tushare_ready: "Tushare", alpaca_ready: "Alpaca", massive_rest_ready: "Massive REST",
  massive_s3_ready: "Massive S3",
} as const;

function RunBadge({state}: {state: Run["state"]}) {
  const tone = state === "succeeded" ? "risk-candidate"
    : state === "failed" || state === "interrupted" ? "risk-observer" : "risk-volcap";
  return <span className={"badge " + tone}>{states[state]}</span>;
}

function Ready({label, ready, on = "就绪", off = "未配置"}: {
  label: string; ready: boolean; on?: string; off?: string;
}) {
  return <span className={"badge " + (ready ? "risk-candidate" : "")}>
    <span aria-hidden="true">●</span> {label} {ready ? on : off}
  </span>;
}

function DateField({label, value, onChange}: {label: string; value: string; onChange: (value: string) => void}) {
  return <label className="field"><span>{label}</span>
    <input type="date" value={value} onChange={(event) => onChange(event.currentTarget.value)} />
  </label>;
}

function Consent({checked, onChange, source}: {checked: boolean; onChange: (value: boolean) => void; source: string}) {
  return <label className="data-center-check"><input type="checkbox" checked={checked}
    onChange={(event) => onChange(event.currentTarget.checked)} />允许 {source} 行情网络请求</label>;
}

function TaskCards({overview, ashareBusy, lakeBusy, submit}: {
  overview: Overview;
  ashareBusy: boolean;
  lakeBusy: boolean;
  submit: (payload: DataCenterRunRequest) => void;
}) {
  const {environment: env, ashare_status: cn, lake_status} = overview;
  const [skip, setSkip] = useState(false);
  const [aConsent, setAConsent] = useState(false);
  const [uConsent, setUConsent] = useState(false);
  const [fConsent, setFConsent] = useState(false);
  const [provider, setProvider] = useState<Provider>("alpaca");
  const [frequency, setFrequency] = useState<Frequency>("monthly");
  const [tax, setTax] = useState("30");
  const [usStart, setUsStart] = useState("2020-01-02");
  const [usEnd, setUsEnd] = useState("");
  const [isEnd, setIsEnd] = useState("2024-06-28");
  const [fStart, setFStart] = useState("2019-12-25");
  const [fEnd, setFEnd] = useState("");
  const [fProducts, setFProducts] = useState(classicFutures);
  const usCredential = provider === "alpaca" ? env.credentials.alpaca_ready : env.credentials.massive_rest_ready;
  const canLake = !env.api_read_only && env.lake_deps_ready && !lakeBusy && lake_status !== "busy";
  const validStudy = !!usStart && usStart < isEnd && (!usEnd || isEnd < usEnd)
    && tax !== "" && Number(tax) >= 0 && Number(tax) <= 100;
  const studyParams = {start_date: usStart, end_date: usEnd || null, is_end: isEnd, frequency, dividend_tax: Number(tax) / 100};
  const products = fProducts.toUpperCase().split(",").map((code) => code.trim());
  const validProducts = products.every((code) => supportedFutures.has(code)) && new Set(products).size === products.length;
  const futuresDisabled = !canLake || !fConsent || !env.credentials.tushare_ready || !validProducts
    || !fStart || (!!fEnd && fEnd < fStart);

  return <>
    <div className="data-center-env" aria-label="数据源与运行环境">
      {(Object.keys(sourceLabels) as (keyof typeof sourceLabels)[]).map((key) =>
        <Ready key={key} label={sourceLabels[key]} ready={env.credentials[key]} />)}
      <Ready label="DuckDB 研究湖" ready={lake_status === "ready"} off={lakeLabels[lake_status]} />
      <Ready label="自动刷新" ready={env.auto_refresh_enabled} on="开启" off="关闭" />
    </div>
    {(lake_status === "busy" || lake_status === "degraded") && <div className="notice" role="status">
      <p>{overview.lake_diagnostic ?? lakeLabels[lake_status]}</p>
      {Object.entries(overview.lake_coverage ?? {}).map(([key, state]) =>
        <span className="badge" key={key}>{sectionLabels[key] ?? key} · {state === "ok" ? "已读取" : state === "failed" ? "读取失败" : "未读取"}</span>)}
      <p>上次成功读取：{overview.lake_last_success_at ? timestamp(overview.lake_last_success_at) : "暂无记录"}</p>
    </div>}
    {env.api_read_only && <ReadOnlyNotice />}
    <div className="data-center-cards">
      <Panel title="A 股日更追平" description="主账本、三柱 60/40 侧车与 Phase 19">
        <dl className="detail-list">
          <div><dt>最新交易日</dt><dd className="mono">{text(cn.latest_session)}</dd></div>
          <div><dt>三柱侧车</dt><dd>{sidecarLabel(cn.sidecar_state)}</dd></div>
        </dl>
        <label className="data-center-check"><input type="checkbox" checked={skip}
          onChange={(event) => setSkip(event.currentTarget.checked)} />跳过 Phase 19 同步</label>
        <Consent source="A 股" checked={aConsent} onChange={setAConsent} />
        <button type="button" className="button workbench-primary" disabled={env.api_read_only || ashareBusy || !aConsent}
          onClick={() => {
            submit({task_type: "ashare_sync", max_sessions: 15, skip_phase19: skip, allow_market_http: true});
            setAConsent(false);
          }}>追平至最新收盘</button>
      </Panel>
      <Panel title="美股同步与 1 万 USDT 回测" description="SIP 行情续采、点时复权和 ETF 轮动对照">
        <Select label="美股数据源" value={provider} options={[["alpaca", "Alpaca"], ["massive", "Massive"]]}
          onChange={(value) => {setProvider(value); setUConsent(false);}} />
        <details className="inline-details data-center-settings">
          <summary>日期、调仓频率和股息税</summary>
          <div className="data-center-inputs">
            <DateField label="美股开始日" value={usStart} onChange={setUsStart} />
            <DateField label="美股结束日（留空自动选择）" value={usEnd} onChange={setUsEnd} />
            <DateField label="样本内截止日" value={isEnd} onChange={setIsEnd} />
            <Select label="调仓频率" value={frequency} options={[["monthly", "每月"], ["biweekly", "每两周"]]}
              onChange={setFrequency} />
            <label className="field"><span>股息税（%）</span>
              <input type="number" min={0} max={100} step="0.1" value={tax}
                onChange={(event) => setTax(event.currentTarget.value)} />
            </label>
          </div>
          {!validStudy && <p className="warning-text">请核对开始日、样本内截止日、结束日和股息税范围。</p>}
        </details>
        {!usCredential && <p className="muted">请在本地 <code>.env</code> 配置所选数据源的凭据。</p>}
        <Consent source="美股" checked={uConsent} onChange={setUConsent} />
        <div className="data-center-actions">
          <button type="button" className="button workbench-primary"
            disabled={!canLake || !validStudy || !uConsent || !usCredential}
            onClick={() => {
              submit({...studyParams, task_type: "lake_us_sync", provider, timeframe: "1m", probe_days: 60,
                run_study: true, allow_market_http: true});
              setUConsent(false);
            }}>同步并跑 1 万 USDT 回测</button>
          <button type="button" className="button" disabled={!canLake || !validStudy || lake_status !== "ready"}
            onClick={() => submit({...studyParams, task_type: "lake_us_study", execution: "auto", allow_market_http: false})}>
            仅离线重跑回测
          </button>
        </div>
      </Panel>
      <Panel title="国内期货同步">
        <div className="data-center-actions">
          <button type="button" className="button" onClick={() => setFProducts(classicFutures)}>经典 8 品种</button>
          <button type="button" className="button" onClick={() => setFProducts(macroFutures)}>宏观 17 商品</button>
        </div>
        <label className="field"><span>期货品种（逗号分隔）</span>
          <input value={fProducts} onChange={(event) => setFProducts(event.currentTarget.value)} />
        </label>
        <div className="data-center-inputs">
          <DateField label="期货开始日" value={fStart} onChange={setFStart} />
          <DateField label="期货结束日（留空自动选择）" value={fEnd} onChange={setFEnd} />
        </div>
        {!env.credentials.tushare_ready && <p className="muted">请在本地 <code>.env</code> 配置 Tushare 凭据。</p>}
        <Consent source="期货" checked={fConsent} onChange={setFConsent} />
        <button type="button" className="button workbench-primary" disabled={futuresDisabled}
          onClick={() => {
            const task_type = products.every((code) => classicFutures.split(",").includes(code))
              ? "lake_futures_sync" : "lake_futures_sync_phase24";
            submit({task_type, products, start_date: fStart, end_date: fEnd || null, allow_market_http: true});
            setFConsent(false);
          }}>断点续采期货</button>
      </Panel>
    </div>
  </>;
}

function resultText(run: Run) {
  const fields = Object.entries(run.result_summary ?? {}).filter(([key, value]) => key in resultLabels && value != null);
  return fields.length ? fields.map(([key, value]) => resultLabels[key] + " " + value).join(" · ") : run.message;
}

function RunConsole({run, log, truncated, canCancel, cancel}: {
  run: Run; log: string | undefined; truncated?: boolean; canCancel: boolean; cancel: () => void;
}) {
  const [scroll, setScroll] = useState(true);
  const terminal = useRef<HTMLPreElement>(null);
  useEffect(() => {
    if (scroll && terminal.current) terminal.current.scrollTop = terminal.current.scrollHeight;
  }, [log, scroll]);
  return <Panel title="实时进度与日志" description={taskLabels[run.task_type]}
    actions={isActiveDataRun(run) && <button type="button" className="button compact" onClick={cancel}
      disabled={!canCancel}>中止任务（支持续传）</button>}>
    <div className="data-center-progress">
      <RunBadge state={run.state} />
      <strong>{run.stage}</strong>
      <progress aria-label="任务进度" max={100} value={run.progress_pct ?? 0} />
      <span className="mono">{run.progress_pct ?? 0}%</span>
    </div>
    <div className="data-center-run-details">
      <span>{run.message}</span><span className="mono">{run.completed_units ?? 0} / {run.total_units ?? 0} 步</span>
      {run.current_item && <span className="mono">{run.current_item}</span>}
      <span className="mono">已用 {integer(run.elapsed_seconds)} 秒</span>
    </div>
    {!isActiveDataRun(run) && run.result_summary && <p>{resultText(run)}</p>}
    <div className="data-center-log-tools">
      <label className="data-center-check"><input type="checkbox" checked={scroll}
        onChange={(event) => setScroll(event.currentTarget.checked)} />自动滚到底部</label>
      {truncated && <span className="muted">仅显示日志尾部</span>}
    </div>
    <pre className="data-center-console mono" aria-label="任务日志" tabIndex={0} ref={terminal}>
      {log || "暂无日志"}
    </pre>
  </Panel>;
}

const invalidatedGroups = new Set(["data-center", "health", "shadow", "tickets", "observer", "workbench", "ops"]);

export default function DataCenterPage() {
  const cache = useQueryClient();
  const overview = useQuery(dataCenterOverviewQuery);
  const history = useQuery(dataCenterRunsQuery);
  const [selection, setSelection] = useState("");
  const selected = selection || history.data?.find(isActiveDataRun)?.id || "";
  const detail = useQuery(dataCenterRunQuery(selected));
  const run = detail.data ?? history.data?.find((row) => row.id === selected);
  const logs = useQuery(dataCenterLogQuery(selected, isActiveDataRun(run)));
  const seenActive = useRef(new Set<string>());
  const seenFinished = useRef(new Set<string>());

  const submit = useMutation({
    mutationFn: api.startDataCenterRun,
    onSuccess: (result) => {
      seenActive.current.add(result.id);
      cache.setQueryData(dataCenterRunQuery(result.id).queryKey, result);
      setSelection(result.id);
      void cache.invalidateQueries({queryKey: ["data-center", "runs"]});
    },
  });
  const cancel = useMutation({
    mutationFn: api.cancelDataCenterRun,
    onSuccess: (result) => {
      cache.setQueryData(dataCenterRunQuery(result.id).queryKey, result);
      void cache.invalidateQueries({queryKey: ["data-center"]});
    },
  });

  useEffect(() => {
    const candidates = [...(history.data ?? []), ...(run ? [run] : [])];
    for (const item of candidates) {
      if (isActiveDataRun(item)) seenActive.current.add(item.id);
    }
    for (const item of candidates) {
      if (isActiveDataRun(item) || !seenActive.current.has(item.id) || seenFinished.current.has(item.id)) continue;
      seenFinished.current.add(item.id);
      if (item.state === "succeeded") {
        void cache.invalidateQueries({predicate: ({queryKey}) => invalidatedGroups.has(String(queryKey[0]))});
      } else {
        void cache.invalidateQueries({queryKey: ["data-center"]});
      }
    }
  }, [cache, history.data, run]);

  const error = submit.error ?? cancel.error;
  const active = [...(history.data ?? []), ...(run ? [run] : [])].filter(isActiveDataRun);
  const ashareBusy = overview.data?.active_locks.ashare_busy || active.some((item) => item.task_type === "ashare_sync")
    || (submit.isPending && submit.variables?.task_type === "ashare_sync");
  const lakeBusy = overview.data?.active_locks.lake_busy || active.some((item) => item.task_type !== "ashare_sync")
    || (submit.isPending && submit.variables?.task_type !== "ashare_sync");

  return <div className="page data-center-page">
    <PageHeading title="数据中心" description="更新本地账本与研究湖，查看运行进度和多市场结果"
      actions={<Link to="/ops" className="button">运维与完整性</Link>} />
    {(overview.isError || overview.isPending) && <QueryNotice query={overview} />}
    {overview.data && <TaskCards overview={overview.data} ashareBusy={ashareBusy} lakeBusy={lakeBusy}
      submit={(request) => {cancel.reset(); submit.mutate(request);}} />}
    {error && <p className="notice error-notice" role="alert">{errorMessage(error)}</p>}
    {selected && (detail.isError || logs.isError) && <QueryNotice query={detail.isError ? detail : logs} />}
    {run && <RunConsole key={run.id} run={run} log={logs.data?.text} truncated={logs.data?.truncated}
      canCancel={overview.data?.environment.api_read_only === false && !cancel.isPending}
      cancel={() => {submit.reset(); cancel.mutate(run.id);}} />}
    {overview.data && <DataCenterResults overview={overview.data} />}
    <Panel title="历史运行记录">
      {(history.isError || history.isPending) && <QueryNotice query={history} />}
      {!history.isPending && history.data && (history.data.length === 0 ? <Empty label="暂无数据中心任务" /> :
        <DataTable label="历史运行记录" rows={history.data} rowKey={(row) => row.id} columns={[
          {title: "任务", render: (row) => <button type="button" className="button compact"
            aria-pressed={row.id === selected} onClick={() => setSelection(row.id)}>{taskLabels[row.task_type]}</button>},
          {title: "状态", render: (row) => <RunBadge state={row.state} />},
          {title: "进度", numeric: true, render: (row) => <span className="mono">{row.progress_pct ?? 0}%</span>},
          {title: "提交时间", render: (row) => <span className="mono">{timestamp(row.created_at)}</span>},
          {title: "完成时间", render: (row) => <span className="mono">{timestamp(row.finished_at)}</span>},
          {title: "退出码", numeric: true, render: (row) => integer(row.exit_code)},
          {title: "结果", render: resultText},
        ]} />)}
    </Panel>
  </div>;
}
