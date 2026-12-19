import { byId, configurationNotice, connectStatus, node, notice } from "./live.js";

const jobs = {
  remove_unregistered: "Unregistered torrents",
  set_seed_limits: "Seed limits",
  remove_stopped: "Stopped torrents",
  maintain_free_space: "Free-space cleanup",
  cleanup_empty_dirs: "Empty directories",
  content_deletion: "Content deletion",
};
const reasons = {
  delay: "Waiting for delay",
  evaluating: "Evaluating removal",
  tracker_retention: "Required tracker limits not met",
  share_limits: "Active share limits not met",
  arr_queue: "Still in Arr queue",
  arr_unavailable: "Arr verification unavailable",
  awaiting_other_deletion: "Another deletion is unconfirmed",
  deletion_check_failed: "Deletion check failed",
  preview: "Dry-run preview",
  requested: "Content deletion requested",
  confirmed: "Content deletion confirmed",
  unconfirmed: "Content deletion unconfirmed",
  metadata_requested: "Torrent-only removal requested",
  metadata_accepted: "Torrent-only removal accepted",
  free_space_selected: "Selected to reclaim free space",
  limits_set: "Share limits updated",
};
let current;
const set = (id, value) => { byId(id).textContent = value; };
const stamp = (ts) => new Date(ts * 1000).toLocaleString();
const countdown = (ts, elapsed) => {
  if (ts == null) return "—";
  const seconds = Math.ceil(ts - Date.now() / 1000);
  if (seconds <= 0) return elapsed;
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds % 3600 / 60)}m`;
  return `${Math.floor(seconds / 86400)}d ${Math.floor(seconds % 86400 / 3600)}h`;
};
const space = (bytes) => `${new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 }).format(bytes / 1073741824)} GiB`;

function refreshCountdowns() {
  if (!current) return;
  set("next-pass", countdown(current.next_pass_at, "Due"));
  for (const el of document.querySelectorAll("[data-delay]")) {
    el.textContent = countdown(Number(el.dataset.delay), "Awaiting next check");
  }
}

function removals(status) {
  const container = byId("removals");
  container.replaceChildren();
  for (const [job, rows] of Object.entries(status.removals)) {
    const section = node("section", undefined, "removal-group");
    const state = status.jobs[job];
    const stale = state.stale && state.enabled;
    const heading = node("h3", jobs[job]);
    heading.append(node("span", state.enabled ? `${rows.length} tracked${stale ? " · stale / scanning" : ""}` : "Disabled", "badge"));
    section.append(heading);
    if (!rows.length) {
      section.append(node("p", stale ? "Waiting for a completed scan." : "No torrents tracked.", "empty"));
    } else {
      const grid = node("div", undefined, "table-wrap");
      const table = node("table");
      const head = table.createTHead().insertRow();
      for (const label of ["Torrent", "Category", "First observed", "Delay", "Latest reason"]) {
        const th = node("th", label);
        th.scope = "col";
        head.append(th);
      }
      const body = table.createTBody();
      for (const row of [...rows].sort((a, b) => a.delay_until - b.delay_until)) {
        const line = body.insertRow();
        const title = node("th", row.name);
        title.title = row.hash;
        title.scope = "row";
        line.append(title);
        line.insertCell().textContent = row.category ?? "Uncategorized";
        line.insertCell().textContent = stamp(row.first_seen);
        const delay = line.insertCell();
        if (row.reason === "delay") delay.dataset.delay = row.delay_until;
        else delay.textContent = "Elapsed";
        line.insertCell().textContent = reasons[row.reason] ?? row.reason;
      }
      grid.append(table);
      section.append(grid);
    }
    container.append(section);
  }
}

function render(status) {
  current = status;
  configurationNotice("config-notice", status);
  const phase = { running: "Running", idle: "Idle", paused: "Paused", starting: "Starting" };
  set("phase", phase[status.phase] ?? status.phase);
  set("pass-detail", `${status.dry_run ? "Dry run" : "Live mode"}${status.job ? ` · ${jobs[status.job]}` : ""}`);
  set("last-pass", status.last_pass_at ? `Last ${status.last_result === "success" ? "completed" : "failed"} · ${stamp(status.last_pass_at)}` : "No pass yet");
  const fs = status.free_space;
  const spaceJob = status.jobs.maintain_free_space;
  set("free-space", fs ? space(fs.observed_bytes) : "—");
  set("space-detail", fs ? `Target ${space(fs.target_bytes)}${fs.estimated_bytes !== null ? ` · estimated ${space(fs.estimated_bytes)}` : ""}` + (spaceJob.stale ? " · stale / scanning" : "") : spaceJob.enabled ? "No measurement yet" : "Job disabled");
  notice("pending", status.pending && `${status.pending.blocked ? "Further content deletion blocked" : "Confirming content deletion"}: ${status.pending.name} · since ${stamp(status.pending.since)}`, status.pending?.blocked ? "warning" : "");
  byId("jobs").replaceChildren(...Object.entries(status.jobs).map(([job, state]) => {
    const item = node("li", jobs[job]);
    item.append(node("span", status.job === job ? "Running" : !state.enabled ? "Off" : state.stale ? "Enabled · stale" : "Enabled", `badge ${state.enabled ? "live" : ""}`));
    return item;
  }));
  removals(status);
  byId("no-activity").hidden = !!status.activity.length;
  byId("activity").replaceChildren(...status.activity.map((event) => {
    const item = node("li");
    const text = node("div");
    text.append(node("strong", reasons[event.event] ?? event.event));
    text.append(node("span", `${jobs[event.job] ?? event.job}${event.name ? ` · ${event.name}` : ""}`, "feed-detail"));
    const time = node("time", stamp(event.at));
    time.dateTime = new Date(event.at * 1000).toISOString();
    item.append(text, time);
    return item;
  }));
  refreshCountdowns();
}

connectStatus(render);
setInterval(refreshCountdowns, 1000);
