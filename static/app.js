(() => {
  "use strict";

  const els = {
    totalInput: document.getElementById("total-input"),
    totalForm: document.getElementById("total-form"),
    resetBtn: document.getElementById("reset-btn"),
    toast: document.getElementById("toast"),
    stats: document.getElementById("stats"),
    tileGrid: document.getElementById("tile-grid"),
    outScope: document.getElementById("out-scope"),
    outScopeGrid: document.getElementById("out-scope-grid"),
    scopeNote: document.getElementById("scope-note"),
    podList: document.getElementById("pod-list"),
    artifactList: document.getElementById("artifact-list"),
    artifactCount: document.getElementById("artifact-count"),
    revokedList: document.getElementById("revoked-list"),
    eventList: document.getElementById("event-list"),
    slotText: document.getElementById("slot-text"),
    slotDots: document.getElementById("slot-dots"),
    batchBanner: document.getElementById("batch-banner"),
    batchState: document.getElementById("batch-state"),
    batchDetail: document.getElementById("batch-detail"),
    batchNote: document.getElementById("batch-note"),
    failureList: document.getElementById("failure-list"),
    failureNote: document.getElementById("failure-note"),
    failureRule: document.getElementById("failure-rule"),
  };

  let state = null;
  let busy = false;
  let toastTimer = null;

  const esc = (value) =>
    String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[ch]);

  const shortTime = (iso) => {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  };

  function showToast(message, kind) {
    if (!message) return;
    els.toast.textContent = message;
    els.toast.className = `toast ${kind || "info"}`;
    els.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { els.toast.hidden = true; }, 6000);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      method: options.method || "GET",
      headers: { "Content-Type": "application/json" },
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch { /* ignore */ }
    if (data && data.state) { state = data.state; render(); }
    if (!res.ok) {
      const msg = (data && data.message) || `请求失败（HTTP ${res.status}）`;
      throw new Error(msg);
    }
    return data;
  }

  async function refresh() {
    try {
      state = await api("/api/state");
      render();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function run(action, successFallback) {
    if (busy) return;
    busy = true;
    setControlsEnabled(false);
    try {
      const data = await action();
      showToast((data && data.message) || successFallback, (data && data.kind) || "success");
      if (state) els.totalInput.value = String(state.total);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      busy = false;
      setControlsEnabled(true);
      render();
    }
  }

  function setControlsEnabled(enabled) {
    const locked = !!(state && state.batch && state.batch.state !== "running");
    const canEdit = enabled && !locked;
    if (els.totalInput) els.totalInput.disabled = !canEdit;
    els.totalForm.querySelector("button").disabled = !canEdit;
    // 重置始终可用：整批停派后写操作只保留完成退出和重置。
    els.resetBtn.disabled = !enabled;
  }

  function tileCard(tile, compact = false) {
    const artifact = tile.artifact
      ? `<div class="meta" title="${esc(tile.artifact.name)}">成果 ${esc(tile.artifact.name)}</div>`
      : "";
    const pod = tile.pod_id
      ? `<div class="meta">${esc(tile.pod_id)} · ${esc(tile.pod_state_label)}</div>`
      : "";
    const failures = tile.failures
      ? `<div class="meta failure">失败 ${tile.failures} 次${tile.stopped ? " · 停派" : ""}</div>`
      : "";
    return `
      <div class="tile ${compact ? "compact" : ""} state-${esc(tile.state)}">
        <div class="idx">#${tile.index}</div>
        <div class="meta">第 ${tile.epoch} 轮 · 尝试 ${tile.attempts}</div>
        <span class="badge ${esc(tile.state)}">${esc(tile.state_label)}</span>
        ${pod}${failures}${artifact}
      </div>`;
  }

  function renderStats(s) {
    const stopped = s.stats.stopped_tiles || 0;
    const items = [
      ["名额占用", `${s.stats.occupied} / ${s.max_slots}`, s.stats.occupied >= s.max_slots ? "warn" : ""],
      ["空余名额", s.stats.free, s.stats.free > 0 ? "ok" : ""],
      ["成果清单", s.stats.accepted, "ok"],
      ["已完成切片", `${s.stats.completed} / ${s.total}`, ""],
      ["待派发", s.stats.pending, ""],
      ["运行中 Pod", s.stats.running_pods, ""],
      ["退出中 Pod", s.stats.terminating_pods, s.stats.terminating_pods ? "warn" : ""],
      ["撤下成果", s.stats.revoked, s.stats.revoked ? "warn" : ""],
      ["失败次数", s.stats.failures, s.stats.failures ? "danger" : ""],
      ["停派切片", stopped, stopped ? "danger" : ""],
    ];
    els.stats.innerHTML = items.map(([k, v, cls]) => `
      <div class="stat"><div class="k">${esc(k)}</div><div class="v ${cls}">${esc(v)}</div></div>
    `).join("");
  }

  function renderBatch(s) {
    const batch = s.batch;
    if (!batch) return;
    const winding = batch.state === "winding_down";
    const failed = batch.state === "failed";
    els.batchBanner.hidden = !winding && !failed;
    els.batchBanner.className = `batch-banner ${batch.state}`;
    if (els.batchBanner.hidden) return;
    els.batchState.textContent = batch.state_label;
    els.batchDetail.textContent = batch.stop_indices.length
      ? `触发整批停派的切片：#${batch.stop_indices.join("、#")}`
      : "";
    els.batchNote.textContent = failed
      ? "整批已停派并完成收尾，结果仍可查看；写操作只剩「重置演练」。"
      : "整批已停止派发：其余运行中的 Pod 转为退出中，最后一个 Pod 退出后转为失败；已交件成果保留。";
  }

  function renderFailures(s) {
    const batch = s.batch;
    if (!batch) return;
    const stop = new Set(batch.stop_indices);
    els.failureNote.textContent = `${batch.failures} 次失败 · 单片上限 ${batch.max_failures_per_tile} 次 · 两片停派即整批`;
    els.failureRule.textContent = batch.stop_indices.length
      ? `整批停派触发切片：#${batch.stop_indices.join("、#")}`
      : "同一片本轮到 2 次失败即停派；范围内两片停派即整批停派。";
    const tiles = batch.stopped_tiles || [];
    els.failureList.innerHTML = tiles.length
      ? tiles.map((t) => {
          const flags = [];
          if (t.stopped) flags.push(`<span class="badge stopped">已停派</span>`);
          if (stop.has(t.index)) flags.push(`<span class="badge danger">触发整批停派</span>`);
          if (t.in_scope === false) flags.push(`<span class="badge out_of_scope">越界</span>`);
          if (t.completed) flags.push(`<span class="badge completed">已交件</span>`);
          return `
            <li>
              <span class="idx">#${t.index}</span>
              <span class="count">失败 ${t.failures} 次</span>
              <span class="meta">第 ${t.epoch} 轮</span>
              ${flags.join("")}
            </li>`;
        }).join("")
      : `<li class="empty">暂无失败。运行中的 Pod 报渲染失败会记在这里。</li>`;
  }

  function renderSlots(s) {
    els.slotText.textContent = `${s.stats.occupied} / ${s.max_slots}`;
    const dots = [];
    const terminating = s.pods.filter((p) => p.state === "terminating").length;
    for (let i = 0; i < s.max_slots; i += 1) {
      let cls = "";
      if (i < s.stats.occupied) cls = i < s.stats.occupied - terminating ? "on" : "term";
      dots.push(`<span class="dot ${cls}"></span>`);
    }
    els.slotDots.innerHTML = dots.join("");
  }

  function renderTiles(s) {
    els.scopeNote.textContent = s.scope
      ? `当前范围 #0 – #${s.scope.to}（${s.total} 片）`
      : "当前范围为空（0 片）";
    els.tileGrid.innerHTML = s.tiles.length
      ? s.tiles.map((t) => tileCard(t)).join("")
      : `<div class="empty">当前没有切片。把总数调大即可纳入。</div>`;

    if (s.out_of_scope_tiles.length) {
      els.outScope.hidden = false;
      els.outScopeGrid.innerHTML = s.out_of_scope_tiles.map((t) => tileCard(t, true)).join("");
    } else {
      els.outScope.hidden = true;
      els.outScopeGrid.innerHTML = "";
    }
  }

  function podActions(pod, batchState) {
    if (pod.state === "exited") {
      return `<span class="badge exited">已退出 · 已释放名额</span>`;
    }
    if (batchState !== "running") {
      if (pod.state === "terminating") {
        return `<button class="btn small" data-act="finish-exit" data-id="${esc(pod.id)}">完成退出</button>
          <span class="meta">整批已停派，只保留完成退出</span>`;
      }
      return `<span class="badge warning">整批已停派，只剩完成退出与重置</span>`;
    }
    const deliver = pod.state === "running"
      ? `<button class="btn small primary" data-act="deliver" data-id="${esc(pod.id)}">交件</button>`
      : `<button class="btn small" disabled title="退出中的 Pod 交件不入清单">交件</button>`;
    const canFail = pod.state === "running" && !pod.delivery_name
      && pod.epoch === pod.tile_epoch && pod.tile_in_scope;
    const fail = canFail
      ? `<button class="btn small danger" data-act="fail" data-id="${esc(pod.id)}">报渲染失败</button>`
      : pod.state === "running"
        ? `<button class="btn small" disabled title="只有仍在运行、尚未交件的 Pod 才能报渲染失败">报渲染失败</button>`
        : `<button class="btn small" disabled title="已在退出中，失败不再重复计数">报渲染失败</button>`;
    const exit = pod.state === "running"
      ? `<button class="btn small" data-act="exit" data-id="${esc(pod.id)}">请求退出</button>`
      : `<button class="btn small" data-act="finish-exit" data-id="${esc(pod.id)}">完成退出</button>`;
    return `${deliver}${fail}${exit}`;
  }

  function renderPods(s) {
    if (!s.pods.length) {
      els.podList.innerHTML = `<div class="empty">还没有 Pod。调整切片总数会自动派发。</div>`;
      return;
    }
    const batchState = s.batch ? s.batch.state : "running";
    els.podList.innerHTML = s.pods.map((pod) => {
      const flags = [];
      if (pod.holds_slot) flags.push(pod.state === "terminating" ? "占名额（退出中）" : "占名额");
      else flags.push("不占名额");
      if (pod.stale) flags.push("旧轮次 Pod");
      if (!pod.tile_in_scope) flags.push("越界切片");
      if (pod.failed) flags.push("已报渲染失败");
      if (pod.exit_reason_label) flags.push(`退出原因：${pod.exit_reason_label}`);
      const delivery = pod.delivery_name
        ? ` · 已交件 <span class="name">${esc(pod.delivery_name)}</span>`
        : "";
      return `
        <div class="pod ${pod.stale ? "stale" : ""} ${pod.failed ? "failed" : ""}">
          <div class="row1">
            <span class="id">${esc(pod.id)}</span>
            <span class="badge ${esc(pod.state)}">${esc(pod.state_label)}</span>
            ${flags.map((f) => `<span class="badge pending">${esc(f)}</span>`).join("")}
          </div>
          <div class="row2">
            切片 #${pod.index} · 第 ${pod.epoch} 轮 · 尝试 ${pod.attempt}${delivery}
            ${pod.exit_requested_at ? ` · 退出请求 ${shortTime(pod.exit_requested_at)}` : ""}
            ${pod.exited_at ? ` · 已退出 ${shortTime(pod.exited_at)}` : ""}
          </div>
          <div class="actions">${podActions(pod, batchState)}</div>
        </div>`;
    }).join("");
  }

  function renderArtifacts(s) {
    els.artifactCount.textContent = `共 ${s.artifacts.length} 份`;
    els.artifactList.innerHTML = s.artifacts.length
      ? s.artifacts.map((a) => `
          <li>
            <span class="name">${esc(a.name)}</span>
            <span class="meta">切片 #${a.index} · 第 ${a.epoch} 轮 · ${esc(a.pod_id)} · ${shortTime(a.delivered_at)}</span>
          </li>`).join("")
      : `<li class="empty">暂无成果。让运行中的 Pod 交件。</li>`;

    els.revokedList.innerHTML = s.revoked.length
      ? s.revoked.map((r) => `
          <li>
            <span class="name">${esc(r.name)}</span>
            <span class="meta">切片 #${r.index} · ${esc(r.reason)} · ${shortTime(r.revoked_at)}</span>
          </li>`).join("")
      : `<li class="empty">暂无撤下记录。</li>`;
  }

  function renderEvents(s) {
    els.eventList.innerHTML = s.events.length
      ? s.events.map((e) => `
          <li class="${esc(e.level)}">
            <span class="t">${shortTime(e.at)}</span>
            <span class="m">${esc(e.message)}</span>
          </li>`).join("")
      : `<li class="empty">暂无事件。</li>`;
  }

  function render() {
    if (!state) return;
    renderSlots(state);
    renderStats(state);
    renderBatch(state);
    renderFailures(state);
    renderTiles(state);
    renderPods(state);
    renderArtifacts(state);
    renderEvents(state);
    if (document.activeElement !== els.totalInput) {
      els.totalInput.value = String(state.total);
    }
    els.totalInput.max = String(state.max_total);
    setControlsEnabled(!busy);
  }

  els.totalForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const raw = els.totalInput.value.trim();
    if (raw === "") { showToast("请填写切片总数。", "error"); return; }
    const total = Number(raw);
    if (!Number.isInteger(total) || total < 0 || total > state.max_total) {
      showToast(`切片总数必须是 0 到 ${state.max_total} 之间的整数。`, "error");
      return;
    }
    run(() => api("/api/total", { method: "POST", body: { total } }), "范围已调整。");
  });

  els.resetBtn.addEventListener("click", () => {
    const raw = els.totalInput.value.trim();
    const parsed = Number(raw);
    const total = raw !== "" && Number.isInteger(parsed) && parsed >= 0 && parsed <= state.max_total
      ? parsed
      : state.total;
    run(() => api("/api/reset", { method: "POST", body: { total } }), "演练已重置。");
  });

  document.addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-act]");
    if (!btn) return;
    const id = btn.dataset.id;
    const act = btn.dataset.act;
    const labels = {
      deliver: "交件",
      fail: "报渲染失败",
      exit: "请求退出",
      "finish-exit": "完成退出",
    };
    if (act === "fail" && !window.confirm(`确认把 ${id} 的渲染失败计入该片当前轮？Pod 会立即开始退出。`)) {
      return;
    }
    const path = `/api/pods/${encodeURIComponent(id)}/${act}`;
    run(() => api(path, { method: "POST", body: {} }), `${labels[act] || "操作"}完成。`);
  });

  refresh();
})();
