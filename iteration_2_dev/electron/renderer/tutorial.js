"use strict";

window.FixAITutorial = (function () {
  const overlay = document.getElementById("tutorial-overlay");
  const spotlight = document.getElementById("tutorial-spotlight");
  const card = document.getElementById("tutorial-card");
  const stepLabel = document.getElementById("tutorial-step-label");
  const titleEl = document.getElementById("tutorial-title");
  const descEl = document.getElementById("tutorial-desc");
  const btnSkip = document.getElementById("btn-tutorial-skip");
  const btnNext = document.getElementById("btn-tutorial-next");

  const STEPS = [
    {
      selector: "#spotlight-chat",
      title: "Chat Area",
      desc: "Describe your PC issue here in plain text. You can chat naturally with the AI troubleshooter."
    },
    {
      selector: "#btn-action",
      title: "Dynamic Stop / Send Button",
      desc: "Press Stop at any time while the agent is running to pause after the current step, or type a message and press Send to steer the agent."
    },
    {
      selector: "#spotlight-workbench",
      title: "Workbench Panel",
      desc: "Watch live diagnostic progress, current hypotheses, and planned repairs in real time."
    },
    {
      selector: "#tab-hyp-btn",
      title: "Hypothesis & Solutions Tab",
      desc: "Inspect all explored hypotheses, their proposed fixes, or why certain causes were ruled out."
    },
    {
      selector: "#tab-info-btn",
      title: "Collected Information Tab",
      desc: "View all system evidence, registry checks, event logs, and command outputs gathered during diagnosis."
    },
    {
      selector: "#resume-bar",
      fallbackSelector: "#pane-workbench",
      title: "Resume Buttons",
      desc: "When paused or after providing information, choose 'Resume Agent' or 'Resume with Changes' to let FixAI proceed."
    }
  ];

  let idx = 0;

  function positionSpotlight() {
    if (overlay.classList.contains("hidden")) {
      return;
    }
    const step = STEPS[idx];
    let target = document.querySelector(step.selector);
    let rect = target ? target.getBoundingClientRect() : null;
    if ((!rect || rect.width === 0 || rect.height === 0) && step.fallbackSelector) {
      target = document.querySelector(step.fallbackSelector);
      rect = target ? target.getBoundingClientRect() : null;
    }

    if (rect && rect.width > 0 && rect.height > 0) {
      const pad = 6;
      const top = Math.max(4, rect.top - pad);
      const left = Math.max(4, rect.left - pad);
      const width = Math.min(window.innerWidth - left - 4, rect.width + pad * 2);
      const height = Math.min(window.innerHeight - top - 4, rect.height + pad * 2);

      spotlight.style.top = `${top}px`;
      spotlight.style.left = `${left}px`;
      spotlight.style.width = `${width}px`;
      spotlight.style.height = `${height}px`;
      spotlight.classList.remove("hidden");

      const cardWidth = Math.min(400, window.innerWidth - 32);
      const cardHeight = card.offsetHeight || 190;
      let cardTop = rect.bottom + 14;
      if (cardTop + cardHeight > window.innerHeight - 16) {
        cardTop = Math.max(16, rect.top - cardHeight - 14);
      }
      let cardLeft = rect.left;
      if (cardLeft + cardWidth > window.innerWidth - 16) {
        cardLeft = Math.max(16, window.innerWidth - cardWidth - 16);
      }
      card.style.top = `${cardTop}px`;
      card.style.left = `${Math.max(16, cardLeft)}px`;
      card.style.transform = "none";
    } else {
      spotlight.classList.add("hidden");
      card.style.top = "50%";
      card.style.left = "50%";
      card.style.transform = "translate(-50%, -50%)";
    }
  }

  function render() {
    const step = STEPS[idx];
    stepLabel.textContent = `Step ${idx + 1} of ${STEPS.length}`;
    titleEl.textContent = step.title;
    descEl.textContent = step.desc;
    btnNext.textContent = idx === STEPS.length - 1 ? "Finish" : "Next";
    requestAnimationFrame(positionSpotlight);
  }

  function start() {
    idx = 0;
    overlay.classList.remove("hidden");
    render();
  }

  function close() {
    overlay.classList.add("hidden");
    spotlight.classList.add("hidden");
    try {
      localStorage.setItem("fixai_tutorial_seen", "true");
    } catch (_err) {
      // ignore
    }
  }

  window.addEventListener("resize", positionSpotlight);
  btnSkip.addEventListener("click", close);
  btnNext.addEventListener("click", () => {
    if (idx < STEPS.length - 1) {
      idx += 1;
      render();
    } else {
      close();
    }
  });

  return {
    start,
    close
  };
})();
