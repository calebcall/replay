const $ = (id) => document.getElementById(id),
  blocks = [...document.querySelectorAll(".block")];
const clock = (t) =>
  new Date(t * 1000).toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
  });
const day = (t) =>
  new Date(t * 1000).toLocaleDateString([], {
    weekday: "short",
    month: "short",
    day: "numeric",
  });
const unit = demo ? 60 : 1800,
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
$("zone").textContent = Intl.DateTimeFormat().resolvedOptions().timeZone;
const days = new Map();
for (let n = 0; n < count; n++) {
  const t = origin + n * unit,
    label = document.createElement("span");
  const midnight = n && !days.has(day(t));
  label.textContent = midnight ? day(t) : clock(t);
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
  const center = Math.max(left + 42, Math.min(x, left + width - 42));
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
      !outside && offset < center + 42 && offset + 95 > center - 42
        ? "hidden"
        : "";
  }
}
function refreshTime() {
  const now = cursor();
  $("clock").textContent = clock(now);
  for (const b of blocks) {
    const { start, end } = b.dataset;
    const live = start <= now && now < end;
    b.classList.toggle("live", live);
    b.classList.toggle("past", end <= now);
    if (live)
      b.style.setProperty(
        "--progress",
        (100 * (now - start)) / (end - start) + "%",
      );
  }
  const today = new Date(now * 1000);
  for (const id of ["tonight", "tomorrow"]) {
    const target = new Date(today);
    if (id === "tomorrow") target.setDate(today.getDate() + 1);
    target.setHours(id === "tonight" ? 20 : 0, 0, 0, 0);
    const t = target.getTime() / 1000;
    $(id).hidden = demo || t <= now || t >= limit;
    $(id).onclick = () => jump((t - origin) / unit);
  }
  position();
}
for (const b of blocks) {
  const d = b.dataset,
    left = Math.max(0, (d.start - origin) / unit),
    width = (d.end - origin) / unit - left;
  b.style.left = "calc(var(--tick) * " + left + " + 1px)";
  b.style.width = "max(2px, calc(var(--tick) * " + width + " - 2px))";
  b.title =
    clock(d.start) + " – " + clock(d.end) + " · " + d.title + " " + d.number;
  b.onclick = () => openDetail(b);
}
function stationOf(b) {
  return b.closest(".channel").querySelector(".station");
}
function filter() {
  const term = $("search").value.trim().toLowerCase(),
    state = $("filter").value;
  const active = !!(term || state),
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
    el.textContent = b.dataset.title + " " + b.dataset.number;
    info.textContent = [
      stationOf(b).dataset.name,
      day(b.dataset.start),
      clock(b.dataset.start),
      b.dataset.state,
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
$("compact").onclick = () => {
  const compact = viewport.classList.toggle("compact");
  $("compact").setAttribute("aria-pressed", String(compact));
};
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
      const other =
        event.key === "ArrowUp"
          ? row.previousElementSibling
          : row.nextElementSibling;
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
function resetPreview() {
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
  $("title").textContent = channel ? station.name : d.title + " " + d.number;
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
    video.hidden = false;
    video.src = d.preview;
    video.play().catch(() => {
      if (video.hasAttribute("src"))
        $("availability").textContent = "Preview unavailable. Try again later.";
    });
  };
  $("once").hidden = !d.key || d.end <= cursor();
  $("once").elements.once.value = d.key || "";
  const seasonRequest = d.provider === "seerr" && Number(d.season) > 0;
  $("identifier").textContent =
    d.provider === "sonarr"
      ? "TVDB series ID"
      : seasonRequest
        ? "TMDB series ID"
        : "TMDB movie ID";
  $("once").querySelector("button").textContent = seasonRequest
    ? "Request entire season " + d.season + " via Seerr"
    : d.provider === "seerr"
      ? "Request movie via Seerr"
      : "Request once";
  $("pid").value = d.id || "";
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
