import { useIsFetching, useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, ArrowRight, ChartNoAxesCombined, ChevronDown, ClipboardList, Database, FlaskConical, Gauge, Layers3, Plus, Radar, RefreshCw, ShieldCheck, Wallet, WalletCards } from "lucide-react";
import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { Link, NavLink, Route, Routes, useLocation } from "react-router-dom";
import { healthQuery, type AssetScope } from "./api/queries";
import ProvenancePopover from "./components/ProvenancePopover";
import { Loading, PageHeading, Segmented } from "./components/ui";
import { AssetScopeContext, assetScopes, KlineContext, WritableContext, useAssetScope } from "./state";
import { text } from "./utils/format";

const DashboardPage = lazy(() => import("./pages/DashboardPage"));
const PositionsPage = lazy(() => import("./pages/PositionsPage"));
const PaperPortfolioPage = lazy(() => import("./pages/PaperPortfolioPage"));
const RecommendationsPage = lazy(() => import("./pages/RecommendationsPage"));
const PlansPage = lazy(() => import("./pages/PlansPage"));
const TicketsPage = lazy(() => import("./pages/TicketsPage"));
const HoldingsFillsPage = lazy(() => import("./pages/HoldingsFillsPage"));
const ResearchPage = lazy(() => import("./pages/ResearchPage"));
const DataCenterPage = lazy(() => import("./pages/DataCenterPage"));
const OpsPage = lazy(() => import("./pages/OpsPage"));
const UniversePage = lazy(() => import("./pages/UniversePage"));
const RadarPage = lazy(() => import("./pages/RadarPage"));
const WalletPage = lazy(() => import("./pages/WalletPage"));
const AccuracyPage = lazy(() => import("./pages/AccuracyPage"));
const StockKlineDrawer = lazy(() => import("./components/StockKlineDrawer"));
const QuickPositionModal = lazy(() => import("./components/QuickPositionModal"));

const personalNavigation = [
  {to: "/", title: "总览驾驶舱", icon: Gauge},
  {to: "/positions", title: "我的持仓", icon: Wallet},
  {to: "/paper", title: "模拟持仓", icon: WalletCards},
  {to: "/recommendations", title: "模型推荐", icon: ChartNoAxesCombined},
  {to: "/plans", title: "交易计划", icon: ClipboardList},
] as const;
const researchNavigation = [
  {to: "/accuracy", title: "预测准确度复盘", icon: Activity},
  {to: "/radar", title: "ETF 雷达与相关性", icon: Radar},
  {to: "/portfolio", title: "持仓与成交", icon: Layers3},
  {to: "/research", title: "研究档案", icon: FlaskConical},
  {to: "/data-center", title: "数据中心", icon: Database},
  {to: "/ops", title: "运维与完整性", icon: ShieldCheck},
] as const;
const legacyTitles: Record<string, string> = {"/wallet": "实盘钱包对账", "/universe": "股票池矩阵", "/tickets": "开盘指令单"};

function AssetScopeSwitcher() {
  const {scope, setScope} = useAssetScope();
  return <Segmented label="资产域" options={assetScopes} value={scope} onChange={setScope} />;
}

function NavigationLinks({items}: {items: typeof personalNavigation | typeof researchNavigation}) {
  return <>{items.map(({to, title, icon: Icon}) => <NavLink to={to} key={to}
    title={to === "/data-center" ? "数据中心 · 日常一键同步与湖仓" : title} end>
    <Icon size={18} strokeWidth={1.75} aria-hidden="true" />
    <span>{title}{to === "/data-center" && <small className="nav-description" aria-hidden="true">日常一键同步与湖仓</small>}</span>
  </NavLink>)}</>;
}

export default function App() {
  const [security, setSecurity] = useState<string | null>(null);
  const [quick, setQuick] = useState(false);
  const [scope, updateScope] = useState<AssetScope>(() => {
    try {
      const saved = localStorage.getItem("workbench-asset-scope");
      return assetScopes.find(([key]) => key === saved)?.[0] ?? "all";
    } catch {return "all";}
  });
  const {pathname} = useLocation();
  useEffect(() => {setSecurity(null);}, [pathname]);
  const [researchPreferred, setResearchPreferred] = useState(() => {
    try {return localStorage.getItem("navigation-research-open") === "true";}
    catch {return false;}
  });
  const researchActive = researchNavigation.some(({to}) => to === pathname);
  const researchOpen = researchActive || researchPreferred;
  const client = useQueryClient();
  const fetching = useIsFetching();
  const health = useQuery(healthQuery);
  const writable = Boolean(health.data) && !health.isError && health.data?.api_read_only !== true;
  const lastObservedSession = useRef<string | null>(null);
  const observedSession = health.data?.latest_session;
  useEffect(() => {
    if (!observedSession) return;
    const previous = lastObservedSession.current;
    lastObservedSession.current = observedSession;
    if (previous && previous !== observedSession) {
      void client.invalidateQueries({predicate: ({queryKey}) => queryKey[0] !== "health"});
    }
  }, [client, observedSession]);
  const title = [...personalNavigation, ...researchNavigation].find((item) => item.to === pathname)?.title ?? legacyTitles[pathname];
  return <AssetScopeContext.Provider value={{scope, setScope: (next) => {
    updateScope(next);
    setSecurity(null);
    try {localStorage.setItem("workbench-asset-scope", next);} catch { /* optional storage */ }
  }}}><WritableContext.Provider value={writable}><KlineContext.Provider value={setSecurity}>
    <a className="skip-link" href="#main-content">跳到主要内容</a>
    <div className="app-shell personal-shell">
      <aside className="sidebar">
        <Link to="/" className="brand" aria-label="个人量化工作台首页">
          <span className="brand-mark"><Activity size={22} strokeWidth={2.15} aria-hidden="true" /></span>
          <span><strong>个人量化工作台</strong><small>多资产持仓与决策</small></span>
        </Link>
        <nav aria-label="主要导航" className="navigation">
          <div className="daily-nav" role="group" aria-labelledby="daily-nav-heading">
            <h2 className="nav-section-label" id="daily-nav-heading">个人工作台</h2>
            <NavigationLinks items={personalNavigation} />
          </div>
          <button type="button" className="nav-disclosure" aria-controls="research-nav" aria-expanded={researchOpen}
            aria-disabled={researchActive} onClick={() => {
              if (researchActive) return;
              const next = !researchPreferred;
              setResearchPreferred(next);
              try {localStorage.setItem("navigation-research-open", String(next));} catch { /* optional storage */ }
            }}>
            <span>研究与后台</span><ChevronDown size={15} aria-hidden="true" />
          </button>
          <div className="research-nav" id="research-nav" hidden={!researchOpen}>
            <NavigationLinks items={researchNavigation} />
          </div>
        </nav>
        <div className="sidebar-footer">
          <div className="panel-mini-line"><span>最新入账交易日</span><span className="mono">{text(observedSession)}</span></div>
          <div className="panel-mini-line"><span>接口版本</span><span className="mono">{text(health.data?.api_version)}</span></div>
        </div>
      </aside>
      <div className="workspace">
        <header className="topbar personal-topbar">
          <AssetScopeSwitcher />
          <div className="topbar-controls">
            <ProvenancePopover health={health.data} failed={health.isError} />
            <button type="button" className="icon-button" title="刷新数据" aria-label="刷新数据"
              onClick={() => void client.invalidateQueries()}>
              <RefreshCw size={16} className={fetching ? "animate-spin" : ""} aria-hidden="true" />
            </button>
            <button type="button" className="button workbench-primary" disabled={!writable}
              title={!writable ? health.data?.api_read_only ? "后端处于只读模式" : "等待 API 确认可写状态" : undefined}
              onClick={() => setQuick(true)}><Plus size={16} aria-hidden="true" />更新持仓</button>
          </div>
        </header>
        <main id="main-content" aria-label={title} className={"workspace-inner " + (security ? "workbench-drawer-open" : "")}>
          <Suspense fallback={<Loading />}>
            <Routes>
              <Route path="/" element={<DashboardPage />} />
              <Route path="/positions" element={<PositionsPage key={scope} onUpdate={() => setQuick(true)} />} />
              <Route path="/paper" element={<PaperPortfolioPage />} />
              <Route path="/recommendations" element={<RecommendationsPage selected={security} />} />
              <Route path="/plans" element={<PlansPage />} />
              <Route path="/accuracy" element={<AccuracyPage />} />
              <Route path="/universe" element={<UniversePage selected={security} />} />
              <Route path="/radar" element={<RadarPage />} />
              <Route path="/wallet" element={<WalletPage />} />
              <Route path="/tickets" element={<TicketsPage />} />
              <Route path="/portfolio" element={<HoldingsFillsPage />} />
              <Route path="/research" element={<ResearchPage />} />
              <Route path="/data-center" element={<DataCenterPage />} />
              <Route path="/ops" element={<OpsPage />} />
              <Route path="*" element={<PageHeading title="页面未找到" description="请使用导航打开工作区。"
                actions={<Link to="/" className="button">回到总览 <ArrowRight size={16} /></Link>} />} />
            </Routes>
          </Suspense>
        </main>
        {security && <Suspense fallback={null}><StockKlineDrawer code={security} close={() => setSecurity(null)} /></Suspense>}
        {quick && <Suspense fallback={null}><QuickPositionModal close={() => setQuick(false)} /></Suspense>}
      </div>
    </div>
  </KlineContext.Provider></WritableContext.Provider></AssetScopeContext.Provider>;
}
