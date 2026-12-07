// PC Remote: phone page translations. The server fills in TABLES from lang/phone.json.
// Texts are looked up by their English wording; anything untranslated shows in English.
"use strict";
const I18N = (() => {
  const TABLES = /*TABLES*/{};
  const LANGS = { en: "English", de: "Deutsch", fr: "Français", es: "Español", nl: "Nederlands",
                  ru: "Русский", uk: "Українська" };
  const chosen = localStorage.getItem("pcremote_lang") || "";
  const fromPhone = () => {
    for (const l of navigator.languages || [navigator.language || "en"]) {
      const code = String(l).slice(0, 2).toLowerCase();
      if (LANGS[code]) return code;
    }
    return "en";
  };
  const lang = LANGS[chosen] ? chosen : fromPhone();
  const table = TABLES[lang] || {};
  document.documentElement.lang = lang;

  const fill = (s, args) => (args ? s.replace(/\{(\w+)\}/g, (m, k) => (k in args ? args[k] : m)) : s);
  function plural(n) {
    n = Math.abs(n);
    if (lang === "ru" || lang === "uk") {
      if (n % 10 === 1 && n % 100 !== 11) return 0;
      if (n % 10 >= 2 && n % 10 <= 4 && !(n % 100 >= 12 && n % 100 <= 14)) return 1;
      return 2;
    }
    if (lang === "fr") return n <= 1 ? 0 : 1;
    return n === 1 ? 0 : 1;
  }
  function _(text, args) {
    const t = table[text];
    return fill(typeof t === "string" && t ? t : text, args);
  }
  function _n(singular, pluralText, n, args) {
    const forms = table[singular];
    const s = Array.isArray(forms) && forms.length ? forms[Math.min(plural(n), forms.length - 1)]
                                                   : (n === 1 ? singular : pluralText);
    return fill(s, { n, ...args });
  }
  // A refusal from the PC: {error: English, msg: template, args}
  const err = (j, fallback) => (j && j.msg ? _(j.msg, j.args) : (j && j.error) || fallback || "");

  // Static texts: <b data-i18n>English</b>, data-i18n-ph (placeholder), data-i18n-label (aria-label)
  function apply(root = document) {
    root.querySelectorAll("[data-i18n]").forEach((el) => { el.textContent = _(el.textContent.trim()); });
    root.querySelectorAll("[data-i18n-ph]").forEach((el) => { el.placeholder = _(el.placeholder); });
    root.querySelectorAll("[data-i18n-label]").forEach((el) => el.setAttribute("aria-label", _(el.getAttribute("aria-label"))));
  }
  function choose(code) {
    if (code) localStorage.setItem("pcremote_lang", code); else localStorage.removeItem("pcremote_lang");
    location.reload();
  }
  return { lang, chosen, LANGS, _, _n, err, apply, choose };
})();
const _ = I18N._, _n = I18N._n;
