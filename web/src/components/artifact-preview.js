import { api } from "../api/client.js";
import { esc } from "./ui.js";

export const previewPane = `<aside class="artifact-preview"><header><h3>产物预览</h3><a hidden download>下载原件</a></header><div class="preview-path"></div><div class="preview-canvas"><p class="muted">暂无产物文件</p></div></aside>`;

export function bindArtifactPreview(row, dialog, signal) {
  const pane = dialog.querySelector(".artifact-preview");
  const canvas = pane.querySelector(".preview-canvas");
  const download = pane.querySelector("a");
  const buttons = [...dialog.querySelectorAll("#files [data-file]")];
  let current, objectURL, selected;
  function release() {
    current?.abort();
    if (objectURL) URL.revokeObjectURL(objectURL);
    objectURL = null;
  }
  signal.addEventListener("abort", release, {once: true});

  async function select(button) {
    if (selected === button) return;
    selected = button;
    release();
    current = new AbortController();
    const {signal} = current;
    for (const b of buttons) b.setAttribute("aria-pressed", String(b === button));
    const path = button.dataset.file;
    const query = new URLSearchParams({path, pool_id: row.pool_id});
    const base = `/trajectories/${row.id}`;
    pane.querySelector(".preview-path").textContent = path;
    download.href = `/api${base}/file?${query}`;
    download.download = path.split("/").pop();
    download.hidden = false;
    canvas.textContent = "正在加载预览…";
    try {
      const blob = await api(`${base}/preview?${query}`, {raw: true, signal});
      const text = blob.type.startsWith("text/") ? await blob.text() : null;
      if (signal.aborted) return;
      let node;
      if (blob.type.startsWith("text/html")) {
        node = document.createElement("iframe");
        node.setAttribute("sandbox", "");
        node.srcdoc = `<meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><style>body{font:16px/1.65 system-ui,sans-serif;margin:24px;color:#182230;overflow-wrap:anywhere}pre{white-space:pre-wrap}table{border-collapse:collapse}td,th{padding:.3em .7em;border:1px solid #ddd}img{max-width:100%}</style>${text}`;
      } else if (blob.type.startsWith("text/plain")) {
        node = document.createElement("pre");
        node.textContent = text;
      } else {
        if (blob.type === "application/pdf") node = document.createElement("iframe");
        else if (blob.type.startsWith("image/")) node = new Image();
        else throw new Error("此格式可下载原件查看");
        objectURL = URL.createObjectURL(blob);
        node.src = blob.type === "application/pdf" ? objectURL + "#navpanes=0&view=FitH" : objectURL;
      }
      node.title = path;
      canvas.replaceChildren(node);
    } catch (error) {
      if (!signal.aborted) {
        selected = null;
        canvas.innerHTML = `<p role="status">${esc(error.message)}</p>`;
      }
    }
  }
  for (const button of buttons) button.onclick = () => select(button);
  if (buttons.length) select(buttons[0]);
}
