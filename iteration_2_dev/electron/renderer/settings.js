"use strict";

window.FixAISettings = (function () {
  const modal = document.getElementById("settings-modal");
  const btnOpen = document.getElementById("btn-settings");
  const btnClose = document.getElementById("btn-close-settings");
  const modeSel = document.getElementById("set-mode");
  const cloudProviderSel = document.getElementById("set-cloud-provider");
  const cloudModelSel = document.getElementById("set-cloud-model");
  const externalUrlInput = document.getElementById("set-external-url");
  const externalModelInput = document.getElementById("set-external-model");
  const offlineStorageInput = document.getElementById("set-offline-storage");
  const offlineTierInfo = document.getElementById("set-offline-tier-info");
  const offlineDlStatus = document.getElementById("set-offline-dl-status");
  const maskedKeySpan = document.getElementById("set-masked-key");
  const btnSmokeSave = document.getElementById("btn-settings-smoke");
  const btnClearApiKey = document.getElementById("btn-clear-api-key");
  const smokeStatus = document.getElementById("settings-smoke-status");

  const tavilyMaskedSpan = document.getElementById("set-tavily-masked");
  const tavilyKeyInput = document.getElementById("set-tavily-key");
  const webEnabledCheck = document.getElementById("set-web-enabled");
  const btnSaveSearch = document.getElementById("btn-save-search");
  const btnClearTavily = document.getElementById("btn-clear-tavily-key");
  const searchStatus = document.getElementById("set-search-status");

  const btnCheckUpdates = document.getElementById("btn-check-updates");
  const btnCheckModel = document.getElementById("btn-check-model");
  const btnUpgradeOfflineModel = document.getElementById("btn-upgrade-offline-model");
  const updateStatusText = document.getElementById("update-status-text");
  const updateCooldownText = document.getElementById("update-cooldown-text");
  const offlineModelUpdateText = document.getElementById("offline-model-update-text");
  const legalConsentMeta = document.getElementById("legal-consent-meta");
  const btnPlayTutorial = document.getElementById("btn-play-tutorial");
  const btnSendFeedback = document.getElementById("btn-send-feedback");

  const FEEDBACK_FORM_BASE =
    "https://docs.google.com/forms/d/e/1FAIpQLSe_DwqWGGjj7ViNdiG9B0sJHgCa0BghAqP0hMiYWFG-y93ckQ/viewform";
  const PRIVACY_URL = "https://github.com/Akshit-yadav-01/FixAI/blob/main/PRIVACY.md";
  const TERMS_URL = "https://github.com/Akshit-yadav-01/FixAI/blob/main/TERMS.md";

  let activeTheme = "black";
  let catalogData = {};
  let offlineModelName = "";
  let offlineModelPath = "";
  let pendingUpgradeTier = "";
  let rpcFn = null;

  function applyTheme(theme) {
    activeTheme = theme;
    for (const cls of ["theme-light", "theme-grey", "theme-black"]) {
      document.body.classList.remove(cls);
    }
    document.body.classList.add(`theme-${theme}`);
    document.querySelectorAll('input[name="settings-theme"]').forEach((r) => {
      r.checked = r.value === theme;
    });
  }

  function updateEngineModeVisibility() {
    const mode = modeSel.value;
    document.getElementById("set-cloud-group").classList.toggle("hidden", mode !== "cloud");
    document.getElementById("set-external-group").classList.toggle("hidden", mode !== "external_local");
    document.getElementById("set-offline-group").classList.toggle("hidden", mode !== "builtin_offline");
    document.getElementById("set-key-group").classList.toggle("hidden", mode === "builtin_offline");
  }

  function populateCloudModels(preferredModel = "") {
    const pid = cloudProviderSel.value || "google";
    cloudModelSel.innerHTML = "";
    const models = (catalogData[pid] && catalogData[pid].models) || {};
    Object.values(models).forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.name || m.id;
      cloudModelSel.appendChild(opt);
    });
    if (preferredModel) {
      cloudModelSel.value = preferredModel;
    }
  }

  function applySettingsData(s) {
    if (!s) return;
    if (s.execution_mode) {
      modeSel.value = s.execution_mode;
      updateEngineModeVisibility();
    }
    if (s.selected_provider && cloudProviderSel.options.length > 0) {
      cloudProviderSel.value = s.selected_provider;
      populateCloudModels(s.selected_model || "");
    }
    if (s.external_endpoint_url) {
      externalUrlInput.value = s.external_endpoint_url;
    }
    if (s.execution_mode === "external_local" && s.selected_model) {
      externalModelInput.value = s.selected_model;
    }
    if (s.offline_models_dir) {
      offlineStorageInput.value = s.offline_models_dir;
    }
    if (s.offline_tier) {
      offlineTierInfo.textContent = `Offline Tier: ${s.offline_tier}`;
    }
    offlineModelName = s.selected_model || s.offline_tier || "";
    offlineModelPath = s.offline_model_path || "";
    maskedKeySpan.textContent = s.masked_api_key ? `(Stored: ${s.masked_api_key})` : "(None stored)";
    tavilyMaskedSpan.textContent = s.masked_tavily_key ? `(Stored: ${s.masked_tavily_key})` : "(None stored)";
    webEnabledCheck.checked = Boolean(s.web_search_enabled);

    const acceptedAt = s.terms_accepted_at || "Not recorded";
    const version = s.terms_version || "1.0";
    legalConsentMeta.textContent = `Terms Version: ${version} | Accepted At: ${acceptedAt}`;
  }

  async function refreshCooldownStatus() {
    if (!window.fixai?.updaterAction) return;
    const st = await window.fixai.updaterAction("status");
    if (st.lastCheck) {
      const lastStr = new Date(st.lastCheck).toLocaleString();
      const minsLeft = Math.ceil((st.cooldownRemainingMs || 0) / 60000);
      updateCooldownText.textContent = minsLeft > 0
        ? `Last checked: ${lastStr} (Cooldown: ${minsLeft} min remaining)`
        : `Last checked: ${lastStr} (Cooldown ready)`;
    } else {
      updateCooldownText.textContent = "No update check recorded yet (5-hour cooldown applies after check).";
    }
  }

  async function loadModalState() {
    if (!rpcFn) return;
    try {
      const [catEnv, setEnv, hwEnv, nodeMemBytes] = await Promise.all([
        Object.keys(catalogData).length ? Promise.resolve(null) : rpcFn("catalog_fetch", {}),
        rpcFn("get_settings", {}),
        rpcFn("hardware_query", {}),
        window.fixai?.getSystemMemory ? window.fixai.getSystemMemory() : Promise.resolve(0)
      ]);
      if (catEnv && catEnv.payload) {
        catalogData = catEnv.payload.catalog || {};
        const providers = catEnv.payload.providers || [];
        cloudProviderSel.innerHTML = "";
        providers.forEach((p) => {
          const opt = document.createElement("option");
          opt.value = p.id;
          opt.textContent = p.name;
          cloudProviderSel.appendChild(opt);
        });
      }
      if (hwEnv && hwEnv.payload) {
        const eligible = Boolean(hwEnv.payload.builtin_offline_eligible) &&
          (!nodeMemBytes || nodeMemBytes >= 16 * (1024 ** 3));
        const offlineOpt = document.getElementById("set-mode-offline-opt");
        const gateNote = document.getElementById("set-offline-gate-note");
        if (offlineOpt) offlineOpt.disabled = !eligible;
        if (gateNote) gateNote.classList.toggle("hidden", eligible);
        if (!eligible && modeSel.value === "builtin_offline") {
          modeSel.value = "cloud";
          updateEngineModeVisibility();
        }
      }
      if (setEnv && setEnv.payload) {
        applySettingsData(setEnv.payload);
      }
    } catch (_err) {
      // ignore if disconnected
    }
    await refreshCooldownStatus();
  }

  function init(callbacks) {
    rpcFn = callbacks.rpc || null;

    btnOpen.addEventListener("click", () => {
      modal.classList.remove("hidden");
      loadModalState();
    });
    btnClose.addEventListener("click", () => modal.classList.add("hidden"));

    document.querySelectorAll(".settings-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        document.querySelectorAll(".settings-tab").forEach((t) => t.classList.remove("active"));
        document.querySelectorAll(".settings-pane").forEach((p) => p.classList.remove("active"));
        tab.classList.add("active");
        document.getElementById(`stab-${tab.dataset.stab}`).classList.add("active");
      });
    });

    modeSel.addEventListener("change", updateEngineModeVisibility);
    cloudProviderSel.addEventListener("change", () => populateCloudModels());

    document.querySelectorAll('input[name="settings-theme"]').forEach((radio) => {
      radio.addEventListener("change", () => {
        applyTheme(radio.value);
        if (window.fixai) {
          window.fixai.setTheme(radio.value);
        }
      });
    });

    document.getElementById("btn-detect-external").addEventListener("click", async () => {
      if (!rpcFn) return;
      try {
        const res = await rpcFn("detect_external_servers", {});
        const servers = res.payload?.servers || [];
        const listEl = document.getElementById("set-external-models-list");
        listEl.innerHTML = "";
        if (servers.length > 0) {
          externalUrlInput.value = servers[0].base_url || externalUrlInput.value;
          const models = servers[0].models || [];
          models.forEach((m) => {
            const opt = document.createElement("option");
            opt.value = m;
            listEl.appendChild(opt);
          });
          if (models.length > 0 && !externalModelInput.value.trim()) {
            externalModelInput.value = models[0];
          }
          smokeStatus.textContent = `Detected ${servers[0].type} (${models.length} models).`;
        } else {
          smokeStatus.textContent = "No running Ollama/LM Studio/LocalAI server found.";
        }
      } catch (err) {
        smokeStatus.textContent = `Detect failed: ${err.message}`;
      }
    });

    document.getElementById("btn-set-browse-offline").addEventListener("click", async () => {
      if (!window.fixai?.selectFolder) return;
      const chosen = await window.fixai.selectFolder(offlineStorageInput.value.trim() || undefined);
      if (chosen) {
        offlineStorageInput.value = chosen;
      }
    });

    document.getElementById("btn-set-download-offline").addEventListener("click", async () => {
      if (!rpcFn) return;
      offlineDlStatus.textContent = "Downloading & verifying...";
      try {
        const res = await rpcFn("download_offline_assets", {
          storage_dir: offlineStorageInput.value.trim() || null
        });
        if (res.payload?.ok) {
          offlineModelName = res.payload.model || res.payload.tier_id;
          offlineModelPath = res.payload.model_path || "";
          offlineDlStatus.textContent = `Ready on port ${res.payload.port}.`;
        } else {
          offlineDlStatus.textContent = `Failed: ${res.payload?.error || "Error"}`;
        }
      } catch (err) {
        offlineDlStatus.textContent = `Error: ${err.message}`;
      }
    });

    btnSmokeSave.addEventListener("click", async () => {
      const mode = modeSel.value;
      const providerId = mode === "cloud" ? cloudProviderSel.value : "";
      const baseUrl = mode === "external_local" ? externalUrlInput.value.trim() : "";
      const model =
        mode === "cloud"
          ? cloudModelSel.value
          : mode === "external_local"
          ? externalModelInput.value.trim()
          : offlineModelName || "active_model.gguf";
      const apiKey = document.getElementById("set-api-key").value.trim();
      const tavilyKey = tavilyKeyInput.value.trim();
      const webEnabled = webEnabledCheck.checked;

      smokeStatus.textContent = "Testing...";
      try {
        const res = await callbacks.onTestAndSave({
          mode,
          provider_id: providerId,
          base_url: baseUrl,
          model,
          api_key: apiKey,
          tavily_key: tavilyKey,
          web_search_enabled: webEnabled,
          offline_model_path: offlineModelPath,
          theme: activeTheme
        });
        smokeStatus.textContent = res.ok ? "Saved & verified." : `Failed: ${res.error || "Error"}`;
        if (res.ok && rpcFn) {
          document.getElementById("set-api-key").value = "";
          const setEnv = await rpcFn("get_settings", {});
          applySettingsData(setEnv.payload);
        }
      } catch (err) {
        smokeStatus.textContent = `Error: ${err.message}`;
      }
    });

    btnClearApiKey.addEventListener("click", async () => {
      if (!rpcFn) return;
      const mode = modeSel.value;
      const target = mode === "cloud" ? cloudProviderSel.value : "external_local";
      if (!target) return;
      const res = await rpcFn("delete_api_key", { provider: target });
      applySettingsData(res.payload);
      smokeStatus.textContent = `Cleared key for ${target}.`;
    });

    document.getElementById("set-tavily-link").addEventListener("click", (e) => {
      e.preventDefault();
      if (window.fixai) {
        window.fixai.openExternal("https://tavily.com");
      }
    });

    btnSaveSearch.addEventListener("click", async () => {
      if (!rpcFn) return;
      const tavKey = tavilyKeyInput.value.trim();
      searchStatus.textContent = webEnabledCheck.checked && tavKey
        ? "Testing Tavily API key & saving..."
        : "Saving...";
      try {
        const res = await rpcFn("save_web_search_settings", {
          web_search_enabled: webEnabledCheck.checked,
          tavily_key: tavKey
        });
        if (res.payload?.search_ok === false) {
          searchStatus.textContent = `Failed: ${res.payload.search_error || "Tavily verification failed"}`;
          return;
        }
        tavilyKeyInput.value = "";
        applySettingsData(res.payload);
        searchStatus.textContent = "Web search settings saved.";
      } catch (err) {
        searchStatus.textContent = `Error: ${err.message}`;
      }
    });

    btnClearTavily.addEventListener("click", async () => {
      if (!rpcFn) return;
      const res = await rpcFn("delete_api_key", { provider: "tavily" });
      applySettingsData(res.payload);
      searchStatus.textContent = "Tavily API key cleared.";
    });

    btnCheckUpdates.addEventListener("click", async () => {
      if (!window.fixai) return;
      const res = await window.fixai.updaterAction("check");
      if (res.status === "deferred") {
        updateStatusText.textContent = res.reason;
      } else {
        updateStatusText.textContent = "Update check complete.";
      }
      await refreshCooldownStatus();
    });

    btnCheckModel.addEventListener("click", async () => {
      if (!rpcFn) return;
      offlineModelUpdateText.textContent = "Checking verified offline manifest...";
      btnUpgradeOfflineModel.classList.add("hidden");
      try {
        const res = await rpcFn("check_offline_model_update", {});
        offlineModelUpdateText.textContent = res.payload?.message || "Check complete.";
        if (res.payload?.update_available && res.payload?.eligible) {
          pendingUpgradeTier = res.payload.tier_id || "";
          btnUpgradeOfflineModel.classList.remove("hidden");
        }
      } catch (err) {
        offlineModelUpdateText.textContent = `Check failed: ${err.message}`;
      }
    });

    btnUpgradeOfflineModel.addEventListener("click", async () => {
      if (!rpcFn) return;
      btnUpgradeOfflineModel.disabled = true;
      offlineModelUpdateText.textContent = "Staging, SHA-256 verifying, and smoke-testing upgrade...";
      try {
        const res = await rpcFn("upgrade_offline_model", {
          tier_id: pendingUpgradeTier || null,
          storage_dir: offlineStorageInput.value.trim() || null
        });
        if (res.payload?.ok) {
          offlineModelName = res.payload.model || pendingUpgradeTier;
          offlineModelPath = res.payload.model_path || "";
          offlineModelUpdateText.textContent = `Model safely upgraded to ${offlineModelName} on port ${res.payload.port}.`;
          btnUpgradeOfflineModel.classList.add("hidden");
        } else {
          offlineModelUpdateText.textContent = `Upgrade failed: ${res.payload?.error || "Error"}`;
        }
      } catch (err) {
        offlineModelUpdateText.textContent = `Upgrade error: ${err.message}`;
      } finally {
        btnUpgradeOfflineModel.disabled = false;
      }
    });

    document.getElementById("link-privacy-policy").addEventListener("click", (e) => {
      e.preventDefault();
      if (window.fixai) window.fixai.openExternal(PRIVACY_URL);
    });
    document.getElementById("link-terms-of-use").addEventListener("click", (e) => {
      e.preventDefault();
      if (window.fixai) window.fixai.openExternal(TERMS_URL);
    });

    btnPlayTutorial.addEventListener("click", () => {
      modal.classList.add("hidden");
      window.FixAITutorial.start();
    });

    btnSendFeedback.addEventListener("click", async () => {
      const version = window.fixai ? await window.fixai.getAppVersion() : "0.1.0";
      const mode = modeSel.value || "cloud";
      const provider = mode === "cloud" ? cloudProviderSel.value : "";
      const engineLabel = provider ? `${mode}:${provider}` : mode;
      const params = new URLSearchParams({
        "entry.433078697": version,
        "entry.2114641329": activeTheme,
        "entry.178274243": engineLabel
      });
      const url = `${FEEDBACK_FORM_BASE}?${params.toString()}`;
      if (window.fixai) {
        window.fixai.openExternal(url);
      }
    });

    updateEngineModeVisibility();
  }

  return {
    init,
    applyTheme,
    setUpdateStatus: (msg) => {
      updateStatusText.textContent = msg;
    }
  };
})();
