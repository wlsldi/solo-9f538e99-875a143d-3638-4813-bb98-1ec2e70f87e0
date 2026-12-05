/* 值班页交互：所有动作走 /api/* JSON 接口，成功后刷新页面以数据库真实状态重渲染。 */
(function () {
  "use strict";

  const resultBox = document.getElementById("action-result");

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  async function api(path, body) {
    const resp = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    let data = null;
    try { data = await resp.json(); } catch (_) { /* 非 JSON */ }
    return { status: resp.status, data: data };
  }

  function showResult(kind, title, htmlExtra) {
    resultBox.className = "result-panel " + kind;
    resultBox.innerHTML = "<h3>" + escapeHtml(title) + "</h3>" + (htmlExtra || "");
    resultBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function showJson(kind, title, obj) {
    showResult(kind, title, "<pre>" + escapeHtml(JSON.stringify(obj, null, 2)) + "</pre>");
  }

  const OUTCOME_LABEL = {
    quarantined: ["已隔离", "ok"],
    moved: ["已隔离", "ok"],
    returned: ["已退回原表", "ok"],
    already_quarantined: ["已在隔离表·跳过", "muted"],
    order_resolved: ["发布单已补齐·留在原表", "ok"],
    absent: ["隔离表无此事件", "muted"],
    write_failed: ["写入失败·留在原表", "err"],
    return_blocked: ["退回被拒·留在隔离表", "err"],
  };

  function outcomeTable(results) {
    const rows = (results || []).map(function (r) {
      const label = OUTCOME_LABEL[r.outcome] || [r.outcome, "muted"];
      return "<tr><td>" + escapeHtml(r.id) + "</td>" +
        '<td><span class="tag tag-' + label[1] + '">' + escapeHtml(label[0]) + "</span></td>" +
        "<td class='detail-cell'>" + escapeHtml(r.detail || "") + "</td></tr>";
    }).join("");
    return '<table class="result-table"><thead><tr><th>事件 ID</th><th>逐条结果（提交时重新核对）</th><th>说明</th></tr></thead><tbody>' +
      rows + "</tbody></table>";
  }

  function lockButton(btn, locked, text) {
    if (!btn) return;
    btn.disabled = locked;
    if (text && locked) btn.dataset.originalText = btn.textContent, btn.textContent = text;
    else if (!locked && btn.dataset.originalText) btn.textContent = btn.dataset.originalText;
  }

  function scheduleReload(ms) {
    setTimeout(function () { window.location.reload(); }, ms || 1800);
  }

  // ---- 全选 -------------------------------------------------------------
  const selectAll = document.getElementById("select-all");
  if (selectAll) {
    selectAll.addEventListener("change", function () {
      document.querySelectorAll(".orphan-check").forEach(function (cb) {
        cb.checked = selectAll.checked;
      });
    });
  }

  // ---- 补录发布单 --------------------------------------------------------
  const orderForm = document.getElementById("order-form");
  if (orderForm) {
    orderForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const btn = orderForm.querySelector('button[type="submit"]');
      lockButton(btn, true, "提交中…");
      const payload = {
        id: orderForm.id.value || null,
        order_code: orderForm.order_code.value,
        title: orderForm.title.value,
      };
      const { status, data } = await api("/api/orders", payload);
      lockButton(btn, false);
      if (status === 201 && data && data.ok) {
        showResult("ok", "发布单已补录：" + data.order.order_code,
          "<pre>" + escapeHtml(JSON.stringify(data.order, null, 2)) + "</pre>" +
          "<p class='hint'>页面即将刷新；若该单 ID 正是孤儿事件引用的缺失 ID，下次隔离提交时该事件会自动留在原表。</p>");
        scheduleReload(1600);
      } else {
        showJson("err", "补录发布单失败（HTTP " + status + "）", data);
      }
    });
  }

  // ---- 事件上报测试 ------------------------------------------------------
  const reportForm = document.getElementById("report-form");
  if (reportForm) {
    reportForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const btn = reportForm.querySelector('button[type="submit"]');
      lockButton(btn, true, "上报中…");
      let payloadObj = {};
      const rawPayload = reportForm.payload.value.trim();
      if (rawPayload) {
        try { payloadObj = JSON.parse(rawPayload); }
        catch (e) { lockButton(btn, false); showResult("err", "payload 不是合法 JSON", "<pre>" + escapeHtml(e.message) + "</pre>"); return; }
      }
      const body = {
        release_order_id: reportForm["release_order_id"].value || null,
        order_code: reportForm.order_code.value || null,
        event_type: reportForm.event_type.value || "published",
        payload: payloadObj,
        source: "duty-page-tester",
      };
      const { status, data } = await api("/api/events/report", body);
      lockButton(btn, false);
      if (status === 201 && data && data.ok) {
        showJson("ok", "上报成功：数据库已入库（HTTP 201）", data.event);
      } else {
        const kind = status === 409 ? "warn" : "err";
        showJson(kind, "上报被数据库拒绝（HTTP " + status + "）：" + (data && data.message ? data.message : ""), data);
      }
    });
  }

  // ---- 隔离提交（含故障注入开关）----------------------------------------
  const qForm = document.getElementById("quarantine-form");
  if (qForm) {
    qForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const fault = ev.submitter && ev.submitter.dataset ? ev.submitter.dataset.fault === "1" : false;
      const ids = Array.prototype.map.call(
        qForm.querySelectorAll(".orphan-check:checked"),
        function (cb) { return Number(cb.value); }
      );
      if (!ids.length) {
        showResult("warn", "请先勾选至少一条孤儿事件", "<p class='hint'>勾选后再点“隔离选中事件”。</p>");
        return;
      }
      const buttons = qForm.querySelectorAll('button[type="submit"]');
      buttons.forEach(function (b) { lockButton(b, true); });
      const { status, data } = await api("/api/quarantine", { ids: ids, fault_inject: fault });
      buttons.forEach(function (b) { lockButton(b, false); });
      if (status === 200 && data && data.ok) {
        const b = data.batch;
        const failed = (b.counts.write_failed || 0);
        const moved = (b.counts.quarantined || 0);
        const kind = failed ? "warn" : "ok";
        const title = "批次 " + b.batch_id.slice(0, 8) + " 处理完成：隔离 " + moved +
          " 条，写入失败 " + failed + " 条" + (fault ? "（已注入第 2 条写入故障）" : "");
        showResult(kind, title, outcomeTable(b.results) +
          "<p class='hint'>失败事件仍在原表；已隔离事件属于本批，可在下方批次区“整批退回”。页面即将刷新为数据库真实状态。</p>");
        scheduleReload(3200);
      } else {
        showJson("err", "隔离请求失败（HTTP " + status + "）", data);
      }
    });
  }

  // ---- 外键验证 ----------------------------------------------------------
  const validateBtn = document.getElementById("btn-validate-fk");
  if (validateBtn) {
    validateBtn.addEventListener("click", async function () {
      lockButton(validateBtn, true, "验证中…");
      const { status, data } = await api("/api/fk/validate", {});
      lockButton(validateBtn, false);
      if (status === 200 && data && data.ok) {
        const c = data.fk.constraint || {};
        showJson("ok", "PostgreSQL 外键验证通过：convalidated = " + c.validated, data.fk);
        scheduleReload(1500);
      } else {
        showJson("err", "外键验证未通过（HTTP " + status + "）：" + (data && data.message ? data.message : ""), data);
      }
    });
  }

  // ---- JSONL 补交文件整批导入 --------------------------------------------
  const importForm = document.getElementById("import-form");
  if (importForm) {
    importForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const fileInput = document.getElementById("import-file");
      const resultBox = document.getElementById("import-result");
      const btn = document.getElementById("btn-import");
      if (!fileInput.files || !fileInput.files.length) {
        resultBox.className = "result-panel warn";
        resultBox.innerHTML = "<h3>请先选择 .jsonl 补交文件</h3>";
        return;
      }
      const form = new FormData();
      form.append("file", fileInput.files[0]);
      form.append("operator", document.getElementById("import-operator").value || "duty-page");
      lockButton(btn, true, "导入中…");
      let resp, data = null;
      try {
        resp = await fetch("/api/imports/jsonl", { method: "POST", body: form });
        try { data = await resp.json(); } catch (_) { /* 非 JSON */ }
      } catch (e) {
        lockButton(btn, false);
        resultBox.className = "result-panel err";
        resultBox.innerHTML = "<h3>导入请求失败</h3><pre>" + escapeHtml(e.message) + "</pre>";
        return;
      }
      lockButton(btn, false);
      if (resp.ok && data && data.ok) {
        const r = data.import;
        resultBox.className = "result-panel ok";
        resultBox.innerHTML =
          "<h3>整批导入成功（单事务提交）：新增发布单 " + escapeHtml(r.orders_created) +
          " 张、新增事件 " + escapeHtml(r.events_created) + " 条</h3>" +
          '<table class="result-table"><tbody>' +
          "<tr><th>文件</th><td>" + escapeHtml(r.filename) + "</td></tr>" +
          "<tr><th>有效记录行</th><td>" + escapeHtml(r.lines_total) + "</td></tr>" +
          "<tr><th>实际新增发布单</th><td><strong>" + escapeHtml(r.orders_created) + "</strong>" +
          "（沿用已有单 " + escapeHtml(r.orders_reused) + " 张）</td></tr>" +
          "<tr><th>实际新增事件</th><td><strong>" + escapeHtml(r.events_created) + "</strong></td></tr>" +
          "<tr><th>新增发布单 ID</th><td class='mono small'>" +
          escapeHtml((r.created_order_ids || []).join(", ") || "—") + "</td></tr>" +
          "<tr><th>沿用发布单 ID</th><td class='mono small'>" +
          escapeHtml((r.reused_order_ids || []).join(", ") || "—") + "</td></tr>" +
          "</tbody></table>" +
          "<p class='hint'>页面即将刷新为数据库真实状态。</p>";
        scheduleReload(2600);
      } else {
        const errs = (data && data.errors) || [];
        const rows = errs.map(function (e) {
          return "<tr><td>" + escapeHtml(e.line) + "</td><td><span class='tag tag-fault'>" +
            escapeHtml(e.code) + "</span></td><td class='detail-cell'>" +
            escapeHtml(e.message) + "</td></tr>";
        }).join("");
        resultBox.className = "result-panel err";
        resultBox.innerHTML =
          "<h3>导入被拒收（HTTP " + resp.status + "）：" +
          (data && data.message ? escapeHtml(data.message) : "整批未入库") + "</h3>" +
          (rows ? ('<table class="result-table"><thead><tr><th>行号</th><th>错误码</th><th>说明</th></tr></thead><tbody>' +
            rows + "</tbody></table>") : "<pre>" + escapeHtml(JSON.stringify(data, null, 2)) + "</pre>") +
          "<p class='hint'>整批回滚，数据库内容未发生任何变化；修正文件后可重新上传。</p>";
      }
      resultBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
  }

  // ---- 退回（事件 / 整批），事件委托 -------------------------------------
  document.addEventListener("click", async function (ev) {
    const fillBtn = ev.target.closest(".btn-fill-order");
    if (fillBtn) {
      const idInput = document.getElementById("order-id");
      if (idInput) {
        idInput.value = fillBtn.dataset.fillOrderId;
        document.getElementById("order-code").focus();
        idInput.scrollIntoView({ behavior: "smooth", block: "center" });
        showResult("warn", "已把缺失发布单 ID " + fillBtn.dataset.fillOrderId + " 填入补录表单",
          "<p class='hint'>请填写单号并提交补录；之后重新隔离该事件时会自动核对并留在原表。</p>");
      }
      return;
    }

    const retEvent = ev.target.closest(".btn-return-event");
    if (retEvent) {
      const id = retEvent.dataset.id;
      if (!window.confirm("确认把隔离表事件 " + id + " 退回原表？若发布单仍缺失，外键会再次拒收。")) return;
      lockButton(retEvent, true, "退回中…");
      const { status, data } = await api("/api/quarantine/events/" + encodeURIComponent(id) + "/return", {});
      if (status === 200 && data && data.ok) {
        const r = data.result;
        showResult(r.outcome === "returned" ? "ok" : "err", "退回结果：事件 " + id,
          outcomeTable([r]));
        scheduleReload(2200);
      } else {
        lockButton(retEvent, false);
        showJson("err", "退回失败（HTTP " + status + "）", data);
      }
      return;
    }

    const retBatch = ev.target.closest(".btn-return-batch");
    if (retBatch) {
      const batch = retBatch.dataset.batch;
      if (!window.confirm("确认将批次 " + batch.slice(0, 8) + " 在隔离表中的剩余事件全部退回原表？\n" +
        "仍缺发布单的事件会被外键拒收并留在隔离表。")) return;
      lockButton(retBatch, true, "退回中…");
      const { status, data } = await api("/api/quarantine/batches/" + encodeURIComponent(batch) + "/return", {});
      lockButton(retBatch, false);
      if (status === 200 && data && data.ok) {
        showResult("warn", "整批退回完成：" + batch.slice(0, 8), outcomeTable(data.batch.results));
        scheduleReload(3200);
      } else {
        showJson("err", "整批退回失败（HTTP " + status + "）", data);
      }
    }
  });
})();
