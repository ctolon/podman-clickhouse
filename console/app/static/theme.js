// Runs before the page is drawn, so that it does not flash in the wrong colours.
"use strict";
document.documentElement.dataset.js = "";
try { const t = localStorage.getItem("console-theme"); if (t === "light" || t === "dark") document.documentElement.dataset.theme = t; } catch { /* storage is blocked */ }
