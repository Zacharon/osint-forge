const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const dashboard = join(__dirname, "..", "osint_forge", "dashboard");
const html = readFileSync(join(dashboard, "index.html"), "utf8");
const scriptName = html.match(/<script src="([^"]+)"><\/script>/)[1];
const script = readFileSync(join(dashboard, scriptName), "utf8");

function makeElement() {
  const listeners = new Map();
  const classes = new Set();
  return {
    children: [],
    dataset: {},
    style: {},
    value: "",
    textContent: "",
    set innerHTML(content) {
      this.markup = content;
      this.children = [];
    },
    get innerHTML() { return this.markup ?? ""; },
    appendChild(child) { this.children.push(child); },
    replaceChildren() { this.innerHTML = ""; },
    querySelector() { return this.children[0]; },
    querySelectorAll() { return []; },
    addEventListener(type, callback) { listeners.set(type, callback); },
    dispatch(type, event = {}) { listeners.get(type)?.(event); },
    classList: {
      contains: (name) => classes.has(name),
      remove: (name) => classes.delete(name),
      add: (name) => classes.add(name),
      toggle: (name, hidden) => hidden ? classes.add(name) : classes.delete(name),
    },
  };
}

function openDashboard() {
  const elements = new Map(
    [...html.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => [id, makeElement()]),
  );
  const element = (id) => elements.get(id);
  const document = {
    getElementById: element,
    createElement: makeElement,
    querySelector: makeElement,
    querySelectorAll: () => [],
  };
  element("confidenceFilter").value = "0";
  const window = makeElement();
  const errorState = element("errorState");
  const [, errorAttributes, errorMessage] = html.match(/<([^>]+\bid="errorState"[^>]*)>([^<]*)<\//);
  const errorClasses = errorAttributes.match(/\bclass="([^"]*)"/)?.[1] ?? "";
  errorClasses.split(/\s+/).filter(Boolean).forEach((name) => errorState.classList.add(name));
  errorState.textContent = errorMessage;
  let onLoad;
  runInNewContext(script, {
    document,
    window,
    Option: makeElement,
    setTimeout(callback) { onLoad = callback; },
  }, { filename: scriptName });
  onLoad();
  return { element, window };
}

test("empty fixture results clear the event inspector until a filter matches again", () => {
  const { element } = openDashboard();
  const search = element("globalSearch");
  assert.equal(element("eventCount").textContent, "3");
  assert.match(element("inspector").innerHTML, /evt-001/);

  search.value = "offline-fixture-no-match";
  search.dispatch("input");
  assert.equal(element("eventCount").textContent, "0");
  assert.equal(element("emptyState").classList.contains("hidden"), false);
  assert.equal(element("eventMap").children.length, 0);
  assert.equal(element("timeline").innerHTML, "");
  assert.equal(element("inspector").innerHTML, "", "empty results must remove fixture details");
  assert.equal(element("selectedType").textContent, "None");

  search.value = "";
  search.dispatch("input");
  assert.equal(element("eventCount").textContent, "3");
  assert.equal(element("emptyState").classList.contains("hidden"), true);
  assert.equal(element("selectedType").textContent, "event");
  assert.match(element("inspector").innerHTML, /evt-001/);
});

test("the offline error banner keeps its public message when the error contains private detail", () => {
  const { element, window } = openDashboard();
  const banner = element("errorState");
  const publicMessage = banner.textContent;
  const initialMarkup = banner.innerHTML;
  assert.notEqual(publicMessage.trim(), "");
  assert.equal(banner.classList.contains("hidden"), true);

  let defaultPrevented = false;
  window.dispatch("error", {
    message: "Fixture failure at C:/synthetic/private-fixture.json",
    preventDefault() { defaultPrevented = true; },
  });
  assert.equal(banner.classList.contains("hidden"), false);
  assert.equal(banner.textContent, publicMessage, "the banner must keep its static message");
  assert.equal(banner.innerHTML, initialMarkup, "error details must not be written to markup");
  assert.equal(defaultPrevented, false, "normal error reporting must remain enabled");
});
