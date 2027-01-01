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
  const profile = form.elements.profile;
  const guide = form.elements.guide_source;
  const guideHint = form.querySelector("[data-guide-hint]");
  const sync = form.querySelector("#sync-guide");
  if (sync) {
    const result = form.querySelector("#sync-result");
    form.addEventListener("input", () => {
      sync.hidden = result.hidden = true;
    });
    sync.onclick = async () => {
      sync.disabled = true;
      result.dataset.state = "busy";
      result.textContent = "Syncing the TV guide with Silo…";
      try {
        const data = new FormData();
        data.set("csrf", form.elements.csrf.value);
        const response = await fetch("./silo-guide/sync", {method: "POST", body: data});
        if (response.status !== 202) throw Error();
        await followBuild();
      } catch {
        result.dataset.state = "error";
        result.textContent = "Couldn’t sync. Check that Replay has a current guide and reload the page.";
      } finally {
        sync.disabled = false;
      }
    };
  }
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
    form.elements[field]?.addEventListener("input", () => {
      cancel();
      if (profile) {
        if (field === "url") guide.replaceChildren(new Option("Off", ""));
        guideHint.textContent = "Test the connection to find Silo’s XMLTV guides.";
        profile.replaceChildren(new Option("", ""));
        profile.closest("label").hidden = true;
      }
    });
  profile?.addEventListener("change", cancel);
  const reveal = form.querySelector("[data-reveal]");
  if (reveal) {
    const input = form.elements.url;
    const mask = (hidden) => {
      input.type = hidden ? "password" : "text";
      reveal.textContent = hidden ? "Show" : "Hide";
    };
    input.addEventListener("input", () => {
      if (reveal.hidden && /[?%=]|[a-f0-9]{16,}|[a-z0-9]{24,}/i.test(input.value)) {
        reveal.hidden = false;
        mask(true);
      }
    });
    reveal.onclick = async () => {
      if (input.type === "text") return mask(true);
      if (!input.value) {
        reveal.disabled = true;
        try {
          const data = new FormData(form);
          data.set("action", "reveal");
          const response = await fetch("./providers", {method: "POST", body: data});
          if (!response.ok) throw Error();
          const result = await response.json();
          if (input.value) return;
          input.value = result.url;
        } catch {
          message("error", "Could not load the saved address. Reload and try again.");
          return;
        } finally {
          reveal.disabled = false;
        }
      }
      mask(false);
    };
  }
  async function submit(action, auto = false, confirmed = []) {
    const testing = action === "test";
    pending?.abort();
    const controller = new AbortController();
    if (testing) pending = controller;
    const data = new FormData(form);
    if (auto) data.delete("key");
    data.set("action", action);
    for (const id of confirmed) data.append("confirm_missing", id);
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
      if (profile && result.silo_profiles) {
        const choices = result.silo_profiles.map(p => new Option(p.name, p.id));
        profile.replaceChildren(new Option("Choose a profile…", ""), ...choices);
        profile.value = result.selected_profile;
        profile.closest("label").hidden = choices.length === 1 && !!profile.value;
      }
      if (guide && result.guides) {
        const selected = guide.value;
        const options = result.guides.map(g => new Option(g.name, g.id));
        if (selected && !result.guides.some(g => g.id === selected))
          options.push(new Option("Saved guide unavailable", selected));
        guide.replaceChildren(new Option("Off", ""), ...options);
        guide.value = selected;
        guideHint.textContent = result.guide_warning || (result.guides.length
          ? "Choose the XMLTV source for Replay’s guide.xml. Replay refreshes it after publishing a schedule."
          : "Add and enable Replay’s XMLTV source in Silo to sync listings.");
      }
      if (!response.ok) {
        if (auto && !profile) throw Error();
        if (result.missing?.length && action === "save") {
          message("warning", result.message);
          if (confirm(result.message + "\n\nSave anyway? Your selections will be kept. Replace missing channels in Settings before cleanup can resume.")) {
            await submit(action, false, result.missing);
          }
          return;
        }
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
      message(result.warning ? "warning" : "success", auto && !profile ? savedMessage : result.message);
    } catch {
      if (controller.signal.aborted) return;
      cancel();
      message(
        "error",
        auto && !profile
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
    if (action === "remove") {
      const title = form.closest("section").querySelector("h2").textContent;
      if (!confirm(`Delete the ${title} connection and its saved settings? This cannot be undone.`)) return;
    }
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
