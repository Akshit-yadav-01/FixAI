"use strict";

(function () {
  let currentStep = 1;
  let selectedTheme = "black";
  let selectedMode = "cloud";
  let catalogData = {};
  let hardwareInfo = null;
  let hardwarePromise = null;
  let catalogPromise = null;
  let offlineReady = false;
  let offlineDownloadedModel = "";
  let offlineDownloadedPath = "";
  const pendingRpc = new Map();

  const FALLBACK_CLOUD_CATALOG = {
    google: {
      id: "google",
      name: "Google",
      models: {
        "gemini-2.5-flash": { id: "gemini-2.5-flash", name: "Gemini 2.5 Flash" },
        "gemini-2.5-pro": { id: "gemini-2.5-pro", name: "Gemini 2.5 Pro" }
      }
    },
    openai: {
      id: "openai",
      name: "OpenAI",
      models: {
        "gpt-4.1": { id: "gpt-4.1", name: "GPT-4.1" },
        "gpt-4.1-mini": { id: "gpt-4.1-mini", name: "GPT-4.1 mini" }
      }
    },
    anthropic: {
      id: "anthropic",
      name: "Anthropic",
      models: {
        "claude-sonnet-4-5": { id: "claude-sonnet-4-5", name: "Claude Sonnet 4.5" }
      }
    },
    groq: {
      id: "groq",
      name: "Groq",
      models: {
        "llama-3.3-70b-versatile": { id: "llama-3.3-70b-versatile", name: "Llama 3.3 70B Versatile" }
      }
    },
    deepseek: {
      id: "deepseek",
      name: "DeepSeek",
      models: {
        "deepseek-chat": { id: "deepseek-chat", name: "DeepSeek Chat" }
      }
    },
    openrouter: {
      id: "openrouter",
      name: "OpenRouter",
      models: {
        "openai/gpt-4.1-mini": { id: "openai/gpt-4.1-mini", name: "OpenAI: GPT-4.1 mini" }
      }
    },
    mistral: {
      id: "mistral",
      name: "Mistral",
      models: {
        "mistral-large-latest": { id: "mistral-large-latest", name: "Mistral Large" }
      }
    }
  };

  const pages = [1, 2, 3, 4].map((n) => document.getElementById(`page-${n}`));
  const dots = Array.from(document.querySelectorAll(".step-dot"));
  const btnBack = document.getElementById("btn-back");
  const btnNext = document.getElementById("btn-next");
  const btnLaunch = document.getElementById("btn-launch");
  const termsCheckbox = document.getElementById("terms-checkbox");
  const termsRow = document.getElementById("terms-row");
  const termsError = document.getElementById("terms-error");
  const smokeBanner = document.getElementById("smoke-banner");

  function applyTheme(theme) {
    selectedTheme = theme;
    for (const cls of ["theme-light", "theme-grey", "theme-black"]) {
      document.documentElement.classList.remove(cls);
      document.body.classList.remove(cls);
    }
    document.documentElement.classList.add(`theme-${theme}`);
    document.body.classList.add(`theme-${theme}`);
    document.querySelectorAll(".theme-card").forEach((card) => {
      card.classList.toggle("selected", card.dataset.theme === theme);
    });
    if (window.fixai) {
      window.fixai.setTheme(theme);
    }
  }

  function rpc(type, payload = {}) {
    const requestId = `onb-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pendingRpc.delete(requestId);
        reject(new Error(`Timed out waiting for ${type}`));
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

  function setOfflineCardAvailability(eligible, showGateNote) {
    const offlineCard = document.getElementById("offline-engine-card");
    const offlineRadio = document.getElementById("offline-radio");
    const gateNote = document.getElementById("offline-gate-note");
    if (!offlineCard || !offlineRadio || !gateNote) {
      return;
    }
    offlineCard.classList.toggle("disabled", !eligible);
    offlineRadio.disabled = !eligible;
    gateNote.classList.toggle("hidden", !showGateNote);
    if (!eligible && selectedMode === "builtin_offline") {
      selectedMode = "cloud";
      document.querySelectorAll(".engine-card").forEach((c) => {
        const isCloud = c.dataset.mode === "cloud";
        c.classList.toggle("selected", isCloud);
        const inp = c.querySelector("input");
        if (inp) inp.checked = isCloud;
      });
    }
  }

  function goToStep(step) {
    currentStep = step;
    pages.forEach((el, idx) => el.classList.toggle("active", idx + 1 === step));
    dots.forEach((dot) => dot.classList.toggle("active", Number(dot.dataset.step) === step));
    btnBack.classList.toggle("hidden", step === 1);
    btnNext.classList.toggle("hidden", step === 4);
    btnLaunch.classList.toggle("hidden", step !== 4);

    if (step === 3 && !hardwareInfo && !hardwarePromise) {
      loadHardwareInfo();
    }
    if (step === 4) {
      renderEngineConfigPanel();
      if (Object.keys(catalogData).length === 0 && !catalogPromise) {
        loadCatalog();
      }
      if (selectedMode === "external_local") {
        detectExternalServers();
      }
    }
  }

  async function detectExternalServers() {
    try {
      const env = await rpc("detect_external_servers", {});
      const servers = env.payload?.servers || [];
      if (servers.length > 0) {
        const first = servers[0];
        const urlEl = document.getElementById("external-url");
        const modelEl = document.getElementById("external-model");
        if (first.base_url && !urlEl.dataset.userEdited) {
          urlEl.value = first.base_url;
        }
        if (Array.isArray(first.models) && first.models.length > 0 && !modelEl.value.trim()) {
          modelEl.value = first.models[0];
        }
      }
    } catch (_err) {
      // Optional discovery; manual input still available
    }
  }

  function renderEngineConfigPanel() {
    document.getElementById("config-cloud").classList.toggle("hidden", selectedMode !== "cloud");
    document.getElementById("config-external").classList.toggle("hidden", selectedMode !== "external_local");
    document.getElementById("config-offline").classList.toggle("hidden", selectedMode !== "builtin_offline");
    if (currentStep === 4) {
      btnLaunch.disabled = selectedMode === "builtin_offline" && !offlineReady;
    }
  }

  function loadHardwareInfo() {
    if (hardwarePromise) {
      return hardwarePromise;
    }
    const summaryEl = document.getElementById("hardware-summary");
    setOfflineCardAvailability(false, false);

    hardwarePromise = (async () => {
      try {
        const [env, nodeMemBytes] = await Promise.all([
          rpc("hardware_query"),
          window.fixai?.getSystemMemory ? window.fixai.getSystemMemory() : Promise.resolve(0)
        ]);
        hardwareInfo = env.payload;
        const ramGb = hardwareInfo.total_ram_gb || (nodeMemBytes ? (nodeMemBytes / (1024 ** 3)).toFixed(1) : 0);
        const gpuText = hardwareInfo.primary_gpu
          ? `${hardwareInfo.primary_gpu.name} (${hardwareInfo.max_dedicated_vram_gb} GB VRAM)`
          : "Integrated / CPU only";
        summaryEl.textContent = `RAM: ${ramGb} GB | GPU: ${gpuText} | Preferred Backend: ${hardwareInfo.preferred_backend.toUpperCase()}`;

        const eligible = Boolean(hardwareInfo.builtin_offline_eligible) &&
          (!nodeMemBytes || nodeMemBytes >= 16 * (1024 ** 3));
        setOfflineCardAvailability(eligible, !eligible);

        if (hardwareInfo.is_laptop) {
          document.getElementById("laptop-warning").classList.remove("hidden");
        }
        const tier = hardwareInfo.offline_tier_details;
        const tierName = hardwareInfo.recommended_offline_tier || "vram_4gb";
        const verifiedBadge = hardwareInfo.offline_manifest_verified ? "Ed25519 Verified" : "Fallback Manifest";
        if (tier) {
          const sizeGb = (Number(tier.size_bytes || 0) / (1024 ** 3)).toFixed(2);
          document.getElementById("offline-tier-info").textContent =
            `Recommended Tier: ${tierName} — ${tier.model} (${verifiedBadge})`;
          document.getElementById("offline-size-info").textContent =
            `Download Size: ${sizeGb} GB GGUF + llama.cpp (${hardwareInfo.preferred_backend.toUpperCase()})`;
          offlineDownloadedModel = tier.model || tierName;
        } else {
          document.getElementById("offline-tier-info").textContent =
            `Recommended Offline Tier: ${tierName} (${verifiedBadge})`;
        }
        if (hardwareInfo.offline_models_dir) {
          document.getElementById("offline-storage-dir").value = hardwareInfo.offline_models_dir;
        }
        if (hardwareInfo.offline_manifest_guidance) {
          showSmokeBanner(hardwareInfo.offline_manifest_guidance, false);
        }
      } catch (_err) {
        const nodeMemBytes = window.fixai?.getSystemMemory
          ? await window.fixai.getSystemMemory().catch(() => 0)
          : 0;
        if (nodeMemBytes > 0) {
          const ramGb = (nodeMemBytes / (1024 ** 3)).toFixed(1);
          summaryEl.textContent = `RAM: ${ramGb} GB | Backend hardware probe unavailable; Cloud AI and External Local remain available.`;
          setOfflineCardAvailability(false, nodeMemBytes < 16 * (1024 ** 3));
        } else {
          summaryEl.textContent = "Hardware detection unavailable; Cloud AI and External Local remain available.";
          setOfflineCardAvailability(false, true);
        }
      } finally {
        hardwarePromise = null;
      }
    })();

    return hardwarePromise;
  }

  function applyCatalogProviders(catalog, providers) {
    catalogData = catalog;
    const providerSel = document.getElementById("cloud-provider");
    const prevValue = providerSel.value;
    providerSel.innerHTML = "";
    providers.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      providerSel.appendChild(opt);
    });
    if (prevValue && providers.some((p) => p.id === prevValue)) {
      providerSel.value = prevValue;
    }
    populateCloudModels();
  }

  function loadCatalog() {
    if (catalogPromise) {
      return catalogPromise;
    }
    catalogPromise = (async () => {
      try {
        const env = await rpc("catalog_fetch");
        const remoteCatalog = env.payload?.catalog || {};
        const providers = env.payload?.providers || [];
        if (providers.length > 0) {
          applyCatalogProviders(remoteCatalog, providers);
        } else {
          const fallbackProviders = Object.values(FALLBACK_CLOUD_CATALOG).map((p) => ({ id: p.id, name: p.name }));
          applyCatalogProviders(FALLBACK_CLOUD_CATALOG, fallbackProviders);
        }
      } catch (_err) {
        if (Object.keys(catalogData).length === 0) {
          const fallbackProviders = Object.values(FALLBACK_CLOUD_CATALOG).map((p) => ({ id: p.id, name: p.name }));
          applyCatalogProviders(FALLBACK_CLOUD_CATALOG, fallbackProviders);
        }
      } finally {
        catalogPromise = null;
      }
    })();
    return catalogPromise;
  }

  function populateCloudModels() {
    const pid = document.getElementById("cloud-provider").value || "google";
    const modelSel = document.getElementById("cloud-model");
    modelSel.innerHTML = "";
    const models = (catalogData[pid] && catalogData[pid].models) || {};
    Object.values(models).forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.name || m.id;
      modelSel.appendChild(opt);
    });
  }

  function showSmokeBanner(text, isError) {
    smokeBanner.textContent = text;
    smokeBanner.classList.remove("hidden", "error", "success");
    smokeBanner.classList.add(isError ? "error" : "success");
  }

  document.querySelectorAll(".theme-card").forEach((card) => {
    card.addEventListener("click", () => applyTheme(card.dataset.theme));
  });

  document.querySelectorAll(".engine-card").forEach((card) => {
    card.addEventListener("click", () => {
      if (card.classList.contains("disabled")) {
        return;
      }
      selectedMode = card.dataset.mode;
      document.querySelectorAll(".engine-card").forEach((c) => c.classList.toggle("selected", c === card));
      card.querySelector("input").checked = true;
    });
  });

  document.getElementById("cloud-provider").addEventListener("change", populateCloudModels);
  document.getElementById("tavily-link").addEventListener("click", (e) => {
    e.preventDefault();
    window.fixai.openExternal("https://tavily.com");
  });

  document.getElementById("btn-browse-storage").addEventListener("click", async () => {
    if (!window.fixai?.selectFolder) {
      return;
    }
    const currentDir = document.getElementById("offline-storage-dir").value.trim();
    const chosen = await window.fixai.selectFolder(currentDir || undefined);
    if (chosen) {
      document.getElementById("offline-storage-dir").value = chosen;
    }
  });

  document.getElementById("btn-download-offline").addEventListener("click", async () => {
    const btnDl = document.getElementById("btn-download-offline");
    const wrap = document.getElementById("offline-progress-wrap");
    const bar = document.getElementById("offline-progress-bar");
    const textEl = document.getElementById("offline-progress-text");
    const storageDir = document.getElementById("offline-storage-dir").value.trim() || null;
    const tierId = hardwareInfo?.recommended_offline_tier || "vram_4gb";

    btnDl.disabled = true;
    wrap.classList.remove("hidden");
    bar.value = 0;
    textEl.textContent = "Verifying Ed25519 manifest and starting download...";

    try {
      const requestId = `dl-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      const resEnv = await new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          pendingRpc.delete(requestId);
          reject(new Error("Download timed out."));
        }, 60 * 60 * 1000);
        pendingRpc.set(requestId, { resolve, reject, timer });
        window.fixai.sendWsMessage("download_offline_assets", {
          tier_id: tierId,
          storage_dir: storageDir
        }, requestId);
      });
      if (resEnv.payload?.ok) {
        offlineReady = true;
        offlineDownloadedModel = resEnv.payload.model || offlineDownloadedModel || tierId;
        offlineDownloadedPath = resEnv.payload.model_path || "";
        bar.value = 100;
        textEl.textContent = `Verified & llama-server ready on port ${resEnv.payload.port}.`;
        btnLaunch.disabled = false;
      } else {
        textEl.textContent = `Download/verification failed: ${resEnv.payload?.error || "Unknown error"}`;
      }
    } catch (err) {
      textEl.textContent = `Download error: ${err.message}`;
    } finally {
      btnDl.disabled = false;
    }
  });

  termsCheckbox.addEventListener("change", () => {
    if (termsCheckbox.checked) {
      termsError.classList.add("hidden");
      termsRow.classList.remove("pulse-alert");
    }
  });

  btnBack.addEventListener("click", () => {
    if (currentStep > 1) {
      goToStep(currentStep - 1);
    }
  });

  btnNext.addEventListener("click", () => {
    if (currentStep === 2 && !termsCheckbox.checked) {
      termsError.classList.remove("hidden");
      termsRow.classList.remove("pulse-alert");
      void termsRow.offsetWidth;
      termsRow.classList.add("pulse-alert");
      return;
    }
    if (currentStep < 4) {
      goToStep(currentStep + 1);
    }
  });

  btnLaunch.addEventListener("click", async () => {
    const providerId = selectedMode === "cloud" ? document.getElementById("cloud-provider").value : "";
    const model =
      selectedMode === "cloud"
        ? document.getElementById("cloud-model").value
        : selectedMode === "external_local"
        ? document.getElementById("external-model").value.trim()
        : offlineDownloadedModel || hardwareInfo?.recommended_offline_tier || "vram_4gb";
    const apiKey =
      selectedMode === "cloud"
        ? document.getElementById("cloud-api-key").value.trim()
        : selectedMode === "external_local"
        ? document.getElementById("external-api-key").value.trim()
        : "";
    const baseUrl =
      selectedMode === "external_local" ? document.getElementById("external-url").value.trim() : "";

    const webSearchDisabled = document.getElementById("disable-web-search").checked;
    const tavilyKey = document.getElementById("tavily-key").value.trim();
    const webSearchEnabled = !webSearchDisabled && Boolean(tavilyKey);

    btnLaunch.disabled = true;
    showSmokeBanner(
      webSearchEnabled ? "Testing AI engine & Tavily API key..." : "Running 1-token smoke test...",
      false
    );

    try {
      const smokeEnv = await rpc("smoke_test", {
        mode: selectedMode,
        provider_id: providerId,
        model,
        api_key: apiKey,
        base_url: baseUrl,
        web_search_enabled: webSearchEnabled,
        tavily_key: tavilyKey
      });

      if (!smokeEnv.payload.ok) {
        showSmokeBanner(`Smoke test failed: ${smokeEnv.payload.error || "Connection error"}`, true);
        btnLaunch.disabled = false;
        return;
      }

      await rpc("save_onboarding_config", {
        theme: selectedTheme,
        terms_accepted: true,
        terms_version: "1.0",
        mode: selectedMode,
        provider_id: providerId,
        model,
        base_url: baseUrl,
        web_search_enabled: webSearchEnabled,
        api_key: apiKey,
        tavily_key: tavilyKey,
        offline_tier: hardwareInfo?.recommended_offline_tier || "",
        offline_model_path: offlineDownloadedPath
      });

      showSmokeBanner("Smoke test succeeded! Launching FixAI...", false);
      await window.fixai.completeOnboarding();
    } catch (err) {
      showSmokeBanner(`Setup failed: ${err.message}`, true);
      btnLaunch.disabled = false;
    }
  });

  if (window.fixai) {
    window.fixai.onWsEvent((envelope) => {
      if (envelope.type === "offline_download_progress") {
        const p = envelope.payload || {};
        const wrap = document.getElementById("offline-progress-wrap");
        const bar = document.getElementById("offline-progress-bar");
        const textEl = document.getElementById("offline-progress-text");
        if (wrap && bar && textEl) {
          wrap.classList.remove("hidden");
          if (typeof p.percent === "number") {
            bar.value = p.percent;
          }
          const mbDone = ((Number(p.bytes_downloaded || 0)) / (1024 * 1024)).toFixed(1);
          const mbTotal = ((Number(p.total_bytes || 0)) / (1024 * 1024)).toFixed(1);
          textEl.textContent = p.total_bytes
            ? `${p.stage || "Downloading"}: ${mbDone} / ${mbTotal} MB (${p.percent || 0}%)`
            : `${p.stage || "Downloading"}: ${mbDone} MB`;
        }
        return;
      }
      if (envelope.type === "offline_download_result" && envelope.request_id && pendingRpc.has(envelope.request_id)) {
        const entry = pendingRpc.get(envelope.request_id);
        clearTimeout(entry.timer);
        pendingRpc.delete(envelope.request_id);
        entry.resolve(envelope);
        return;
      }
      if (envelope.request_id && pendingRpc.has(envelope.request_id)) {
        const entry = pendingRpc.get(envelope.request_id);
        clearTimeout(entry.timer);
        pendingRpc.delete(envelope.request_id);
        entry.resolve(envelope);
      }
    });

    window.fixai.getSystemTheme().then((sysTheme) => {
      applyTheme(sysTheme === "light" ? "light" : "black");
    });

    // Start hardware detection and catalog fetch immediately so Step 3 & Step 4 are ready upfront.
    loadHardwareInfo();
    loadCatalog();
  }
})();
