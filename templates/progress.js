// Follow a guide build that is running or queued. Idle pages do not poll.
let following = false;
let touched = false;
for (const name of ["pointerdown", "keydown", "wheel"])
  addEventListener(name, () => (touched = true), { passive: true });

async function followBuild() {
  if (following) return;
  following = true;
  const line = document.getElementById("build-status");
  document.querySelector("main").prepend(line);
  let seen = false;
  let failures = 0;
  while (true) {
    let state;
    try {
      const response = await fetch("./status.json");
      if (!response.ok || response.redirected) throw Error();
      state = await response.json();
      failures = 0;
    } catch {
      // Replay can be unreachable for a moment while it restarts.
      if (++failures < 5) {
        await new Promise((done) => setTimeout(done, 2000));
        continue;
      }
      line.hidden = true;
      const result = document.getElementById("sync-result");
      if (result) result.textContent = "Sync status unavailable. Reload to check again.";
      break;
    }
    const result = document.getElementById("sync-result");
    const sync = state.guide_sync;
    if (result && sync) {
      result.dataset.state = sync.state;
      result.textContent = sync.message;
      if (sync.at) {
        const stamp = document.createElement("time");
        const date = new Date(sync.at * 1000);
        stamp.dateTime = date.toISOString();
        stamp.textContent = date.toLocaleString([], {
          month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
        });
        result.append(" ", stamp);
      }
      if (!state.building && sync.state === "busy") {
        await new Promise((done) => setTimeout(done, 1000));
        continue;
      }
    }
    if (!state.building) {
      if (seen) finishBuild(line, state);
      break;
    }
    seen = true;
    line.hidden = false;
    document.getElementById("preparing")?.remove();
    const text =
      "Updating guide · " +
      state.stage +
      (state.total ? " " + state.done + " of " + state.total : "");
    if (line.textContent !== text) line.textContent = text;
    await new Promise((done) => setTimeout(done, 1000));
  }
  following = false;
}

function finishBuild(line, state) {
  dispatchEvent(new Event("guide-updated"));
  if (state.error) {
    line.textContent = "Guide update failed · " + state.error;
    return;
  }
  const empty = guidePage && !document.querySelector(".channel");
  if (guidePage && (empty || !touched) && !document.querySelector("dialog[open]")) {
    location.reload();
    return;
  }
  const link = document.createElement("a");
  link.href = "./";
  link.textContent = guidePage ? "Show latest" : "View guide";
  line.replaceChildren("Guide updated · ", link);
}
addEventListener("DOMContentLoaded", followBuild);
