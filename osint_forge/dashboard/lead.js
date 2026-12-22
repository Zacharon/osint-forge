// First screen: one saved USGS day (usgs-day.js) on a Pacific-centred map, next to the selected record.
(() => {
  const SVG = "http://www.w3.org/2000/svg";
  const WEST = -25; // left edge of the map, so the Pacific is not cut in half
  const WIDTH = 1000;
  const TOP = 76;
  const BOTTOM = -57;
  const scale = WIDTH / 360;
  const miller = (lat) => (1.25 * Math.log(Math.tan(Math.PI / 4 + (0.4 * lat * Math.PI) / 180)) * 180) / Math.PI;
  const y = (lat) => (miller(TOP) - miller(lat)) * scale;
  const x = (lon) => ((((lon - WEST) % 360) + 360) % 360) * scale;
  const HEIGHT = Math.round(y(BOTTOM));
  const byId = (id) => document.getElementById(id);
  const map = byId("worldMap");
  const plate = byId("plate");
  const record = byId("record");
  const leader = byId("leader");
  const marks = [];
  let selected = 0;

  function shape(name, attributes, parent) {
    const node = document.createElementNS(SVG, name);
    Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
    parent.appendChild(node);
    return node;
  }

  function outline(rings, px, py, close) {
    return rings
      .map((ring) => ring.map(([lon, lat], i) => `${i ? "L" : "M"}${px(lon).toFixed(1)} ${py(lat).toFixed(1)}`).join("") + (close ? "Z" : ""))
      .join("");
  }

  function drawWorld() {
    map.setAttribute("viewBox", `0 0 ${WIDTH} ${HEIGHT}`);
    // Drawn twice, one turn apart: the frame then shows a whole world from any western edge.
    [0, 360].forEach((turn) => {
      shape("path", { class: "land", d: outline(LAND, (lon) => (lon - WEST + turn) * scale, y, true) }, map);
    });
    USGS_DAY.forEach((quake, index) => {
      const radius = 2.6 * 1.75 ** (quake.magnitude - 2.5);
      const at = { cx: x(quake.lon).toFixed(1), cy: y(quake.lat).toFixed(1) };
      const mark = shape("g", { class: `quake${quake.reviewed ? "" : " automatic"}` }, map);
      shape("circle", { ...at, r: Math.max(radius, 9).toFixed(1), class: "hit" }, mark);
      shape("circle", { ...at, r: radius.toFixed(1), class: "ring" }, mark);
      shape("title", {}, mark).textContent = `M ${quake.magnitude.toFixed(1)}, ${quake.place}`;
      mark.addEventListener("click", () => select(index));
      marks.push(mark);
    });
  }

  function add(parent, tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    parent.appendChild(node);
    return node;
  }

  const utc = (iso) =>
    new Date(iso).toLocaleString("en-GB", { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit", timeZone: "UTC" }) + " UTC";

  function select(index) {
    selected = index;
    const quake = USGS_DAY[selected];
    marks.forEach((mark, i) => mark.classList.toggle("selected", i === selected));
    map.appendChild(marks[selected]);

    record.replaceChildren();
    const title = add(record, "h2", "");
    add(title, "span", "magnitude", `M ${quake.magnitude.toFixed(1)}`);
    add(title, "span", "place", quake.place);
    add(record, "p", "when", `${utc(quake.time)}, ${Math.round(quake.depthKm)} km down`);

    const facts = add(record, "dl");
    const fact = (label) => {
      add(facts, "dt", "", label);
      return add(facts, "dd", "");
    };
    const link = add(fact("Source"), "a", "", "USGS event page");
    link.href = quake.sourceUrl;
    link.rel = "noreferrer";
    fact("Checked").textContent = quake.reviewed ? "By a USGS analyst" : "Not yet, automatic reading";
    fact("Confidence").textContent = `${quake.confidence}%. A fixed rule: 96 once USGS has checked it, 88 before.`;
    fact("Saved").textContent = utc(quake.readAt);
    const print = fact("Fingerprint");
    const code = add(print, "code", "");
    quake.contentHash.match(/.{16}/g).forEach((part) => code.append(part, document.createElement("wbr")));

    const steps = add(record, "div", "steps");
    const step = (label, name, move) => {
      const button = add(steps, "button", "", label);
      button.type = "button";
      button.setAttribute("aria-label", name);
      button.disabled = !USGS_DAY[selected + move];
      button.addEventListener("click", () => {
        select(selected + move);
        const again = record.querySelector(`[aria-label="${name}"]`);
        (again.disabled ? record.querySelector(".steps button:enabled") : again).focus();
      });
    };
    step("Stronger", "Next stronger quake", -1);
    add(steps, "span", "", `${selected + 1} of ${USGS_DAY.length}`);
    step("Weaker", "Next weaker quake", 1);
    drawLeader();
  }

  // The one line that matters: from the mark on the map to its record.
  function drawLeader() {
    const frame = plate.getBoundingClientRect();
    const ring = marks[selected].querySelector(".ring").getBoundingClientRect();
    const sheet = record.getBoundingClientRect();
    const cx = ring.left + ring.width / 2 - frame.left;
    const cy = ring.top + ring.height / 2 - frame.top;
    const beside = sheet.left - frame.left > cx;
    const edge = sheet.left - frame.left;
    const targetY = Math.min(Math.max(cy, sheet.top - frame.top + 20), sheet.bottom - frame.top - 20);
    leader.querySelector("path").setAttribute(
      "d",
      beside
        ? `M${cx + ring.width / 2} ${cy}L${edge - 28} ${cy}L${edge} ${targetY}`
        : `M${cx} ${cy + ring.height / 2}L${cx} ${sheet.top - frame.top}`,
    );
  }

  function drawBaltic() {
    const { west, east, north, south } = SAMPLE_BOUNDS;
    const px = (lon) => ((lon - west) / (east - west)) * 1000;
    const py = (lat) => ((north - lat) / (north - south)) * 560;
    shape("path", { d: outline(BALTIC, px, py, false) }, byId("sampleCoast"));
  }

  byId("dayCount").textContent = String(USGS_DAY.length);
  drawWorld();
  select(0);
  drawBaltic();
  window.addEventListener("resize", drawLeader);
  document.fonts?.ready.then(drawLeader);
})();
