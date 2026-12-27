"use strict";

window.FixAICollectedInfo = (function () {
  const listEl = document.getElementById("collected-list");
  const countEl = document.getElementById("info-count");
  const toggleRes = document.getElementById("toggle-show-results");
  const toggleCode = document.getElementById("toggle-show-code");

  const items = [];

  function reset() {
    items.length = 0;
    render();
  }

  const CATEGORY_LABELS = {
    evidence: "Evidence",
    web_search: "Web Search",
    user_fact: "System Fact"
  };

  function addEvidence(payload) {
    const showRes = Boolean(toggleRes && toggleRes.checked);
    const showCode = Boolean(toggleCode && toggleCode.checked);
    items.push({
      category: payload.category || "evidence",
      task: payload.task || "Diagnostic Check",
      result_summary: payload.result_summary || "",
      code: payload.code || "",
      raw_output: payload.raw_output || "",
      collapsed: !(showRes || showCode),
      codeCollapsed: !showCode
    });
    render();
  }

  function render() {
    countEl.textContent = String(items.length);
    listEl.innerHTML = "";

    items.forEach((item, idx) => {
      const card = document.createElement("div");
      card.className = "tree-card";

      const header = document.createElement("div");
      header.className = "step-header-row";

      const title = document.createElement("div");
      const catLabel = CATEGORY_LABELS[item.category] || "Evidence";

      if (item.category === "web_search") {
        const query = String(item.task || item.code || "").replace(/^Web Search:\s*/i, "");
        title.innerHTML = `<strong>#${idx + 1} [${catLabel}]:</strong> `;
        title.appendChild(document.createTextNode(query));
        header.appendChild(title);
        card.appendChild(header);
        listEl.appendChild(card);
        return;
      }

      header.style.cursor = "pointer";
      title.innerHTML = `<strong>#${idx + 1} [${catLabel}]</strong>`;

      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "step-expand-btn";
      toggleBtn.textContent = item.collapsed ? "▶ show" : "▼ hide";
      const toggleLevel1 = (e) => {
        if (e) e.stopPropagation();
        item.collapsed = !item.collapsed;
        render();
      };
      toggleBtn.addEventListener("click", toggleLevel1);
      header.addEventListener("click", toggleLevel1);

      header.appendChild(title);
      header.appendChild(toggleBtn);
      card.appendChild(header);

      if (!item.collapsed) {
        const body = document.createElement("div");
        body.style.marginTop = "6px";

        const taskEl = document.createElement("div");
        taskEl.style.fontSize = "13px";
        taskEl.style.fontWeight = "600";
        taskEl.textContent = item.task;
        body.appendChild(taskEl);

        if (item.result_summary && item.result_summary !== item.task) {
          const res = document.createElement("div");
          res.className = "muted";
          res.style.marginTop = "4px";
          res.textContent = item.result_summary;
          body.appendChild(res);
        }

        if (item.code || item.raw_output) {
          const codeHeader = document.createElement("div");
          codeHeader.style.marginTop = "6px";
          const codeBtn = document.createElement("button");
          codeBtn.type = "button";
          codeBtn.className = "step-expand-btn";
          codeBtn.textContent = item.codeCollapsed ? "▶ show Code & Output" : "▼ hide Code & Output";
          codeBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            item.codeCollapsed = !item.codeCollapsed;
            render();
          });
          codeHeader.appendChild(codeBtn);
          body.appendChild(codeHeader);

          if (!item.codeCollapsed) {
            const wrap = document.createElement("div");
            wrap.className = "nested-code-wrap";
            const pre = document.createElement("pre");
            pre.className = "terminal-view";
            pre.textContent = `${item.code}\n\n${item.raw_output}`.trim();
            wrap.appendChild(pre);
            body.appendChild(wrap);
          }
        }

        card.appendChild(body);
      }

      listEl.appendChild(card);
    });
  }

  if (toggleRes) {
    toggleRes.addEventListener("change", () => {
      const expand = toggleRes.checked;
      items.forEach((item) => {
        item.collapsed = !expand;
        if (!expand) {
          item.codeCollapsed = true;
        }
      });
      if (!expand && toggleCode) {
        toggleCode.checked = false;
      }
      render();
    });
  }

  if (toggleCode) {
    toggleCode.addEventListener("change", () => {
      const expand = toggleCode.checked;
      items.forEach((item) => {
        if (expand) {
          item.collapsed = false;
          item.codeCollapsed = false;
        } else {
          item.codeCollapsed = true;
        }
      });
      if (expand && toggleRes) {
        toggleRes.checked = true;
      }
      render();
    });
  }

  return {
    reset,
    addEvidence
  };
})();
