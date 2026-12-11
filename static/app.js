/* Lead Pipeline v4 Dashboard Client Helpers (HTMX-safe event delegation) */
(() => {
  const SIDEBAR_KEY = "lp_sidebar_collapsed";

  function showToast(msg, isErr = false) {
    let box = document.getElementById("lp-toast");
    if (!box) {
      box = document.createElement("div");
      box.id = "lp-toast";
      box.className = "lp-toast";
      document.body.appendChild(box);
    }
    box.textContent = msg;
    box.classList.toggle("is-error", !!isErr);
    box.classList.add("is-visible");
    clearTimeout(box._timer);
    box._timer = setTimeout(() => box.classList.remove("is-visible"), 2600);
  }

  function openLeadOverlay() {
    const ov = document.getElementById("lead-overlay");
    if (ov) {
      ov.hidden = false;
      document.body.style.overflow = "hidden";
    }
  }

  function closeLeadOverlay() {
    const ov = document.getElementById("lead-overlay");
    if (ov) {
      ov.hidden = true;
      document.body.style.overflow = "";
    }
  }

  function closeEmailModal() {
    const slot = document.getElementById("email-modal-container");
    if (slot) slot.innerHTML = "";
  }

  function closeLightbox() {
    const lb = document.getElementById("screenshot-lightbox");
    if (lb) lb.hidden = true;
  }

  window.lpToast = showToast;
  window.lpOpenOverlay = openLeadOverlay;
  window.lpCloseOverlay = closeLeadOverlay;
  window.lpCloseEmailModal = closeEmailModal;

  document.addEventListener("DOMContentLoaded", () => {
    const shell = document.getElementById("app-shell");
    try {
      if (shell && localStorage.getItem(SIDEBAR_KEY) === "1") shell.classList.add("is-collapsed");
    } catch (_) {}

    const collapseBtn = document.getElementById("sidebar-collapse-btn");
    if (collapseBtn && shell) {
      collapseBtn.addEventListener("click", () => {
        shell.classList.toggle("is-collapsed");
        try { localStorage.setItem(SIDEBAR_KEY, shell.classList.contains("is-collapsed") ? "1" : "0"); } catch (_) {}
      });
    }

    const pollHealth = async () => {
      const dot = document.getElementById("db-health-dot");
      if (!dot) return;
      try {
        const res = await fetch("/health", { cache: "no-store" });
        const data = await res.json();
        dot.classList.toggle("is-ok", !!data.ok);
        dot.classList.toggle("is-err", !data.ok);
        dot.title = data.ok ? `WAL OK (${data.total_leads} leads)` : "DB issue";
      } catch (_) {
        dot.classList.remove("is-ok");
        dot.classList.add("is-err");
        dot.title = "Server unreachable";
      }
    };
    pollHealth();
    setInterval(pollHealth, 30000);
  });

  document.addEventListener("click", async (e) => {
    const tableRow = e.target.closest("tr[data-card-url]");
    if (tableRow && !e.target.closest("a, button, form, input, select, textarea")) {
      const cardUrl = tableRow.getAttribute("data-card-url");
      if (cardUrl && window.htmx) {
        window.htmx.ajax("GET", cardUrl, { target: "#lead-overlay-body", swap: "innerHTML" });
      }
      return;
    }

    const tabBtn = e.target.closest("[data-tab-target]");
    if (tabBtn) {
      const scope = tabBtn.closest("[data-tabs-scope]") || document;
      const target = tabBtn.getAttribute("data-tab-target");
      scope.querySelectorAll("[data-tab-target]").forEach((b) => b.classList.toggle("is-active", b === tabBtn));
      scope.querySelectorAll("[data-tab-panel]").forEach((p) => {
        p.hidden = p.getAttribute("data-tab-panel") !== target;
      });
      return;
    }

    const shotBtn = e.target.closest("[data-shot-src]");
    if (shotBtn) {
      const viewer = shotBtn.closest("[data-shot-scope]");
      const img = viewer ? viewer.querySelector("[data-shot-img]") : null;
      if (img) {
        img.src = shotBtn.getAttribute("data-shot-src");
        viewer.querySelectorAll("[data-shot-src]").forEach((b) => b.classList.toggle("is-active", b === shotBtn));
      }
      return;
    }

    const zoomImg = e.target.closest("[data-lightbox-open]");
    if (zoomImg) {
      const lb = document.getElementById("screenshot-lightbox");
      const lbImg = document.getElementById("lightbox-img");
      if (lb && lbImg && zoomImg.getAttribute("src")) {
        lbImg.src = zoomImg.getAttribute("src");
        lb.hidden = false;
      }
      return;
    }

    if (e.target.matches("[data-lightbox-close]")) { closeLightbox(); return; }
    if (e.target.matches("[data-overlay-close]")) { closeLeadOverlay(); return; }
    if (e.target.matches("[data-modal-close]")) { closeEmailModal(); return; }

    const subjOpt = e.target.closest("[data-fill-subject]");
    if (subjOpt) {
      const text = subjOpt.getAttribute("data-fill-subject") || "";
      const form = subjOpt.closest("form") || document;
      const inp = form.querySelector("input[name='subject']");
      if (inp) inp.value = text;
      subjOpt.closest(".subject-pills")?.querySelectorAll(".subject-pill").forEach((b) => b.classList.toggle("is-active", b === subjOpt));
      return;
    }

    const copyBtn = e.target.closest("[data-copy-selector]");
    if (copyBtn) {
      const scope = copyBtn.closest("[data-tabs-scope]") || document;
      const el = scope.querySelector(copyBtn.getAttribute("data-copy-selector"));
      const txt = el ? ("value" in el ? el.value : el.textContent) : "";
      if (txt.trim()) {
        await navigator.clipboard.writeText(txt.trim());
        showToast("Copied to clipboard");
      }
      return;
    }

    const waBtn = e.target.closest("[data-wa-auto]");
    if (waBtn) {
      e.preventDefault();
      const digits = waBtn.getAttribute("data-wa-digits") || "";
      const leadId = waBtn.getAttribute("data-lead-id");
      const scope = waBtn.closest(".lead-card") || document;
      let dm = scope.querySelector("textarea[name='initial_dm_sms']")?.value?.trim() || "";
      if (!dm && leadId) {
        try {
          waBtn.disabled = true;
          const r = await fetch(`/leads/${leadId}/generate-pitch`, { method: "POST", headers: { Accept: "application/json" } });
          const data = await r.json();
          if (data.ok && data.dm_text) dm = data.dm_text;
        } catch (_) {} finally {
          waBtn.disabled = false;
        }
      }
      const url = `https://wa.me/${digits}` + (dm ? `?text=${encodeURIComponent(dm)}` : "");
      window.open(url, "_blank", "noopener");
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      const lb = document.getElementById("screenshot-lightbox");
      if (lb && !lb.hidden) return closeLightbox();
      const modal = document.getElementById("email-modal-container");
      if (modal && modal.innerHTML.trim()) return closeEmailModal();
      const ov = document.getElementById("lead-overlay");
      if (ov && !ov.hidden) return closeLeadOverlay();
    }
    const tag = (e.target && e.target.tagName) || "";
    if (["INPUT", "TEXTAREA", "SELECT"].includes(tag) || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "?") {
      const dlg = document.getElementById("shortcuts-modal");
      if (dlg) dlg.hidden = !dlg.hidden;
    }
  });

  document.body.addEventListener("htmx:afterSwap", (e) => {
    if (e.detail.target && e.detail.target.id === "lead-overlay-body") openLeadOverlay();
  });
  document.body.addEventListener("emailSent", () => {
    closeEmailModal();
    showToast("Email sent successfully");
  });
})();
