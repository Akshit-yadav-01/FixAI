"use strict";

window.FixAIHypotheses = (function () {
  const treeEl = document.getElementById("hypotheses-tree");
  const countEl = document.getElementById("hyp-count");
  const toggleHyp = document.getElementById("toggle-expand-hyp");
  const toggleSol = document.getElementById("toggle-expand-sol");
  const toggleRes = document.getElementById("toggle-expand-res");

  const hypotheses = [];

  function reset() {
    hypotheses.length = 0;
    render();
  }

  function upsertHypothesis(payload) {
    const idx = Number(payload.index || 0);
    while (hypotheses.length <= idx) {
      hypotheses.push({ text: "", status: "under_process", solutions: [], textExpanded: false });
    }
    hypotheses[idx].text = payload.text || hypotheses[idx].text;
    hypotheses[idx].status = payload.status || hypotheses[idx].status;
    if (Array.isArray(payload.solutions) && payload.solutions.length > 0) {
      hypotheses[idx].solutions = payload.solutions.map((s) => ({
        text: s.text || "",
        status: s.status || "queued",
        script: s.script || "",
        output: s.output || "",
        collapsed: !(toggleSol && toggleSol.checked) && !(toggleRes && toggleRes.checked),
        resultCollapsed: !(toggleRes && toggleRes.checked),
        textExpanded: false
      }));
    }
    render();
  }

  function upsertSolution(payload) {
    const hIdx = Number(payload.hyp_index || 0);
    const sIdx = Number(payload.sol_index || 0);
    while (hypotheses.length <= hIdx) {
      hypotheses.push({ text: "Current Hypothesis", status: "under_process", solutions: [], textExpanded: false });
    }
    const sols = hypotheses[hIdx].solutions;
    const expandSol = Boolean((toggleSol && toggleSol.checked) || (toggleRes && toggleRes.checked));
    const expandRes = Boolean(toggleRes && toggleRes.checked);
    while (sols.length <= sIdx) {
      sols.push({
        text: "",
        status: "queued",
        script: "",
        output: "",
        collapsed: !expandSol,
        resultCollapsed: !expandRes,
        textExpanded: false
      });
    }
    sols[sIdx] = {
      text: payload.text || sols[sIdx].text,
      status: payload.status || sols[sIdx].status,
      script: payload.script || sols[sIdx].script,
      output: payload.output || sols[sIdx].output,
      collapsed: sols[sIdx].collapsed,
      resultCollapsed: sols[sIdx].resultCollapsed,
      textExpanded: Boolean(sols[sIdx].textExpanded)
    };
    render();
  }

  const STATUS_BADGES = {
    rejected: { label: "[✗ Rejected]", cls: "rejected" },
    failed: { label: "[✗ Failed]", cls: "failed" },
    succeeded: { label: "[✓ Succeeded]", cls: "succeeded" },
    under_process: { label: "[● Under Process]", cls: "under_process" },
    active: { label: "[● Under Process]", cls: "under_process" },
    queued: { label: "[⏭ Queued]", cls: "queued" }
  };

  function formatBadge(status) {
    const key = String(status || "under_process").toLowerCase();
    const meta = STATUS_BADGES[key] || { label: `[● ${escapeHtml(key)}]`, cls: "under_process" };
    return `<span class="badge badge-${meta.cls}">${meta.label}</span>`;
  }

  function buildClampedBlock(htmlContent, itemObj) {
    const wrap = document.createElement("div");
    wrap.className = "clamp-wrap";

    const textEl = document.createElement("div");
    textEl.className = `clamp-text${itemObj.textExpanded ? " expanded" : ""}`;
    textEl.innerHTML = htmlContent;
    wrap.appendChild(textEl);

    const moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.className = `btn-link-inline${itemObj.textExpanded ? "" : " hidden"}`;
    moreBtn.textContent = itemObj.textExpanded ? "Show less" : "Show more";
    moreBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      itemObj.textExpanded = !itemObj.textExpanded;
      render();
    });
    wrap.appendChild(moreBtn);

    if (!itemObj.textExpanded) {
      requestAnimationFrame(() => {
        if (textEl.scrollHeight > textEl.clientHeight + 2) {
          moreBtn.classList.remove("hidden");
        }
      });
    }
    return wrap;
  }

  function render() {
    const visibleItems = hypotheses
      .map((h, i) => ({ h, i }))
      .filter(({ h }) => Boolean(h.text || h.solutions.length > 0));
    countEl.textContent = String(visibleItems.length);
    treeEl.innerHTML = "";

    // Reverse order: latest hypothesis on top
    for (let k = visibleItems.length - 1; k >= 0; k--) {
      const { h, i } = visibleItems[k];
      const card = document.createElement("div");
      card.className = "tree-card";

      const header = buildClampedBlock(
        `<span class="hyp-label">Hypothesis ${i + 1}:</span> ${escapeHtml(h.text)} ${formatBadge(h.status)}`,
        h
      );
      card.appendChild(header);

      // Solutions always stay visible under their respective hypothesis, reversed (latest on top)
      if (h.solutions.length > 0) {
        for (let j = h.solutions.length - 1; j >= 0; j--) {
          const s = h.solutions[j];
          const solBox = document.createElement("div");
          solBox.style.marginTop = "8px";
          solBox.style.paddingLeft = "12px";
          solBox.style.borderLeft = "2px solid var(--border)";

          const solHeader = document.createElement("div");
          solHeader.className = "step-header-row";

          const solTitle = buildClampedBlock(
            `<span class="sol-label">Solution ${j + 1}:</span> ${escapeHtml(s.text)} ${formatBadge(s.status)}`,
            s
          );
          solHeader.appendChild(solTitle);

          if (s.script || s.output) {
            const solBtn = document.createElement("button");
            solBtn.type = "button";
            solBtn.className = "step-expand-btn";
            solBtn.textContent = s.collapsed ? "▶ show" : "▼ hide";
            solBtn.addEventListener("click", (e) => {
              e.stopPropagation();
              s.collapsed = !s.collapsed;
              render();
            });
            solHeader.appendChild(solBtn);
          }
          solBox.appendChild(solHeader);

          if (!s.collapsed) {
            if (s.script) {
              const pre = document.createElement("pre");
              pre.className = "terminal-view";
              pre.textContent = s.script;
              solBox.appendChild(pre);
            }
            if (s.output) {
              const resHeader = document.createElement("div");
              resHeader.style.marginTop = "6px";
              const resBtn = document.createElement("button");
              resBtn.type = "button";
              resBtn.className = "step-expand-btn";
              resBtn.textContent = s.resultCollapsed ? "▶ show Result" : "▼ hide Result";
              resBtn.addEventListener("click", (e) => {
                e.stopPropagation();
                s.resultCollapsed = !s.resultCollapsed;
                render();
              });
              resHeader.appendChild(resBtn);
              solBox.appendChild(resHeader);

              if (!s.resultCollapsed) {
                const wrap = document.createElement("div");
                wrap.className = "nested-code-wrap";
                const preOut = document.createElement("pre");
                preOut.className = "terminal-view";
                preOut.textContent = s.output;
                wrap.appendChild(preOut);
                solBox.appendChild(wrap);
              }
            }
          }
          card.appendChild(solBox);
        }
      }
      treeEl.appendChild(card);
    }
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");
  }

  if (toggleHyp) {
    toggleHyp.addEventListener("change", () => {
      const expand = toggleHyp.checked;
      hypotheses.forEach((h) => {
        h.solutions.forEach((s) => {
          s.collapsed = !expand;
          s.resultCollapsed = !expand;
        });
      });
      if (toggleSol) toggleSol.checked = expand;
      if (toggleRes) toggleRes.checked = expand;
      render();
    });
  }

  if (toggleSol) {
    toggleSol.addEventListener("change", () => {
      const expand = toggleSol.checked;
      hypotheses.forEach((h) => {
        h.solutions.forEach((s) => {
          s.collapsed = !expand;
          if (!expand) {
            s.resultCollapsed = true;
          }
        });
      });
      if (!expand && toggleRes) toggleRes.checked = false;
      render();
    });
  }

  if (toggleRes) {
    toggleRes.addEventListener("change", () => {
      const expand = toggleRes.checked;
      hypotheses.forEach((h) => {
        h.solutions.forEach((s) => {
          if (expand) {
            s.collapsed = false;
            s.resultCollapsed = false;
          } else {
            s.resultCollapsed = true;
          }
        });
      });
      if (expand && toggleSol) toggleSol.checked = true;
      render();
    });
  }

  return {
    reset,
    upsertHypothesis,
    upsertSolution
  };
})();
