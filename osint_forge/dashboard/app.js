// Sample case for the lower half of the page. Everything in `state` except `sources` is invented.
const SAMPLE_BOUNDS = { west: 13, east: 29, north: 58.6, south: 53.6 };

const state = {
  events: [
    {
      id: "evt-001",
      source: "gdelt",
      confidence: 0.78,
      timestamp: "2026-07-01T08:42:00Z",
      location: "Gdansk, PL",
      lon: 18.65,
      lat: 54.35,
      severity: "high",
      event_type: "TRANSPORT",
      text: "Port access delays reported by two public sources.",
      provenance: ["gdelt:doc:gdansk-port-001", "raw:8c31"],
      sourceCount: 2,
    },
    {
      id: "evt-002",
      source: "telegram",
      confidence: 0.52,
      timestamp: "2026-07-01T09:10:00Z",
      location: "Klaipeda, LT",
      lon: 21.14,
      lat: 55.7,
      severity: "medium",
      event_type: "LOGISTICS",
      text: "Authorized channel reports rerouted truck queues.",
      provenance: ["telegram:-1007:4421"],
      sourceCount: 1,
    },
    {
      id: "evt-003",
      source: "reddit",
      confidence: 0.44,
      timestamp: "2026-07-01T09:18:00Z",
      location: "Riga, LV",
      lon: 24.1,
      lat: 56.95,
      severity: "low",
      event_type: "NORMAL_OPS",
      text: "Community post mentions normal ferry operations.",
      provenance: ["reddit:t3_sample"],
      sourceCount: 1,
    },
  ],
  missions: [
    { id: "m-100", name: "Baltic Port Watch", stage: "verification", gate: "SAT review", blocked: false },
    { id: "m-101", name: "Energy Protest Monitor", stage: "collection", gate: "source quota", blocked: true },
    { id: "m-102", name: "Airport Disruption Sweep", stage: "reporting", gate: "citations", blocked: false },
  ],
  sources: [
    { name: "USGS earthquakes", use: "Reads a saved file, or the live feed with --live --confirm-live.", quota: "none needed", last: "12 October 2026, the saved day above", state: "ok" },
    { name: "GDELT news", use: "Reads sample files by default. A live read needs a person to approve it.", quota: "small batches only", last: "sample files", state: "ok" },
    { name: "Reddit, Telegram and X", use: "Switched off. The code is a placeholder with no access.", quota: "none", last: "never", state: "off" },
  ],
  claims: [
    {
      id: "claim-1",
      text: "Port delays increased after 08:30Z.",
      supports: ["evt-001", "evt-002"],
      contradicts: ["evt-003"],
      confidence: 0.67,
    },
    {
      id: "claim-2",
      text: "Riga ferry operations remain normal.",
      supports: ["evt-003"],
      contradicts: ["evt-001"],
      confidence: 0.46,
    },
  ],
  agents: [
    { id: "collector.gdelt", credits: 42, rep: 0.81, bid: "retrieve", outcome: "+6 verified", action: "won memory retrieval for port-delay cluster" },
    { id: "verifier.sat", credits: 36, rep: 0.88, bid: "challenge", outcome: "+3 contradiction", action: "challenged single-source normal-ops claim" },
    { id: "summarizer.1", credits: 12, rep: 0.54, bid: "write", outcome: "-2 weak claim", action: "submitted report paragraph proposal" },
  ],
};

const el = (id) => document.getElementById(id);

function render() {
  document.querySelector(".app-shell").dataset.state = "ready";
  el("loadingState").classList.add("hidden");
  hydrateFilters();
  const events = filteredEvents();
  el("eventCount").textContent = String(events.length);
  el("confidenceAvg").textContent = `${Math.round(avg(events.map((event) => event.confidence)) * 100)}%`;
  el("graphSummary").textContent = `${state.claims.length} claims`;
  el("marketSummary").textContent = `${state.agents.length} bids`;
  el("contradictionCount").textContent = `${state.claims.filter((claim) => claim.contradicts.length).length} open`;
  renderMap(events);
  renderMissions();
  renderSources();
  renderGraph();
  renderAgents();
  renderContradictions();
  renderReport();
  renderTimeline(events);
  const firstMatch = events[0];
  el("emptyState").classList.toggle("hidden", Boolean(firstMatch));
  if (firstMatch) {
    selectEvent(firstMatch);
  } else {
    el("selectedType").textContent = "None";
    el("inspector").replaceChildren();
  }
}

function renderMap(events) {
  const map = el("eventMap");
  map.innerHTML = "";
  events.forEach((event) => {
    const dot = document.createElement("button");
    dot.className = `event-dot ${event.severity}`;
    dot.type = "button";
    dot.style.left = `${((event.lon - SAMPLE_BOUNDS.west) / (SAMPLE_BOUNDS.east - SAMPLE_BOUNDS.west)) * 100}%`;
    dot.style.top = `${((SAMPLE_BOUNDS.north - event.lat) / (SAMPLE_BOUNDS.north - SAMPLE_BOUNDS.south)) * 100}%`;
    dot.textContent = event.location.split(",")[0];
    dot.addEventListener("click", () => selectEvent(event));
    map.appendChild(dot);
  });
}

function renderMissions() {
  el("missionBoard").innerHTML = state.missions
    .map(
      (mission) => `
        <div class="row">
          <strong>${mission.name}</strong>
          <span>${mission.blocked ? "Blocked" : "Open"} in ${mission.stage}, waiting on ${mission.gate}</span>
        </div>
      `,
    )
    .join("");
}

function renderSources() {
  el("sourceHealth").innerHTML = state.sources
    .map(
      (source) => `
        <div class="source ${source.state}">
          <strong>${source.name}</strong>
          <span>${source.use}</span>
          <span>Last read: ${source.last}. Quota: ${source.quota}.</span>
        </div>
      `,
    )
    .join("");
}

function renderGraph() {
  const graph = el("memoryGraph");
  const place = (items, x) => items.map((item, i) => [item.id, { x, y: ((i + 0.5) / items.length) * 100 }]);
  const at = Object.fromEntries([...place(state.events, 14), ...place(state.claims, 86)]);
  const edges = state.claims.flatMap((claim) =>
    ["supports", "contradicts"].flatMap((kind) =>
      claim[kind].map((id) => `<line class="${kind}" x1="${at[id].x}" y1="${at[id].y}" x2="${at[claim.id].x}" y2="${at[claim.id].y}" />`),
    ),
  );
  const nodes = [...state.events, ...state.claims].map(
    (item) => `<button type="button" class="graph-node" style="left:${at[item.id].x}%;top:${at[item.id].y}%" data-node="${item.id}">${item.id}</button>`,
  );
  graph.innerHTML = `<svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">${edges.join("")}</svg>${nodes.join("")}`;
  graph.querySelectorAll(".graph-node").forEach((node) => {
    node.addEventListener("click", () => {
      selectEvent(state.events.find((item) => item.id === node.dataset.node));
      selectClaim(state.claims.find((item) => item.id === node.dataset.node));
    });
  });
}

function renderAgents() {
  el("agentMarket").innerHTML = state.agents
    .map(
      (agent) => `
        <button class="row" type="button" data-agent="${agent.id}">
          <strong>${agent.id}</strong>
          <span>Bid to ${agent.bid}, ${agent.credits} credits, reputation ${agent.rep}</span>
        </button>
      `,
    )
    .join("");
  el("agentMarket").querySelectorAll("[data-agent]").forEach((row) => {
    row.addEventListener("click", () => selectAgent(state.agents.find((agent) => agent.id === row.dataset.agent)));
  });
}

function renderContradictions() {
  el("contradictionQueue").innerHTML = state.claims
    .filter((claim) => claim.contradicts.length)
    .map(
      (claim) => `
        <div class="row">
          <button class="claim" type="button" data-claim="${claim.id}">${claim.text}</button>
          <span class="supports">Backed by ${evidenceLinks(claim.supports)}</span>
          <span class="contradicts">Disputed by ${evidenceLinks(claim.contradicts)}</span>
        </div>
      `,
    )
    .join("");
  el("contradictionQueue").querySelectorAll("[data-claim]").forEach((card) => {
    card.addEventListener("click", () => selectClaim(state.claims.find((claim) => claim.id === card.dataset.claim)));
  });
}

function renderReport() {
  el("reportBuilder").innerHTML = state.claims
    .map(
      (claim) => `
        <p>${claim.text} Confidence ${Math.round(claim.confidence * 100)}%, from ${evidenceLinks(claim.supports)}.</p>
      `,
    )
    .join("");
  document.querySelectorAll("[data-evidence]").forEach((link) => {
    link.addEventListener("click", (event) => {
      event.stopPropagation();
      selectEvent(state.events.find((item) => item.id === link.dataset.evidence));
    });
  });
}

function renderTimeline(events) {
  el("timeline").innerHTML = events
    .map(
      (event) => `
        <button class="timeline-event" type="button" data-event="${event.id}">
          <time>${event.timestamp.slice(11, 16)}</time>
          <span>${event.text}</span>
          <span>${event.location}, ${Math.round(event.confidence * 100)}%</span>
        </button>
      `,
    )
    .join("");
  el("timeline").querySelectorAll("[data-event]").forEach((item) => {
    item.addEventListener("click", () => selectEvent(state.events.find((event) => event.id === item.dataset.event)));
  });
}

function selectEvent(event) {
  if (!event) return;
  el("selectedType").textContent = "event";
  el("inspector").innerHTML = [
    field("ID", event.id),
    field("Source", event.source),
    field("Confidence", `${Math.round(event.confidence * 100)}%`),
    field("Timestamp", event.timestamp),
    field("Location", event.location),
    field("Source count", String(event.sourceCount)),
    field("Provenance", event.provenance.join(" | ")),
    field("Text", event.text),
  ].join("");
}

function selectClaim(claim) {
  if (!claim) return;
  el("selectedType").textContent = "claim";
  el("inspector").innerHTML = [
    field("ID", claim.id),
    field("Confidence", `${Math.round(claim.confidence * 100)}%`),
    field("Supports", claim.supports.join(" | ")),
    field("Contradicts", claim.contradicts.join(" | ")),
    field("Claim", claim.text),
  ].join("");
}

function selectAgent(agent) {
  if (!agent) return;
  el("selectedType").textContent = "agent";
  el("inspector").innerHTML = [
    field("ID", agent.id),
    field("Bid", agent.bid),
    field("Credits", String(agent.credits)),
    field("Reputation", String(agent.rep)),
    field("Outcome", agent.outcome),
    field("Action", agent.action),
  ].join("");
}

function evidenceLinks(ids) {
  return ids.map((id) => `<button class="inline-link" type="button" data-evidence="${id}">${id}</button>`).join(" ");
}

function field(label, value) {
  return `<div class="field"><span>${label}</span><b>${value}</b></div>`;
}

function avg(values) {
  return values.reduce((sum, value) => sum + value, 0) / Math.max(1, values.length);
}

el("globalSearch").addEventListener("input", (event) => {
  render();
});

["sourceFilter", "confidenceFilter", "eventTypeFilter"].forEach((id) => {
  el(id).addEventListener("input", () => {
    el("confidenceFilterValue").textContent = `${el("confidenceFilter").value}%`;
    render();
  });
});

el("draftReport").addEventListener("click", () => {
  selectClaim(state.claims[0]);
});

window.addEventListener("error", () => {
  el("errorState").classList.remove("hidden");
});

setTimeout(render, 180);

function hydrateFilters() {
  hydrateSelect("sourceFilter", unique(state.events.map((event) => event.source)));
  hydrateSelect("eventTypeFilter", unique(state.events.map((event) => event.event_type)));
  el("confidenceFilterValue").textContent = `${el("confidenceFilter").value}%`;
}

function hydrateSelect(id, values) {
  const select = el(id);
  const current = select.value;
  const first = select.querySelector("option");
  select.innerHTML = "";
  select.appendChild(first || new Option("All", ""));
  values.forEach((value) => {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = value;
    select.appendChild(option);
  });
  select.value = values.includes(current) ? current : "";
}

function filteredEvents() {
  const query = el("globalSearch").value.toLowerCase();
  const source = el("sourceFilter").value;
  const type = el("eventTypeFilter").value;
  const minConfidence = Number(el("confidenceFilter").value) / 100;
  return state.events.filter((event) => {
    if (query && !JSON.stringify(event).toLowerCase().includes(query)) return false;
    if (source && event.source !== source) return false;
    if (type && event.event_type !== type) return false;
    if (event.confidence < minConfidence) return false;
    return true;
  });
}

function unique(values) {
  return Array.from(new Set(values.filter(Boolean))).sort();
}
