/* Northern AZ Flash Flood Analog Tool — Hydrograph Viewer & Comparison UI */

const state = {
  catalog: null,
  filteredEvents: [],
  selectedEventId: null,
  compareEventId: "",
  qpeSource: "mrms",
  tz: "MST",
  showCfs: true,
  showStage: true,
  chart: null,
};

// DOM references
const el = {
  qpeSourceSelect: document.getElementById("qpeSourceSelect"),
  tzSelect: document.getElementById("tzSelect"),
  basinFilter: document.getElementById("basinFilter"),
  seasonFilter: document.getElementById("seasonFilter"),
  sortSelect: document.getElementById("sortSelect"),
  catalogMeta: document.getElementById("catalogMeta"),
  eventList: document.getElementById("eventList"),
  emptyState: document.getElementById("emptyState"),
  eventDetail: document.getElementById("eventDetail"),
  detailTitle: document.getElementById("detailTitle"),
  detailSub: document.getElementById("detailSub"),
  detailBadges: document.getElementById("detailBadges"),
  kpiPeakCfs: document.getElementById("kpiPeakCfs"),
  kpiBaseCfs: document.getElementById("kpiBaseCfs"),
  kpiStageRise: document.getElementById("kpiStageRise"),
  kpiStageRange: document.getElementById("kpiStageRange"),
  kpiTimeToPeak: document.getElementById("kpiTimeToPeak"),
  kpiPeakTime: document.getElementById("kpiPeakTime"),
  kpiQpeLabel: document.getElementById("kpiQpeLabel"),
  kpiQpeVal: document.getElementById("kpiQpeVal"),
  kpiQpeSub: document.getElementById("kpiQpeSub"),
  toggleCfs: document.getElementById("toggleCfs"),
  toggleStage: document.getElementById("toggleStage"),
  compareSelect: document.getElementById("compareSelect"),
  compareNote: document.getElementById("compareNote"),
  hydroChart: document.getElementById("hydroChart"),
};

// --- Formatting Helpers ------------------------------------------------------

function formatNumber(val, decimals = 0) {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  return Number(val).toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function formatTimestamp(isoStr, tz = state.tz) {
  if (!isoStr) return "—";
  const d = new Date(isoStr);
  if (tz === "MST") {
    // Arizona is permanently UTC-7 (no DST)
    const mst = new Date(d.getTime() - 7 * 3600 * 1000);
    const yyyy = mst.getUTCFullYear();
    const mm = String(mst.getUTCMonth() + 1).padStart(2, "0");
    const dd = String(mst.getUTCDate()).padStart(2, "0");
    const hh = String(mst.getUTCHours()).padStart(2, "0");
    const min = String(mst.getUTCMinutes()).padStart(2, "0");
    return `${yyyy}-${mm}-${dd} ${hh}:${min} MST`;
  }
  return isoStr.replace("T", " ").replace("Z", " UTC");
}

function formatShortDate(isoStr) {
  return formatTimestamp(isoStr).slice(0, 10);
}

function seasonLabel(season) {
  return season === "monsoon" ? "Monsoon" : "Cool Season";
}

// --- Data Loading ------------------------------------------------------------

async function init() {
  try {
    const res = await fetch("./data/usgs_events.json", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status} loading usgs_events.json`);
    state.catalog = await res.json();

    populateBasinFilter(state.catalog.basins || []);
    wireListeners();
    applyFiltersAndRender();
  } catch (err) {
    el.catalogMeta.textContent = `Error loading data: ${err.message}`;
    el.emptyState.innerHTML =
      `Could not load <code>docs/data/usgs_events.json</code>.<br/>` +
      `Push to GitHub Pages (or open via VS Code Live Server) so browser fetch is allowed.`;
  }
}

function populateBasinFilter(basins) {
  basins.forEach((b) => {
    const opt = document.createElement("option");
    opt.value = b.short_name;
    opt.textContent = b.name;
    el.basinFilter.appendChild(opt);
  });
}

function wireListeners() {
  el.qpeSourceSelect.addEventListener("change", () => {
    state.qpeSource = el.qpeSourceSelect.value;
    renderSelectedEvent();
  });

  el.tzSelect.addEventListener("change", () => {
    state.tz = el.tzSelect.value;
    renderEventList();
    renderSelectedEvent();
  });

  el.basinFilter.addEventListener("change", applyFiltersAndRender);
  el.seasonFilter.addEventListener("change", applyFiltersAndRender);
  el.sortSelect.addEventListener("change", applyFiltersAndRender);

  el.toggleCfs.addEventListener("change", () => {
    state.showCfs = el.toggleCfs.checked;
    renderChart();
  });

  el.toggleStage.addEventListener("change", () => {
    state.showStage = el.toggleStage.checked;
    renderChart();
  });

  el.compareSelect.addEventListener("change", () => {
    state.compareEventId = el.compareSelect.value;
    renderChart();
  });
}

// --- Filtering & List Rendering ----------------------------------------------

function applyFiltersAndRender() {
  const basinVal = el.basinFilter.value;
  const seasonVal = el.seasonFilter.value;
  const sortVal = el.sortSelect.value;

  let list = [...(state.catalog.events || [])];

  if (basinVal !== "all") {
    list = list.filter((e) => e.short_name === basinVal);
  }
  if (seasonVal !== "all") {
    list = list.filter((e) => e.season === seasonVal);
  }

  list.sort((a, b) => {
    if (sortVal === "cfs_desc") return (b.peak_cfs ?? -1) - (a.peak_cfs ?? -1);
    if (sortVal === "rise_desc") return (b.stage_rise_ft ?? 0) - (a.stage_rise_ft ?? 0);
    if (sortVal === "ttp_asc") return (a.time_to_peak_hours ?? 999) - (b.time_to_peak_hours ?? 999);
    return b.peak_time.localeCompare(a.peak_time);
  });

  state.filteredEvents = list;

  const dr = state.catalog.date_range || {};
  el.catalogMeta.textContent =
    `Showing ${list.length} of ${state.catalog.event_count} events (${dr.start || "?"} to ${dr.end || "?"})`;

  if (!list.some((e) => e.event_id === state.selectedEventId)) {
    state.selectedEventId = list.length ? list[0].event_id : null;
    state.compareEventId = "";
  }

  renderEventList();
  renderSelectedEvent();
}

function renderEventList() {
  el.eventList.innerHTML = "";

  if (!state.filteredEvents.length) {
    el.eventList.innerHTML = `<div class="empty-state">No events match these filters.</div>`;
    return;
  }

  state.filteredEvents.forEach((ev) => {
    const card = document.createElement("div");
    card.className = "event-item" + (ev.event_id === state.selectedEventId ? " active" : "");
    card.addEventListener("click", () => {
      state.selectedEventId = ev.event_id;
      state.compareEventId = "";
      renderEventList();
      renderSelectedEvent();
    });

    const cfsText = ev.peak_cfs !== null ? `${formatNumber(ev.peak_cfs, 0)} cfs` : "cfs n/a";
    card.innerHTML = `
      <div class="event-item-top">
        <span class="event-basin">${ev.basin_name}</span>
        <span class="badge badge-${ev.season}">${seasonLabel(ev.season)}</span>
      </div>
      <div class="event-date">${formatTimestamp(ev.peak_time)}</div>
      <div class="event-metrics">
        <span>Peak: <strong>${cfsText}</strong></span>
        <span>Rise: <strong>+${formatNumber(ev.stage_rise_ft, 2)} ft</strong></span>
      </div>
    `;
    el.eventList.appendChild(card);
  });
}

// --- Detail Panel & Analog Selector ------------------------------------------

function getEventById(id) {
  return (state.catalog.events || []).find((e) => e.event_id === id) || null;
}

function renderSelectedEvent() {
  const ev = getEventById(state.selectedEventId);
  if (!ev) {
    el.emptyState.classList.remove("hidden");
    el.eventDetail.classList.add("hidden");
    return;
  }

  el.emptyState.classList.add("hidden");
  el.eventDetail.classList.remove("hidden");

  el.detailTitle.textContent = `${ev.basin_name} — ${formatShortDate(ev.peak_time)}`;
  el.detailSub.textContent = `${ev.site_id} • Event ID: ${ev.event_id}`;
  el.detailBadges.innerHTML = `<span class="badge badge-${ev.season}">${seasonLabel(ev.season)}</span>`;

  el.kpiPeakCfs.textContent = ev.peak_cfs !== null ? `${formatNumber(ev.peak_cfs, 0)} cfs` : "N/A";
  el.kpiBaseCfs.textContent =
    ev.base_cfs !== null ? `Base: ${formatNumber(ev.base_cfs, 1)} cfs` : "Base: N/A";

  el.kpiStageRise.textContent = `+${formatNumber(ev.stage_rise_ft, 2)} ft`;
  el.kpiStageRange.textContent =
    `${formatNumber(ev.base_stage_ft, 2)} ft → ${formatNumber(ev.peak_stage_ft, 2)} ft`;

  el.kpiTimeToPeak.textContent = `${formatNumber(ev.time_to_peak_hours, 2)} hrs`;
  el.kpiPeakTime.textContent = `Peak: ${formatTimestamp(ev.peak_time)}`;

  // QPE Card (reads modular slot for active radar source)
  const qpeLabel = state.qpeSource === "mrms" ? "MRMS RadarOnly QPE" : "KFSX Dual-Pol QPE";
  el.kpiQpeLabel.textContent = qpeLabel;
  const qpeObj = ev.qpe_features ? ev.qpe_features[state.qpeSource] : null;
  if (qpeObj && qpeObj.basin_mean_in !== undefined) {
    el.kpiQpeVal.textContent = `${formatNumber(qpeObj.basin_mean_in, 2)}" mean`;
    el.kpiQpeSub.textContent = `Max: ${formatNumber(qpeObj.basin_max_in, 2)}" • 1-hr peak: ${formatNumber(qpeObj.peak_1hr_in, 2)}"`;
  } else {
    el.kpiQpeVal.textContent = "Pending";
    el.kpiQpeSub.textContent =
      state.qpeSource === "mrms" ? "Awaiting MRMS ingest" : "KFSX phase on hold";
  }

  // Populate same-basin analog comparison dropdown
  const peers = (state.catalog.events || []).filter(
    (other) => other.short_name === ev.short_name && other.event_id !== ev.event_id
  );
  el.compareSelect.innerHTML = `<option value="">None (Single Event)</option>`;
  peers.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.event_id;
    const cfsTxt = p.peak_cfs !== null ? `${formatNumber(p.peak_cfs, 0)} cfs` : "cfs n/a";
    opt.textContent = `${formatShortDate(p.peak_time)} (${seasonLabel(p.season)} | ${cfsTxt} | +${p.stage_rise_ft} ft)`;
    if (p.event_id === state.compareEventId) opt.selected = true;
    el.compareSelect.appendChild(opt);
  });

  renderChart();
}

// --- Hydrograph Rendering (Chart.js) -----------------------------------------

function toRelativeHours(isoStr, baseIsoStr) {
  return (new Date(isoStr).getTime() - new Date(baseIsoStr).getTime()) / 3600000;
}

function shiftForDisplay(isoStr) {
  const ms = new Date(isoStr).getTime();
  return state.tz === "MST" ? ms - 7 * 3600 * 1000 : ms;
}

function renderChart() {
  const primary = getEventById(state.selectedEventId);
  if (!primary) return;

  const analog = state.compareEventId ? getEventById(state.compareEventId) : null;
  const isCompareMode = Boolean(analog);

  if (isCompareMode) {
    el.compareNote.classList.remove("hidden");
    el.compareNote.innerHTML =
      `<strong>Analog Overlay Mode:</strong> X-axis aligned to <code>t = 0 hrs</code> (pre-storm baseflow time) ` +
      `comparing <strong>${formatShortDate(primary.peak_time)}</strong> (solid) vs. ` +
      `<strong>${formatShortDate(analog.peak_time)}</strong> (dashed).`;
  } else {
    el.compareNote.classList.add("hidden");
  }

  const datasets = [];

  if (state.showCfs) {
    datasets.push({
      label: `Discharge (cfs) — ${formatShortDate(primary.peak_time)}`,
      data: primary.hydrograph.map((pt) => ({
        x: isCompareMode ? toRelativeHours(pt[0], primary.base_time) : shiftForDisplay(pt[0]),
        y: pt[2],
      })),
      borderColor: "#58a6ff",
      backgroundColor: "rgba(88, 166, 255, 0.14)",
      yAxisID: "yCfs",
      borderWidth: 2.2,
      pointRadius: 0,
      pointHoverRadius: 4,
      fill: !isCompareMode,
      spanGaps: false,
      tension: 0.15,
    });

    if (isCompareMode) {
      datasets.push({
        label: `Analog Discharge (cfs) — ${formatShortDate(analog.peak_time)}`,
        data: analog.hydrograph.map((pt) => ({
          x: toRelativeHours(pt[0], analog.base_time),
          y: pt[2],
        })),
        borderColor: "#f0883e",
        borderDash: [6, 4],
        yAxisID: "yCfs",
        borderWidth: 2,
        pointRadius: 0,
        pointHoverRadius: 4,
        fill: false,
        spanGaps: false,
        tension: 0.15,
      });
    }
  }

  if (state.showStage) {
    datasets.push({
      label: `Stage (ft) — ${formatShortDate(primary.peak_time)}`,
      data: primary.hydrograph.map((pt) => ({
        x: isCompareMode ? toRelativeHours(pt[0], primary.base_time) : shiftForDisplay(pt[0]),
        y: pt[1],
      })),
      borderColor: "#3fb950",
      yAxisID: "yStage",
      borderWidth: 2,
      pointRadius: 0,
      pointHoverRadius: 4,
      fill: false,
      spanGaps: false,
      tension: 0.15,
    });

    if (isCompareMode) {
      datasets.push({
        label: `Analog Stage (ft) — ${formatShortDate(analog.peak_time)}`,
        data: analog.hydrograph.map((pt) => ({
          x: toRelativeHours(pt[0], analog.base_time),
          y: pt[1],
        })),
        borderColor: "#d29922",
        borderDash: [4, 4],
        yAxisID: "yStage",
        borderWidth: 1.8,
        pointRadius: 0,
        pointHoverRadius: 4,
        fill: false,
        spanGaps: false,
        tension: 0.15,
      });
    }
  }

  const xScale = isCompareMode
    ? {
        type: "linear",
        title: { display: true, text: "Hours Relative to Pre-Storm Baseflow (t = 0)", color: "#8b949e" },
        grid: { color: "rgba(48, 54, 61, 0.5)" },
        ticks: { color: "#8b949e", callback: (v) => `${v >= 0 ? "+" : ""}${v}h` },
      }
    : {
        type: "time",
        time: { tooltipFormat: "yyyy-MM-dd HH:mm" },
        title: { display: true, text: state.tz === "MST" ? "Arizona Time (MST)" : "UTC Time", color: "#8b949e" },
        grid: { color: "rgba(48, 54, 61, 0.5)" },
        ticks: { color: "#8b949e", maxRotation: 0, autoSkipPadding: 18 },
      };

  if (state.chart) state.chart.destroy();

  state.chart = new Chart(el.hydroChart.getContext("2d"), {
    type: "line",
    data: { datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      plugins: {
        legend: { labels: { color: "#e6edf3", boxWidth: 18 } },
        tooltip: {
          backgroundColor: "#1c222b",
          borderColor: "#30363d",
          borderWidth: 1,
          titleColor: "#e6edf3",
          bodyColor: "#e6edf3",
        },
      },
      scales: {
        x: xScale,
        yCfs: {
          type: "linear",
          position: "left",
          display: state.showCfs,
          beginAtZero: true,
          title: { display: true, text: "Discharge (cfs)", color: "#58a6ff" },
          grid: { color: "rgba(48, 54, 61, 0.5)" },
          ticks: { color: "#58a6ff" },
        },
        yStage: {
          type: "linear",
          position: "right",
          display: state.showStage,
          title: { display: true, text: "Gage Height / Stage (ft)", color: "#3fb950" },
          grid: { drawOnChartArea: !state.showCfs, color: "rgba(48, 54, 61, 0.5)" },
          ticks: { color: "#3fb950" },
        },
      },
    },
  });
}

document.addEventListener("DOMContentLoaded", init);