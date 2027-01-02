const $ = (id) => document.getElementById(id),
  blocks = [...document.querySelectorAll(".block")];
const clock = (t) =>
  new Date(t * 1000).toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
  });
const day = (t) =>
  new Date(t * 1000).toLocaleDateString([], {
    weekday: "long",
    month: "long",
    day: "numeric",
  });
const unit = 1800,
  origin = Math.floor(serverNow / unit) * unit;
const limit = blocks.reduce(
  (end, b) => Math.max(end, +b.dataset.end),
  origin + unit * 4,
);
const count = Math.ceil((limit - origin) / unit),
  root = document.documentElement;
const cursor = () => Date.now() / 1000;
const px = () => parseFloat(getComputedStyle(root).getPropertyValue("--tick"));
root.style.setProperty("--length", "calc(var(--tick) * " + count + ")");
document
  .querySelectorAll("time")
  .forEach((t) => (t.textContent = clock(t.dataset.t)));
$("zone").textContent = new Intl.DateTimeFormat([], { timeZoneName: "short" })
  .formatToParts(new Date())
  .find((part) => part.type === "timeZoneName").value;
const days = new Map();
for (let n = 0; n < count; n++) {
  const t = origin + n * unit,
    label = document.createElement("span");
  const midnight = n && !days.has(day(t));
  label.textContent = midnight
    ? new Date(t * 1000).toLocaleDateString([], {
        month: "short",
        day: "numeric",
      })
    : clock(t);
  if (midnight) label.className = "midnight";
  label.dataset.index = n;
  $("ticks").append(label);
  if (!days.has(day(t))) {
    days.set(day(t), n);
    $("day").add(new Option(day(t), n));
  }
}
const viewport = $("scroll");
function position() {
  if (viewport.hidden) return;
  const station = document.querySelector(".axis .label").offsetWidth;
  const scale = px(),
    left = viewport.scrollLeft,
    width = viewport.clientWidth - station;
  const x = ((cursor() - origin) / unit) * scale;
  const center = Math.max(left + 48, Math.min(x, left + width - 48));
  const outside = x < left || x > left + width;
  $("needle").style.left = station + x + "px";
  $("clock").style.left = center + "px";
  $("clock").hidden = $("needle").hidden = outside;
  $("now").setAttribute("aria-pressed", String(!outside));
  $("back").disabled = left <= 0;
  $("next").disabled = left + viewport.clientWidth >= viewport.scrollWidth - 1;
  $("day").value = days.get(day(origin + Math.floor(left / scale) * unit));
  for (const tick of $("ticks").querySelectorAll("span")) {
    const offset = Number(tick.dataset.index) * scale;
    if (offset < left - scale || offset > left + width) continue;
    tick.style.visibility =
      !outside && offset + 10 < center + 44 && offset + 68 > center - 44
        ? "hidden"
        : "";
  }
}
function refreshTime() {
  const now = cursor();
  $("clock").textContent = "Now " + clock(now);
  $("date").textContent = day(now) + " · " + clock(now);
  for (const b of blocks) {
    const { start, end } = b.dataset;
    const live = start <= now && now < end;
    b.classList.toggle("live", live);
    b.classList.toggle("past", end <= now);
    if (live)
      b.style.setProperty(
        "--progress",
        (100 * (now - Math.max(start, origin))) /
          (end - Math.max(start, origin)) +
          "%",
      );
  }
  const today = new Date(now * 1000);
  for (const [id, hour] of [
    ["soon", today.getHours() + 1],
    ["later", today.getHours() + 3],
    ["tomorrow", 24],
  ]) {
    const target = new Date(today);
    target.setHours(hour, 0, 0, 0);
    const t = target.getTime() / 1000;
    $(id).hidden = (id !== "tomorrow" && hour >= 24) || t >= limit;
    if (id !== "tomorrow") $(id).textContent = clock(t);
    $(id).onclick = () => jump((t - origin) / unit);
  }
  position();
}
function availabilityLabel(d) {
  if (d.state === "bonus") return "Bonus";
  return d.preview ? "Exact match" : "Missing";
}
for (const b of blocks) {
  const d = b.dataset,
    left = Math.max(0, (d.start - origin) / unit),
    width = (d.end - origin) / unit - left;
  b.style.left = "calc(var(--tick) * " + left + " + 1px)";
  b.style.width = "max(2px, calc(var(--tick) * " + width + " - 2px))";
  b.title =
    clock(d.start) + " – " + clock(d.end) + " · " + d.title + " " + d.number;
  const range = b.querySelector(".range");
  if (range) range.textContent = clock(d.start) + " – " + clock(d.end);
  b.title +=
    " · " +
    (d.alt ? "Playing instead: " + d.alt : availabilityLabel(d));
  b.onclick = () => openDetail(b);
}
function stationOf(b) {
  return b.closest(".channel").querySelector(".station");
}
const channels = [...document.querySelectorAll(".channel")];
let favoritesOnly = false;
function showChannels(only) {
  favoritesOnly = only;
  let total = 0,
    selected = 0;
  for (const row of channels) {
    const favorite =
      row.querySelector(".favorite").getAttribute("aria-pressed") === "true";
    if (favorite) selected++;
    row.hidden = only && !favorite;
    if (!row.hidden) total++;
  }
  $("favCount").textContent = selected;
  $("channelCount").textContent = total;
  $("all").setAttribute("aria-pressed", String(!only));
  $("favorites").setAttribute("aria-pressed", String(only));
  $("emptyFavorites").hidden = !only || total > 0;
  filter();
}
async function savePreference(button, field, channel = "") {
  const value = button.getAttribute("aria-pressed") !== "true";
  showBusy(button, true);
  button.disabled = true;
  try {
    const response = await fetch("./preferences", {
      method: "POST",
      body: new URLSearchParams({ csrf, field, channel, value }),
    });
    if (response.status !== 204) throw Error();
    $("prefError").hidden = true;
    button.setAttribute("aria-pressed", String(value));
    if (field === "compact") viewport.classList.toggle("compact", value);
    else showChannels(favoritesOnly);
  } catch {
    $("prefError").hidden = false;
  } finally {
    showBusy(button, false);
    button.disabled = false;
  }
}
for (const row of channels) {
  const button = row.querySelector(".favorite");
  button.onclick = () =>
    savePreference(button, "favorite", stationOf(button).dataset.id);
}
$("all").onclick = () => showChannels(false);
$("favorites").onclick = () => showChannels(true);
$("kind").onchange = filter;
showChannels(false);
function filter() {
  const term = $("search").value.trim().toLowerCase(),
    state = $("filter").value;
  const kind = $("kind").value;
  const active = !!(term || state || kind),
    results = $("matches");
  results.replaceChildren();
  results.hidden = !active;
  $("scroll").hidden = active;
  if (!active) {
    position();
    return;
  }
  for (const b of blocks
    .filter((b) => {
      const d = b.dataset;
      return (
        !b.closest(".channel").hidden &&
        (!kind || d.kind === kind) &&
        (!state || d.state === state) &&
        [d.title, d.number, d.subtitle, d.alt, stationOf(b).dataset.name]
          .join(" ")
          .toLowerCase()
          .includes(term) &&
        d.end > cursor()
      );
    })
    .sort((a, b) => a.dataset.start - b.dataset.start)) {
    const el = document.createElement("button"),
      info = document.createElement("small");
    const d = b.dataset;
    el.textContent = d.alt || d.title + " " + d.number;
    info.textContent = [
      stationOf(b).dataset.name,
      day(b.dataset.start),
      clock(b.dataset.start),
      d.alt
        ? "Substitute for " + d.title + " " + d.number
        : availabilityLabel(d),
    ].join(" · ");
    el.append(info);
    el.onclick = b.onclick;
    results.append(el);
  }
  if (!results.children.length) results.textContent = "No matching listings.";
}
function jump(n) {
  $("search").value = "";
  $("filter").value = "";
  $("kind").value = "";
  filter();
  $("scroll").scrollLeft = n * px();
  position();
}
$("search").oninput = filter;
$("filter").onchange = filter;
$("now").onclick = () => jump(Math.floor((cursor() - origin) / unit));
$("day").onchange = () => jump(+$("day").value);
$("back").onclick = () => jump($("scroll").scrollLeft / px() - 2);
$("next").onclick = () => jump($("scroll").scrollLeft / px() + 2);
$("scroll").onscroll = position;
new ResizeObserver(position).observe(viewport);
$("compact").onclick = () => savePreference($("compact"), "compact");
viewport.onkeydown = (event) => {
  const b = event.target;
  if (!b.matches(".block")) return;
  let next;
  switch (event.key) {
    case "ArrowRight":
      next = b.nextElementSibling;
      break;
    case "ArrowLeft":
      next = b.previousElementSibling;
      break;
    case "ArrowUp":
    case "ArrowDown": {
      const row = b.closest(".channel");
      let other =
        event.key === "ArrowUp"
          ? row.previousElementSibling
          : row.nextElementSibling;
      while (other?.hidden)
        other =
          event.key === "ArrowUp"
            ? other.previousElementSibling
            : other.nextElementSibling;
      const at = Math.max(
        +b.dataset.start,
        origin + (viewport.scrollLeft / px()) * unit,
      );
      next = [...(other?.querySelectorAll(".block") || [])].find(
        (el) => el.dataset.end > at,
      );
      break;
    }
    default:
      return;
  }
  event.preventDefault();
  if (next) {
    next.focus({ preventScroll: true });
    next.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
};
refreshTime();
setInterval(refreshTime, 15000);
function connect() {
  if (location.hash === "#connect") {
    $("links").showModal();
    history.replaceState(null, "", location.pathname + location.search);
  }
}
window.addEventListener("hashchange", connect);
connect();
const video = document.querySelector("video");
function previewBusy(busy) {
  showBusy($("watch"), busy);
  $("watch").disabled = busy;
}
video.onplaying = video.onerror = () => previewBusy(false);
function resetPreview() {
  previewBusy(false);
  video.pause();
  video.removeAttribute("src");
  video.load();
  video.hidden = true;
  document.querySelector(".selected")?.classList.remove("selected");
}
function openDetail(b) {
  resetPreview();
  b.classList.add("selected");
  const station = stationOf(b).dataset,
    d = b.dataset,
    channel = b.classList.contains("station");
  $("when").textContent = channel
    ? "Channel settings"
    : station.name +
      " · " +
      day(d.start) +
      " · " +
      clock(d.start) +
      " – " +
      clock(d.end);
  $("title").textContent = channel
    ? station.name
    : (d.alt ? "Scheduled · " : "") + d.title + " " + d.number;
  $("description").textContent = channel
    ? station.id
    : [d.subtitle, d.info].filter(Boolean).join(" · ");
  $("availability").textContent = channel
    ? "Playback rule: " +
      {
        off: "No substitute",
        series: "Same series",
        smart: "Smart · same show, then similar programming",
        channel: "Same series, then channel reruns",
      }[station.rule]
    : d.alt
      ? "Playing instead: " + d.alt + (d.why ? " · " + d.why : "")
      : d.state === "bonus"
        ? "Bonus · Extra programming from your library"
        : d.preview
          ? "Available in your library"
          : "Off air · " + d.reason;
  const filler = {
    ident: "Station ID",
    off: "Off-air card",
    clips: "Filler clips",
  }[station.fill];
  if (channel) $("availability").textContent += " · " + filler;
  else if (!d.preview)
    $("availability").textContent = filler + " · " + d.reason;
  $("policy").elements.branding.value = station.branding;
  $("policy").elements.fill.value = station.fill;
  $("live").href = station.live;
  $("watch").hidden = !d.preview;
  $("watch").onclick = () => {
    previewBusy(true);
    video.hidden = false;
    video.src = d.preview;
    video.play().catch(() => {
      if (video.getAttribute("src") !== d.preview) return;
      previewBusy(false);
      if (video.hasAttribute("src"))
        $("availability").textContent = "Preview unavailable. Try again later.";
    });
  };
  $("once").hidden = !d.key || d.end <= cursor();
  $("once").elements.once.value = d.key || "";
  const seasonRequest = (d.provider === "seerr" || d.wholeSeason === "1") && Number(d.season) > 0;
  $("identifier").textContent =
    d.provider === "sonarr"
      ? "TVDB series ID"
      : seasonRequest
        ? "TMDB series ID"
        : "TMDB movie ID";
  const arr = ["sonarr", "radarr"].includes(d.provider);
  $("once").matchScope = null;
  $("once").querySelector(".title-match").hidden = !arr;
  $("identifier").hidden = arr;
  $("pid").type = arr ? "hidden" : "number";
  $("once").querySelector(".send-request").disabled = false;
  $("once").querySelector(".send-request").textContent = seasonRequest
    ? "Request entire season " + d.season + (arr ? " via Sonarr" : " via Seerr")
    : d.provider === "seerr"
      ? "Request movie via Seerr"
      : "Request once";
  $("pid").value = d.id || "";
  if (arr && !$("once").hidden)
    matchTitle($("once"), d.key, d.title, d.provider);
  $("policy").hidden = !channel || !editable;
  $("policy").elements.alternate.value = station.id;
  $("policy").elements.mode.value = station.rule;
  const detail = $("detail");
  if (!detail.open) {
    if (matchMedia("(min-width: 1280px)").matches) detail.show();
    else detail.showModal();
  }
  detail.scrollTop = 0;
  if (!detail.matches(":modal") && !viewport.hidden)
    b.scrollIntoView({ block: "nearest", inline: "nearest" });
}
document
  .querySelectorAll(".station")
  .forEach((b) => (b.onclick = () => openDetail(b)));
document
  .querySelectorAll(".close")
  .forEach((b) => (b.onclick = () => b.closest("dialog").close()));
$("detail").onclose = resetPreview;
document.addEventListener("keydown", (event) => {
  if (
    event.key === "Escape" &&
    $("detail").open &&
    !document.querySelector(":modal")
  )
    $("detail").close();
});
matchMedia("(min-width: 1280px)").onchange = () => $("detail").close();
