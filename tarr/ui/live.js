export const byId = (id) => document.getElementById(id);

export function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

export function notice(id, text, kind = "") {
  const element = byId(id);
  element.hidden = !text;
  element.textContent = text || "";
  element.className = `notice ${kind}`;
}

export function configurationNotice(id, status, revision = null) {
  if (status?.config_state === "error") notice(id, status.config_message, "warning");
  else if (status?.config_state === "waiting") notice(id, status.config_message, "warning");
  else if (revision && status?.config_revision !== revision) notice(id, "The daemon has not reported this file revision as active yet.");
  else if (status?.restart_required) notice(id, "Live settings are active. Web listener changes require a restart.", "warning");
  else notice(id, revision ? "This YAML revision has been loaded by the daemon." : "");
}

export function connectStatus(render) {
  const badge = byId("connection");
  let source, pulse = Date.now(), status;
  const connection = (label, kind) => {
    badge.textContent = label;
    badge.className = `connection badge ${kind}`;
  };
  const offline = () => connection(status ? "Reconnecting · stale" : "Connecting", "warning");
  const online = () => {
    pulse = Date.now();
    connection("Live", "live");
  };
  function connect() {
    pulse = Date.now();
    source = new EventSource("api/events");
    source.addEventListener("status", (event) => {
      status = JSON.parse(event.data);
      online();
      render(status);
    });
    source.addEventListener("heartbeat", online);
    source.addEventListener("error", offline);
  }
  connect();
  setInterval(() => {
    if (Date.now() - pulse < 35000) return;
    offline();
    source.close();
    connect();
  }, 5000);
}
