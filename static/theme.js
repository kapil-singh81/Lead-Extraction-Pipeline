/* Hybrid Theme Engine: Crisp Dark & Light (Cream) Modes + Continuous Temperature Slider (-100..+100)
 * Drives :root CSS custom properties via oklch() with instant binary mode switching (Alt+D or toggle)
 * and smooth continuous cool-neutral-warm color temperature adjustment.
 */
(function (global) {
  "use strict";

  var KEY_THEME = "theme";
  var KEY_TEMP = "leadpipeline_theme_temp";

  function clamp(num, min, max) {
    return Math.min(max, Math.max(min, num));
  }

  function fmt(n, digits) {
    return Number(n).toFixed(digits === undefined ? 4 : digits);
  }

  function polarToOklab(c, hueDeg) {
    var rad = (hueDeg * Math.PI) / 180;
    return { a: c * Math.cos(rad), b: c * Math.sin(rad) };
  }

  function oklabToPolar(a, b, fallbackHue) {
    var c = Math.sqrt(a * a + b * b);
    if (c < 0.0002) return { c: 0, h: fallbackHue };
    var h = ((Math.atan2(b, a) * 180) / Math.PI + 360) % 360;
    return { c: c, h: h };
  }

  function loadStoredThemeState() {
    var theme = "dark";
    var temp = 0;
    try {
      var rawTheme = global.localStorage ? global.localStorage.getItem(KEY_THEME) : null;
      if (rawTheme === "light" || rawTheme === "dark") {
        theme = rawTheme;
      }
      var rawT = global.localStorage ? global.localStorage.getItem(KEY_TEMP) : null;
      if (rawT !== null && rawT !== "") {
        var parsedT = Number(rawT);
        if (!Number.isNaN(parsedT)) temp = clamp(Math.round(parsedT), -100, 100);
      }
    } catch (e) { }
    return { theme: theme, temp: temp };
  }

  function computeThemeTokens(modeOrDark, tempVal) {
    var isDark = modeOrDark === true || modeOrDark === "dark";
    var theme = isDark ? "dark" : "light";
    var temp = clamp(Math.round(Number(tempVal) || 0), -100, 100);
    var tempNorm = temp / 100;
    var tempAbs = Math.abs(tempNorm);

    // Fixed cool (250deg) vs warm (72deg/82deg) bases
    var surfaceHue = temp < 0 ? 250 : 72;
    var surfaceChroma = 0;
    var cardChroma = 0;
    var subtleChroma = 0;
    var inkHue = surfaceHue;
    var inkChroma = 0;

    var lCanvas, lSidebar, lCard, lElevated, lSubtle, lInput;
    var lTextPrimary, lTextSecondary, lTextMuted;

    if (isDark) {
      // Dark Modern palette (VS Code / Antigravity inspired graphite surfaces: #181818 sidebar, #1f1f1f canvas, #252526 cards)
      surfaceHue = temp < 0 ? 250 : 72;
      surfaceChroma = tempAbs === 0 ? 0.002 : 0.022 * Math.pow(tempAbs, 0.92);
      cardChroma = surfaceChroma;
      subtleChroma = surfaceChroma;
      inkHue = surfaceHue;
      inkChroma = tempAbs === 0 ? 0.002 : 0.010 * tempAbs;

      lCanvas = 0.240;
      lSidebar = 0.209;
      lCard = 0.264;
      lElevated = 0.295;
      lSubtle = 0.228;
      lInput = 0.215;

      lTextPrimary = 0.920;
      lTextSecondary = 0.790;
      lTextMuted = 0.630;
    } else {
      // Editorial warm yellow-cream base (#fbf7ee / #fffdf9 / #f5eedc) at temp = 0;
      // interpolates smoothly via OKLab toward cool daylight (-100) or toasted parchment (+100).
      var baseLab = polarToOklab(0.015, 82);
      var targetLab = temp < 0
        ? polarToOklab(0.024, 250)
        : polarToOklab(0.032, 74);
      var mixA = (1 - tempAbs) * baseLab.a + tempAbs * targetLab.a;
      var mixB = (1 - tempAbs) * baseLab.b + tempAbs * targetLab.b;
      var polar = oklabToPolar(mixA, mixB, temp < 0 ? 250 : 82);

      surfaceHue = polar.h;
      surfaceChroma = polar.c;
      cardChroma = clamp(polar.c * 0.55, 0, 0.022);
      subtleChroma = clamp(polar.c * 1.42, 0, 0.040);

      inkHue = temp < 0 ? 250 : 68;
      inkChroma = temp < 0 ? 0.012 * tempAbs : 0.008 + 0.006 * tempAbs;

      lCanvas = 0.976;
      lSidebar = 0.962;
      lCard = 0.994;
      lElevated = 0.998;
      lSubtle = 0.946;
      lInput = 0.996;

      lTextPrimary = 0.214;
      lTextSecondary = 0.440;
      lTextMuted = 0.585;
    }

    var borderMixPct = isDark ? 13 : 14;
    var borderStrongMixPct = isDark ? 22 : 24;

    // Crisp VS Code / Antigravity azure-cobalt accent across cool -> neutral -> warm
    var warmShare = temp > 0 ? tempNorm : 0;
    var coolBoost = temp < 0 ? -tempNorm : 0;
    var accentHue = 252.0 + 4.0 * coolBoost - 10.0 * warmShare;
    var accentChroma = 0.182 + 0.022 * coolBoost - 0.014 * warmShare;

    var lAccent = isDark ? 0.575 : 0.520;
    var lAccentHover = isDark ? 0.625 : 0.465;
    var lAccentActive = isDark ? 0.660 : 0.425;
    var lAccentText = isDark ? 0.765 : 0.440;
    var btnPrimaryFg = "oklch(0.990 " + fmt(tempAbs === 0 ? 0 : 0.003 * tempAbs) + " " + fmt(surfaceHue, 1) + ")";

    var shadowAlpha1 = isDark ? "0.280" : "0.060";
    var shadowAlpha2 = isDark ? "0.420" : "0.100";

    return {
      theme: theme,
      isDark: isDark,
      temp: temp,
      vars: {
        "--bg-canvas": "oklch(" + fmt(lCanvas) + " " + fmt(surfaceChroma) + " " + fmt(surfaceHue, 1) + ")",
        "--bg-main": "oklch(" + fmt(lCanvas) + " " + fmt(surfaceChroma) + " " + fmt(surfaceHue, 1) + ")",
        "--bg-sidebar": "oklch(" + fmt(lSidebar) + " " + fmt(surfaceChroma) + " " + fmt(surfaceHue, 1) + ")",
        "--bg-card": "oklch(" + fmt(lCard) + " " + fmt(cardChroma) + " " + fmt(surfaceHue, 1) + ")",
        "--bg-elevated": "oklch(" + fmt(lElevated) + " " + fmt(cardChroma) + " " + fmt(surfaceHue, 1) + ")",
        "--bg-subtle": "oklch(" + fmt(lSubtle) + " " + fmt(subtleChroma) + " " + fmt(surfaceHue, 1) + ")",
        "--bg-input": "oklch(" + fmt(lInput) + " " + fmt(cardChroma) + " " + fmt(surfaceHue, 1) + ")",

        "--text-primary": "oklch(" + fmt(lTextPrimary) + " " + fmt(inkChroma) + " " + fmt(inkHue, 1) + ")",
        "--text-secondary": "oklch(" + fmt(lTextSecondary) + " " + fmt(inkChroma) + " " + fmt(inkHue, 1) + ")",
        "--text-muted": "oklch(" + fmt(lTextMuted) + " " + fmt(inkChroma) + " " + fmt(inkHue, 1) + ")",

        "--border-subtle": "color-mix(in srgb, var(--text-primary) " + borderMixPct + "%, var(--bg-card))",
        "--border-strong": "color-mix(in srgb, var(--text-primary) " + borderStrongMixPct + "%, var(--bg-card))",
        "--border-color": "color-mix(in srgb, var(--text-primary) " + borderMixPct + "%, var(--bg-card))",
        "--border-focus": "oklch(" + fmt(lAccent) + " " + fmt(accentChroma) + " " + fmt(accentHue, 1) + ")",

        "--accent-primary": "oklch(" + fmt(lAccent) + " " + fmt(accentChroma) + " " + fmt(accentHue, 1) + ")",
        "--accent-text": "oklch(" + fmt(lAccentText) + " " + fmt(accentChroma * 0.78) + " " + fmt(accentHue, 1) + ")",
        "--accent-hover": "oklch(" + fmt(lAccentHover) + " " + fmt(accentChroma) + " " + fmt(accentHue, 1) + ")",
        "--accent-active": "oklch(" + fmt(lAccentActive) + " " + fmt(accentChroma) + " " + fmt(accentHue, 1) + ")",
        "--accent-tint": "color-mix(in srgb, var(--accent-primary) 16%, var(--bg-card))",

        "--btn-primary-bg": "oklch(" + fmt(lAccent) + " " + fmt(accentChroma) + " " + fmt(accentHue, 1) + ")",
        "--btn-primary-fg": btnPrimaryFg,
        "--btn-primary-hover": "oklch(" + fmt(lAccentHover) + " " + fmt(accentChroma) + " " + fmt(accentHue, 1) + ")",
        "--btn-secondary-bg": "oklch(" + fmt(lSubtle) + " " + fmt(subtleChroma) + " " + fmt(surfaceHue, 1) + ")",
        "--btn-secondary-border": "color-mix(in srgb, var(--text-primary) " + borderStrongMixPct + "%, var(--bg-card))",
        "--btn-ghost-hover": "color-mix(in srgb, var(--text-primary) 9%, var(--bg-card))",
        "--nav-active-bg": "color-mix(in srgb, var(--accent-primary) 16%, var(--bg-sidebar))",

        "--shadow-sm": "0 1px 2px 0 rgba(0, 0, 0, " + shadowAlpha1 + ")",
        "--shadow-md": "0 4px 10px -2px rgba(0, 0, 0, " + shadowAlpha1 + ")",
        "--shadow-lg": "0 12px 24px -4px rgba(0, 0, 0, " + shadowAlpha2 + ")"
      }
    };
  }

  function formatTemperatureReadout(temp) {
    if (temp === 0) return "0";
    return temp > 0 ? "+" + temp : String(temp);
  }

  function syncThemeControls(theme, temp) {
    var doc = global.document;
    if (!doc) return;
    var isDark = theme === "dark";
    var darkBtns = [doc.getElementById("top-theme-btn-dark"), doc.getElementById("side-theme-btn-dark")];
    var lightBtns = [doc.getElementById("top-theme-btn-light"), doc.getElementById("side-theme-btn-light")];
    for (var i = 0; i < darkBtns.length; i++) {
      if (darkBtns[i]) darkBtns[i].classList.toggle("active", isDark);
    }
    for (var j = 0; j < lightBtns.length; j++) {
      if (lightBtns[j]) lightBtns[j].classList.toggle("active", !isDark);
    }

    var tSlider = doc.getElementById("theme-temperature-slider");
    var tValEl = doc.getElementById("theme-temperature-value");
    if (tSlider && String(tSlider.value) !== String(temp)) tSlider.value = String(temp);
    if (tValEl) tValEl.textContent = formatTemperatureReadout(temp);
  }

  function applyThemeState(themeVal, tempVal, skipPersist) {
    var computed = computeThemeTokens(themeVal, tempVal);
    var root = global.document && global.document.documentElement;
    if (root) {
      var style = root.style;
      var keys = Object.keys(computed.vars);
      for (var k = 0; k < keys.length; k++) {
        style.setProperty(keys[k], computed.vars[keys[k]]);
      }
      root.classList.toggle("dark", computed.isDark);
      root.setAttribute("data-theme", computed.theme);
      root.setAttribute("data-theme-temp", String(computed.temp));
    }
    if (!skipPersist) {
      try {
        if (global.localStorage) {
          global.localStorage.setItem(KEY_THEME, computed.theme);
          global.localStorage.setItem(KEY_TEMP, String(computed.temp));
        }
      } catch (e) { }
    }
    syncThemeControls(computed.theme, computed.temp);
    return computed;
  }

  function setTheme(theme) {
    var state = loadStoredThemeState();
    applyThemeState(theme === "light" ? "light" : "dark", state.temp, false);
  }

  function toggleTheme() {
    var isDark = global.document && global.document.documentElement
      ? global.document.documentElement.classList.contains("dark")
      : true;
    setTheme(isDark ? "light" : "dark");
  }

  function handleTemperatureSlider(val) {
    var state = loadStoredThemeState();
    applyThemeState(state.theme, val, false);
  }

  function resetThemeTemperature() {
    var state = loadStoredThemeState();
    applyThemeState(state.theme, 0, false);
  }

  // Run immediately in <head> for zero FOUC
  var initial = loadStoredThemeState();
  applyThemeState(initial.theme, initial.temp, true);

  if (global.document && global.document.addEventListener) {
    global.document.addEventListener("DOMContentLoaded", function () {
      var current = loadStoredThemeState();
      applyThemeState(current.theme, current.temp, true);
    });
    global.document.addEventListener("keydown", function (e) {
      if (e.altKey && (e.key === "d" || e.key === "D")) {
        e.preventDefault();
        toggleTheme();
      }
    });
  }

  global.computeThemeTokens = computeThemeTokens;
  global.applyThemeState = applyThemeState;
  global.setTheme = setTheme;
  global.toggleTheme = toggleTheme;
  global.handleTemperatureSlider = handleTemperatureSlider;
  global.resetThemeTemperature = resetThemeTemperature;
})(window);
