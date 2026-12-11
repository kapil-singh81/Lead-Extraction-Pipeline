/* OKLCH Theme & Color-Temperature Controller (Light/Dark + -100..+100 slider) */
(() => {
  const MODE_KEY = "lp_theme_mode";
  const TEMP_KEY = "lp_theme_temp";
  const root = document.documentElement;
  const clamp = (n) => Math.max(-100, Math.min(100, Number.isFinite(n) ? Math.round(n) : 0));

  function applyTheme(mode, temp) {
    const cleanMode = mode === "dark" ? "dark" : "light";
    const t = clamp(Number(temp));
    root.dataset.theme = cleanMode;
    root.dataset.temp = String(t);

    const frac = Math.abs(t) / 100;
    const hue = t >= 0 ? 75 : 245;
    const chroma = (frac * (cleanMode === "dark" ? 0.014 : 0.010)).toFixed(4);
    const accentHue = (255 + (t * 0.12)).toFixed(1);

    if (cleanMode === "dark") {
      const tint = (l) => `oklch(${l}% ${chroma} ${hue})`;
      root.style.setProperty("--bg-canvas", tint(14.5));
      root.style.setProperty("--bg-surface", tint(19));
      root.style.setProperty("--bg-subtle", tint(23.5));
      root.style.setProperty("--bg-sidebar", tint(16.5));
      root.style.setProperty("--text-primary", "oklch(96% 0.004 250)");
      root.style.setProperty("--text-secondary", "oklch(75% 0.012 250)");
      root.style.setProperty("--text-muted", "oklch(60% 0.012 250)");
      root.style.setProperty("--border", "oklch(28% 0.015 250)");
      root.style.setProperty("--border-strong", "oklch(36% 0.02 250)");
      root.style.setProperty("--accent", `oklch(63% 0.19 ${accentHue})`);
      root.style.setProperty("--accent-hover", `oklch(69% 0.19 ${accentHue})`);
      root.style.setProperty("--accent-soft", `oklch(27% 0.055 ${accentHue})`);
    } else {
      const tint = (l) => (t === 0 ? `oklch(${l}% 0 0)` : `oklch(${l}% ${chroma} ${hue})`);
      root.style.setProperty("--bg-canvas", tint(98.2));
      root.style.setProperty("--bg-surface", t === 0 ? "#ffffff" : tint(99.6));
      root.style.setProperty("--bg-subtle", tint(95.8));
      root.style.setProperty("--bg-sidebar", tint(97.0));
      root.style.setProperty("--text-primary", "oklch(20% 0.02 255)");
      root.style.setProperty("--text-secondary", "oklch(44% 0.022 255)");
      root.style.setProperty("--text-muted", "oklch(57% 0.016 255)");
      root.style.setProperty("--border", "oklch(91% 0.008 250)");
      root.style.setProperty("--border-strong", "oklch(82% 0.015 250)");
      root.style.setProperty("--accent", `oklch(54% 0.21 ${accentHue})`);
      root.style.setProperty("--accent-hover", `oklch(48% 0.21 ${accentHue})`);
      root.style.setProperty("--accent-soft", `oklch(95% 0.035 ${accentHue})`);
    }

    try {
      localStorage.setItem(MODE_KEY, cleanMode);
      localStorage.setItem(TEMP_KEY, String(t));
    } catch (_) {}
    syncUI(cleanMode, t);
  }

  function syncUI(mode, t) {
    document.querySelectorAll("[data-theme-mode]").forEach((btn) => {
      const active = btn.getAttribute("data-theme-mode") === mode;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const slider = document.getElementById("theme-temp-slider");
    if (slider) slider.value = String(t);
    const valEl = document.getElementById("theme-temp-val");
    if (valEl) valEl.textContent = t > 0 ? `+${t}` : String(t);
  }

  const savedMode = (() => { try { return localStorage.getItem(MODE_KEY) || "light"; } catch (_) { return "light"; } })();
  const savedTemp = (() => { try { return clamp(Number(localStorage.getItem(TEMP_KEY) || 0)); } catch (_) { return 0; } })();
  applyTheme(savedMode, savedTemp);

  window.addEventListener("DOMContentLoaded", () => {
    syncUI(root.dataset.theme || "light", clamp(Number(root.dataset.temp || 0)));
    document.querySelectorAll("[data-theme-mode]").forEach((btn) => {
      btn.addEventListener("click", () => applyTheme(btn.getAttribute("data-theme-mode"), root.dataset.temp || 0));
    });
    const slider = document.getElementById("theme-temp-slider");
    if (slider) slider.addEventListener("input", (e) => applyTheme(root.dataset.theme || "light", e.target.value));
    const resetBtn = document.getElementById("theme-temp-reset");
    if (resetBtn) resetBtn.addEventListener("click", () => applyTheme(root.dataset.theme || "light", 0));
  });

  document.addEventListener("keydown", (e) => {
    if (e.altKey && (e.key === "d" || e.key === "D")) {
      e.preventDefault();
      applyTheme(root.dataset.theme === "dark" ? "light" : "dark", root.dataset.temp || 0);
    }
  });
})();
