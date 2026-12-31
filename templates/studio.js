const $ = (id) => document.getElementById(id);
let secret = "",
  state = {},
  folders = [],
  stations = {},
  current = "",
  playlist = [],
  clips = false,
  browse = [],
  busy = false;
const tell = (text) => ($("message").textContent = text);
const rules = {
  ident: "Station ID + up next",
  clips: "Filler clips",
  off: "Off-air card",
};
function options(select) {
  for (const [key, label] of Object.entries(rules))
    select.add(new Option(label, key));
}
options($("fill"));
function button(label, action, cls = "") {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = label;
  b.onclick = action;
  b.className = cls;
  return b;
}
function line(box, label, actions, note) {
  const row = document.createElement("div"),
    title = document.createElement("div");
  title.textContent = label;
  title.className = "grow";
  row.className = "line";
  if (note) {
    const hint = document.createElement("small");
    hint.textContent = note;
    title.append(hint);
  }
  row.append(title, ...actions);
  box.append(row);
}
async function api(action, body = {}) {
  const r = await fetch("./studio", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Rewind-Key": secret },
    body: JSON.stringify({ action, version: state.version || 0, ...body }),
  });
  if (!r.ok)
    throw Error(
      {
        403: "Check your management key.",
        409: "Settings changed elsewhere. Reload before editing.",
      }[r.status] ||
        "Could not save or read this selection. Check the files and settings.",
    );
  return r.json();
}
async function run(fn) {
  if (busy) return;
  busy = true;
  $("editor").inert = true;
  tell("Working…");
  try {
    tell((await fn()) || "");
  } catch (e) {
    tell(e.message);
  } finally {
    busy = false;
    $("editor").inert = false;
  }
}
function sidebar() {
  const box = $("channels");
  box.replaceChildren();
  for (const [key, c] of Object.entries(state.channels || {}))
    box.append(
      button(
        c.name + (c.enabled ? "" : " · Draft"),
        () => edit(key),
        "wide" + (key === current ? " selected" : ""),
      ),
    );
  if (!box.children.length) box.textContent = "No custom channels yet.";
}
function edit(key = "", isClips = false) {
  const c = state.channels?.[key];
  current = key;
  clips = isClips;
  tell("");
  sidebar();
  $("edit").hidden = false;
  $("guide").hidden = true;
  $("options").hidden = clips;
  $("clipInfo").hidden = !clips;
  $("heading").textContent = c ? "Edit channel" : "New channel";
  $("delete").hidden = !c;
  $("name").value = c?.name || "";
  $("enabled").checked = c?.enabled ?? true;
  $("order").value = c?.shuffle ? "shuffle" : "order";
  $("gap").value = c?.gap || 0;
  $("fill").value = state.fill?.[key] || "ident";
  $("save").textContent = clips ? "Save filler list" : "Save channel";
  $("search").value = "";
  playlist = clips
    ? (state.clips || []).map((ref) => ({ ref, title: ref.split("/").pop() }))
    : [...(c?.items || [])];
  titles();
  draw();
}
function titles() {
  $("filters").hidden = clips;
  $("pick").hidden = true;
  const box = $("results");
  box.replaceChildren();
  const matches = folders.filter(
    (f) =>
      f.group === (clips ? "Filler" : $("kind").value) &&
      f.name.toLowerCase().includes($("search").value.toLowerCase()),
  );
  for (const f of matches.slice(0, 100))
    box.append(
      button(
        f.name,
        () =>
          run(async () => {
            browse = (await api("browse", { ref: f.ref })).items;
            $("filters").hidden = true;
            $("pick").hidden = false;
            box.replaceChildren();
            for (const i of browse)
              line(
                box,
                caption(i),
                [button("+ Add", () => add([i]))],
                i.ref.split("/").pop(),
              );
            if (!browse.length) box.textContent = "No supported videos found.";
          }),
        "wide",
      ),
    );
  if (!matches.length)
    box.textContent = clips
      ? "No clips mounted. Station IDs are available."
      : "No matching titles.";
  if (matches.length > 100)
    box.append("Showing 100 results. Narrow your search.");
}
function caption(i) {
  return (
    i.title +
    (i.episode
      ? " · S" + i.season + " E" + i.episode
      : i.year
        ? " · " + i.year
        : "")
  );
}
function add(items) {
  for (const item of items)
    if (!playlist.some((x) => x.ref === item.ref)) {
      if (playlist.length >= (clips ? 40 : 500)) {
        tell("Playlist limit reached.");
        break;
      }
      playlist.push(item);
    }
  draw();
}
function draw() {
  const box = $("queue");
  box.replaceChildren();
  playlist.forEach((i, n) => {
    function move(step) {
      const j = n + step;
      if (j < 0 || j >= playlist.length) return;
      [playlist[n], playlist[j]] = [playlist[j], playlist[n]];
      draw();
    }
    line(
      box,
      n + 1 + ". " + caption(i),
      [
        button("↑", () => move(-1)),
        button("↓", () => move(1)),
        button("×", () => {
          playlist.splice(n, 1);
          draw();
        }),
      ],
      i.seconds ? Math.ceil(i.seconds / 60) + " min" : "",
    );
  });
  if (!playlist.length) box.textContent = "Add items from the library.";
  const sec = playlist.reduce(
    (n, i) => n + (i.seconds || 0) + (clips ? 0 : Number($("gap").value)),
    0,
  );
  $("runtime").textContent =
    playlist.length +
    (playlist.length===1?" item":" items") +
    (playlist.length && playlist.every((i) => i.seconds)
      ? " · " + Math.ceil(sec / 60) + " min"
      : "");
}
$("save").onclick = () =>
  run(async () => {
    const name = $("name").value.trim();
    if (!clips && (!name || !playlist.length))
      throw Error("Enter a channel name and choose at least one programme.");
    const refs = playlist.map((i) => i.ref);
    for (let n = 0; n < playlist.length; n++) {
      if (playlist[n].seconds) continue;
      tell(
        "Checking runtime " +
          (n + 1) +
          " of " +
          playlist.length +
          " · " +
          caption(playlist[n]),
      );
      const measured = await api("probe", { ref: refs[n] });
      if (!clips && measured.seconds < 60)
        throw Error("Remove short clip: " + caption(measured));
      playlist[n] = measured;
    }
    const r = await api(clips ? "clips" : "save", {
      key: current,
      name,
      refs,
      fill: $("fill").value,
      enabled: $("enabled").checked,
      shuffle: $("order").value === "shuffle",
      gap: $("gap").value,
    });
    state = r.settings;
    edit(r.key, clips);
    return clips
      ? "Filler list saved."
      : $("enabled").checked
        ? "Channel published. Refresh the playlist and guide in Silo."
        : "Draft saved.";
  });
$("delete").onclick = () => {
  if (
    confirm(
      "Remove this channel and its schedule? Library files will stay intact.",
    )
  )
    run(async () => {
      state = (await api("delete", { key: current })).settings;
      edit();
      return "Channel removed.";
    });
};
$("breaks").onclick = () => {
  $("guide").hidden = false;
  $("edit").hidden = true;
  current = "";
  sidebar();
  tell("");
  const box = $("stations");
  box.replaceChildren();
  for (const [key, name] of Object.entries(stations)) {
    const select = document.createElement("select");
    options(select);
    select.value = state.fill?.[key] || "off";
    line(box, name, [
      select,
      button("Save", () =>
        run(async () => {
          state = (await api("fill", { key, fill: select.value })).settings;
          return name + " updated.";
        }),
      ),
    ]);
  }
};
$("unlock").onsubmit = (e) => {
  e.preventDefault();
  secret = $("password").value;
  $("password").value = "";
  run(async () => {
    const r = await api("list");
    state = r.settings;
    folders = r.folders;
    stations = r.stations;
    $("unlock").hidden = true;
    $("lock").hidden = false;
    $("editor").hidden = false;
    edit(Object.keys(state.channels || {})[0] || "");
    if (location.hash === "#filler") $("breaks").onclick();
  });
};
$("lock").onclick = () => location.reload();
$("new").onclick = () => edit();
$("clips").onclick = () => edit("", true);
$("search").oninput = titles;
$("kind").onchange = titles;
$("return").onclick = titles;
$("all").onclick = () => add(browse);
$("gap").onchange = draw;
