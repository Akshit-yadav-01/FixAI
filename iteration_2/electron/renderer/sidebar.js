"use strict";

window.FixAISidebar = (function () {
  const drawer = document.getElementById("sidebar-drawer");
  const listEl = document.getElementById("sessions-list");
  const btnSidebar = document.getElementById("btn-sidebar");
  const btnNewSession = document.getElementById("btn-new-session");
  const btnSidebarSettings = document.getElementById("btn-sidebar-settings");

  function toggle() {
    drawer.classList.toggle("hidden");
  }

  function close() {
    drawer.classList.add("hidden");
  }

  function renderSessions(sessions, onLoad, onDelete) {
    listEl.innerHTML = "";
    (sessions || []).forEach((s) => {
      const li = document.createElement("li");
      li.className = "session-item";

      const label = document.createElement("span");
      label.textContent = s.title || s.thread_id;
      label.style.fontSize = "13px";
      label.addEventListener("click", () => {
        close();
        onLoad(s.thread_id);
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "icon-btn";
      delBtn.textContent = "✕";
      delBtn.title = "Delete session";
      delBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        onDelete(s.thread_id);
      });

      li.appendChild(label);
      li.appendChild(delBtn);
      listEl.appendChild(li);
    });
  }

  function init(callbacks) {
    btnSidebar.addEventListener("click", () => {
      toggle();
      if (!drawer.classList.contains("hidden")) {
        callbacks.onRefresh();
      }
    });
    btnNewSession.addEventListener("click", () => {
      close();
      callbacks.onNewSession();
    });
    if (btnSidebarSettings) {
      btnSidebarSettings.addEventListener("click", () => {
        close();
        document.getElementById("btn-settings")?.click();
      });
    }
  }

  return {
    init,
    renderSessions,
    close
  };
})();
