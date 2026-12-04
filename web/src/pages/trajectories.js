import { api } from "../api/client.js";
import { esc, date, formatDuration, showModal, toast } from "../components/ui.js";
import { renderTrajectory } from "../components/trajectory-view.js";

export function trajectorySummary(row) {
  const result = row.spec;
  const info = result.agent_result?.metadata || {};
  const config = result.configuration?.agent || {};
  const agent = info.agent || config.config?.name || config.class?.split(".").pop() || "—";
  const model = info.model || config.config?.model || "—";
  const task = row.relations.find(link => link.role === "task")?.asset;
  const taskName = task ? task.name + (task.deleted ? " · 记录已删除" : task.state === "missing" ? " · 实体缺失" : "") : result.name;
  const taskLink = task
    ? `<button class="task-reference" data-related="${esc(task.id)}" title="${esc(result.task_ref || "")}" ${task.deleted ? "disabled" : ""}>${esc(taskName)} ↗</button>`
    : `<span title="${esc(result.task_ref || "")}">${esc(taskName || "—")}</span>`;
  const stats = row.trajectory_stats || {};
  return `<dl class="facts trajectory-facts"><dt>关联 Task</dt><dd>${taskLink}</dd><dt>Agent</dt><dd>${esc(agent)}</dd><dt>模型</dt><dd>${esc(model)}</dd><dt>得分</dt><dd>${esc(result.score_valid ? result.verification_result?.score : "—")}</dd><dt>退出原因</dt><dd>${esc(result.agent_stop_reason || "—")}</dd><dt>开始时间</dt><dd>${date(result.started_at)}</dd><dt>结束时间</dt><dd>${result.ended_at ? date(result.ended_at) : "—"}</dd><dt>耗时</dt><dd>${formatDuration(result.duration_seconds)}</dd><dt>轨迹长度</dt><dd>${stats.trajectory_length == null ? "—" : stats.trajectory_length.toLocaleString() + " tokens"}</dd><dt>步数</dt><dd>${stats.step_count ?? "—"}</dd><dt>轨迹统计</dt><dd id="trajectory-metrics" class="trajectory-metrics">加载中…</dd></dl>`;
}

const jump = (id, label, d) => `<button class="quiet" data-jump="${id}" aria-label="${label}" title="${label}" disabled><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${d}"/></svg></button>`;

export const trajectoryTimeline = `<section class="trajectory-timeline"><header><h3>ATIF 轨迹</h3>${jump("first", "跳到第一条消息", "M5 4h14M12 20V8m-5 5 5-5 5 5")}${jump("last", "跳到最后一条消息", "M5 20h14M12 4v12m-5-5 5 5 5-5")}</header><div id="trajectory-content">加载中…</div></section>`;

function filePath(row, path) {
  return `/trajectories/${row.id}/file?path=${encodeURIComponent(path)}&pool_id=${encodeURIComponent(row.pool_id)}`;
}

function readTrajectory(row, path, signal) {
  return api(filePath(row, path), {signal});
}

function render(row, target, value, signal, metricsTarget = null, path = null) {
  target.replaceChildren();
  target.classList.add("trajectory-reader");
  const visited = new Set(path ? [fileKey(path)] : []);
  const options = {
    openEmbedded: (child, title) => trajectoryDialog(row, title, () => child),
    openTrajectory: path => trajectoryDialog(row, path, signal => readTrajectory(row, path, signal), path),
    openContent: (title, text) => {
      const modal = showModal(title, '<div class="trajectory-text"></div>', {wide: true});
      modal.querySelector(".trajectory-text").textContent = text;
    },
    mediaURL: file => "/api" + filePath(row, file),
    onError: error => { if (!signal.aborted) toast(error.message, true); },
  };
  let loadNext;
  function append(trajectory, continuation = false, startIndex = 0) {
    const segment = document.createElement("div");
    target.append(segment);
    let nextIndex;
    try {
      nextIndex = renderTrajectory(segment, trajectory, {...options, metricsTarget, continuation, startIndex});
    } catch (error) { segment.remove(); throw error; }
    const next = trajectory.continued_trajectory_ref;
    if (!next) return;
    const file = "agent/" + next;
    const pending = document.createElement("div");
    pending.className = "trace-continuation";
    target.append(pending);
    if (visited.has(fileKey(file))) { pending.textContent = "续接轨迹存在循环引用"; return; }
    pending.textContent = "加载后续步骤…";
    let loading;
    function load() {
      cleanup();
      return loading ??= fetchNext().finally(() => { loading = null; });
    }
    async function fetchNext() {
      pending.textContent = "加载后续步骤…";
      try {
        const document = await readTrajectory(row, file, signal);
        if (signal.aborted) return;
        visited.add(fileKey(file));
        loadNext = null;
        try { append(document, true, nextIndex); }
        catch (error) { visited.delete(fileKey(file)); throw error; }
        pending.remove();
        return true;
      } catch (error) {
        if (signal.aborted) return;
        loadNext = load;
        pending.innerHTML = `<span role="alert">${esc(error.message)}</span> <button class="text-button">重试</button>`;
        pending.querySelector("button").onclick = load;
      }
    }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) load();
    }, {root: target, rootMargin: "200px"});
    function cleanup() { observer.disconnect(); signal.removeEventListener("abort", cleanup); }
    signal.addEventListener("abort", cleanup, {once: true});
    loadNext = load;
    observer.observe(pending);
  }
  append(value);
  for (const button of target.parentElement.querySelectorAll("[data-jump]")) {
    button.disabled = !target.querySelector(".trace-card") && !loadNext;
    button.onclick = async () => {
      const last = button.dataset.jump === "last";
      if (last) {
        button.disabled = true;
        while (!signal.aborted && loadNext && await loadNext()) { /* follow the main session */ }
        button.disabled = false;
      }
      if (signal.aborted) return;
      const cards = target.querySelectorAll(".trace-card");
      const card = last ? cards[cards.length - 1] : cards[0];
      if (card) {
        target.scrollTop += card.getBoundingClientRect().top - target.getBoundingClientRect().top;
        card.scrollIntoView({block: "nearest"});
      }
    };
  }
}

function fileKey(path) {
  return new URL(path, "https://trajectory.invalid/").pathname;
}

function trajectoryDialog(row, title, load, path = null) {
  const dialog = document.createElement("dialog");
  dialog.className = "trajectory-viewer";
  dialog.setAttribute("aria-label", title);
  dialog.innerHTML = `<div class="dialog-heading"><h2>${esc(title)}</h2><button class="quiet" aria-label="关闭轨迹">×</button></div><div class="trajectory-body">加载中…</div>`;
  const controller = new AbortController();
  dialog.querySelector(".quiet").onclick = () => dialog.close();
  dialog.addEventListener("close", () => {
    controller.abort();
    dialog.remove();
  }, {once: true});
  document.body.append(dialog);
  dialog.showModal();
  const target = dialog.querySelector(".trajectory-body");
  async function refresh() {
    target.textContent = "加载中…";
    try {
      const value = await load(controller.signal);
      if (!controller.signal.aborted) render(row, target, value, controller.signal, null, path);
    } catch (error) {
      if (controller.signal.aborted) return;
      target.innerHTML = `<p role="alert">${esc(error.message)}</p><button class="text-button">重试</button>`;
      target.querySelector("button").onclick = refresh;
    }
  }
  refresh();
}

export async function loadTrajectory(row, dialog, signal) {
  const target = dialog.querySelector("#trajectory-content");
  const metrics = dialog.querySelector("#trajectory-metrics");
  const path = row.spec.agent_result?.artifacts?.trajectory;
  if (!path) { target.textContent = "没有已保存的轨迹"; metrics.textContent = "—"; return; }
  try {
    const value = await readTrajectory(row, "agent/" + path, signal);
    if (!signal.aborted) render(row, target, value, signal, metrics, "agent/" + path);
  } catch (error) {
    if (!signal.aborted) {metrics.textContent = "加载失败"; target.textContent = "轨迹加载失败"; toast(error.message, true);}
  }
}
