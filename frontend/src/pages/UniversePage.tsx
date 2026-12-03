import { useQuery } from "@tanstack/react-query";
import { ArrowDown, ArrowUp, Search } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api, type Schema } from "../api/client";
import GlossaryTerm from "../components/GlossaryTerm";
import SecurityCode from "../components/SecurityCode";
import { Empty, PageHeading, QueryNotice, Segmented, Select } from "../components/ui";
import { useCapital, useKline } from "../state";
import { changeClass, decimal, pct, text } from "../utils/format";

type SortKey = "code" | "industry" | "close" | "change_pct" | "pe_ttm" | "dv_ttm" | "valuediv_rank" | "ivol_60d" | "ch4_rank";
const fields: readonly [SortKey, string][] = [
  ["code", "代码 / 简称"], ["industry", "行业"], ["close", "最新价"], ["change_pct", "涨跌幅"],
  ["pe_ttm", "滚动市盈率"], ["dv_ttm", "股息率"], ["valuediv_rank", "低估高息排名"], ["ivol_60d", "60日独立波动"], ["ch4_rank", "CH-4 排名"],
];
const statusName = {open: "正常", suspended: "停牌", up_limit: "涨停", down_limit: "跌停"};
type Preset = "all" | "valuediv50" | "ch4_50" | "held";
const pageSizes = [["30", "30 条"], ["50", "50 条"], ["100", "100 条"], ["all", "全部"]] as const;
type PageSize = typeof pageSizes[number][0];

function display(row: Schema["StockRow"], field: SortKey) {
  if (field === "code") return <SecurityCode code={row.code} name={row.name} />;
  if (field === "industry") return row.industry;
  if (field === "change_pct") return <span className={changeClass(row.change_pct)}>{pct(row.change_pct, true)}</span>;
  if (field === "dv_ttm" || field === "ivol_60d") return pct(row[field]);
  if (field === "valuediv_rank" || field === "ch4_rank") {
    return <>{row[field] == null ? "—" : `#${row[field]}`}{field === "valuediv_rank" && row.in_buffer && " · 缓冲"}</>;
  }
  return decimal(row[field]);
}

export default function UniversePage({selected, embedded = false}: {selected: string | null; embedded?: boolean}) {
  const capital = useCapital();
  const open = useKline();
  const [research, setResearch] = useState(!embedded);
  const visibleFields = research ? fields : fields.filter(([key]) => key !== "ch4_rank");
  const [preset, setPreset] = useState<Preset>("all");
  const [industry, setIndustry] = useState("");
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<{key: SortKey; direction: 1 | -1} | null>(null);
  const [pageSize, setPageSize] = useState<PageSize>("50");
  const [page, setPage] = useState(1);
  const q = search.trim();
  const query = useQuery({queryKey: ["market", "universe", preset, industry, q, capital],
    queryFn: ({signal}) => api.universe({preset, industry, q, capital_rmb: capital}, signal)});
  const data = query.data;
  const items = sort ? [...(data?.items ?? [])].sort((a, b) => {
    const x = a[sort.key], y = b[sort.key];
    if (x == null || y == null) return Number(x == null) - Number(y == null);
    return sort.direction * (typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), "zh-CN"));
  }) : data?.items ?? [];
  const limit = pageSize === "all" ? Math.max(1, items.length) : Number(pageSize);
  const pageCount = Math.max(1, Math.ceil(items.length / limit));
  const activePage = Math.min(page, pageCount);
  const pageItems = items.slice((activePage - 1) * limit, activePage * limit);
  return <>
    {!embedded && <PageHeading title="股票池与因子矩阵" description="全市场矩阵独立视图，与模型推荐页共用同一全池数据源。"
      actions={<Link to="/recommendations" className="button">返回模型推荐</Link>} />}
    <div className="workbench-filters">
      <Segmented<Preset> label="股票池筛选" value={preset} onChange={(choice) => { setPreset(choice); setSort(null); setPage(1); }}
        options={[["all", data ? `全部成分（${data.pool_size}）` : "全部成分"], ["valuediv50", "低估高息前 50"],
          ...(research ? [["ch4_50", "CH-4 前 50"], ["held", "当前持仓"]] as const : [])]} />
      <Select label="行业" value={industry} onChange={(choice) => { setIndustry(choice); setPage(1); }}
        options={[["", "全部行业"], ...(data?.industries ?? []).map((item) => [item, item] as const)]} />
      <label className="workbench-search"><Search size={16} aria-hidden="true" />
        <input type="search" value={search} maxLength={64} onChange={(event) => { setSearch(event.target.value); setPage(1); }}
          placeholder="搜索代码或简称" aria-label="搜索代码或简称" />
      </label>
      {embedded && <label className="workbench-asof"><input type="checkbox" checked={research} onChange={(e) => {
        setResearch(e.currentTarget.checked);
        setSort(null);
        setPage(1);
        if (!e.currentTarget.checked && (preset === "ch4_50" || preset === "held")) setPreset("all");
      }} /> 显示研究列</label>}
      <Select label="每页显示" value={pageSize} options={pageSizes}
        onChange={(choice) => { setPageSize(choice); setPage(1); }} />
    </div>
    <QueryNotice query={query} />
    {data && <p className="workbench-asof">收盘 {text(data.as_of)} · 估值观察日 {text(data.basic_as_of)} · {items.length} 只
      {" · "}<GlossaryTerm term="valuediv" />{" · "}<GlossaryTerm term="ivol" /></p>}
    {data && (items.length ? <div className="table-scroll workbench-table" role="region" aria-label="个股因子矩阵">
      <table className="data-table"><thead><tr>
        {visibleFields.map(([key, label]) => <th key={key} scope="col" className={key !== "code" && key !== "industry" ? "numeric" : ""}
          aria-sort={key === sort?.key ? sort.direction === 1 ? "ascending" : "descending" : undefined}>
          <button className="sort-head" type="button" onClick={() => {
            setSort({key, direction: sort?.key === key && sort.direction === 1 ? -1 : 1});
            setPage(1);
          }}>
            {label}{sort?.key === key && (sort.direction === 1 ? <ArrowUp size={13} /> : <ArrowDown size={13} />)}
          </button>
        </th>)}
        <th scope="col">{research ? "状态与持仓" : "状态"}</th>
      </tr></thead><tbody>
        {pageItems.map((r) => <tr key={r.code} className={`instrument-row ${selected === r.code ? "instrument-selected" : ""}`} onClick={() => open(r.code)}>
          {visibleFields.map(([key]) => <td key={key} className={key !== "code" && key !== "industry" ? "numeric" : ""}>{display(r,key)}</td>)}
          <td><span className={`workbench-badge ${research && r.held_in.length ? "held" : ""}`}>{statusName[r.status]}</span>
            {research && r.held_in.length > 0 && <small className="held-label">{r.held_in.join(" / ")}</small>}</td>
        </tr>)}
      </tbody></table>
    </div> : <Empty />)}
    {data && <nav className="pagination" aria-label="股票池分页">
      <button type="button" className="button compact" disabled={activePage === 1}
        onClick={() => setPage(activePage - 1)}>上一页</button>
      <span className="mono" aria-live="polite">第 {activePage} / {pageCount} 页 · 共 {items.length} 只</span>
      <button type="button" className="button compact" disabled={activePage === pageCount}
        onClick={() => setPage(activePage + 1)}>下一页</button>
    </nav>}
  </>;
}
