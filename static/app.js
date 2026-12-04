// 危险操作二次确认
document.addEventListener("submit", function (event) {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  const message = form.getAttribute("data-confirm");
  if (message && !window.confirm(message)) {
    event.preventDefault();
  }
});

// 筛选栏：选择项变更即提交，输入框停顿后提交
document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll("form[data-autofilter]").forEach(function (form) {
    let timer = null;
    const submit = function () {
      if (typeof form.requestSubmit === "function") {
        form.requestSubmit();
      } else {
        form.submit();
      }
    };
    form.querySelectorAll("select, input[type=date], input[type=checkbox]").forEach(function (el) {
      el.addEventListener("change", submit);
    });
    form.querySelectorAll("input[type=search]").forEach(function (el) {
      el.addEventListener("input", function () {
        window.clearTimeout(timer);
        timer = window.setTimeout(submit, 420);
      });
    });
  });

  // 下拉筛选：选中项回填摘要、点空白关闭、「全部」清空该组
  document.querySelectorAll("[data-ms]").forEach(function (root) {
    const summary = root.querySelector("summary");
    const value = root.querySelector("[data-ms-value]");
    const boxes = root.querySelectorAll('input[type="checkbox"]');
    const allLabel = root.getAttribute("data-ms-all-label") || "";
    const refresh = function () {
      const picked = [...boxes].filter(function (b) { return b.checked; })
        .map(function (b) { return b.closest("label").querySelector(".ms-text").textContent.trim(); });
      root.classList.toggle("has-value", picked.length > 0);
      if (!value) return;
      if (!picked.length) value.textContent = allLabel;
      else if (picked.length === 1) value.textContent = picked[0];
      else value.textContent = picked[0] + " 等 " + picked.length + " 项";
    };
    const reset = root.querySelector("[data-ms-all]");
    if (reset) {
      reset.addEventListener("click", function () {
        boxes.forEach(function (b) { b.checked = false; });
        refresh();
        const form = root.closest("form");
        if (form) form.requestSubmit();
      });
    }
    boxes.forEach(function (b) { b.addEventListener("change", refresh); });
    document.addEventListener("click", function (event) {
      if (!root.contains(event.target)) root.removeAttribute("open");
    });
    if (summary) {
      summary.addEventListener("keydown", function (event) {
        if (event.key === "Escape") root.removeAttribute("open");
      });
    }
    refresh();
  });
});

// 复制 MD5 等按钮
document.addEventListener("click", function (event) {
  const target = event.target;
  if (!(target instanceof HTMLElement)) return;
  const trigger = target.closest("[data-copy]");
  if (!trigger) return;
  event.preventDefault();
  const value = trigger.getAttribute("data-copy") || "";
  if (!value) return;
  const done = function () {
    const original = trigger.textContent;
    trigger.textContent = "已复制";
    window.setTimeout(function () {
      trigger.textContent = original;
    }, 1200);
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(value).then(done, function () {});
  } else {
    const area = document.createElement("textarea");
    area.value = value;
    document.body.appendChild(area);
    area.select();
    try { document.execCommand("copy"); done(); } catch (e) {}
    document.body.removeChild(area);
  }
});
