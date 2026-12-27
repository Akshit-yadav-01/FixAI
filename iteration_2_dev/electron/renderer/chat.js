"use strict";

window.FixAIChat = (function () {
  const container = document.getElementById("chat-messages");
  const actionDock = document.getElementById("chat-action-dock");
  const actionPrompt = document.getElementById("chat-action-prompt");
  const actionButtons = document.getElementById("chat-action-buttons");

  function clearActionDock() {
    if (actionDock) actionDock.classList.add("hidden");
    if (actionPrompt) actionPrompt.textContent = "";
    if (actionButtons) actionButtons.innerHTML = "";
  }

  function clear() {
    container.innerHTML = "";
    clearActionDock();
  }

  function addUserMessage(text) {
    const bubble = document.createElement("div");
    bubble.className = "chat-bubble user";
    bubble.textContent = text;
    container.appendChild(bubble);
    container.scrollTop = container.scrollHeight;
  }

  function addAgentMessage(text, proposedChanges = []) {
    const bubble = document.createElement("div");
    bubble.className = "chat-bubble agent";

    const msgEl = document.createElement("div");
    msgEl.textContent = text;
    bubble.appendChild(msgEl);

    if (Array.isArray(proposedChanges) && proposedChanges.length > 0) {
      const card = document.createElement("div");
      card.className = "proposed-delta-card";
      const title = document.createElement("strong");
      title.textContent = "Proposed Changes";
      card.appendChild(title);
      const list = document.createElement("ul");
      list.style.margin = "4px 0 0 16px";
      list.style.padding = "0";
      proposedChanges.forEach((item) => {
        const li = document.createElement("li");
        li.textContent = item;
        list.appendChild(li);
      });
      card.appendChild(list);
      bubble.appendChild(card);
    }

    container.appendChild(bubble);
    container.scrollTop = container.scrollHeight;
  }

  function addQuestionMessage(questionId, text, buttons, onAnswer, options = {}) {
    if (!options.silent && text) {
      const bubble = document.createElement("div");
      bubble.className = "chat-bubble agent";
      const msgEl = document.createElement("div");
      msgEl.textContent = text;
      bubble.appendChild(msgEl);
      container.appendChild(bubble);
      container.scrollTop = container.scrollHeight;
    }

    if (!actionDock || !actionButtons || !actionPrompt) {
      return;
    }
    actionPrompt.textContent = options.dockPrompt || text || "";
    actionButtons.innerHTML = "";
    const primaryLabels = new Set(["Start Troubleshooting", "Yes", "Solved", "Resume Session", "Allow 2 More Tries"]);
    (buttons || []).forEach((label) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = primaryLabels.has(label) ? "btn-small btn-accent" : "btn-small";
      btn.textContent = label;
      btn.addEventListener("click", () => {
        actionButtons.querySelectorAll("button").forEach((b) => (b.disabled = true));
        clearActionDock();
        onAnswer(questionId, label);
      });
      actionButtons.appendChild(btn);
    });
    actionDock.classList.remove("hidden");
  }

  return {
    clear,
    clearActionDock,
    addUserMessage,
    addAgentMessage,
    addQuestionMessage
  };
})();
