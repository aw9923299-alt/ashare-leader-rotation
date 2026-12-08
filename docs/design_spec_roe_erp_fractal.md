# 设计规范：路线 A（行业中性盈利质量）与路线 C（ERP 底部解锁阀及严格确认分型止损）数学定义

> 只读修订索引：[PR #28 实施补遗 v1.1](design_spec_roe_erp_fractal_addendum_v1_1.md)。

- **文档状态**：`DRAFT / PRE-REGISTERED MATH SPEC`（事前锁定设计规范，仅归档定义，暂不改动现役策略参数）
- **适用范围**：`PIT300_ex688`（及后续 `PIT500 / PIT800` 扩池）L3 真实摩擦研究层（`research/v2` / `v3`）
- **隔离声明**：本规范严禁触碰冻结引擎（`engine.py`、`offline/engine.js`）、历史 OpenAPI 契约及既有签发账本；所有研究脚本须在 `forbid_http()`、`market_http_requests == 0` 条件下通过因果不变量测试，并在 `IS (2016-01-04 ~ 2023-01-20)` 唯一落锁、`OOS (2023-01-21 ~ 2026-11-20)` 只读一次加 200 次 20 日块配对置换裁决。

---

## 一、路线 A：行业中性盈利质量（`ROE_TTM + ΔROE_YoY`）

### 1.1 因果可见财报集（杜绝重述与盘后偷看）

设证券 $i$ 在交易日 $t$ 的盘后信号截面（次交易日 $t+1$ 开盘执行）所允许读取的合并财报集合为 $\mathcal{F}_{i,t}$，必须同时满足 4 条硬过滤：

1. **合并报表口径**：$\text{report\_type} = \text{"1"}$；
2. **严格首发版本**：$\text{update\_flag} = \text{"0"}$（严禁读取事后财务重述覆盖历史）；
3. **严格因果可见日**：$\text{f\_ann\_date} < t$（剔除当日盘后公告，确保最晚在 $t$ 日开盘前已公开发布；若 `f_ann_date` 缺失则回退至 `ann_date`，两者皆缺则丢弃）；
4. **时效性门限**：最新可见报告期期末 $p^*(i,t) = \max \{ p \in \mathcal{F}_{i,t} \}$ 须满足自然日间隔 $t - p^*(i,t) \le 210$ 天（超过 7 个月未披露新季报的标的置为 $\text{NULL}$）。

记最新可见报告期 $p^*(i,t)$ 对应的财年与季度为 $(y, q)$，其中 $q \in \{1, 2, 3, 4\}$。

### 1.2 中国会计累计数转 TTM 与单季盈利公式

A 股利润表归母净利润 `n_income_attr_p` 为**年初至今累计数**，记为 $NI^{\text{cum}}_{i,y,q}$；资产负债表归母净资产 `total_hldr_eqy_exc_min_int` 为**时点存量**，记为 $E_{i,y,q}$。所有参与运算的报告期均必须全部属于 $\mathcal{F}_{i,t}$，缺项直接置 $\text{NULL}$，严禁插值。

- **滚动十二个月归母净利润（TTM）**：
  $$NI^{\text{TTM}}_{i,t} = \begin{cases} NI^{\text{cum}}_{i,y,4}, & q = 4 \\ NI^{\text{cum}}_{i,y,q} + NI^{\text{cum}}_{i,y-1,4} - NI^{\text{cum}}_{i,y-1,q}, & q \in \{1, 2, 3\} \end{cases}$$

- **单季归母净利润（去除累计扭曲）**：
  $$NI^{\text{Q}}_{i,y,q} = \begin{cases} NI^{\text{cum}}_{i,y,1}, & q = 1 \\ NI^{\text{cum}}_{i,y,q} - NI^{\text{cum}}_{i,y,q-1}, & q \in \{2, 3, 4\} \end{cases}$$

- **期初期末平均归母净资产与负净资产硬保护**：
  $$\bar{E}^{\text{TTM}}_{i,t} = \frac{E_{i,y,q} + E_{i,y-1,q}}{2}, \qquad \bar{E}^{\text{Q}}_{i,y,q} = \frac{E_{i,y,q} + E_{\text{prev}(y,q)}}{2}$$
  其中 $\text{prev}(y,q)$ 为上一季度末（$q=1$ 时取 $(y-1, 4)$，否则取 $(y, q-1)$）。
  **硬保护条件**：必须满足 $E_{i,y,q} > 0 \land E_{i,y-1,q} > 0$（计算单季时为 $E_{i,y,q} > 0 \land E_{\text{prev}(y,q)} > 0$），否则对应指标置 $\text{NULL}$（防止资不抵债且亏损时出现负负得正的虚假高 ROE）。

- **盈利水平与盈利改善斜率（q-factor 核心双项）**：
  $$\text{ROE}^{\text{TTM}}_{i,t} = \frac{NI^{\text{TTM}}_{i,t}}{\bar{E}^{\text{TTM}}_{i,t}}, \qquad \text{ROE}^{\text{Q}}_{i,y,q} = \frac{NI^{\text{Q}}_{i,y,q}}{\bar{E}^{\text{Q}}_{i,y,q}}$$
  $$\Delta \text{ROE}^{\text{YoY}}_{i,t} = \text{ROE}^{\text{Q}}_{i,y,q} - \text{ROE}^{\text{Q}}_{i,y-1,q}$$
  采用单季同比差分（YoY）天然消除行业季节性，且在银行、保险、周期、科技全行业口径完全一致，无需金融股会计豁免。

### 1.3 行业内中性化秩合成（适配小行业边界）

设 $U_t$ 为交易日 $t$ 有效开市截面，记 $S_k(t) = \{ i \in U_t : \text{ind}(i,t) = k \land x_{i,t} \text{ 有限} \}$ 为行业 $k$ 在指标 $x \in \{\text{ROE}^{\text{TTM}}, \Delta \text{ROE}^{\text{YoY}}\}$ 上的有效集合。统一采用与 `core/factor_court.py` 同源的 **Midrank 百分位秩**（天然免疫极值）：

$$r^{(\text{ind})}_{i,t}(x) = \frac{\text{midrank}_{S_k(t)}(x_{i,t}) - 0.5}{|S_k(t)|} \in (0, 1), \qquad r^{(\text{all})}_{i,t}(x) = \frac{\text{midrank}_{U_t}(x_{i,t}) - 0.5}{|U_t|} \in (0, 1)$$

针对成分偏少的细分行业，采用连续收缩（Shrinkage，行业样本锚 $N_0 = 5$）：

$$\lambda_k(t) = \frac{|S_k(t)|}{|S_k(t)| + N_0}, \qquad \tilde{r}_{i,t}(x) = \lambda_k(t)\, r^{(\text{ind})}_{i,t}(x) + \bigl(1 - \lambda_k(t)\bigr)\, r^{(\text{all})}_{i,t}(x)$$

**事前固定合成因子（等权，严禁 IS 权重寻优）**：

$$Q^{\text{ind}}_{i,t} = \frac{1}{2}\,\tilde{r}_{i,t}\!\left(\text{ROE}^{\text{TTM}}\right) + \frac{1}{2}\,\tilde{r}_{i,t}\!\left(\Delta \text{ROE}^{\text{YoY}}\right)$$

> **工程复用说明**：后续进入实现阶段时，直接剪裁复用既有 `income` + `balancesheet` PIT 采集与 TTM 视图逻辑（剥离在金融股上失真的 `cashflow` 与稀疏的 `repurchase`），并与 `report_rc` 卖方预期修正及 `stk_holdertrade` 减持排雷正交检验。

---

## 二、路线 C1：沪深 300 股债性价比（`ERP`）底部右侧解锁状态机

### 2.1 指标定义与因果滚动分位

在交易日 $t$ 收盘，定义沪深 300 股债风险溢价（Equity Risk Premium）：

$$\text{ERP}_t = \frac{1}{\text{PE}^{\text{TTM}}_{\text{CSI300},\,t}} - y^{(10\text{Y})}_{\text{CGB},\,t}$$

- $\text{PE}^{\text{TTM}}_{\text{CSI300}, t}$：沪深 300 指数当日收盘滚动市盈率（或由 `PIT300` 成分股自由流通市值加权盈利收益率精确计算）；
- $y^{(10\text{Y})}_{\text{CGB}, t}$：中债 10 年期国债到期收益率（小数口径，如 `2.10%` 记为 `0.021`），严格取当日收盘已发布值。

使用**严格因果滚动 5 年窗口**（$W = 1260$ 个交易日，历史早期不足 5 年时要求至少 $W_{\min} = 252$ 日并做扩张窗口，严禁全样本分位）计算估值安全垫分位：

$$P_{\text{ERP}}(t) = \frac{1}{|\mathcal{W}_t|} \sum_{\tau \in \mathcal{W}_t} \mathbb{I}\!\left(\text{ERP}_\tau \le \text{ERP}_t\right), \qquad \mathcal{W}_t = \{\max(1, t - W + 1), \dots, t\}$$

### 2.2 与现役 `M200` 及国债保护伞的耦合状态机

记现役 `M200` 迟滞状态为 $S^{\text{M200}}_t \in \{\text{strong}, \text{weak}\}$。定义增强后的进攻腿宏观状态 $S^{\text{macro}}_t \in \{\text{strong}, \text{unlocked\_neutral}, \text{weak}\}$：

1. **强势态**：只要 $S^{\text{M200}}_t = \text{strong}$，直接置 $S^{\text{macro}}_t = \text{strong}$；
2. **底部右侧解锁（`weak` $\to$ `unlocked_neutral`）**：当 $S^{\text{M200}}_t = \text{weak}$ 且同时满足极高估值安全垫与右侧止跌确认：
   $$P_{\text{ERP}}(t) \ge 0.80 \quad \land \quad \left(\text{Close}_{300,t} > \text{MA}_{20}(t) \;\land\; \text{Close}_{300,t} > \text{Close}_{300,t-5}\right)$$
   （可选附加对照：将右侧项替换为“近 10 日内触发行业级 `B3` 超跌反转且站上 $\text{MA}_{20}$”）；
3. **解锁失效回退（`unlocked_neutral` $\to$ `weak`）**：设 `2%` 迟滞带防反复打脸：
   $$\text{Close}_{300,t} < 0.98 \cdot \text{MA}_{20}(t)$$
4. **进攻腿资金映射**：

| 宏观状态 $S^{\text{macro}}_t$ | 进攻腿股票 / 宽基 ETF 权重 | 5 年国债 ETF（`511010.SH`）权重 | 目标作用 |
| :--- | :---: | :---: | :--- |
| **`strong`** | `100%` | `0%` | 完整承接牛市主升浪 |
| **`unlocked_neutral`** | `50%` | `50%` | 缓解 `MA200` 深度滞后时的底部右侧踏空 |
| **`weak`** | `0%` | `100%` | 消除弱势期宽基权益负期望拖累 |

---

## 三、路线 C2：严格因果缠论几何（包含合并 + 零重绘确认分型）与结构性止损

严禁引入依赖未来 K 线回溯修改起点的“笔延伸”或“重绘背驰”。本规范采用**纯在线单调栈状态机**，从数学上保证零未来泄露与零重绘。

### 3.1 时点复权与因果 K 线包含关系合并

在交易日 $t$，对单只标的按**截至 $t$ 日的已知复权因子**计算相对后复权序列（$\tilde{X}_\tau = X_\tau \cdot \text{adj\_factor}_\tau$），不依赖 $t$ 日之后的除权事件。

维护合并 K 线栈 $\mathcal{B}^{(t)} = \bigl[(\bar{H}_1, \bar{L}_1), \dots, (\bar{H}_m, \bar{L}_m)\bigr]$。当 $t$ 日收盘新 K 线 $(\tilde{H}_t, \tilde{L}_t)$ 到达时（停牌日跳过）：

1. **包含判定**：
   $$\text{Contained}(m, t) \iff \bigl(\tilde{H}_t \le \bar{H}_m \land \tilde{L}_t \ge \bar{L}_m\bigr) \;\lor\; \bigl(\tilde{H}_t \ge \bar{H}_m \land \tilde{L}_t \le \bar{L}_m\bigr)$$
2. **方向判定与栈顶更新**：
   - 若 $\text{Contained}(m, t)$ 为假：直接将 $(\tilde{H}_t, \tilde{L}_t)$ 压栈成为新栈顶 $m+1$；
   - 若 $\text{Contained}(m, t)$ 为真：仅依赖栈顶前两根已无包含关系的 K 线定方向：
     $$d_m = \begin{cases} +1 \text{（向上包含）}, & m = 1 \text{ 或 } \bar{H}_m > \bar{H}_{m-1} \\ -1 \text{（向下包含）}, & m \ge 2 \text{ 且 } \bar{H}_m < \bar{H}_{m-1} \end{cases}$$
     按方向仅更新栈顶 $m$（**永不修改 $1, \dots, m-1$**）：
     $$(\bar{H}'_m, \bar{L}'_m) = \begin{cases} \bigl(\max(\bar{H}_m, \tilde{H}_t),\; \max(\bar{L}_m, \tilde{L}_t)\bigr), & d_m = +1 \\ \bigl(\min(\bar{H}_m, \tilde{H}_t),\; \min(\bar{L}_m, \tilde{L}_t)\bigr), & d_m = -1 \end{cases}$$

### 3.2 零重绘确认分型及其单调不变性证明

在每次新 K 线压栈使栈长增至 $m \ge 3$ 的交易日 $t$，检查索引 $m-1$ 是否构成严格分型：

- **确认底分型（Confirmed Bottom Fractal）**：
  $$\bar{L}_{m-1} < \bar{L}_{m-2} \;\land\; \bar{L}_{m-1} < \bar{L}_m \;\land\; \bar{H}_{m-1} < \bar{H}_{m-2} \;\land\; \bar{H}_{m-1} < \bar{H}_m$$
  成立时登记底分型低点 $L^* = \bar{L}_{m-1}$，**确认时间戳严格记为 $t_{\text{conf}} = t$**（绝不回填到 $t-1$）。

- **确认顶分型（Confirmed Top Fractal）**：
  $$\bar{H}_{m-1} > \bar{H}_{m-2} \;\land\; \bar{H}_{m-1} > \bar{H}_m \;\land\; \bar{L}_{m-1} > \bar{L}_{m-2} \;\land\; \bar{L}_{m-1} > \bar{L}_m$$
  成立时登记顶分型高点 $H^* = \bar{H}_{m-1}$，确认时间戳严格记为 $t_{\text{conf}} = t$。

- **零重绘证明**：当 $t$ 日压栈 $m$ 触发底分型确认时，必有 $\bar{H}_m > \bar{H}_{m-1}$，故 $d_m = +1$（向上包含）。此后即便出现被 $m$ 包含的 K 线，向上包含取 $(\max, \max)$，必然维持 $\bar{H}'_m \ge \bar{H}_m > \bar{H}_{m-1}$ 且 $\bar{L}'_m \ge \bar{L}_m > \bar{L}_{m-1}$——**任何后续包含合并均不可能推翻已确认底分型**。顶分型满足 $d_m = -1$（向下包含取 $\min$），同理单调不变。

### 3.3 最小独立间隔过滤、中枢状态机与只升不降结构止损

维护交替的有效结构高低点序列 $\{(H^*_j, k^H_j)\}$ 与 $\{(L^*_j, k^L_j)\}$（仅使用 $t_{\text{conf}} \le t$ 的事件）：仅当新分型与前一个反向有效分型的合并 K 线索引差 $k_{\text{new}} - k_{\text{prev}} \ge 4$ 且波幅 $|\text{Pivot}_{\text{new}} - \text{Pivot}_{\text{prev}}| \ge 1.5 \cdot \text{ATR}_{14}(t)$ 时，才记为有效结构拐点。

1. **中枢 vs 主升状态识别（辅助刻画 `T2` 与 `T3`）**：
   取截至 $t$ 日最近两个有效结构顶 $H^*_1, H^*_2$ 与底 $L^*_1, L^*_2$，定义中枢上下沿：
   $$ZG_t = \min(H^*_1, H^*_2), \qquad ZD_t = \max(L^*_1, L^*_2)$$
   - **脱离中枢主升态（对应 `T3` 锁筹防卖飞）**：$L^*_2 > L^*_1 \;\land\; H^*_2 > H^*_1 \;\land\; \tilde{C}_t > ZG_t$；
   - **中枢箱体震荡态（对应 `T2` 逢高锁利）**：$ZG_t > ZD_t \;\land\; ZD_t \le \tilde{C}_t \le ZG_t$。

2. **只升不降的混合结构止损（替代滞后 `MA60` 硬砍仓）**：
   设标的于 $t_0$ 日以真实开盘价买入（转为同口径复权价 $\tilde{P}_{\text{entry}}$）：
   - **初始硬底线**：
     $$S_{t_0} = \tilde{P}_{\text{entry}} - 2.5 \cdot \text{ATR}_{14}(t_0 - 1)$$
   - **逐日棘轮上移（$t > t_0$）**：设 $\mathcal{L}_{\text{post}}(t)$ 为所有满足 $t_{\text{conf}} \le t$ 且分型发生日在建仓日之后的确认底分型低点集合，取最新值 $L^*_{\text{last}}(t)$（缓冲系数 $\delta = 0.3$ 防止 1 跳刺穿扫损）：
     $$S_t = \max\!\Bigl(S_{t-1},\;\; L^*_{\text{last}}(t) - 0.3 \cdot \text{ATR}_{14}(t)\Bigr)$$
     （当 $\mathcal{L}_{\text{post}}(t) = \varnothing$ 时保持 $S_t = S_{t-1}$）。
   - **触发与 L3 撮合**：每日收盘判定 $\tilde{C}_t < S_t$；触发后于 **$t+1$ 日真实开盘价成交**（跌停/停牌按 L3 规则顺延）。

---

## 四、防泄露单测不变量与事前锁定消融清单

| 模块 | 必过因果单测不变量（`forbid_http()`） | 事前锁定消融对照（IS 锁选，OOS 只读一次） |
| :--- | :--- | :--- |
| **路线 A · 行业中性 `ROE`** | 篡改未来重述（`update_flag="1"`）或当日 `f_ann_date == t` 财报，当日截面逐字节不变；$E \le 0$ 或过期 $>210$ 日必出 $\text{NULL}$ | ① 纯 `ROE_TTM` vs ② 纯 `ΔROE_YoY` vs ③ `0.5/0.5` 合成；分别检验与 `ValueDiv` 及 `report_rc` 叠加后的 L3 增量 |
| **路线 C1 · `ERP` 解锁阀** | 向未来追加极端 `ERP` 行，历史任意日 $t$ 的 $P_{\text{ERP}}(t)$ 与 $S^{\text{macro}}_t$ 逐日不变 | ① 现役 `M200` vs ② `M200 + 国债保护伞` vs ③ `M200 + 国债保护伞 + ERP(≥80%) 右侧解锁` |
| **路线 C2 · 确认分型止损** | 截断输入至 $t$ 日与保留全期至 $T$ 日，二者在 $t$ 日产出的合并栈 $\mathcal{B}^{(t)}$、确认分型集与止损位 $S_t$ 逐位一致 | 在同一进攻趋势腿做 3 路退出对照：① 原 `MA60` 门禁 vs ② 纯 `2.5×ATR` 吊灯止损 vs ③ 严格确认底分型结构止损 |