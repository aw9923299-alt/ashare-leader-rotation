import { useQuery } from "@tanstack/react-query";
import { ArrowDown, ArrowRight, ClipboardList, Wallet } from "lucide-react";
import { Link } from "react-router-dom";
import { api, type Schema } from "../api/client";
import { useCapital } from "../state";

const actionLabels: Record<Schema["DailyBrief"]["action_level"], string> = {
  ACTION_REQUIRED: "今日有操作",
  SIGNAL_TONIGHT: "今晚出信号",
  HOLD_STEADY: "今日安心持有",
  DATA_PENDING: "等待数据更新",
};

export default function DailyBriefCard() {
  const capital = useCapital();
  const query = useQuery({queryKey: ["shadow", "daily-brief", capital],
    queryFn: ({signal}) => api.dailyBrief({capital_rmb: capital}, signal), refetchInterval: 60_000});
  const brief = query.data;
  const state = brief?.action_level ?? "DATA_PENDING";
  return <section className="daily-brief" aria-labelledby="daily-brief-title">
    <div className="brief-main">
      <div className="brief-heading">
        <h2 id="daily-brief-title">今日待办</h2>
        <span className={`brief-state state-${state.toLowerCase()}`}><span aria-hidden="true" />{actionLabels[state]}</span>
        {brief && <time dateTime={brief.today_cn}>{brief.today_cn}</time>}
      </div>
      <p className="brief-headline">{brief?.headline ?? (query.isError ? "今日待办暂未载入，请刷新后再核对。" : "正在读取最新账本和信号。")}</p>
      {brief && <ul className="brief-bullets">
        {brief.bullets.map(({tag, text, tone}) => <li className={tone === "warning" ? "brief-warning" : ""} key={tag}>
          <strong>{tag}</strong><span>{text}</span>
        </li>)}
      </ul>}
    </div>
    <div className="brief-actions">
      <Link to="/tickets" className="button brief-primary"><ClipboardList size={16} aria-hidden="true" />去核对开盘指令单<ArrowRight size={15} aria-hidden="true" /></Link>
      <Link to="/wallet" className="button"><Wallet size={16} aria-hidden="true" />去记一笔实盘账<ArrowRight size={15} aria-hidden="true" /></Link>
    </div>
    {brief && <div className="brief-footer"><p>{brief.observer_tip}</p>
      <a href="#phase12-observer">查看观察区 <ArrowDown size={14} aria-hidden="true" /></a>
    </div>}
  </section>;
}
