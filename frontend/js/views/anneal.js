(function (global) {
  const { defineComponent, ref, onMounted, onUnmounted, h } = Vue;

  const STATUS_LABELS = {
    pending: "待启动",
    armed: "待开",
    finished: "本段结束",
    running: "运行中",
    logged: "已入窑志",
    broken: "断点",
  };

  function fmtClock(sec) {
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
  }

  const AnnealView = defineComponent({
    name: "AnnealView",
    setup() {
      const curves = ref([]);
      const chronicle = ref([]);
      const segState = ref(null);
      const runId = ref(1);
      const nowTick = ref(Date.now());
      const segForm = ref({
        segment_no: 1,
        hold_minutes: 30,
        setpoint_celsius: 500,
        cool_rate_c_per_min: 0.6,
      });
      const msg = ref("");
      const err = ref("");
      let clockHandle = null;

      function fanOk() {
        return segState.value ? Number(segState.value.fan_feedback_ok) === 1 : true;
      }

      function isUnauthorizedRow(c) {
        const st = segState.value;
        return !!(
          st &&
          Number(c.segment_no) > Number(st.current_segment_no) &&
          c.segment_status === "running" &&
          Number(st.fan_feedback_ok) === 0
        );
      }

      function holdRemaining(c) {
        if (c.segment_status !== "running" || !c.started_at) return null;
        const start = Date.parse(c.started_at);
        if (Number.isNaN(start)) return null;
        const total = Number(c.hold_minutes) * 60;
        const elapsed = Math.floor((nowTick.value - start) / 1000);
        return Math.max(0, total - elapsed);
      }

      async function refreshCurves() {
        const res = await GlassApi.anneal.runCurves(runId.value);
        curves.value = res.items || [];
      }

      async function refreshState() {
        try {
          segState.value = await GlassApi.anneal.runState(runId.value);
        } catch (_e) {
          segState.value = null;
        }
      }

      async function refreshChronicle() {
        try {
          const res = await GlassApi.anneal.chronicle(runId.value);
          chronicle.value = res.items || [];
        } catch (_e) {
          chronicle.value = [];
        }
      }

      async function refreshAll() {
        await refreshCurves();
        await refreshState();
        await refreshChronicle();
      }

      async function saveSeg() {
        err.value = "";
        try {
          await GlassApi.anneal.saveSegment(runId.value, segForm.value);
          msg.value = "已保存第 " + segForm.value.segment_no + " 段参数（段控状态不受参数录入影响）";
          await refreshCurves();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function setFan(ok) {
        err.value = "";
        try {
          await GlassApi.anneal.setFanFeedback(runId.value, ok);
          msg.value = ok === 1 ? "风机反馈已恢复正常，段控门禁放行" : "风机反馈已置为中断，下一段程控停住";
          await refreshAll();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function activate(segNo) {
        err.value = "";
        msg.value = "";
        try {
          const res = await GlassApi.anneal.activate(runId.value, segNo);
          // 只信任服务端事务结果，刷新后由服务端数据渲染，绝不本地乐观置 running
          msg.value =
            "已合法开段：第 " + (res.current_segment_no || segNo + 1) + " 段保温开始计时";
          await refreshAll();
        } catch (e) {
          err.value = e.message;
          await refreshAll();
        }
      }

      onMounted(function () {
        clockHandle = setInterval(function () {
          nowTick.value = Date.now();
        }, 1000);
        refreshAll();
      });
      onUnmounted(function () {
        if (clockHandle) clearInterval(clockHandle);
      });

      function statusBadge(c) {
        if (c.segment_status === "broken") {
          return h("span", { class: "badge err" }, "断点");
        }
        if (isUnauthorizedRow(c)) {
          return h(
            "span",
            { class: "badge err", title: "该段处于权威段号之后且风机反馈为断，属越段写入，页面不予承认" },
            "越段·未授权"
          );
        }
        if (c.segment_status === "running") {
          return h("span", { class: "badge warn" }, STATUS_LABELS.running);
        }
        if (c.segment_status === "finished") {
          return h("span", { class: "badge ok" }, STATUS_LABELS.finished);
        }
        if (c.segment_status === "logged") {
          return h("span", { class: "badge ok" }, STATUS_LABELS.logged);
        }
        if (c.segment_status === "armed") {
          return h("span", { class: "badge" }, STATUS_LABELS.armed);
        }
        return h("span", { class: "badge" }, STATUS_LABELS.pending);
      }

      function timerCell(c) {
        if (isUnauthorizedRow(c)) {
          return h(
            "span",
            { class: "hold-timer frozen", "data-hold-timer": String(c.segment_no), "data-active": "0" },
            "计时已冻结·未授权"
          );
        }
        const remain = holdRemaining(c);
        if (c.segment_status === "running" && remain !== null) {
          return h(
            "span",
            { class: "hold-timer ticking", "data-hold-timer": String(c.segment_no), "data-active": "1" },
            "保温 " + fmtClock(remain)
          );
        }
        if (c.segment_status === "running") {
          return h(
            "span",
            { class: "hold-timer", "data-hold-timer": String(c.segment_no), "data-active": "0" },
            "保温计时待起点"
          );
        }
        if (c.segment_status === "finished" || c.segment_status === "logged") {
          return h(
            "span",
            { class: "hold-timer done", "data-hold-timer": String(c.segment_no), "data-active": "0" },
            "保温 " + c.hold_minutes + " min 已结束"
          );
        }
        return h(
          "span",
          { class: "hold-timer idle", "data-hold-timer": String(c.segment_no), "data-active": "0" },
          "未计时"
        );
      }

      function eventLabel(type) {
        const map = {
          segment_opened: "开段",
          segment_blocked: "开段拦截",
          segment_stale: "过期请求",
          segment_closed: "段结束",
          fan_feedback: "风机反馈",
        };
        return map[type] || type;
      }

      return function render() {
        const st = segState.value;
        const fan = fanOk();
        const ptr = st ? Number(st.current_segment_no) : null;
        const gateOpen = st ? !!st.next_allowed : true;
        const blockedReason = st && !st.next_allowed ? st.block_reason || "下一段程控暂不允许启动" : "";

        return h("div", {}, [
          h("h2", { class: "page-title" }, "退火曲线"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          msg.value ? h("div", { class: "alert ok" }, msg.value) : null,

          // —— 同一屏对账条：第二段结束时刻 / 风机反馈灯 / 当前段号 / 门禁结论 ——
          h("div", { class: "card gd-f06-status" }, [
            h("div", { class: "gd-f06-status-row" }, [
              h(
                "span",
                {
                  class: "fan-lamp " + (fan ? "ok" : "err"),
                  "data-fan-lamp": "1",
                  "data-fan-state": fan ? "ok" : "broken",
                },
                [
                  h("span", { class: "lamp-dot" }),
                  "风机反馈：" + (fan ? "正常（灯亮）" : "断（灯灭）"),
                ]
              ),
              h(
                "span",
                { class: "current-segment", "data-current-segment": "1" },
                ptr === null
                  ? "当前段：载入中…"
                  : "当前段：第 " + ptr + " 段" +
                      (st.current_segment_status ? "（" + (STATUS_LABELS[st.current_segment_status] || st.current_segment_status) + "）" : "")
              ),
              h(
                "span",
                { class: "gate-pill " + (gateOpen ? "ok" : "err"), "data-gate-state": gateOpen ? "open" : "blocked" },
                gateOpen ? "下一段门禁：放行" : "下一段门禁：停住"
              ),
            ]),
            blockedReason
              ? h(
                  "div",
                  { class: "alert error gd-f06-banner", "data-gate-blocked": "1" },
                  "⛔ " + blockedReason +
                    (ptr !== null ? "；第 " + (ptr + 1) + " 段在风机恢复前不得启动，段号/反馈灯/保温计时三处同时停。" : "")
                )
              : null,
            h("div", { class: "fan-controls", "data-fan-buttons": "1" }, [
              h("span", { class: "fan-controls-label" }, "风机反馈写入（唯一信号源）："),
              h(
                "button",
                {
                  class: "secondary fan-btn " + (fan ? "active-ok" : ""),
                  "data-fan-value": "1",
                  onClick: function () { setFan(1); },
                },
                "反馈正常"
              ),
              h(
                "button",
                {
                  class: "secondary fan-btn " + (!fan ? "active-err" : ""),
                  "data-fan-value": "0",
                  onClick: function () { setFan(0); },
                },
                "反馈中断"
              ),
            ]),
          ]),

          h("div", { class: "grid-2" }, [
            h("div", { class: "card" }, [
              h("h3", {}, "段参数录入"),
              h("label", {}, "机次 ID"),
              h("input", {
                type: "number",
                value: runId.value,
                onInput: function (e) { runId.value = Number(e.target.value); },
              }),
              h("button", { class: "secondary", onClick: refreshAll }, "载入曲线"),
              h("label", {}, "段号"),
              h("input", {
                type: "number",
                value: segForm.value.segment_no,
                onInput: function (e) { segForm.value.segment_no = Number(e.target.value); },
              }),
              h("label", {}, "保温分钟"),
              h("input", {
                type: "number",
                value: segForm.value.hold_minutes,
                onInput: function (e) { segForm.value.hold_minutes = Number(e.target.value); },
              }),
              h("label", {}, "设定温度 ℃"),
              h("input", {
                type: "number",
                value: segForm.value.setpoint_celsius,
                onInput: function (e) { segForm.value.setpoint_celsius = Number(e.target.value); },
              }),
              h("label", {}, "降温速率 ℃/min"),
              h("input", {
                type: "number",
                step: "0.1",
                value: segForm.value.cool_rate_c_per_min,
                onInput: function (e) { segForm.value.cool_rate_c_per_min = Number(e.target.value); },
              }),
              h("p", { class: "form-hint" }, "风机反馈请用上方「风机反馈写入」；段号推进由开段门禁事务统一处理。"),
              h("button", { onClick: saveSeg }, "保存段参数"),
            ]),
            h("div", { class: "card" }, [
              h("h3", {}, "曲线分段表"),
              h(
                "table",
                { class: "data", "data-curve-table": "1" },
                h("thead", {}, [
                  h("tr", {}, [
                    h("th", {}, "段"),
                    h("th", {}, "保温"),
                    h("th", {}, "设定温"),
                    h("th", {}, "状态"),
                    h("th", {}, "保温计时"),
                    h("th", {}, "操作"),
                  ]),
                ]),
                h(
                  "tbody",
                  {},
                  curves.value.map(function (c) {
                    const isCurrent = st ? Number(c.segment_no) === Number(st.current_segment_no) : false;
                    const canOpen = isCurrent && gateOpen;
                    return h("tr", { key: c.id, "data-segment-row": String(c.segment_no) }, [
                      h("td", {}, c.segment_no),
                      h("td", {}, c.hold_minutes + " min"),
                      h("td", {}, c.setpoint_celsius + " ℃"),
                      h("td", {}, statusBadge(c)),
                      h("td", {}, timerCell(c)),
                      h(
                        "td",
                        {},
                        h(
                          "button",
                          {
                            class: "secondary",
                            "data-activate-segment": String(c.segment_no),
                            disabled: !canOpen,
                            title: !isCurrent
                              ? "只有当前段可以申请开下一段"
                              : gateOpen
                                ? "开第 " + (Number(c.segment_no) + 1) + " 段程控"
                                : "风机反馈断，门禁禁止开下一段",
                            onClick: function () { activate(c.segment_no); },
                          },
                          "开下一段"
                        )
                      ),
                    ]);
                  })
                )
              ),
            ]),
          ]),

          h("div", { class: "card" }, [
            h("h3", {}, "开段编年审计"),
            chronicle.value.length === 0
              ? h("p", { class: "form-hint" }, "暂无段控事件留痕。")
              : h(
                  "table",
                  { class: "data", "data-chronicle": "1" },
                  h("thead", {}, [
                    h("tr", {}, [
                      h("th", {}, "时间"),
                      h("th", {}, "段"),
                      h("th", {}, "事件"),
                      h("th", {}, "风机反馈"),
                      h("th", {}, "操作人"),
                      h("th", {}, "明细"),
                    ]),
                  ]),
                  h(
                    "tbody",
                    {},
                    chronicle.value.map(function (e) {
                      let detail = "";
                      try {
                        detail = e.detail_json ? JSON.stringify(JSON.parse(e.detail_json)) : "";
                      } catch (_e) {
                        detail = e.detail_json || "";
                      }
                      return h("tr", { key: e.id }, [
                        h("td", {}, e.created_at || "—"),
                        h("td", {}, e.segment_no == null ? "—" : "第 " + e.segment_no + " 段"),
                        h("td", {}, [
                          h("span", {
                            class: "badge " + (e.event_type === "segment_opened" ? "ok"
                              : e.event_type === "segment_blocked" || e.event_type === "segment_stale" ? "err" : "warn"),
                          }, eventLabel(e.event_type)),
                          h("code", { class: "event-code" }, " " + e.event_type),
                        ]),
                        h("td", {}, e.fan_feedback_ok == null ? "—" : (Number(e.fan_feedback_ok) === 1 ? "正常" : "断")),
                        h("td", {}, e.actor || "—"),
                        h("td", { class: "chronicle-detail" }, detail),
                      ]);
                    })
                  )
                )
          ]),
        ]);
      };
    },
  });

  global.GlassAnnealView = AnnealView;
})(window);
