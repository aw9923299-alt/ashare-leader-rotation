import { expect, test } from "@playwright/test";
import { mkdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import type { components } from "../../src/api/schema";

type Overview = components["schemas"]["Overview"];

test.beforeEach(async ({context, baseURL}) => {
  if (!baseURL) throw new Error("Loopback base URL required");
  const origin = new URL(baseURL).origin;
  await context.route("**/*", async (route) => {
    const request = route.request();
    if (new URL(request.url()).origin !== origin || !["GET", "HEAD", "OPTIONS"].includes(request.method())) {
      await route.abort();
      throw new Error(`Unexpected browser request ${request.method()} ${request.url()}`);
    }
    await route.continue();
  });
});

test("desktop shows all six accounts and switches to signed numbers for either capital", async ({page}) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const response = await page.goto("/");
  expect(response?.status()).toBe(200);
  const module = await page.locator("script[type=module]").getAttribute("src");
  if (!module) throw new Error("Missing frontend entry module");
  expect((await page.request.head(module)).headers()["content-type"]).toContain("javascript");
  await expect(page.getByRole("heading", {name:"总览驾驶舱"})).toBeVisible();
  const topbar = page.locator(".personal-topbar");
  await expect(topbar.getByRole("button", {name: "¥200 万"})).toHaveCount(0);
  await expect(topbar.getByRole("button", {name: "更新持仓"})).toBeDisabled();
  await expect(page.getByRole("img", {name: "个人账户净值对比曲线"}).locator("canvas").first()).toBeVisible();
  const personalScreenshots = process.env.PHASE17_SCREENSHOTS;
  if (personalScreenshots) {
    await mkdir(personalScreenshots, {recursive: true});
    await page.screenshot({path: join(personalScreenshots, "personal-overview.png"), fullPage: true, animations: "disabled"});
  }
  await topbar.getByRole("button", {name: /A 股 · 已收盘|A 股 · 交易中/}).click();
  await expect(topbar.getByText("API 正常 · 只读")).toBeVisible();
  await expect(page.getByLabel("账簿来源状态")).toContainText("盘后补录");
  await expect(page.getByLabel("账簿来源状态").locator(".glossary-tooltip").first()).toBeHidden();
  await topbar.getByRole("button", {name: /A 股 · 已收盘|A 股 · 交易中/}).click();
  const navigation = page.getByRole("navigation", {name: "主要导航"});
  const research = navigation.getByRole("button", {name: "研究与后台"});
  await expect(research).toHaveAttribute("aria-expanded", "false");
  await expect(navigation.getByRole("link")).toHaveCount(4);
  await research.click();
  await expect(navigation.getByRole("link", {name: "研究档案"})).toBeVisible();
  await navigation.getByRole("link", {name: "研究档案"}).click();
  await page.getByRole("button", {name: "影子策略总览"}).click();
  const brief = page.getByRole("region", {name: "今日待办"});
  await expect(brief.getByText(/铝占 2 只/)).toBeVisible();
  await expect(brief.getByRole("link", {name: "去核对开盘指令单"})).toBeVisible();
  const table = page.getByRole("region",{name:"六线账户对照"});
  await expect(table.getByRole("row")).toHaveCount(7);
  await expect(table.locator(".risk-observer").filter({hasText: "波动率观察盘"})).toBeVisible();
  await expect(page.getByRole("button",{name:"主力实盘策略",exact:true,pressed:true})).toBeVisible();
  const chart = page.getByRole("img",{name:"六线净值曲线"});
  await expect(chart.locator("canvas").first()).toBeVisible();
  const observer = page.locator("#phase12-observer");
  await expect(observer.getByRole("heading", {name: /下一代全天候三柱并行观察/})).toBeVisible();
  await expect(observer.getByText(/四只 ETF 最近核验至 2026-11-20/)).toBeVisible();
  await expect(observer.getByText(/买入前请核对券商 IOPV/)).toBeVisible();
  await expect(observer.getByText("Phase 12 归档观察线").locator("..")).not.toHaveAttribute("open", "");
  const screenshots = process.env.PHASE15_SCREENSHOTS ?? process.env.PHASE7B_SCREENSHOTS;
  if (screenshots) {
    await mkdir(screenshots,{recursive:true});
    await page.screenshot({path:join(screenshots,"dashboard-desktop.png"),fullPage:true,animations:"disabled"});
  }
  const overview = await (await page.request.get("/api/v1/shadow/overview")).json() as Overview;
  const e4m = overview.accounts.find((row) => row.account === "E4M" && row.capital_rmb === 2000000);
  expect(e4m).toBeDefined();
  const nav = new Intl.NumberFormat("zh-CN", {style:"currency",currency:"CNY",currencyDisplay:"narrowSymbol"})
    .format((e4m?.nav_cents ?? NaN) / 100);
  await page.getByRole("button",{name:"¥200 万"}).click();
  await expect(page.locator(".kpi-value").first()).toHaveText(nav);
  await page.getByRole("button",{name:"超额",exact:true}).click();
  await expect(page.getByRole("img",{name:"六线超额曲线"})).toBeVisible();
  await page.getByRole("button",{name:"回撤",exact:true}).click();
  await expect(page.getByRole("img",{name:"六线回撤曲线"})).toBeVisible();
  expect(errors).toEqual([]);
});

test("routes, refreshes, CSV/Markdown downloads, audit tabs and archive tabs work against the live contract", async ({page}) => {
  await page.goto("/");
  const guardRequest = page.waitForResponse((response) =>
    new URL(response.url()).pathname === "/api/v1/workbench/execution-guard");
  await page.getByRole("link",{name:"交易计划",exact:true}).click();
  const guard = await guardRequest;
  expect(guard.ok()).toBe(true);
  expect(await guard.json()).toMatchObject({status: "disabled", market_http_requests: 0, items: []});
  await expect(page.getByRole("heading",{name:"次日开盘影子试算"})).toBeVisible();
  await page.reload();
  await expect(page.getByRole("button", {name: "实验观察盘（严禁重仓）"})).toBeVisible();
  for (const [format, label] of [["csv","下载 CSV"],["md","下载 Markdown"]] as const) {
    const pending = page.waitForEvent("download");
    await page.getByRole("button",{name:label}).click();
    const download = await pending;
    expect(download.suggestedFilename()).toBe(`next_open_order_ticket.${format}`);
    const downloadPath = await download.path();
    if (!downloadPath) throw new Error("No download file");
    const bytes = await readFile(downloadPath);
    expect(bytes.equals(await (await page.request.get(`/api/v1/tickets/next-open.${format}`)).body())).toBe(true);
  }
  expect((await page.goto("/portfolio"))?.status()).toBe(200);
  await page.getByRole("combobox",{name:"账户",exact:true}).selectOption("PIT300_ex688_EW_PROP");
  await page.getByRole("button",{name:"成交",exact:true}).click();
  const fills = page.getByRole("region",{name:"成交明细"});
  await expect(fills.getByRole("row")).toHaveCount(26);
  await expect(fills.getByText("PIT300_ex688_EW_PROP", {exact: true}).first()).toBeVisible();
  await page.getByRole("button",{name:"下一页"}).click();
  await expect(page.getByText("第 2 页")).toBeVisible();
  await expect(fills.getByRole("row")).toHaveCount(26);
  await page.getByRole("button",{name:"公司行动",exact:true}).click();
  const actions = await (await page.request.get("/api/v1/shadow/corporate-actions?account=PIT300_ex688_EW_PROP&capital_rmb=450000")).json();
  if (actions.items.length) {
    await expect(page.getByRole("region",{name:"公司行动"}).getByRole("row")).toHaveCount(Math.min(actions.items.length,25) + 1);
  } else {
    await expect(page.getByText("该筛选条件下暂无记录")).toBeVisible();
  }
  expect((await page.goto("/research"))?.status()).toBe(200);
  await expect(page.getByRole("region",{name:"研究组合比较"}).getByRole("row")).toHaveCount(7);
  await page.getByRole("button",{name:"逐年收益",exact:true}).click();
  await expect(page.getByRole("img",{name:"年度收益柱状图"})).toBeVisible();
  await page.getByRole("button",{name:"回撤事件",exact:true}).click();
  await expect(page.getByRole("region",{name:"回撤事件"})).toBeVisible();
  await page.getByRole("button",{name:"因子法庭",exact:true}).click();
  await expect(page.getByRole("img",{name:"五分组收益"})).toBeVisible();
  await page.getByRole("button",{name:"置换检验",exact:true}).click();
  const placebos = page.getByRole("region",{name:"置换检验档案"});
  await expect(placebos.getByText("phase7c_addendum").first()).toBeVisible();
  await expect(placebos.getByText("波动率边际置换 · 固定 M200").first()).toBeVisible();
  await expect(placebos.getByText("联合进攻仓位置换").first()).toBeVisible();
  await page.getByRole("button",{name:"数据覆盖",exact:true}).click();
  await expect(page.getByRole("region",{name:"ETF 覆盖明细"}).getByRole("row")).toHaveCount(6);
  await page.getByRole("button",{name:"Phase 9–14 多引擎与三柱",exact:true}).click();
  await expect(page.getByRole("region",{name:"单行业限仓消融"}).getByRole("row")).toHaveCount(10);
  const isPlacebo = page.getByRole("region", {name: "样本内（IS）", exact: true});
  const oosPlacebo = page.getByRole("region", {name: "样本外（OOS）", exact: true});
  await expect(isPlacebo.getByRole("row", {name: "实际 Calmar 0.427 0.323"})).toBeVisible();
  await expect(oosPlacebo.getByRole("row", {name: "置换中位数 1.217 1.229"})).toBeVisible();
  await expect(isPlacebo.getByText("0.582", {exact: true})).toBeVisible();
  await expect(oosPlacebo.getByText("0.289", {exact: true})).toBeVisible();
  expect((await isPlacebo.boundingBox())?.y).toBe((await oosPlacebo.boundingBox())?.y);
  await page.setViewportSize({width: 390, height: 844});
  await expect(oosPlacebo.getByRole("columnheader", {name: "INDCAP2"})).toBeVisible();
  expect(await oosPlacebo.locator(".table-scroll").evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.setViewportSize({width: 1440, height: 1000});
  expect((await page.goto("/accuracy"))?.status()).toBe(200);
  await expect(page.getByRole("heading", {name: "预测准确度复盘"})).toBeVisible();
  await page.getByRole("button", {name: "历史 11 年基线复盘"}).click();
  await expect(page.getByRole("img", {name: "12 周滚动排序准度折线图"}).locator("canvas").first()).toBeVisible();
  await expect(page.getByRole("region", {name: "预测准确度明细"})).toBeVisible();
  const accuracyScreenshots = process.env.PHASE7B_SCREENSHOTS;
  if (accuracyScreenshots) {
    await mkdir(accuracyScreenshots, {recursive: true});
    await page.mouse.move(0, 0);
    await page.screenshot({path: join(accuracyScreenshots, "accuracy-desktop.png"), fullPage: true, animations: "disabled"});
  }
  expect((await page.goto("/ops"))?.status()).toBe(200);
  await expect(page.getByText("签发文件校验通过")).toBeVisible();
  await expect(page.getByRole("region",{name:"采集状态"})).toBeVisible();
  await page.getByRole("combobox",{name:"任务类型",exact:true}).selectOption("Collect");
  await expect(page.getByRole("button",{name:"提交任务"})).toBeDisabled();
  expect((await page.request.get("/api/v1/no-such-resource")).status()).toBe(404);
  expect((await page.request.get("/assets/missing.js")).status()).toBe(404);
  expect((await page.request.get("/future/nested/route")).status()).toBe(200);
});

test("narrow viewport resizes the chart and keeps page-level scrolling in bounds", async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  await page.goto("/");
  const menu = page.getByRole("button", {name: "研究与后台"});
  await expect(menu).toHaveAttribute("aria-expanded", "false");
  await expect(page.getByRole("img",{name:"个人账户净值对比曲线"}).locator("canvas").first()).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  await page.getByRole("button", {name:"国内期货", exact:true}).click();
  await expect(page.getByText("录入账户快照后查看历史权益")).toBeVisible();
  await page.getByRole("link", {name:"我的持仓"}).click();
  await expect(page.getByText(/当前资产域暂无持仓/)).toBeVisible();
  await page.getByRole("link", {name:"模型推荐"}).click();
  await expect(page.getByText("期货行情因子尚未接入，暂无期货模型推荐。")).toBeVisible();
  await menu.click();
  await page.getByRole("link", {name:"研究档案"}).click();
  await page.getByRole("button", {name:"影子策略总览"}).click();
  await expect(page.locator("#phase12-observer").getByText("侧车报价待同步", {exact:true})).toBeVisible();
  const cards = page.getByRole("list",{name:"六线账户对照"}).getByRole("listitem");
  await expect(cards).toHaveCount(6);
  for (const card of await cards.all()) {
    for (const metric of ["最新净值", "累计收益", "最大回撤", "超额 · 等权"]) {
      const value = card.locator("dl > div").filter({has:page.getByText(metric,{exact:true})}).locator("dd");
      await expect(value).toBeVisible();
      await expect(value).not.toHaveText("");
      expect(await value.evaluate((element) => {
        const range = document.createRange();
        range.selectNodeContents(element);
        const bounds = range.getBoundingClientRect();
        return bounds.left >= 0 && bounds.right <= window.innerWidth && element.scrollWidth <= element.clientWidth;
      })).toBe(true);
    }
  }
  const screenshots = process.env.PHASE7B_SCREENSHOTS;
  if (screenshots) {
    await mkdir(screenshots,{recursive:true});
    await page.screenshot({path:join(screenshots,"dashboard-mobile.png"),fullPage:true,animations:"disabled"});
  }
  await page.setViewportSize({width:700,height:850});
  await expect.poll(async () => page.getByRole("img",{name:"六线净值曲线"}).locator("canvas").first()
    .evaluate((canvas) => canvas.getBoundingClientRect().width)).toBeGreaterThan(500);
  await page.getByRole("link",{name:"持仓与成交",exact:true}).click();
  await expect(page.getByRole("heading",{name:"持仓、成交与分红审计"})).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(700);
});

test("radar displays nine verified ETFs and the official Nasdaq split", async ({page}) => {
  expect((await page.goto("/radar"))?.status()).toBe(200);
  const radar = page.getByRole("region", {name: "已核销 ETF 雷达"});
  await expect(radar.getByRole("row")).toHaveCount(10);
  await expect(radar.getByRole("columnheader", {name: /夏普动量/})).toBeVisible();
  await expect(radar.getByRole("button", {name: "60日波动率"})).toBeVisible();
  expect(await radar.evaluate((table) => table.scrollWidth <= table.clientWidth)).toBe(true);
  const screenshots = process.env.PHASE15_SCREENSHOTS;
  if (screenshots) {
    await mkdir(screenshots, {recursive: true});
    await page.screenshot({path: join(screenshots, "radar-desktop.png"), fullPage: true, animations: "disabled"});
  }
  await radar.getByRole("button", {name: /查看 513100.SH/}).click();
  await expect(page.getByRole("img", {name: "513100.SH 前复权 K 线与成交量"})).toBeVisible();
  await expect(page.getByText("份额拆分 1:5")).toBeVisible();
  expect((await page.goto("/accuracy"))?.status()).toBe(200);
  await expect(page.getByText(/11年 64.79% \/ OOS 68.89%/)).toBeVisible();
});


test("signed PIT recommendations surface factor evidence and hide research columns by default", async ({page}) => {
  expect((await page.goto("/recommendations"))?.status()).toBe(200);
  await expect(page.getByRole("navigation", {name: "推荐队列"}).getByRole("heading")).toHaveCount(4);
  await expect(page.getByRole("heading", {name: "五维因子对照"})).toBeVisible();
  await expect(page.getByRole("heading", {name: "按参考资金测算"})).toBeVisible();
  await expect(page.getByRole("button", {name: "加入交易计划"})).toBeDisabled();
  const screenshots = process.env.PHASE17_SCREENSHOTS;
  if (screenshots) {
    await mkdir(screenshots, {recursive: true});
    await page.screenshot({path: join(screenshots, "personal-recommendations.png"), fullPage: true, animations: "disabled"});
  }
  await page.getByRole("button", {name: "全市场矩阵"}).click();
  const matrix = page.getByRole("region", {name: "个股因子矩阵"});
  await expect(matrix.getByRole("row").first()).toBeVisible();
  await expect(matrix.getByRole("columnheader", {name: "CH-4 排名"})).toHaveCount(0);
  await page.getByRole("checkbox", {name: "显示研究列"}).check();
  await expect(matrix.getByRole("columnheader", {name: "CH-4 排名"})).toBeVisible();
});
