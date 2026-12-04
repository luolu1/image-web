// 断点续传上传：文件按固定大小切片，逐片 PUT 到服务端。
// - 断线/刷新后重新选择同名同大小文件即可从已完成分片继续
// - 会话 ID 记忆在 localStorage（按文件指纹索引）
// - 支持暂停 / 继续 / 取消
(function () {
  "use strict";

  const form = document.getElementById("upload-form");
  if (!form) return;

  const STORAGE_KEY = "imageweb.uploads.v1";

  const input = document.getElementById("file-input");
  const box = document.getElementById("progress-box");
  const fill = document.getElementById("progress-fill");
  const text = document.getElementById("progress-text");
  const percent = document.getElementById("progress-percent");
  const speedEl = document.getElementById("progress-speed");
  const submit = document.getElementById("submit-btn");
  const pauseBtn = document.getElementById("pause-btn");
  const cancelBtn = document.getElementById("cancel-btn");
  const errors = document.getElementById("upload-errors");
  const resumeNote = document.getElementById("resume-note");

  const csrf = form.querySelector('input[name="csrf_token"]').value;

  let session = null;      // { id, chunkSize, totalChunks, size, received:Set }
  let file = null;
  let paused = false;
  let cancelled = false;
  let running = false;
  let sentBytes = 0;
  let startedAt = 0;

  // ---------------------------------------------------------------------
  // 工具
  // ---------------------------------------------------------------------
  function humanSize(value) {
    const units = ["B", "KB", "MB", "GB", "TB"];
    let size = value;
    let i = 0;
    while (size >= 1024 && i < units.length - 1) {
      size /= 1024;
      i += 1;
    }
    return (i === 0 ? size.toFixed(0) : size.toFixed(2)) + " " + units[i];
  }

  function fingerprint(f) {
    return [f.name, f.size, f.lastModified].join("|");
  }

  function loadStore() {
    try {
      return JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}") || {};
    } catch (e) {
      return {};
    }
  }

  function saveStore(store) {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(store));
    } catch (e) {
      /* 隐私模式下忽略 */
    }
  }

  function rememberSession(fp, sid) {
    const store = loadStore();
    store[fp] = { id: sid, at: Date.now() };
    saveStore(store);
  }

  function forgetSession(fp) {
    const store = loadStore();
    delete store[fp];
    saveStore(store);
  }

  function showError(message) {
    if (!errors) return window.alert(message);
    errors.innerHTML = "";
    const block = document.createElement("div");
    block.className = "flash flash-error";
    block.textContent = message;
    errors.appendChild(block);
    errors.scrollIntoView({ block: "center" });
  }

  function clearErrors() {
    if (errors) errors.innerHTML = "";
  }

  function setBusy(busy) {
    running = busy;
    submit.disabled = busy;
    input.disabled = busy;
    submit.textContent = busy ? "上传中…" : "开始上传";
    pauseBtn.hidden = !busy;
    cancelBtn.hidden = !busy;
    pauseBtn.textContent = paused ? "继续" : "暂停";
  }

  function paint() {
    const total = session ? session.size : (file ? file.size : 0);
    const done = sentBytes;
    const ratio = total ? Math.min(100, (done / total) * 100) : 0;
    fill.style.width = ratio.toFixed(1) + "%";
    percent.textContent = ratio.toFixed(0) + "%";
    let label = "已上传 " + humanSize(done) + " / " + humanSize(total);
    if (running && startedAt && done > 0) {
      const seconds = (Date.now() - startedAt) / 1000;
      if (seconds > 0.3) {
        const speed = done / seconds;
        label += " · " + humanSize(speed) + "/s";
        if (speed > 0) {
          const remain = (total - done) / speed;
          if (isFinite(remain) && remain > 1) {
            label += " · 剩余约 " + Math.ceil(remain) + " 秒";
          }
        }
      }
    }
    if (paused) label = "已暂停 · " + label;
    text.textContent = label;
    if (speedEl) speedEl.textContent = "";
  }

  // ---------------------------------------------------------------------
  // 网络
  // ---------------------------------------------------------------------
  async function api(path, options) {
    const opts = options || {};
    opts.headers = Object.assign(
      { "X-CSRF-Token": csrf, Accept: "application/json" },
      opts.headers || {}
    );
    if (opts.credentials === undefined) opts.credentials = "same-origin";
    const response = await fetch(path, opts);
    if (response.status === 401) {
      window.location.href = "/login";
      throw new Error("未登录");
    }
    let payload = null;
    try {
      payload = await response.json();
    } catch (e) {
      payload = null;
    }
    if (!response.ok) {
      const detail = payload && (payload.detail || payload.error);
      const err = new Error(detail || "请求失败（HTTP " + response.status + "）");
      err.status = response.status;
      err.payload = payload;
      throw err;
    }
    return payload || {};
  }

  async function initSession() {
    const payload = await api("/api/uploads/init", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        filename: file.name,
        size: file.size,
        os_name: form.os_name ? form.os_name.value : "",
        os_version: form.os_version ? form.os_version.value : "",
        architecture: form.architecture ? form.architecture.value : "",
        description: form.description ? form.description.value : "",
        pool_id: form.pool_id ? Number(form.pool_id.value) : null,
      }),
    });
    const received = new Set(payload.received || []);
    session = {
      id: payload.session_id,
      chunkSize: payload.chunk_size,
      totalChunks: payload.total_chunks,
      size: payload.total_size,
      received,
    };
    sentBytes = payload.uploaded_bytes || 0;
    rememberSession(fingerprint(file), session.id);
    if (received.size > 0) {
      if (resumeNote) {
        resumeNote.hidden = false;
        resumeNote.textContent =
          "检测到未完成的上传，已跳过 " + received.size + " / " + session.totalChunks +
          " 个分片（" + humanSize(sentBytes) + "），继续传输剩余部分。";
      }
    }
  }

  async function uploadOne(index) {
    const start = index * session.chunkSize;
    const end = Math.min(start + session.chunkSize, session.size);
    const blob = file.slice(start, end);
    let attempt = 0;
    for (;;) {
      if (cancelled) throw new Error("已取消");
      while (paused && !cancelled) {
        await new Promise((r) => setTimeout(r, 300));
      }
      if (cancelled) throw new Error("已取消");
      try {
        await api("/api/uploads/" + session.id + "/chunk/" + index, {
          method: "PUT",
          headers: { "Content-Type": "application/octet-stream" },
          body: blob,
        });
        session.received.add(index);
        sentBytes += blob.size;
        paint();
        return;
      } catch (err) {
        attempt += 1;
        if (err.status && err.status >= 400 && err.status < 500 && err.status !== 429) {
          throw err; // 4xx 不重试（除限流）
        }
        if (attempt >= 6) throw err;
        const wait = Math.min(15000, 500 * Math.pow(2, attempt));
        text.textContent = "网络异常，第 " + attempt + " 次重试（" + Math.round(wait / 1000) + " 秒后）…";
        await new Promise((r) => setTimeout(r, wait));
      }
    }
  }

  async function runQueue() {
    const pending = [];
    for (let i = 0; i < session.totalChunks; i += 1) {
      if (!session.received.has(i)) pending.push(i);
    }
    // 并发 3 个分片，兼顾吞吐与稳定性
    let cursor = 0;
    const workerCount = Math.min(3, pending.length);
    async function worker() {
      while (cursor < pending.length) {
        if (cancelled) return;
        const index = pending[cursor];
        cursor += 1;
        await uploadOne(index);
      }
    }
    const workers = [];
    for (let i = 0; i < workerCount; i += 1) workers.push(worker());
    await Promise.all(workers);
  }

  async function complete() {
    text.textContent = "正在合并分片并校验…";
    const payload = await api("/api/uploads/" + session.id + "/complete", { method: "POST" });
    forgetSession(fingerprint(file));
    fill.style.width = "100%";
    percent.textContent = "100%";
    text.textContent = payload.message || "上传完成，正在跳转…";
    window.location.href = payload.redirect || "/images";
  }

  async function cancelSession() {
    if (!session) return;
    try {
      await api("/api/uploads/" + session.id, { method: "DELETE" });
    } catch (e) {
      /* 取消失败不阻塞界面 */
    }
    forgetSession(fingerprint(file));
  }

  // ---------------------------------------------------------------------
  // 事件
  // ---------------------------------------------------------------------
  let cancelledByUser = false;

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    clearErrors();
    if (!input.files || input.files.length === 0) {
      showError("请先选择要上传的镜像文件");
      return;
    }
    file = input.files[0];
    if (file.size === 0) {
      showError("文件为空");
      return;
    }

    paused = false;
    cancelled = false;
    cancelledByUser = false;
    box.hidden = false;
    if (resumeNote) resumeNote.hidden = true;
    setBusy(true);
    startedAt = Date.now();
    sentBytes = 0;
    paint();
    text.textContent = "正在初始化上传会话…";

    try {
      await initSession();
      paint();
      await runQueue();
      if (cancelled) return;
      await complete();
    } catch (err) {
      if (cancelledByUser) {
        text.textContent = "已取消上传";
        setBusy(false);
        return;
      }
      setBusy(false);
      session = null;
      showError(err.message || "上传失败");
    }
  });

  pauseBtn.addEventListener("click", function () {
    paused = !paused;
    pauseBtn.textContent = paused ? "继续" : "暂停";
    paint();
  });

  cancelBtn.addEventListener("click", async function () {
    if (!running) return;
    cancelled = true;
    cancelledByUser = true;
    pauseBtn.hidden = true;
    cancelBtn.hidden = true;
    await cancelSession();
    session = null;
    setBusy(false);
  });

  // 页面重新加载时提示可续传的会话
  (function hintResume() {
    if (!resumeNote) return;
    const store = loadStore();
    const now = Date.now();
    let count = 0;
    for (const key of Object.keys(store)) {
      if (now - (store[key].at || 0) < 48 * 3600 * 1000) count += 1;
    }
    if (count > 0) {
      resumeNote.hidden = false;
      resumeNote.textContent =
        "你有 " + count + " 个未完成的上传。重新选择同一个文件即可从断点继续。";
    }
  })();
})();
