"use strict";

window.FixAIWorkbench = (function () {
  const statusPill = document.getElementById("status-pill");
  const hypTextEl = document.getElementById("current-hypothesis-text");
  const timelineEl = document.getElementById("timeline-steps");
  const steps = new Map();

  const STATUS_LABELS = {
    idle: "● Ready",
    working: "● Working",
    running_script: "● Running Script",
    generating: "● Generating...",
    waiting_for_user: "● Waiting For User"
  };

  function setStatus(status) {
    statusPill.className = `status-pill status-${status}`;
    statusPill.textContent = STATUS_LABELS[status] || `● ${status}`;
  }

  function setCurrentHypothesis(text) {
    hypTextEl.textContent = text || "Waiting to start diagnostics...";
  }

  function clearTimeline() {
    steps.clear();
    timelineEl.innerHTML = "";
  }

  function upsertStep(node, displayName, state, summary = "", expandable = false, details = "") {
    let el = steps.get(node);
    if (!el) {
      el = document.createElement("div");
      el.className = "timeline-step";

      const headerRow = document.createElement("div");
      headerRow.className = "step-header-row";

      const titleWrap = document.createElement("div");
      titleWrap.className = "step-title-wrap";

      const expandBtn = document.createElement("button");
      expandBtn.type = "button";
      expandBtn.className = "step-expand-btn hidden";
      expandBtn.textContent = "▼ expand";
      expandBtn.addEventListener("click", () => {
        const det = el.querySelector(".step-details");
        if (!det) return;
        const isHidden = det.classList.toggle("hidden");
        expandBtn.textContent = isHidden ? "▼ expand" : "▲ collapse";
      });

      headerRow.appendChild(titleWrap);
      headerRow.appendChild(expandBtn);

      const sub = document.createElement("div");
      sub.className = "muted";

      const detailsEl = document.createElement("div");
      detailsEl.className = "step-details hidden";

      el.appendChild(headerRow);
      el.appendChild(sub);
      el.appendChild(detailsEl);
      timelineEl.appendChild(el);
      steps.set(node, el);
    }

    el.className = `timeline-step ${state}`;
    const titleWrap = el.querySelector(".step-title-wrap");
    const subEl = el.querySelector(".muted");
    const expandBtn = el.querySelector(".step-expand-btn");
    const detailsEl = el.querySelector(".step-details");

    titleWrap.innerHTML = "";
    if (state === "active") {
      const spinner = document.createElement("span");
      spinner.className = "step-spinner";
      spinner.setAttribute("aria-hidden", "true");
      titleWrap.appendChild(spinner);
    } else {
      const iconSpan = document.createElement("span");
      iconSpan.textContent =
        state === "done" ? "🟢" : state === "failed" ? "🔴" : "⚪";
      titleWrap.appendChild(iconSpan);
    }
    const labelSpan = document.createElement("span");
    const suffix = state === "done" ? " ✓" : state === "failed" ? " ✗" : state === "pending" ? " — Pending" : "";
    labelSpan.textContent = `${displayName || node}${suffix}`;
    titleWrap.appendChild(labelSpan);

    subEl.textContent = summary;
    const detailText = details || summary;
    const showExpand = Boolean(expandable || (detailText && detailText.length > 80));
    expandBtn.classList.toggle("hidden", !showExpand);
    if (detailText) {
      detailsEl.textContent = detailText;
    }
  }

  return {
    setStatus,
    setCurrentHypothesis,
    clearTimeline,
    upsertStep
  };
})();
