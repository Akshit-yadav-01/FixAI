"use strict";

window.FixAIButtons = (function () {
  const actionBtn = document.getElementById("btn-action");
  const chatInput = document.getElementById("chat-input");
  const resumeBar = document.getElementById("resume-bar");
  const btnResumeOnly = document.getElementById("btn-resume-only");
  const btnResumeChanges = document.getElementById("btn-resume-changes");

  let appState = "idle"; // "idle" | "working" | "running_script" | "generating" | "waiting_for_user"
  let hasUncommittedDelta = false;
  let sessionStarted = false;
  let resumeDisabled = false;

  function updateActionButton() {
    actionBtn.classList.remove("state-stop", "state-send-disabled", "state-send-enabled");

    if (appState === "working" || appState === "running_script") {
      actionBtn.textContent = "■ Stop";
      actionBtn.disabled = false;
      actionBtn.classList.add("state-stop");
      return;
    }

    if (appState === "generating") {
      actionBtn.textContent = "▶ Send";
      actionBtn.disabled = true;
      actionBtn.classList.add("state-send-disabled");
      return;
    }

    const hasText = chatInput.value.trim().length > 0;
    actionBtn.textContent = "▶ Send";
    actionBtn.disabled = !hasText;
    actionBtn.classList.add(hasText ? "state-send-enabled" : "state-send-disabled");
  }

  function updateResumeButtons() {
    const isPaused = appState === "waiting_for_user" && sessionStarted;
    resumeBar.classList.toggle("hidden", !isPaused);
    btnResumeOnly.disabled = resumeDisabled;
    btnResumeChanges.classList.toggle("hidden", !(isPaused && hasUncommittedDelta));
  }

  function setDisableResume(flag) {
    resumeDisabled = Boolean(flag);
    updateResumeButtons();
  }

  function setAppState(nextState) {
    appState = nextState;
    if (nextState === "working" || nextState === "running_script") {
      sessionStarted = true;
      resumeDisabled = false;
    }
    updateActionButton();
    updateResumeButtons();
  }

  function setHasUncommittedDelta(flag) {
    hasUncommittedDelta = Boolean(flag);
    updateResumeButtons();
  }

  function setSessionStarted(flag) {
    sessionStarted = Boolean(flag);
    updateResumeButtons();
  }

  function getAppState() {
    return appState;
  }

  function init(callbacks) {
    chatInput.addEventListener("input", updateActionButton);
    chatInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        if (!actionBtn.disabled && appState !== "working" && appState !== "running_script") {
          actionBtn.click();
        }
      }
    });

    actionBtn.addEventListener("click", () => {
      if (appState === "working" || appState === "running_script") {
        callbacks.onStop();
        return;
      }
      const text = chatInput.value.trim();
      if (!text) {
        return;
      }
      chatInput.value = "";
      updateActionButton();
      callbacks.onSend(text, sessionStarted);
    });

    btnResumeOnly.addEventListener("click", () => {
      hasUncommittedDelta = false;
      updateResumeButtons();
      callbacks.onResumeWithoutChanges();
    });

    btnResumeChanges.addEventListener("click", () => {
      hasUncommittedDelta = false;
      updateResumeButtons();
      callbacks.onResumeWithChanges();
    });

    updateActionButton();
    updateResumeButtons();
  }

  return {
    init,
    setAppState,
    setHasUncommittedDelta,
    setSessionStarted,
    setDisableResume,
    getAppState
  };
})();
