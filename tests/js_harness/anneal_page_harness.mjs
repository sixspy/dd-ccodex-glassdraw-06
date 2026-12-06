// gd_f06 页面渲染夹具：用 jsdom + 真实 Vue 3 加载仓库里的真实前端视图，
// 以桩替换 GlassApi，渲染后把页面上的段号/风机灯/状态徽标/保温计时/按钮
// 全部结构化输出为 JSON，供 tests/gd_f06_seg_yi.py 断言。
//
// 用法: node anneal_page_harness.mjs <scenario.json> <frontend_root>
// scenario 见 tests/gd_f06_seg_yi.py 中的场景构造。
import { JSDOM } from "jsdom";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const scenarioPath = process.argv[2];
const frontendRoot = process.argv[3] || "/workspace";
if (!scenarioPath) {
  process.stderr.write("usage: node anneal_page_harness.mjs <scenario.json> [frontend_root]\n");
  process.exit(64);
}

const scenario = JSON.parse(readFileSync(scenarioPath, "utf8"));
const view = scenario.view || "anneal";

const dom = new JSDOM(
  "<!DOCTYPE html><html><body><div id=\"app\"></div></body></html>",
  { url: "http://localhost:13411/", pretendToBeVisual: true, runScripts: "dangerously" }
);
const window = dom.window;
const ctx = dom.getInternalVMContext();

function loadRepoScript(relPath) {
  const src = readFileSync(`${frontendRoot}/${relPath}`, "utf8");
  vm.runInContext(src, ctx, { filename: relPath });
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function flush(times = 3) {
  for (let i = 0; i < times; i += 1) {
    await sleep(60);
    if (window.Vue && window.Vue.nextTick) {
      await window.Vue.nextTick();
    }
  }
}

function collectAlerts(doc) {
  return [...doc.querySelectorAll("#app .alert")].map((a) => ({
    cls: a.className,
    text: a.textContent.replace(/\s+/g, " ").trim(),
  }));
}

function collectAnneal(doc) {
  const lamp = doc.querySelector("[data-fan-lamp]");
  const table = doc.querySelector("[data-curve-table]") || doc.querySelector("table.data");
  const rows = [];
  if (table) {
    for (const tr of [...table.querySelectorAll("tbody tr")]) {
      const tds = [...tr.querySelectorAll("td")];
      const badgeEl = tr.querySelector(".badge");
      const timerEl = tr.querySelector("[data-hold-timer]");
      rows.push({
        segment: tds[0] ? tds[0].textContent.trim() : null,
        cells: tds.map((td) => td.textContent.replace(/\s+/g, " ").trim()),
        badge: badgeEl ? badgeEl.textContent.replace(/\s+/g, " ").trim() : null,
        badgeCls: badgeEl ? badgeEl.className : null,
        timer: timerEl
          ? {
              segment: timerEl.getAttribute("data-hold-timer"),
              active: timerEl.getAttribute("data-active") === "1",
              text: timerEl.textContent.replace(/\s+/g, " ").trim(),
            }
          : null,
        buttons: [...tr.querySelectorAll("button")].map((b) => ({
          text: b.textContent.replace(/\s+/g, " ").trim(),
          disabled: !!b.disabled,
          cls: b.className,
        })),
      });
    }
  }
  const chronicleTable = doc.querySelector("[data-chronicle]");
  const chronicle = chronicleTable
    ? [...chronicleTable.querySelectorAll("tbody tr")].map((tr) =>
        [...tr.querySelectorAll("td")].map((td) => td.textContent.replace(/\s+/g, " ").trim())
      )
    : null;
  const currentEl = doc.querySelector("[data-current-segment]");
  return {
    fanLamp: lamp
      ? { state: lamp.getAttribute("data-fan-state"), text: lamp.textContent.replace(/\s+/g, " ").trim() }
      : null,
    currentSegment: currentEl ? currentEl.textContent.replace(/\s+/g, " ").trim() : null,
    pageText: doc.getElementById("app").textContent.replace(/\s+/g, " ").trim(),
    alerts: collectAlerts(doc),
    rows,
    chronicle,
    calls: annealCalls,
  };
}

function collectDashboard(doc) {
  const tables = [...doc.querySelectorAll("#app table.data")].map((t) => ({
    marker: t.getAttribute("data-table"),
    headers: [...t.querySelectorAll("thead th")].map((th) => th.textContent.trim()),
    bodyRows: [...t.querySelectorAll("tbody tr")].map((tr) =>
      [...tr.querySelectorAll("td")].map((td) => td.textContent.replace(/\s+/g, " ").trim())
    ),
  }));
  return {
    pageText: doc.getElementById("app").textContent.replace(/\s+/g, " ").trim(),
    groups: [...doc.querySelectorAll("#app .card")].map((c) => ({
      title: c.querySelector("h3") ? c.querySelector("h3").textContent.trim() : null,
      text: c.textContent.replace(/\s+/g, " ").trim(),
    })),
    tables,
    alerts: collectAlerts(doc),
  };
}

function collectFurnace(doc) {
  const tables = [...doc.querySelectorAll("#app table.data")].map((t) => ({
    headers: [...t.querySelectorAll("thead th")].map((th) => th.textContent.trim()),
    bodyRows: [...t.querySelectorAll("tbody tr")].map((tr) =>
      [...tr.querySelectorAll("td")].map((td) => td.textContent.replace(/\s+/g, " ").trim())
    ),
  }));
  return {
    pageText: doc.getElementById("app").textContent.replace(/\s+/g, " ").trim(),
    tables,
    alerts: collectAlerts(doc),
  };
}

const annealCalls = { activate: [], fan: [], save: [], runCurves: [], runState: [], chronicle: [] };

async function main() {
  const report = { ok: true, view, errors: [] };

  const vueSrc = readFileSync(
    new URL("./node_modules/vue/dist/vue.global.prod.js", import.meta.url),
    "utf8"
  );
  vm.runInContext(vueSrc, ctx, { filename: "vue.global.prod.js" });
  loadRepoScript("frontend/js/api.js");

  // ---- 安装 API 桩 -------------------------------------------------------
  let curvesData = (scenario.curves || []).map((c) => ({ ...c }));
  let stateData = scenario.state ? { ...scenario.state } : null;
  const chronicleData = scenario.chronicle || [];

  const annealApi = window.GlassApi.anneal;
  annealApi.runCurves = async function (runId) {
    annealCalls.runCurves.push(runId);
    return { items: curvesData.map((c) => ({ ...c })) };
  };
  annealApi.runState = async function (runId) {
    annealCalls.runState.push(runId);
    return stateData ? { ...stateData } : null;
  };
  annealApi.chronicle = async function (runId) {
    annealCalls.chronicle.push(runId);
    return { items: chronicleData.map((e) => ({ ...e })) };
  };
  annealApi.setFanFeedback = async function (runId, ok) {
    annealCalls.fan.push([runId, ok]);
    if (stateData) stateData.fan_feedback_ok = ok;
    return { ok: true, fan_feedback_ok: ok };
  };
  annealApi.saveSegment = async function (runId, seg) {
    annealCalls.save.push([runId, seg]);
    return { ok: true, segment: seg };
  };
  annealApi.activate = async function (runId, segmentNo) {
    annealCalls.activate.push([runId, segmentNo]);
    const act = scenario.activate || { mode: "resolve", result: { ok: true } };
    if (act.mode === "reject") {
      throw new Error(act.message || "冷却风机反馈断禁开下一段程控");
    }
    if (act.refreshCurves) curvesData = act.refreshCurves.map((c) => ({ ...c }));
    if (act.refreshState) stateData = { ...act.refreshState };
    return act.result || { ok: true };
  };

  if (view === "dashboard") {
    window.GlassApi.overview = async function () {
      return scenario.overview || {};
    };
  }
  if (view === "furnace") {
    window.GlassApi.furnace = window.GlassApi.furnace || {};
    window.GlassApi.furnace.runs = async function () {
      return { items: scenario.runs || [] };
    };
    window.GlassApi.furnace.validateWizard = async function () {
      return { step: 1, ok: true, issues: [] };
    };
  }

  // ---- 加载并挂载目标视图 ------------------------------------------------
  const doc = window.document;
  if (view === "anneal") {
    loadRepoScript("frontend/js/views/anneal.js");
    window.Vue.createApp(window.GlassAnnealView).mount(doc.getElementById("app"));
    await flush();
  } else if (view === "dashboard") {
    loadRepoScript("frontend/js/views/dashboard.js");
    window.Vue.createApp(window.GlassDashboardView).mount(doc.getElementById("app"));
    await flush(4);
  } else if (view === "furnace") {
    loadRepoScript("frontend/js/components/wizard.js");
    loadRepoScript("frontend/js/views/furnace-wizard.js");
    window.Vue.createApp(window.GlassFurnaceWizardView).mount(doc.getElementById("app"));
    await flush(4);
  } else {
    report.ok = false;
    report.errors.push(`unknown view: ${view}`);
    process.stdout.write(JSON.stringify(report));
    return;
  }

  // ---- 交互：点击开段按钮 / 风机按钮 -------------------------------------
  if (view === "anneal" && scenario.click) {
    const click = scenario.click;
    const table = doc.querySelector("[data-curve-table]") || doc.querySelector("table.data");
    const trs = table ? [...table.querySelectorAll("tbody tr")] : [];
    const target = trs.find((tr) => {
      const first = tr.querySelector("td");
      return first && first.textContent.trim() === String(click.rowSegment);
    });
    let clicked = null;
    if (target) {
      const btn = [...target.querySelectorAll("button")].find((b) =>
        (b.textContent || "").includes(click.buttonTextIncludes || "开下一段")
      );
      if (btn) {
        clicked = { text: btn.textContent.trim(), disabled: !!btn.disabled };
        if (btn.disabled && !click.force) {
          report.clickSkippedDisabled = true;
        } else if (click.force) {
          btn.dispatchEvent(new window.MouseEvent("click", { bubbles: true, cancelable: true }));
        } else {
          btn.click();
        }
      }
    }
    report.click = clicked;
    await flush(4);
  }

  if (view === "anneal" && scenario.clickFan != null) {
    const val = String(scenario.clickFan);
    const btn = [...doc.querySelectorAll("[data-fan-buttons] button, .fan-controls button")].find(
      (b) =>
        b.getAttribute("data-fan-value") === val ||
        b.textContent.includes(val === "0" ? "断" : "正常")
    );
    if (btn) {
      btn.click();
      report.fanClicked = { text: btn.textContent.trim(), disabled: !!btn.disabled };
      await flush(4);
    }
  }

  if (view === "anneal") report.anneal = collectAnneal(doc);
  else if (view === "dashboard") report.dashboard = collectDashboard(doc);
  else if (view === "furnace") report.furnace = collectFurnace(doc);

  process.stdout.write(JSON.stringify(report), () => process.exit(0));
}

main().catch((err) => {
  const report = { ok: false, view, errors: [String(err && err.stack ? err.stack : err)] };
  try {
    if (view === "anneal") report.anneal = collectAnneal(window.document);
  } catch (_e) {
    /* 收集失败只保留错误栈 */
  }
  process.stdout.write(JSON.stringify(report), () => process.exit(0));
});
