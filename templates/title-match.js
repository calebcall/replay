function matchTitle(form, key, title, provider) {
  const panel = form.querySelector(".title-match");
  const status = panel.querySelector(".match-note");
  const search = panel.querySelector(".match-search");
  const term = search.querySelector("input");
  const options = panel.querySelector(".match-options");
  const select = options.querySelector("select");
  const find = search.querySelector("button");
  const choose = options.querySelector("button");
  const send = form.querySelector(".send-request");
  const id = form.elements.provider_id;
  const name = provider === "sonarr" ? "Sonarr" : "Radarr";
  const label = (c) => [c.title, c.year, c.network].filter(Boolean).join(" · ");
  const scope = Symbol();
  form.matchScope = scope;
  term.value = title;
  id.value = "";
  send.disabled = true;
  options.hidden = true;
  search.hidden = false;
  async function load(params = {}, button = find) {
    status.textContent = params.choice
      ? "Saving match…"
      : "Searching " + name + "…";
    find.disabled = choose.disabled = send.disabled = true;
    showBusy(button, true);
    try {
      const response = await fetch("./match", {
        method: "POST",
        body: new URLSearchParams({
          csrf: form.elements.csrf.value,
          key,
          ...params,
        }),
      });
      const data = await response.json();
      if (form.matchScope !== scope) return;
      if (!response.ok) throw Error(data.message);
      const saved = data.match;
      id.value = saved?.id || "";
      search.hidden = !!data.approved;
      const choices = data.choices;
      select.replaceChildren(
        new Option("Choose a title…", ""),
        ...choices.map((c) => new Option(label(c), c.id)),
      );
      options.hidden =
        !choices.length ||
        data.approved ||
        (saved &&
          (!("term" in params) ||
            (choices.length === 1 && choices[0].id === saved.id)));
      const note = saved
        ? (data.approved ? "Approved · " : "Matched · ") + label(saved)
        : "";
      status.textContent =
        options.hidden && !choices.length && !params.choice && !data.approved
          ? (note ? note + " · " : "") + "No results. Try another title."
          : note || "Select the correct title and save the match.";
      choose.disabled = true;
      const row = form.closest(".line");
      if (row && saved) {
        row.querySelector("em").textContent =
          name + " · " + (data.approved ? "Approved" : "Matched");
        row.querySelector("summary").textContent = "Request once";
      }
      if (params.choice) notifyUser("Match saved for " + title + ".");
    } catch (error) {
      if (form.matchScope === scope)
        status.textContent = error.message || "Lookup failed. Try again.";
    } finally {
      if (form.matchScope === scope) {
        showBusy(find, false);
        showBusy(choose, false);
        find.disabled = false;
        choose.disabled = !select.value;
        send.disabled = !id.value || (!options.hidden && !!select.value);
      }
    }
  }
  find.onclick = () => load({ term: term.value });
  term.onkeydown = (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      find.click();
    }
  };
  select.onchange = () => {
    choose.disabled = !select.value;
    send.disabled = !!select.value || !id.value;
  };
  choose.onclick = () => load({ choice: select.value }, choose);
  load();
}
document.querySelectorAll("details[data-match]").forEach((details) => {
  details.ontoggle = () => {
    if (details.open)
      matchTitle(
        details.querySelector("form"),
        details.dataset.match,
        details.dataset.title,
        details.dataset.provider,
      );
  };
});
