// Show server errors from HTMX requests in the page instead of failing silently.
document.addEventListener("htmx:responseError", function (event) {
  var target = document.getElementById("error");
  if (!target) return;
  var text = event.detail.xhr.responseText || "Something went wrong.";
  try { text = JSON.parse(text).detail || text; } catch (e) { /* plain text */ }
  target.textContent = text;
  target.hidden = false;
});
document.addEventListener("htmx:beforeRequest", function () {
  var target = document.getElementById("error");
  if (target) target.hidden = true;
});
// Clear and refocus the chat box after a question is sent.
document.addEventListener("htmx:afterRequest", function (event) {
  var form = event.target;
  if (form && form.matches && form.matches("form[data-reset]") && event.detail.successful) {
    form.reset();
    var box = form.querySelector("textarea, input[type=text]");
    if (box) box.focus();
    var log = document.getElementById("transcript");
    if (log) log.lastElementChild && log.lastElementChild.scrollIntoView({ block: "start" });
  }
});

// Evidence drawer: any [data-open] button opens the <dialog> it names. Delegated, so it
// works for answers HTMX adds later. Clicking the dimmed backdrop closes the drawer.
document.addEventListener("click", function (event) {
  var opener = event.target.closest && event.target.closest("[data-open]");
  if (opener) {
    var dialog = document.getElementById(opener.getAttribute("data-open"));
    if (dialog && dialog.showModal) dialog.showModal();
    return;
  }
  var d = event.target;
  if (d.tagName === "DIALOG" && d.open) {
    var r = d.getBoundingClientRect();
    var inside = event.clientX >= r.left && event.clientX <= r.right &&
                 event.clientY >= r.top && event.clientY <= r.bottom;
    if (!inside) d.close();
  }
});
// The load line rises once on load (SMIL). Reduced-motion visitors see it settled.
document.addEventListener("DOMContentLoaded", function () {
  if (!window.matchMedia || !window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  document.querySelectorAll("svg.loadline-svg").forEach(function (svg) {
    if (svg.setCurrentTime) svg.setCurrentTime(10);
  });
});
