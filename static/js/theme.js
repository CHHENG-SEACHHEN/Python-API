(function () {
  const KEY = "flamingo-theme";
  const MODES = ["light", "dark", "system"];
  const ICONS = { light: "fa-sun", dark: "fa-moon", system: "fa-desktop" };
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  let mode = read();

  function read() {
    try {
      const saved = localStorage.getItem(KEY);
      return MODES.includes(saved) ? saved : "system";
    } catch {
      return "system";
    }
  }

  function apply() {
    const dark = mode === "dark" || (mode === "system" && media.matches);
    document.documentElement.classList.toggle("dark", dark);
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.innerHTML = `<i class="fa-solid ${ICONS[mode]}" aria-hidden="true"></i>`;
      const label = `Theme: ${mode}. Click to change.`;
      btn.title = label;
      btn.setAttribute("aria-label", label);
    });
  }

  apply(); // runs in <head>, so there is no white flash

  document.addEventListener("DOMContentLoaded", () => {
    apply();
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        mode = MODES[(MODES.indexOf(mode) + 1) % MODES.length];
        try { localStorage.setItem(KEY, mode); } catch {}
        apply();
      });
    });
  });

  media.addEventListener("change", apply);
  window.addEventListener("storage", (e) => {
    if (e.key === KEY) { mode = read(); apply(); }
  });
})();
