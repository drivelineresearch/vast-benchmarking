"use strict";

(() => {
  function openHistory() {
    if (location.hash === "#history") document.querySelector("#history details")?.setAttribute("open", "");
  }
  window.addEventListener("hashchange", openHistory);
  openHistory();
  const scores = document.querySelector("#scores");
  if (!scores) return;
  const rows = Array.from(scores.rows);
  const sort = document.querySelector("#sort");
  const job = document.querySelector("#job");
  const pick = document.querySelector("#pick");
  const checks = Array.from(scores.querySelectorAll('input[name="rental"]'));
  const chart = document.querySelector("#plot");
  const readout = document.querySelector("#readout");
  const fmt = (value, digits) => value.toLocaleString("en-US", {
    minimumFractionDigits: digits, maximumFractionDigits: digits
  });

  function order() {
    const field = sort.value;
    const direction = field === "rate" ? 1 : -1;
    const ranked = [...rows].sort((a, b) => {
      const x = a.dataset[field];
      const y = b.dataset[field];
      if (!x || !y) return Number(Boolean(y)) - Number(Boolean(x));
      return direction * (Number(x) - Number(y));
    });
    scores.append(...ranked);
  }
  function elapsed(seconds) {
    if (seconds < 0.1) return "<0.1 s";
    if (seconds < 60) return fmt(seconds, 1) + " s";
    const rounded = Math.round(seconds);
    if (rounded < 3600) return Math.floor(rounded / 60) + " min " + rounded % 60 + " s";
    const minutes = Math.round(seconds / 60);
    return fmt(Math.floor(minutes / 60), 0) + " h " + minutes % 60 + " min";
  }
  function estimate() {
    const count = job.valueAsNumber;
    for (const row of rows) {
      const { rate, score } = row.dataset;
      const hours = count / Number(score) / Number(job.dataset.factor);
      const valid = job.validity.valid && Number.isFinite(hours) && hours > 0;
      row.querySelector(".duration").textContent = valid ? elapsed(hours * 3600) : "";
      const cost = hours * Number(rate);
      row.querySelector(".estimate").textContent = valid && rate && Number.isFinite(cost) && cost > 0
        ? (cost < 0.001 ? "<$0.001" : "$" + fmt(cost, 3))
        : "Unavailable";
    }
  }
  function selection() {
    const n = checks.filter(box => box.checked).length;
    for (const box of checks) {
      box.disabled = n >= 4 && !box.checked;
      box.closest("tr").classList.toggle("chosen", box.checked);
    }
    pick.querySelector("button").disabled = n < 1;
    document.querySelector("#selection").textContent = n ? n + " of 4 selected" : "Select up to 4 machines";
  }

  const points = new Map();
  function focus(row) {
    for (const [entry, point] of points) {
      entry.classList.toggle("highlight", entry === row);
      point.setAttribute("r", entry === row ? 8 : 5);
    }
    readout.textContent = row ? points.get(row).getAttribute("aria-label") : "Select a point to see its run.";
  }
  function draw() {
    const width = chart.clientWidth;
    if (!width) return;
    const left = 63, right = width - 24, bottom = 117, top = 14;
    const price = Number(chart.dataset.max);
    const ceiling = Math.ceil(price * 4) / 4;
    const peak = Number(chart.dataset.top);
    const axis = (value) => value >= 1000
      ? fmt(value / 1000, 1) + "k" : fmt(value, value < 10 ? 1 : 0);
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 " + width + " 147");
    svg.setAttribute("aria-label", "Hourly cost in dollars and speed in " + chart.dataset.unit);
    function add(type, attrs, parent = svg) {
      const element = document.createElementNS(svg.namespaceURI, type);
      for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
      parent.append(element);
      return element;
    }
    for (const tick of [0, 0.5, 1]) {
      const y = bottom - (bottom - top) * tick;
      const x = left + (right - left) * tick;
      add("line", {x1: left, x2: right, y1: y, y2: y});
      add("text", {x: left - 11, y: y + 4, "text-anchor":"end"}).textContent = axis(peak * tick);
      add("text", {x, y: bottom + 23, "text-anchor":"middle"}).textContent = "$" + fmt(ceiling * tick, 2);
    }
    points.clear();
    for (const row of rows.filter(row => row.dataset.rate).sort((a,b) =>
      Number(a.dataset.optimal === "yes") - Number(b.dataset.optimal === "yes"))) {
      const { name, rate, score, optimal } = row.dataset;
      const label = name + " · $" + fmt(+rate,3) + "/h · " + fmt(+score,2) + " " + chart.dataset.unit;
      const link = add("a", {href: row.querySelector("th a").getAttribute("href"), "aria-label": label});
      const point = add("circle", {
        cx: left + Number(rate) / ceiling * (right - left),
        cy: bottom - Number(score) / peak * (bottom - top),
        r: 5, class: optimal === "yes" ? "efficient" : "regular", "aria-label":label
      }, link);
      points.set(row, point);
      for (const [event, active] of [["mouseenter",true],["mouseleave",false],["focus",true],["blur",false]]) {
        link.addEventListener(event, () => focus(active ? row : null));
      }
    }
    chart.replaceChildren(svg);
  }
  if (chart) {
    for (const row of rows.filter(row => row.dataset.rate)) {
      row.addEventListener("mouseenter", () => focus(row));
      row.addEventListener("mouseleave", () => focus(null));
    }
    draw();
    new ResizeObserver(draw).observe(chart);
  }
  function restore() {
    order();
    selection();
    if (job) estimate();
  }
  // Share the sort and workload size without reloading or starting a benchmark.
  function shareView() {
    const url = new URL(location.href);
    if (sort.value === "score") url.searchParams.delete("sort");
    else url.searchParams.set("sort", sort.value);
    if (job && job.value && job.validity.valid && job.value !== job.defaultValue) {
      url.searchParams.set("job", job.value);
    } else url.searchParams.delete("job");
    history.replaceState(null, "", url);
  }
  const query = new URLSearchParams(location.search);
  const field = query.get("sort");
  if (Array.from(sort.options).some(option => option.value === field)) sort.value = field;
  if (job && query.has("job")) {
    job.value = query.get("job");
    if (!job.value || !job.validity.valid) job.value = job.defaultValue;
  }
  scores.addEventListener("change", selection);
  sort.addEventListener("change", () => { order(); shareView(); });
  if (job) {
    job.addEventListener("input", estimate);
    job.addEventListener("change", shareView);
  }
  window.addEventListener("pageshow", restore);
  restore();
})();
