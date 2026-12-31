function populate(form, result) {
  let missing = false;
  for (const [field, choices] of [
    ["root", result.roots.map((path) => [path, path])],
    ["quality", result.profiles.map((p) => [p.name, String(p.id)])],
  ]) {
    const select = form.elements[field],
      previous = select.value;
    select.replaceChildren(
      new Option("Select…", ""),
      ...choices.map(([label, value]) => new Option(label, value)),
    );
    if (choices.some(([, value]) => value === previous))
      select.value = previous;
    else missing = true;
  }
  return missing;
}

for (const form of document.querySelectorAll(".setting form")) {
  const status = form.querySelector("output");
  const saved =
    new URLSearchParams(location.search).get("saved") ===
    form.elements.provider.value;
  const savedMessage = saved ? "Settings updated. Guide refresh queued." : "";
  let pending;
  function message(state, text) {
    status.dataset.state = state;
    status.textContent = text;
  }
  function cancel() {
    pending?.abort();
    pending = null;
    const select = form.elements.quality;
    if (select?.options[0].text === "Loading…")
      select.options[0].text = "Profile " + select.options[0].value;
    message("", "");
  }
  for (const field of ["url", "key"])
    form.elements[field]?.addEventListener("input", cancel);
  async function submit(action, auto = false) {
    const testing = action === "test";
    pending?.abort();
    const controller = new AbortController();
    if (testing) pending = controller;
    const data = new FormData(form);
    if (auto) data.delete("key");
    data.set("action", action);
    const buttons = form.querySelectorAll("button");
    if (!auto) {
      showBusy(form.querySelector('button[value="' + action + '"]'), true);
      message(
        "busy",
        testing
          ? "Testing connection…"
          : action === "remove"
            ? "Removing connection…"
            : "Saving…",
      );
      buttons.forEach((b) => (b.disabled = true));
    }
    try {
      const response = await fetch("./providers", {
        method: "POST",
        body: data,
        signal: controller.signal,
      });
      if (response.status === 403 && !auto) {
        message("error", "Session expired. Reload Replay and sign in again.");
        return;
      }
      const result = await response.json();
      if (controller.signal.aborted) return;
      if (!response.ok) {
        if (auto) throw Error();
        message("error", result.message);
        return;
      }
      if (!testing) {
        const name = data.get("provider");
        location.replace("./providers?saved=" + name + "#" + name);
        return;
      }
      if (result.roots && populate(form, result)) {
        message(
          "error",
          "Select an available root folder and quality profile before saving.",
        );
        return;
      }
      message("success", auto ? savedMessage : result.message);
    } catch {
      if (controller.signal.aborted) return;
      cancel();
      message(
        "error",
        auto
          ? "Couldn’t refresh provider options. Showing saved values. Test the connection to retry."
          : "Could not reach Replay. Reload and try again.",
      );
    } finally {
      if (pending === controller) pending = null;
      if (!auto)
        buttons.forEach((b) => {
          b.disabled = false;
          showBusy(b, false);
        });
    }
  }
  form.onsubmit = (event) => {
    event.preventDefault();
    const action = event.submitter?.value || "test";
    if (
      action === "remove" &&
      !confirm(
        form.querySelector(".remove-connection p").textContent +
          "\n\nRemove saved connection?",
      )
    )
      return;
    submit(action);
  };
  message("success", savedMessage);
  if (saved) {
    const url = new URL(location.href);
    url.searchParams.delete("saved");
    history.replaceState(null, "", url);
    notifyUser(
      form.closest("section").querySelector("h2").textContent +
        " settings updated. Guide refresh queued.",
    );
  }
  if (form.hasAttribute("data-discover")) submit("test", true);
}
