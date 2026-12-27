"use strict";

(function () {
  const pendingRpc = new Map();
  const closeBanner = document.getElementById("close-banner");
  const sessionTitleEl = document.getElementById("session-title");
  let intakeThreadId = null;
  let refinedProblem = "";
  let startFreshIntake = true;

  function rpc(type, payload = {}) {
    const requestId = `app-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pendingRpc.delete(requestId);
        reject(new Error(`RPC timeout for ${type}`));
      }, 45000);
      pendingRpc.set(requestId, { resolve, reject, timer });
      Promise.resolve(window.fixai.sendWsMessage(type, payload, requestId))
        .then((res) => {
          if (res && res.sent === false) {
            clearTimeout(timer);
            pendingRpc.delete(requestId);
            reject(new Error(res.error || `Failed to send ${type}`));
          }
        })
        .catch((err) => {
          clearTimeout(timer);
          pendingRpc.delete(requestId);
          reject(err);
        });
    });
  }

  function resetUIForNewSession(title = "FixAI") {
    intakeThreadId = null;
    refinedProblem = "";
    startFreshIntake = true;
    sessionTitleEl.textContent = title;
    window.FixAIChat.clear();
    window.FixAIWorkbench.clearTimeline();
    window.FixAIWorkbench.setCurrentHypothesis("Waiting to start diagnostics...");
    window.FixAIWorkbench.setStatus("idle");
    window.FixAIHypotheses.reset();
    window.FixAICollectedInfo.reset();
    window.FixAIButtons.setSessionStarted(false);
    window.FixAIButtons.setHasUncommittedDelta(false);
    window.FixAIButtons.setAppState("idle");
  }

  // Right-panel tab switching
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-pane").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(`pane-${btn.dataset.tab}`).classList.add("active");
    });
  });

  // Custom window controls
  document.getElementById("win-min").addEventListener("click", () => window.fixai?.windowAction("minimize"));
  document.getElementById("win-max").addEventListener("click", () => window.fixai?.windowAction("maximize"));
  document.getElementById("win-close").addEventListener("click", () => window.fixai?.windowAction("close"));

  window.FixAIButtons.init({
    onSend: (text, isActiveSession) => {
      window.FixAIChat.addUserMessage(text);
      if (!isActiveSession) {
        sessionTitleEl.textContent = `FixAI — ${text.slice(0, 48)}`;
        window.FixAIButtons.setAppState("generating");
        window.FixAIWorkbench.setStatus("generating");
        window.fixai.sendWsMessage("intake_chat", { text, new_session: startFreshIntake });
        startFreshIntake = false;
      } else {
        window.FixAIButtons.setAppState("generating");
        window.FixAIWorkbench.setStatus("generating");
        window.fixai.sendWsMessage("user_message", { text });
      }
    },
    onStop: () => {
      window.fixai.sendWsMessage("stop", {});
    },
    onResumeWithoutChanges: () => {
      window.FixAIButtons.setAppState("working");
      window.FixAIWorkbench.setStatus("working");
      window.fixai.sendWsMessage("resume_without_changes", {});
    },
    onResumeWithChanges: () => {
      window.FixAIButtons.setAppState("working");
      window.FixAIWorkbench.setStatus("working");
      window.fixai.sendWsMessage("resume_with_changes", {});
    }
  });

  window.FixAISidebar.init({
    onRefresh: () => window.fixai.sendWsMessage("list_sessions", {}),
    onNewSession: () => resetUIForNewSession("FixAI"),
    onLoad: (threadId) => window.fixai.sendWsMessage("load_session", { thread_id: threadId }),
    onDelete: (threadId) => window.fixai.sendWsMessage("delete_session", { thread_id: threadId })
  });

  window.FixAISettings.init({
    rpc,
    onTestAndSave: async (cfg) => {
      const smokeEnv = await rpc("smoke_test", {
        mode: cfg.mode,
        provider_id: cfg.provider_id,
        model: cfg.model,
        api_key: cfg.api_key,
        base_url: cfg.base_url,
        web_search_enabled: Boolean(cfg.web_search_enabled),
        tavily_key: cfg.tavily_key || ""
      });
      if (!smokeEnv.payload.ok) {
        return smokeEnv.payload;
      }
      await rpc("save_onboarding_config", {
        theme: cfg.theme,
        terms_accepted: true,
        terms_version: "1.0",
        mode: cfg.mode,
        provider_id: cfg.provider_id,
        model: cfg.model,
        base_url: cfg.base_url,
        web_search_enabled: cfg.web_search_enabled,
        api_key: cfg.api_key,
        tavily_key: cfg.tavily_key,
        offline_model_path: cfg.offline_model_path || ""
      });
      return { ok: true };
    }
  });

  function showCloseWarning(reason) {
    closeBanner.textContent = reason || "A script is currently running.";
    closeBanner.classList.remove("hidden");
    setTimeout(() => closeBanner.classList.add("hidden"), 5000);
  }

  function handleWsEnvelope(envelope) {
    if (envelope.request_id && pendingRpc.has(envelope.request_id)) {
      const entry = pendingRpc.get(envelope.request_id);
      clearTimeout(entry.timer);
      pendingRpc.delete(envelope.request_id);
      entry.resolve(envelope);
    }

    const p = envelope.payload || {};
    switch (envelope.type) {
      case "status_change":
        window.FixAIWorkbench.setStatus(p.status);
        window.FixAIButtons.setAppState(p.status);
        break;
      case "node_start":
        window.FixAIWorkbench.upsertStep(p.step_key || p.node, p.display_name, "active", "Running...");
        break;
      case "node_complete":
        window.FixAIWorkbench.upsertStep(
          p.step_key || p.node,
          p.display_name,
          "done",
          p.result_summary || "",
          Boolean(p.expandable),
          p.details || p.result_summary || ""
        );
        break;
      case "hypothesis_update":
        window.FixAIWorkbench.setCurrentHypothesis(p.text);
        window.FixAIHypotheses.upsertHypothesis(p);
        break;
      case "solution_update":
        window.FixAIHypotheses.upsertSolution(p);
        break;
      case "evidence_update":
        window.FixAICollectedInfo.addEvidence(p);
        break;
      case "paused":
        window.FixAIButtons.setDisableResume(Boolean(p.disable_resume));
        window.FixAIWorkbench.setStatus("waiting_for_user");
        window.FixAIButtons.setAppState("waiting_for_user");
        break;
      case "resumed":
        window.FixAIButtons.setDisableResume(false);
        window.FixAIWorkbench.setStatus("working");
        window.FixAIButtons.setAppState("working");
        window.FixAIButtons.setHasUncommittedDelta(false);
        break;
      case "chat_reply":
        window.FixAIChat.addAgentMessage(p.text || "", p.proposed_changes_summary || []);
        if (p.intake_mode) {
          if (p.thread_id) intakeThreadId = p.thread_id;
          if (p.refined_problem) refinedProblem = p.refined_problem;
          window.FixAIWorkbench.setStatus("idle");
          window.FixAIButtons.setAppState("idle");
        } else if (p.proposed_delta) {
          window.FixAIButtons.setHasUncommittedDelta(true);
        }
        break;
      case "agent_question":
        window.FixAIChat.addQuestionMessage(
          p.id,
          p.text,
          p.buttons,
          (qId, choice) => {
            if (qId === "start_troubleshooting") {
              const problemText = p.refined_problem || refinedProblem || "Windows diagnostic issue";
              const tid = p.thread_id || intakeThreadId;
              sessionTitleEl.textContent = `FixAI — ${problemText.slice(0, 48)}`;
              window.FixAIButtons.setSessionStarted(true);
              window.FixAIButtons.setAppState("working");
              window.FixAIWorkbench.setStatus("working");
              window.fixai.sendWsMessage("start", { problem: problemText, thread_id: tid });
            } else if (qId === "verification_confirm") {
              window.fixai.sendWsMessage(
                choice === "Solved" ? "problem_solved" : "problem_not_solved",
                {}
              );
            } else if (qId === "offline_fallback_failed") {
              if (choice === "Open AI Settings") {
                document.getElementById("btn-settings").click();
              } else {
                window.fixai.sendWsMessage("yes_reply", { question_id: qId });
              }
            } else if (qId && qId.startsWith("crash_lock:")) {
              const tid = qId.slice("crash_lock:".length);
              window.fixai.sendWsMessage("reconcile_session", {
                thread_id: tid,
                action: choice === "Resume Session" ? "resume" : "rollback"
              });
            } else if (choice === "Yes" || choice === "Allow 2 More Tries") {
              window.fixai.sendWsMessage("yes_reply", { question_id: qId });
            } else {
              window.fixai.sendWsMessage("no_reply", { question_id: qId, reason: choice });
            }
          },
          {
            silent: Boolean(p.keep_text_silent),
            dockPrompt: p.keep_text_silent
              ? `Ready to troubleshoot: ${p.refined_problem || refinedProblem || ""}`
              : p.text
          }
        );
        break;
      case "close_warning":
        showCloseWarning(p.reason);
        break;
      case "session_end":
        window.FixAIChat.clearActionDock();
        window.FixAIWorkbench.setStatus("idle");
        window.FixAIButtons.setSessionStarted(false);
        window.FixAIButtons.setAppState("idle");
        intakeThreadId = null;
        refinedProblem = "";
        startFreshIntake = true;
        window.FixAIChat.addAgentMessage(p.summary || "Diagnostic session completed.");
        break;
      case "sessions_list":
        window.FixAISidebar.renderSessions(
          p.sessions,
          (tid) => window.fixai.sendWsMessage("load_session", { thread_id: tid }),
          (tid) => window.fixai.sendWsMessage("delete_session", { thread_id: tid })
        );
        break;
      case "session_state_sync": {
        resetUIForNewSession(p.session?.title ? `FixAI — ${p.session.title}` : "FixAI");
        (p.conversation_log || []).forEach((turn) => {
          if (turn.role === "user") {
            window.FixAIChat.addUserMessage(turn.content);
          } else {
            window.FixAIChat.addAgentMessage(turn.content);
          }
        });
        if (p.state?.current_hypothesis) {
          window.FixAIWorkbench.setCurrentHypothesis(p.state.current_hypothesis);
        }
        const hypHist = Array.isArray(p.state?.hypothesis_history) ? p.state.hypothesis_history : [];
        const solHist = Array.isArray(p.state?.solution_history) ? p.state.solution_history : [];
        const isCompleted = p.session?.status === "completed" || p.session?.status === "archived";
        hypHist.forEach((hEntry, hIdx) => {
          const isLastHyp = hIdx === hypHist.length - 1;
          const hStatus = isLastHyp
            ? (p.state?.problem_resolved ? "succeeded" : (isCompleted ? "failed" : "under_process"))
            : "failed";
          window.FixAIHypotheses.upsertHypothesis({
            index: hIdx,
            text: hEntry.hypothesis || "",
            status: hStatus,
            solutions: []
          });
        });
        const solCountPerHyp = new Map();
        solHist.forEach((sEntry, sIdx) => {
          const isLastSol = sIdx === solHist.length - 1;
          const hypIdx = typeof sEntry?.hypothesis_index === "number"
            ? sEntry.hypothesis_index
            : Math.max(0, hypHist.length - 1);
          const perHypSolIdx = solCountPerHyp.get(hypIdx) || 0;
          solCountPerHyp.set(hypIdx, perHypSolIdx + 1);
          const execOut = isLastSol ? (p.state?.execution_output || null) : null;
          const outText = execOut
            ? [execOut.stdout || "", execOut.stderr || ""].filter(Boolean).join("\n")
            : "";
          window.FixAIHypotheses.upsertSolution({
            hyp_index: hypIdx,
            sol_index: perHypSolIdx,
            text: sEntry.solution || "",
            status: isLastSol
              ? (p.state?.problem_resolved ? "succeeded" : (isCompleted ? "failed" : "under_process"))
              : "failed",
            script: isLastSol ? (p.state?.ps_code || "") : "",
            output: outText
          });
        });
        (p.state?.user_facts || []).forEach((fact) => {
          window.FixAICollectedInfo.addEvidence({
            category: "user_fact",
            task: "System Fact",
            result_summary: String(fact),
            raw_output: String(fact)
          });
        });
        (p.state?.collected_evidence || []).forEach((ev) => {
          window.FixAICollectedInfo.addEvidence({
            category: "evidence",
            task: ev.task,
            result_summary: ev.result_summary,
            code: ev.code,
            raw_output: ev.stdout_or_stderr
          });
        });
        (p.state?.web_search_results || []).forEach((ws) => {
          window.FixAICollectedInfo.addEvidence({
            category: "web_search",
            task: ws.query,
            result_summary: String(ws.result || "").slice(0, 300),
            code: ws.query,
            raw_output: String(ws.result || "")
          });
        });
        const hasGraphProgress = Boolean(
          p.state?.paused_node || p.state?.current_hypothesis || (p.state?.user_facts || []).length > 0
        );
        if (isCompleted) {
          window.FixAIButtons.setSessionStarted(false);
          window.FixAIButtons.setHasUncommittedDelta(false);
          window.FixAIButtons.setAppState("idle");
          window.FixAIWorkbench.setStatus("idle");
        } else if (!hasGraphProgress && p.session?.status === "paused") {
          intakeThreadId = p.thread_id || null;
          refinedProblem = p.session?.problem_summary || "";
          startFreshIntake = false;
          window.FixAIButtons.setSessionStarted(false);
          window.FixAIButtons.setHasUncommittedDelta(false);
          window.FixAIButtons.setAppState("idle");
          window.FixAIWorkbench.setStatus("idle");
        } else {
          window.FixAIButtons.setSessionStarted(true);
          window.FixAIButtons.setHasUncommittedDelta(Boolean(p.uncommitted_delta));
          window.FixAIButtons.setAppState("waiting_for_user");
          window.FixAIWorkbench.setStatus("waiting_for_user");
        }
        break;
      }
      case "error":
        window.FixAIChat.addAgentMessage(`Error: ${p.message || "Unexpected backend error"}`);
        if (window.FixAIButtons.getAppState() === "generating") {
          window.FixAIButtons.setAppState("idle");
          window.FixAIWorkbench.setStatus("idle");
        }
        break;
      default:
        break;
    }
  }

  const updateBanner = document.getElementById("update-banner");
  const updateBannerText = document.getElementById("update-banner-text");
  const btnUpdNow = document.getElementById("btn-upd-now");
  const btnUpdBg = document.getElementById("btn-upd-bg");
  const btnUpdOptOut = document.getElementById("btn-upd-optout");
  const btnUpdCancel = document.getElementById("btn-upd-cancel");

  if (btnUpdNow) {
    btnUpdNow.addEventListener("click", () => {
      updateBanner.classList.add("hidden");
      if (btnUpdNow.dataset.mode === "install") {
        window.fixai?.updaterAction("install");
      } else {
        window.fixai?.updaterAction("download-and-install");
      }
    });
    btnUpdBg.addEventListener("click", () => {
      updateBanner.classList.add("hidden");
      window.fixai?.updaterAction("download");
    });
    btnUpdOptOut.addEventListener("click", () => {
      updateBanner.classList.add("hidden");
      window.fixai?.updaterAction("opt-out");
    });
    btnUpdCancel.addEventListener("click", () => {
      updateBanner.classList.add("hidden");
    });
  }

  if (window.fixai) {
    window.fixai.onWsEvent(handleWsEnvelope);
    window.fixai.onThemeChanged((theme) => window.FixAISettings.applyTheme(theme));
    window.fixai.onCloseWarning((info) => showCloseWarning(info?.reason));
    if (window.fixai.onUpdateStatus) {
      window.fixai.onUpdateStatus((status) => {
        if (!status || !status.state) return;
        if (status.state === "available") {
          updateBannerText.textContent = `FixAI v${status.version || ""} is available.`;
          btnUpdNow.textContent = "Update Now";
          btnUpdNow.dataset.mode = "download-and-install";
          btnUpdBg.classList.remove("hidden");
          updateBanner.classList.remove("hidden");
        } else if (status.state === "downloaded") {
          updateBannerText.textContent = `FixAI v${status.version || ""} downloaded and ready to install.`;
          btnUpdNow.textContent = "Install & Restart Now";
          btnUpdNow.dataset.mode = "install";
          btnUpdBg.classList.add("hidden");
          updateBanner.classList.remove("hidden");
        } else if (status.state === "deferred") {
          window.FixAISettings.setUpdateStatus(
            status.message || "Update deferred while repair/diagnostic script is active."
          );
        } else if (status.state === "error") {
          window.FixAISettings.setUpdateStatus(status.message || "Update check failed.");
        }
      });
    }
    window.fixai.getTheme().then((theme) => window.FixAISettings.applyTheme(theme));
  }

  try {
    if (!localStorage.getItem("fixai_tutorial_seen")) {
      window.FixAITutorial.start();
    }
  } catch (_err) {
    // ignore storage access issues
  }
})();
