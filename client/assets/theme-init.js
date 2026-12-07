/* Immediate Anti-FOUC Theme Initializer (modern-web-guidance: dark-mode-toggle) */
(function () {
  try {
    var stored = null;
    try {
      stored = localStorage.getItem("pwa_theme");
    } catch (_) {}

    var explicit = stored === "dark" || stored === "light" ? stored : null;
    var prefersDark = Boolean(
      window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
    );
    var resolved = explicit || (prefersDark ? "dark" : "light");
    var scheme = explicit || "light dark";
    var root = document.documentElement;

    if (root) {
      root.dataset.theme = resolved;
      if (resolved === "dark") {
        root.classList.remove("light");
        root.classList.add("dark");
      } else {
        root.classList.remove("dark");
        root.classList.add("light");
      }
    }

    var schemeMeta = document.querySelector('meta[name="color-scheme"]');
    if (schemeMeta) {
      schemeMeta.setAttribute("content", scheme);
    }

    var themeColor = resolved === "dark" ? "#1c1c1e" : "#f2f2f7";
    var themeMetas = document.querySelectorAll('meta[name="theme-color"]');
    for (var i = 0; i < themeMetas.length; i++) {
      var meta = themeMetas[i];
      var media = meta.media || meta.getAttribute("media") || "";
      if (!explicit && media.indexOf("dark") !== -1) {
        meta.setAttribute("content", "#1c1c1e");
      } else if (!explicit && media.indexOf("light") !== -1) {
        meta.setAttribute("content", "#f2f2f7");
      } else {
        meta.setAttribute("content", themeColor);
      }
    }
  } catch (_) {}
})();
