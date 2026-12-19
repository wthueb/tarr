import { byId, configurationNotice, connectStatus, node, notice } from "./live.js";

const groups = {
  Connections: ["qbittorrent", "arrs"],
  Trackers: ["trackers"],
  Jobs: ["remove_unregistered", "set_seed_limits", "remove_stopped", "maintain_free_space", "cleanup_empty_dirs"],
  System: ["interval_seconds", "content_deletion", "logging", "web"],
};
const highImpact = new Set([...groups.Connections, ...groups.Trackers, ...groups.Jobs, "content_deletion"]);
const labels = { qbittorrent: "qBittorrent", arrs: "Radarr / Sonarr", web: "Web listener", maintain_free_space: "Free-space cleanup" };
const pretty = (key) => labels[key] ?? key.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const emptySecrets = () => ({ qbittorrent_password: null, arr_api_keys: Object.create(null) });
let schema, file, draft, live, busy = false, configErrors = [];
let secrets = emptySecrets();
let formField = 0;

function resolve(def) {
  if (!def.$ref) return def;
  const ref = def.$ref.split("/").at(-1);
  return { ...schema.$defs[ref], ...def };
}

function union(def) {
  return def.type ? null : (def.anyOf ?? def.oneOf)?.map(resolve);
}

function secretKind(path) {
  if (path.length === 2 && path[0] === "qbittorrent" && path[1] === "password") return "password";
  if (path.length === 3 && path[0] === "arrs" && path[2] === "api_key") return "key";
  return null;
}

function initial(raw, preferDefault = true) {
  const def = resolve(raw);
  if (preferDefault && Object.hasOwn(def, "default")) return structuredClone(def.default);
  const variants = union(def);
  if (variants) return initial(variants.find((item) => item.type === "string") ?? variants[0]);
  if (def.enum) return def.enum[0];
  if (def.type === "object") {
    return Object.fromEntries((def.required ?? []).filter((key) => !["api_key", "password"].includes(key))
      .map((key) => [key, initial(def.properties[key])]));
  }
  if (def.type === "array") return [];
  if (def.type === "boolean") return false;
  if (def.type === "integer" || def.type === "number") return def.minimum ?? 0;
  return def.type === "null" ? null : "";
}

function valueType(value) {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  return typeof value;
}

function option(value, text) {
  const item = node("option", text);
  item.value = value;
  return item;
}

function miniButton(text, click) {
  const button = node("button", text, "secondary small");
  button.type = "button";
  button.addEventListener("click", click);
  return button;
}

function own(object, key) {
  return object && Object.hasOwn(object, key) ? object[key] : undefined;
}

function put(object, key, value) {
  Object.defineProperty(object, key, { value, writable: true, enumerable: true, configurable: true });
}

function field(raw, path, label, value, change, required = true) {
  const def = resolve(raw);
  const id = `field-${++formField}`;
  const line = node("div", undefined, "field");
  line.dataset.path = path.join(".");
  const title = node("label", label, "field-label");
  title.htmlFor = id;
  line.append(title);
  if (def.description) line.append(node("p", def.description, "help"));
  const kind = secretKind(path);
  if (kind) {
    const input = node("input");
    input.id = id;
    input.type = "password";
    input.autocomplete = "new-password";
    const name = path[1];
    const stored = kind === "password" ? file.secret_set.qbittorrent_password : own(file.secret_set.arr_api_keys, name);
    const replacement = kind === "password" ? secrets.qbittorrent_password : own(secrets.arr_api_keys, name);
    input.value = replacement ?? "";
    input.placeholder = stored ? "Leave blank to keep the stored secret" : "Enter a secret";
    input.addEventListener("input", () => {
      if (kind === "password") secrets.qbittorrent_password = input.value || null;
      else if (input.value) put(secrets.arr_api_keys, name, input.value);
      else delete secrets.arr_api_keys[name];
    });
    line.append(input);
    if (kind === "password") {
      const blank = node("input");
      blank.type = "checkbox";
      blank.checked = replacement === "";
      input.disabled = blank.checked;
      blank.addEventListener("change", () => {
        if (blank.checked) input.value = "";
        secrets.qbittorrent_password = blank.checked ? "" : null;
        input.disabled = blank.checked;
      });
      const override = node("label", undefined, "toggle");
      override.append(blank, node("span", "Replace with an empty password"));
      line.append(override);
    }
    return line;
  }
  if (!required && def.type === "boolean") {
    const select = node("select");
    select.id = id;
    const defaultLabel = def.default === undefined ? "Use default" : `Use default (${def.default ? "on" : "off"})`;
    select.append(option("", defaultLabel), option("true", "On"), option("false", "Off"));
    select.value = value === undefined ? "" : String(value);
    select.addEventListener("input", () => change(select.value === "" ? undefined : select.value === "true"));
    line.append(select);
    return line;
  }
  if (!required) {
    const set = node("input");
    set.type = "checkbox";
    set.id = id;
    set.checked = value !== undefined;
    set.addEventListener("change", () => {
      change(set.checked ? initial(def) : undefined);
      render();
      byId(id)?.focus();
    });
    const choose = node("label", undefined, "toggle");
    choose.append(set, node("span", value === undefined ? "Use default · set explicitly to edit" : "Set explicitly"));
    title.htmlFor = id;
    line.append(choose);
    if (value === undefined) return line;
    line.append(editor(def, path, value, change, `${id}-value`, label));
  } else {
    line.append(editor(def, path, value, change, id, label));
  }
  return line;
}

function editor(def, path, value, change, id, label) {
  const variants = union(def);
  if (variants) {
    const wrapper = node("div", undefined, "variant");
    const selected = variants.findIndex((item) => item.type === valueType(value) || (item.type === "integer" && typeof value === "number"));
    const choices = { string: "Text", object: "Detailed settings", array: "List", null: "Null / no value", number: "Number", integer: "Integer" };
    const select = node("select");
    select.setAttribute("aria-label", `${label} format`);
    select.id = id;
    select.append(...variants.map((item, index) => option(index, choices[item.type] ?? item.title ?? "Value")));
    select.value = String(selected < 0 ? 0 : selected);
    select.addEventListener("change", () => { change(initial(variants[Number(select.value)])); render(); byId(id)?.focus(); });
    wrapper.append(select);
    const variant = variants[Number(select.value)];
    if (variant.type !== "null") wrapper.append(editor(variant, path, value, change, `${id}-item`, label));
    return wrapper;
  }
  if (def.type === "object" || def.type === "array") {
    const body = node("div", undefined, "nested");
    body.id = id;
    if (def.type === "object" && def.properties) {
      const object = value ?? {};
      for (const [key, sub] of Object.entries(def.properties)) {
        const subPath = [...path, key];
        body.append(field(sub, subPath, pretty(key), own(object, key), (next) => {
          if (next === undefined) delete object[key];
          else put(object, key, next);
          change(object);
        }, def.required?.includes(key) ?? false));
      }
    } else if (def.type === "object" && def.additionalProperties) {
      const object = value ?? {};
      for (const [name, item] of Object.entries(object)) {
        const entry = node("div", undefined, "list-item");
        const tools = node("div", undefined, "list-tools");
        const title = node("label", "Instance name", "field-label");
        const input = node("input");
        input.value = name;
        title.append(input);
        input.addEventListener("change", () => {
          const next = input.value.trim();
          if (next === name) return;
          if (!next || Object.hasOwn(object, next)) {
            input.value = name;
            notice("result", "Use a unique, nonempty Arr instance name.", "warning");
            return;
          }
          put(object, next, item);
          delete object[name];
          delete secrets.arr_api_keys[name];
          change(object);
          render();
        });
        tools.append(title, miniButton("Remove instance", () => {
          delete object[name]; delete secrets.arr_api_keys[name]; change(object); render();
        }));
        entry.append(tools, field(def.additionalProperties, [...path, name], `Connection · ${name}`, item, (next) => {
          put(object, name, next); change(object);
        }));
        body.append(entry);
      }
      body.append(miniButton("Add Arr instance", () => {
        let count = 1;
        while (Object.hasOwn(object, `arr${count}`)) count++;
        put(object, `arr${count}`, initial(def.additionalProperties));
        change(object); render();
      }));
    } else if (def.type === "array") {
      const items = value ?? [];
      items.forEach((item, index) => {
        const entry = node("div", undefined, "list-item");
        const tools = node("div", undefined, "list-tools");
        tools.append(node("span", `Item ${index + 1}`, "subtle"), miniButton(`Remove item ${index + 1}`, () => {
          items.splice(index, 1); change(items); render();
        }));
        entry.append(tools, field(def.items, [...path, index], `${label} ${index + 1}`, item, (next) => {
          items[index] = next; change(items);
        }));
        body.append(entry);
      });
      body.append(miniButton(`Add ${label.toLowerCase()} item`, () => { items.push(initial(def.items)); change(items); render(); }));
    }
    return body;
  }
  const input = def.enum ? node("select") : node("input");
  input.id = id;
  input.setAttribute("aria-label", label);
  if (def.enum) input.append(...def.enum.map((item) => option(item, item)));
  else if (def.type === "boolean") input.type = "checkbox";
  else if (["integer", "number"].includes(def.type)) {
    input.type = "number";
    input.step = def.type === "integer" ? "1" : "any";
  } else input.type = "text";
  if (def.type === "boolean") input.checked = value === true;
  else input.value = value ?? "";
  input.addEventListener("input", () => change(def.type === "boolean" ? input.checked : input.type === "number" ? (input.value === "" ? null : Number(input.value)) : input.value));
  return input;
}

function renderErrors() {
  const list = byId("error-list");
  list.replaceChildren();
  for (const old of document.querySelectorAll(".field.invalid")) old.classList.remove("invalid");
  for (const error of configErrors) {
    const row = node("li", `${error.path}: ${error.message}`);
    const target = [...document.querySelectorAll(".field")].reverse().find((el) => error.path === el.dataset.path || error.path.startsWith(`${el.dataset.path}.`));
    if (target) {
      target.classList.add("invalid");
      row.replaceChildren(miniButton(`${error.path}: ${error.message}`, () => {
        target.scrollIntoView({ block: "center" }); target.querySelector("input,select,button")?.focus({ preventScroll: true });
      }));
    }
    list.append(row);
  }
  byId("errors").hidden = !configErrors.length;
}

function render() {
  const nav = byId("groups"), fields = byId("fields");
  nav.replaceChildren(); fields.replaceChildren();
  formField = 0;
  if (file) for (const [group, keys] of Object.entries(groups)) {
    const section = node("section", undefined, "card settings-group");
    section.id = group.toLowerCase();
    section.append(node("h2", group));
    const link = node("a", group);
    link.href = `#${section.id}`;
    nav.append(link);
    for (const key of keys) section.append(field(schema.properties[key], [key], pretty(key), draft[key], (next) => {
      if (next === undefined) delete draft[key];
      else put(draft, key, next);
    }, schema.required.includes(key)));
    fields.append(section);
  }
  renderErrors();
  byId("readonly").hidden = !file || file.writable;
  buttons();
}

function buttons() {
  byId("fields").inert = busy;
  byId("save").disabled = busy || !file?.writable;
  byId("validate").disabled = busy || !file;
  byId("reload").disabled = busy;
}

async function request(url, opts) {
  const response = await fetch(url, opts);
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.message ?? "The request failed."), { errors: data.errors });
  return data;
}

function loaded(next, preserve = false) {
  let incoming = structuredClone(next.config);
  if (preserve && draft) {
    const changes = Object.values(groups).flat().filter((key) => !same(file.config[key], draft[key]));
    const conflicts = changes.filter((key) => !same(file.config[key], incoming[key]) && !same(draft[key], incoming[key]));
    if (conflicts.length && !window.confirm(`The file also changed these sections: ${conflicts.map(pretty).join(", ")}. Keep your draft for those sections? Cancel to keep the current draft without reloading.`)) return false;
    for (const key of changes) {
      if (draft[key] === undefined) delete incoming[key];
      else incoming[key] = draft[key];
    }
  } else secrets = emptySecrets();
  file = next;
  draft = incoming;
  configErrors = [];
  render();
  configurationNotice("activation", live, file.revision);
  return true;
}

async function reload() {
  busy = true; buttons();
  try {
    schema ??= await request("api/schema");
    if (loaded(await request("api/config"), true)) notice("result", "YAML loaded. Unsaved draft edits are kept.");
  } catch (error) {
    notice("result", error.message || "Unable to load YAML.", "warning");
  } finally { busy = false; buttons(); }
}

async function submit(save) {
  const changed = [...highImpact].filter((key) => !same(file.config[key], draft[key]));
  if (secrets.qbittorrent_password !== null || Object.keys(secrets.arr_api_keys).length) changed.push("connection credentials");
  if (save && changed.length && !window.confirm(`Save changes to ${changed.map(pretty).join(", ")}? Changes may affect which torrents or files tarr removes.`)) return;
  busy = true; buttons();
  configErrors = []; renderErrors(); notice("result", "");
  try {
    const data = await request(save ? "api/config" : "api/config/validate", {
      method: save ? "PUT" : "POST",
      headers: { "Content-Type": "application/json", "X-Tarr-Request": "1" },
      body: JSON.stringify({ revision: file.revision, config: draft, secrets }),
    });
    if (save) {
      try { loaded(await request("api/config")); }
      catch (error) {
        notice("result", `Settings saved, but the file could not be reloaded: ${error.message}`, "warning");
        return;
      }
    }
    notice("result", save ? (data.changed ? "Settings saved to YAML." : "No changes to save.") : "Configuration is valid. Nothing was saved.");
  } catch (error) {
    notice("result", error.message || "The request failed.", "warning");
    configErrors = error.errors ?? []; renderErrors();
  } finally { busy = false; buttons(); }
}

byId("settings").addEventListener("submit", (event) => { event.preventDefault(); if (!busy && file?.writable) submit(true); });
byId("reload").addEventListener("click", reload);
byId("validate").addEventListener("click", () => submit(false));
connectStatus((status) => { live = status; configurationNotice("activation", status, file?.revision); });
reload();
