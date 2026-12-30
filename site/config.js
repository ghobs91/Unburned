/*
 * The Unburned site configuration.
 *
 * Leave a value empty to avoid pointing visitors at a particular server:
 *   api       catalog API base (empty = same origin as this site)
 *   repo      source repository URL (empty = hide repository links)
 *   contact   email address or URL (empty = hide contact links)
 *   turnstile Cloudflare Turnstile site key (empty = no third-party captcha)
 */
window.UNBURNED = {
  api: "",
  repo: "",
  contact: "",
  turnstile: ""
};

(function (global) {
  var raw = global.UNBURNED || {};
  var trim = function (v) { return typeof v === "string" ? v.trim().replace(/\/+$/, "") : ""; };
  var http = function (v) { v = trim(v); return /^https?:\/\//i.test(v) ? v : ""; };
  var cfg = {
    api: http(raw.api),
    repo: http(raw.repo),
    contact: typeof raw.contact === "string" ? raw.contact.trim() : "",
    turnstile: typeof raw.turnstile === "string" ? raw.turnstile.trim() : ""
  };

  // Local development may point the static pages at a local catalog server.
  try {
    if (/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/i.test(global.location.origin)) {
      var q = new URLSearchParams(global.location.search).get("api");
      var local = q ? http(q) : "";
      if (local) cfg.api = local;
    }
  } catch (_) {}

  cfg.apiFor = function (path) {
    return cfg.api + (String(path || "").startsWith("/") ? path : "/" + path);
  };
  cfg.repoUrl = function (path) {
    if (!cfg.repo) return "";
    return cfg.repo + (path ? "/" + String(path).replace(/^\/+/, "") : "");
  };
  cfg.contactUrl = function () {
    if (!cfg.contact) return "";
    if (/^(mailto:|https?:\/\/)/i.test(cfg.contact)) return cfg.contact;
    return "mailto:" + cfg.contact;
  };
  cfg.apply = function (root) {
    var scope = root || document;
    scope.querySelectorAll("[data-repo]").forEach(function (a) {
      var suffix = a.getAttribute("data-repo");
      var href = suffix && suffix !== "code" ? cfg.repoUrl(suffix) : cfg.repo;
      if (href) { a.href = href; a.hidden = false; a.removeAttribute("aria-disabled"); }
      else { a.hidden = true; a.removeAttribute("href"); }
    });
    scope.querySelectorAll("[data-contact]").forEach(function (a) {
      var url = cfg.contactUrl();
      if (url) { a.href = url; a.textContent = cfg.contact; a.hidden = false; }
      else { a.hidden = true; a.removeAttribute("href"); }
    });
  };

  global.UNBURNED = cfg;
})(window);
