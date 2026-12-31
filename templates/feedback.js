let noticeTimer;
function notifyUser(message) {
  const notice = document.getElementById("feedback");
  clearTimeout(noticeTimer);
  notice.hidden = false;
  notice.textContent = message;
  noticeTimer = setTimeout(() => {
    notice.hidden = true;
  }, 5200);
}

function showBusy(button, busy) {
  if (!button) return;
  if (busy) button.setAttribute("aria-busy", "true");
  else button.removeAttribute("aria-busy");
}

// Keep the response visible after a quick tap or keyboard activation.
document.addEventListener(
  "click",
  (event) => {
    const control = event.target.closest("button, summary, .action, header a");
    if (!control || control.disabled) return;
    control.animate(
      [{ filter: "brightness(1.65)" }, { filter: "brightness(1)" }],
      { duration: 260, easing: "ease-out" },
    );
  },
  true,
);

// Native form submits must keep the clicked button's name and value.
document.addEventListener("submit", (event) => {
  if (event.defaultPrevented) return;
  const form = event.target;
  if (form.hasAttribute("data-submitting")) {
    event.preventDefault();
    return;
  }
  form.setAttribute("data-submitting", "");
  showBusy(event.submitter, true);
});
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  document.getElementById("feedback").hidden = true;
  for (const form of document.querySelectorAll("form[data-submitting]")) {
    form.removeAttribute("data-submitting");
    showBusy(form.querySelector("[aria-busy]"), false);
  }
});
