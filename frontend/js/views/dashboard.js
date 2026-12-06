(function (global) {
  const { defineComponent, ref, onMounted, h } = Vue;

  const STATUS_LABELS = {
    pending: "待启动",
    armed: "待开",
    finished: "本段结束",
    running: "运行中",
    logged: "已入窑志",
    broken: "断点",
  };

  const DashboardView = defineComponent({
    name: "DashboardView",
    setup() {
      const data = ref(null);
      const err = ref("");

      onMounted(async function () {
        try {
          data.value = await GlassApi.overview();
        } catch (e) {
          err.value = e.message;
        }
      });

      function group(title, pairs) {
        return h("div", { class: "card" }, [
          h("h3", {}, title),
          ...pairs.map(function (p) {
            return h("div", { style: "display:flex;justify-content:space-between;padding:0.35rem 0" }, [
              h("span", {}, p[0]),
              h("strong", {}, String(p[1])),
            ]);
          }),
        ]);
      }

      function segmentTable(anneal) {
        const runs = (anneal && anneal.runs) || [];
        return h("div", { class: "card gd-f06-dashboard-segments" }, [
          h("h3", {}, "机次段号（权威段号 · 风机门禁口径）"),
          runs.length === 0
            ? h("p", {}, "暂无在控机次段号数据。")
            : h(
                "table",
                { class: "data", "data-table": "segments" },
                h("thead", {}, [
                  h("tr", {}, [
                    h("th", {}, "机次号"),
                    h("th", {}, "炉线"),
                    h("th", {}, "当前段"),
                    h("th", {}, "风机反馈灯"),
                    h("th", {}, "当前段状态"),
                    h("th", {}, "越段残留"),
                  ]),
                ]),
                h(
                  "tbody",
                  {},
                  runs.map(function (r) {
                    const fanBroken = Number(r.fan_feedback_ok) === 0;
                    const illegal = Number(r.illegal_running_beyond_pointer || 0);
                    return h("tr", { key: r.run_id || r.run_code, "data-run-code": r.run_code }, [
                      h("td", {}, r.run_code),
                      h("td", {}, r.furnace_lane || "—"),
                      h("td", { class: "seg-no" }, "第 " + r.current_segment_no + " 段"),
                      h("td", {}, h(
                        "span",
                        { class: "badge " + (fanBroken ? "err" : "ok"), "data-fan-state": fanBroken ? "broken" : "ok" },
                        fanBroken ? "断（灯灭·门禁停）" : "正常（灯亮）"
                      )),
                      h("td", {}, STATUS_LABELS[r.current_segment_status] || r.current_segment_status || "—"),
                      h("td", {}, illegal > 0
                        ? h("span", { class: "badge err" }, illegal + " 段越段运行")
                        : h("span", { class: "badge ok" }, "无")),
                    ]);
                  })
                )
              ),
        ]);
      }

      return function render() {
        const d = data.value;
        return h("div", {}, [
          h("h2", { class: "page-title" }, "总览看板"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          !d
            ? h("p", {}, "正在汇总炉温、退火、测厚与出窑指标…")
            : h("div", {}, [
                h("div", { class: "grid-3" }, [
                  group("炉温开次", [
                    ["在运机次", d.furnace.active_runs],
                    ["已结批", d.furnace.closed_runs],
                    ["未达线", d.furnace.below_line_runs],
                  ]),
                  group("退火曲线", [
                    ["运行段", d.anneal.running_segments],
                    ["断点段", d.anneal.broken_segments],
                    ["已入窑志", d.anneal.logged_segments],
                    ["风机断拦截机次", d.anneal.blocked_runs || 0],
                  ]),
                  group("测厚联检", [
                    ["待回样", d.gauges.pending_samples],
                    ["空读", d.gauges.bad_reads],
                    ["均值壁厚", d.gauges.avg_wall_mm || "—"],
                  ]),
                  group("出窑", [
                    ["在窑批", d.shipping.in_kiln_lots],
                    ["已盖章", d.shipping.stamped_lots],
                    ["段程拦截批次", d.shipping.blocked_program_lots || 0],
                    ["窑位数", (d.shipping.slots || []).length],
                  ]),
                ]),
                segmentTable(d.anneal),
              ]),
        ]);
      };
    },
  });

  global.GlassDashboardView = DashboardView;
})(window);
