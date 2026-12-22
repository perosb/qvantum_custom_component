/**
 * Qvantum adaptive heating-curve card.
 *
 * Visualizes the custom heating-curve module of the Qvantum integration:
 * frozen baseline, computed shadow curve, the seven points actually written
 * to the pump, the shared adjustment term breakdown and the control state.
 *
 * Loaded from `/qvantum/qvantum-curve-card.js` (registered by the
 * integration) or copied to `config/www/` and referenced as
 * `/local/qvantum-curve-card.js`. No build step, no dependencies.
 */

const CARD_VERSION = "1.0.4";

/** Outdoor temperature → the ``curve_*`` key the trim layer is keyed by. */
const trimKey = (outdoor) =>
  outdoor < 0 ? `curve_minus_${Math.abs(outdoor)}` : `curve_${outdoor}`;

/** Metric keys (unique_id suffix) → outdoor temperature for the seven points. */
const POINT_METRICS = [
  { metric: "adaptive_curve_30", outdoor: 30, slug: "adaptive_curve_01_30" },
  { metric: "adaptive_curve_20", outdoor: 20, slug: "adaptive_curve_02_20" },
  { metric: "adaptive_curve_10", outdoor: 10, slug: "adaptive_curve_03_10" },
  { metric: "adaptive_curve_0", outdoor: 0, slug: "adaptive_curve_04_0" },
  {
    metric: "adaptive_curve_minus_10",
    outdoor: -10,
    slug: "adaptive_curve_05_minus_10",
  },
  {
    metric: "adaptive_curve_minus_20",
    outdoor: -20,
    slug: "adaptive_curve_06_minus_20",
  },
  {
    metric: "adaptive_curve_minus_30",
    outdoor: -30,
    slug: "adaptive_curve_07_minus_30",
  },
];

const ADJUSTMENT_METRIC = "adaptive_curve_adjustment";
const DEVIATION_METRIC = "adaptive_curve_deviation";
const SOLAR_METRIC = "adaptive_curve_solar_model";
//: ``trim_evidence`` lives on the coverage sensor, not on the deviation one —
//: the card read it from ``dev`` and the footer therefore never rendered on a
//: real installation, only in a harness that put the attribute where the code
//: expected it.
const COVERAGE_METRIC = "adaptive_curve_coverage";
//: The one entity that answers "what should I do": a verdict from the signed
//: room error, `unknown` until it has a day of it.
const ADVICE_METRIC = "adaptive_curve_advice";
const SWITCH_METRIC = "adaptive_curve_control";
const SELECT_METRIC = "curve_type_heating";

const KNOWN_METRICS = [
  ...POINT_METRICS.map((p) => p.metric),
  ADJUSTMENT_METRIC,
  DEVIATION_METRIC,
  SOLAR_METRIC,
  COVERAGE_METRIC,
  ADVICE_METRIC,
  SWITCH_METRIC,
  SELECT_METRIC,
];

/**
 * Stable entity-id slug per metric, used only when the entity registry is not
 * exposed to the card (older frontend). The select uses a translated slug, so
 * it is intentionally absent here and resolved via the registry.
 */
const METRIC_SLUGS = {
  ...Object.fromEntries(POINT_METRICS.map((p) => [p.metric, p.slug])),
  [ADJUSTMENT_METRIC]: "adaptive_curve_adjustment",
  [DEVIATION_METRIC]: "adaptive_curve_deviation",
  [SOLAR_METRIC]: "adaptive_curve_solar_model",
  [COVERAGE_METRIC]: "adaptive_curve_coverage",
  [ADVICE_METRIC]: "adaptive_curve_advice",
  [SWITCH_METRIC]: "adaptive_curve_control",
};

const STRINGS = {
  en: {
    baseline: "Baseline (frozen)",
    shadow: "Computed (shadow)",
    pump: "Pump table",
    band: (n) => `±${n} °C write band`,
    operating: "Operating point",
    active: "Active",
    shadowMode: "Shadow",
    ready: "Ready",
    notReady: "Not ready",
    noData: "No data",
    blocker: "blocker",
    writeBlocked: "No write",
    writeBlockedReason: {
      not_writable: "writes disabled",
      no_device_id: "no device",
      pump_left_user_defined: "pump left User defined",
      table_invalid: "table outside limits",
      dead_band: "within write band",
      outside_reach: "outside reach",
      no_baseline: "no baseline",
    },
    pumpUser: "Pump: User defined",
    pumpAuto: "Pump: Auto",
    userCurveNote:
      "The pump runs a user-defined table and the integration is not writing — " +
      "this compares our baseline with your table, not a readiness verdict.",
    clamped: "Clamped to supply limits",
    capped: "Indoor cap",
    trust: "Solar trust",
    learned: "Baseline learned",
    extrapolated: "extrapolated",
    trimEvidence: "Trim evidence",
    trimPerKnot: "Trims per knot",
    capBand: "Indoor cap",
    roomError: "room error 24 h",
    tOutdoor: "Outdoor",
    tSolar: "Solar",
    tCop: "COP",
    tPrecharge: "Pre-charge",
    tRoomIntegral: "Room error",
    tWind: "Wind",
    off: "off",
    tLoad: "Load",
    tInternalGain: "Internal gains",
    noGainProfile: "no valid profile",
    tTrims: "Trims",
    tTotal: "Total",
    outdoorAxis: "Outdoor temperature (°C)",
    waiting: "Waiting for curve data…",
    notFound: "Qvantum adaptive curve entities not found.",
    hours: "h",
    days: "d",
    advice: { reduce: "Reduce", ok: "OK", increase: "Increase" },
    adviceMedian: "median",
    lastWrite: "Last write",
  },
  sv: {
    baseline: "Baslinje (fryst)",
    shadow: "Beräknad (skugga)",
    pump: "Pumpens tabell",
    band: (n) => `±${n} °C skrivband`,
    operating: "Driftpunkt",
    active: "Aktiv",
    shadowMode: "Skugga",
    ready: "Redo",
    notReady: "Inte redo",
    noData: "Ingen data",
    blocker: "blockerare",
    writeBlocked: "Ingen skrivning",
    writeBlockedReason: {
      not_writable: "skrivning avstängd",
      no_device_id: "enhet saknas",
      pump_left_user_defined: "pumpen lämnade egen tabell",
      table_invalid: "tabell utanför gränser",
      dead_band: "inom skrivband",
      outside_reach: "utanför räckvidd",
      no_baseline: "ingen baslinje",
    },
    pumpUser: "Pump: egen tabell",
    pumpAuto: "Pump: Auto",
    userCurveNote:
      "Pumpen kör en egen tabell och integrationen styr inte — jämförelsen är " +
      "vår baslinje mot din tabell, inte ett readiness-omdöme.",
    clamped: "Klämd mot gränser",
    capped: "Inomhustak",
    trust: "Sol-tilltro",
    learned: "Baslinje inlärd",
    extrapolated: "extrapolerade",
    trimEvidence: "Trim-eviden",
    trimPerKnot: "Trimmar per knut",
    capBand: "Inomhustak",
    roomError: "rumfel 24 h",
    tOutdoor: "Ute",
    tSolar: "Sol",
    tCop: "COP",
    tPrecharge: "Förladdning",
    tRoomIntegral: "Rumsfel",
    tWind: "Vind",
    off: "av",
    tLoad: "Last",
    tInternalGain: "Interna laster",
    noGainProfile: "ingen giltig profil",
    tTrims: "Trimmar",
    tTotal: "Totalt",
    outdoorAxis: "Utetemperatur (°C)",
    waiting: "Väntar på kurvdata…",
    notFound: "Qvantum adaptiva kurventiteter hittades inte.",
    hours: "h",
    days: "d",
    advice: { reduce: "Sänk", ok: "OK", increase: "Höj" },
    adviceMedian: "median",
    lastWrite: "Senaste skrivning",
  },
};

/** Chip text for the internal-gain term: enabled but without a valid profile
 * is not the same state as switched off, and must not read as "off". */
const internalGainChip = (enabled, valid, value, t) => {
  if (!enabled) {
    return { label: `${t.tInternalGain} (${t.off})`, text: "–", idle: true };
  }
  const kelvin =
    value === null || value === undefined ? "–" : `${signed(value)} K`;
  return {
    label: t.tInternalGain,
    text: valid ? kelvin : `${kelvin} · ${t.noGainProfile}`,
    idle: false,
  };
};

const esc = (value) =>
  String(value).replace(
    /[&<>"']/g,
    (c) =>
      ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      })[c],
  );

const num = (value) => {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
};

const attr = (state, key) => {
  if (!state || !state.attributes) return null;
  return state.attributes[key];
};

const fmt = (value, digits = 1) =>
  value === null || value === undefined ? "–" : Number(value).toFixed(digits);

const signed = (value, digits = 1) =>
  value === null || value === undefined
    ? "–"
    : `${value >= 0 ? "+" : ""}${Number(value).toFixed(digits)}`;

/** Evenly spaced, human-friendly ticks. */
function niceTicks(min, max, count) {
  if (!(max > min) || count < 2) return [min];
  const raw = (max - min) / (count - 1);
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  const step = (norm >= 5 ? 10 : norm >= 2 ? 5 : norm >= 1 ? 2 : 1) * mag;
  const start = Math.ceil(min / step) * step;
  const ticks = [];
  for (let v = start; v <= max + 1e-9; v += step)
    ticks.push(Math.round(v * 100) / 100);
  return ticks;
}

/**
 * The trim in force at an outdoor temperature.
 *
 * Each knot applies at its own outdoor temperature, so the value that acts
 * now is the interpolation between the two bracketing knots -- never the sum
 * over the axis, which has no physical meaning. `at` is the measured air
 * temperature (not the outdoor *term*, which is clamped to ±1 K). A missing
 * reading falls back to the largest correction, signed by the sum.
 */
function trimInForce(knots, at) {
  const usable = knots
    .filter((p) => p.trim !== null && p.trim !== undefined)
    .sort((x, y) => x.outdoor - y.outdoor);
  if (!usable.length) return 0;
  if (at === null || at === undefined) {
    return (
      Math.max(...usable.map((p) => Math.abs(p.trim))) *
      Math.sign(usable.reduce((acc, p) => acc + p.trim, 0) || 1)
    );
  }
  if (at <= usable[0].outdoor) return usable[0].trim;
  if (at >= usable[usable.length - 1].outdoor) return usable[usable.length - 1].trim;
  for (let i = 0; i < usable.length - 1; i += 1) {
    const lo = usable[i];
    const hi = usable[i + 1];
    if (at >= lo.outdoor && at <= hi.outdoor) {
      const span = hi.outdoor - lo.outdoor;
      if (span === 0) return lo.trim;
      return lo.trim + ((at - lo.outdoor) * (hi.trim - lo.trim)) / span;
    }
  }
  return 0;
}

/**
 * The write-decision chip text, or null when there is nothing to say.
 *
 * Not gated on `active`: the vetoes that also revert the curve (writes
 * disabled, no device, pump left User defined, invalid table) are set on the
 * snapshot that lands the module in shadow, so an `active` gate would hide the
 * very reasons that stopped the writes.
 */
/** One-line summary of the last applied write, or null without a journal. */
function lastWriteLine(model, t) {
  const journal = model.writeJournal || [];
  if (!journal.length) return null;
  const last = journal[journal.length - 1];
  const from =
    last.from_c === null || last.from_c === undefined
      ? "–"
      : fmt(last.from_c, 0);
  return `${t.lastWrite}: ${last.knot} ${from}→${fmt(last.to_c, 0)} (${last.driver})`;
}

function writeBlockedChip(model, t) {
  if (!model.writeBlockedBy) return null;
  const reason =
    (t.writeBlockedReason || {})[model.writeBlockedBy] || model.writeBlockedBy;
  return `${t.writeBlocked}: ${reason}`;
}

class QvantumCurveCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = undefined;
    this._sig = "";
    this._width = 520;
    this._observer = null;
  }

  static get version() {
    return CARD_VERSION;
  }

  setConfig(config) {
    if (!config) throw new Error("Invalid configuration");
    this._config = {
      title: "Värmekurva",
      entity: "",
      min_outdoor: -30,
      max_outdoor: 30,
      min_supply: null,
      max_supply: null,
      band: 0.75,
      show_baseline: true,
      show_shadow: true,
      show_pump: true,
      show_band: true,
      show_grid: true,
      operating_point: null,
      entities: null,
      language: "auto",
      ...config,
    };
    this._sig = "";
  }

  set hass(hass) {
    this._hass = hass;
    this._maybeRender();
  }

  connectedCallback() {
    if (!this._observer && typeof ResizeObserver !== "undefined") {
      this._observer = new ResizeObserver((entries) => {
        const width = entries[0]?.contentRect?.width;
        if (width && Math.abs(width - this._width) > 2) {
          this._width = width;
          this._render();
        }
      });
      this._observer.observe(this);
    }
  }

  disconnectedCallback() {
    if (this._observer) {
      this._observer.disconnect();
      this._observer = null;
    }
  }

  getCardSize() {
    return 9;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  _strings() {
    const lang = this._config.language;
    const active =
      lang === "auto" ? (this._hass?.language || "en").slice(0, 2) : lang;
    return STRINGS[active] || STRINGS.en;
  }

  _registryEntries() {
    const entities = this._hass?.entities;
    if (!entities) return [];
    return Object.values(entities);
  }

  _entryId(entry) {
    return entry?.entity_id ?? entry?.ei ?? null;
  }

  /**
   * Metric for a registry entry, or null.
   *
   * HA 2026.9+ exposes the display registry as `hass.entities`: entries carry
   * `platform` and `translation_key` but no `unique_id` (HA core encodes
   * `pl`/`tk`/`ei`). Older frontends and tests expose the full entry with
   * `unique_id`, so both shapes are accepted.
   */
  _metricOf(entry) {
    if (!entry) return null;
    const platform = entry.platform ?? entry.pl;
    if (platform && platform !== "qvantum") return null;
    const translationKey = entry.translation_key ?? entry.tk;
    if (translationKey && KNOWN_METRICS.includes(translationKey)) {
      return translationKey;
    }
    const uid = entry.unique_id;
    if (uid && uid.startsWith("qvantum_")) {
      for (const metric of KNOWN_METRICS) {
        if (uid.startsWith(`qvantum_${metric}_`)) return metric;
      }
    }
    return null;
  }

  /** Resolve the anchor entity and the sibling map of metric → entity_id. */
  _resolveEntities() {
    const hass = this._hass;
    if (!hass) return { anchor: null, map: {} };

    // The registry object is stable between registry updates, so reuse the
    // resolution instead of walking it on every `hass` push.
    const source = hass.entities || null;
    if (
      this._resolved &&
      this._resolvedSource === source &&
      this._resolvedEntity === this._config.entity &&
      this._resolvedOverrides === this._config.entities
    ) {
      return this._resolved;
    }

    const entries = this._registryEntries();
    const map = {};
    // Explicit overrides win.
    if (this._config.entities) {
      for (const [metric, entityId] of Object.entries(this._config.entities)) {
        if (entityId) map[metric] = entityId;
      }
    }

    // `single_config_entry`: exactly one Qvantum device, so a known metric is
    // unambiguous and needs no device scoping.
    for (const entry of entries) {
      const metric = this._metricOf(entry);
      const id = this._entryId(entry);
      if (metric && id && !map[metric]) map[metric] = id;
    }

    // No registry (or nothing matched): match state entity ids by slug.
    if (!Object.keys(map).length) {
      const stateIds = Object.keys(hass.states);
      for (const metric of KNOWN_METRICS) {
        const slug = METRIC_SLUGS[metric];
        if (!slug || map[metric]) continue;
        const hit = stateIds.find((id) => id.includes(slug));
        if (hit) map[metric] = hit;
      }
    }

    let anchor = this._config.entity || null;
    if (anchor && !hass.states[anchor]) anchor = null;
    if (!anchor) anchor = map[ADJUSTMENT_METRIC] || null;
    if (!anchor) {
      anchor =
        Object.keys(hass.states).find((id) =>
          id.includes("adaptive_curve_adjustment"),
        ) || null;
    }
    if (!anchor) anchor = Object.values(map)[0] || null;

    this._resolved = { anchor, map };
    this._resolvedSource = source;
    this._resolvedEntity = this._config.entity;
    this._resolvedOverrides = this._config.entities;
    return this._resolved;
  }

  _signature(anchor, map) {
    const hass = this._hass;
    const parts = [anchor || "", this._config.language, this._width];
    for (const metric of Object.keys(map)) {
      const state = hass.states[map[metric]];
      if (!state) {
        parts.push(`${metric}:missing`);
        continue;
      }
      parts.push(
        `${metric}:${state.state}:${JSON.stringify(state.attributes)}`,
      );
    }
    return parts.join("|");
  }

  _maybeRender() {
    if (!this._hass) return;
    const { anchor, map } = this._resolveEntities();
    const sig = this._signature(anchor, map);
    if (sig === this._sig) return;
    this._sig = sig;
    this._renderModel(anchor, map);
  }

  _render() {
    if (!this._hass) return;
    const { anchor, map } = this._resolveEntities();
    this._renderModel(anchor, map);
  }

  _renderModel(anchor, map) {
    const t = this._strings();
    const root = this.shadowRoot;

    if (!anchor) {
      root.innerHTML = `
        <style>${this._style()}</style>
        <ha-card>
          <div class="pad muted notfound">${esc(t.notFound)}</div>
        </ha-card>`;
      return;
    }

    const model = this._collect(map);
    // The pump runs a table the integration did not author *and* the module is
    // not writing: the deviation is our baseline minus their table, so it must
    // not read like any other shadow card. Active means the table is ours.
    // `shadow` reads false when the deviation entity is missing or has not
    // published yet — absence is not evidence, so gate on a known sensor.
    const userCurveOff =
      !model.active && !model.shadow && model.known.deviation;
    const chart = model.pointCount
      ? this._svg(model)
      : `<div class="pad muted waiting">${esc(t.waiting)}${
          model.blocker
            ? ` <span class="blocker">(${esc(t.blocker)}: ${esc(model.blocker)})</span>`
            : ""
        }</div>`;

    root.innerHTML = `
      <style>${this._style()}</style>
      <ha-card${userCurveOff ? ' class="user-curve"' : ""}>
        <div class="content">
          <div class="header">
            <div class="title">${esc(this._config.title)}</div>
            ${this._legend(model, t)}
          </div>
          ${
            userCurveOff
              ? `<div class="user-curve-note">${esc(t.userCurveNote)}</div>`
              : ""
          }
          ${chart}
          ${this._status(model, t)}
          ${this._terms(model, t)}
        </div>
      </ha-card>`;
  }

  _collect(map) {
    const hass = this._hass;
    const state = (metric) =>
      map[metric] ? hass.states[map[metric]] : undefined;

    const points = POINT_METRICS.map((p) => {
      const s = state(p.metric);
      return {
        outdoor: p.outdoor,
        value: num(s?.state),
        baseline: num(attr(s, "baseline")),
        trim: num(attr(s, "trim")) ?? 0,
        // Hours behind this knot's trim: 0 means the knot gets no *new*
        // correction, not that its trim is 0 — the trims have no leak.
        evidence: num(attr(s, "evidence_hours")),
        // What the fit indicates right now, so a knot resting on 0 hours can be
        // read as pinned rather than as still being driven.
        indicated: num(attr(s, "indicated_c")),
        // A knot the weather reaches beyond the trims' own reach is the frozen
        // table's shape, not a measurement — a distinction the chart cannot
        // show by itself.
        extrapolated: attr(s, "extrapolated") === true,
        floorPinned: attr(s, "floor_pinned") === true,
      };
    }).sort((a, b) => a.outdoor - b.outdoor);

    const sel = state(SELECT_METRIC);
    const pump = Array.isArray(attr(sel, "points"))
      ? attr(sel, "points")
          .filter((p) => Array.isArray(p) && p.length >= 2)
          .map((p) => ({ outdoor: Number(p[0]), value: Number(p[1]) }))
          .sort((a, b) => a.outdoor - b.outdoor)
      : [];

    const adj = state(ADJUSTMENT_METRIC);
    const dev = state(DEVIATION_METRIC);
    const solar = state(SOLAR_METRIC);
    const coverage = state(COVERAGE_METRIC);
    const advice = state(ADVICE_METRIC);
    const sw = state(SWITCH_METRIC);

    const op = this._operatingPoint();

    const shadowValues = points.map((p) => p.value).filter((v) => v !== null);
    const pointCount = shadowValues.length;
    const known = (metric) => {
      const s = map[metric] ? hass.states[map[metric]] : undefined;
      return !!s && s.state !== "unavailable" && s.state !== "unknown";
    };

    return {
      points: points.filter((p) => p.value !== null),
      allPoints: points,
      pump,
      pointCount,
      known: {
        switch: known(SWITCH_METRIC),
        deviation: known(DEVIATION_METRIC),
        adjustment: known(ADJUSTMENT_METRIC),
        select: known(SELECT_METRIC),
        solar: known(SOLAR_METRIC),
        advice: known(ADVICE_METRIC),
      },
      advice: {
        state: advice?.state,
        median: num(attr(advice, "median_c")),
        medianAbs: num(attr(advice, "median_abs_c")),
        p90: num(attr(advice, "p90_abs_c")),
        samples: num(attr(advice, "samples")),
        appliesTo: attr(advice, "applies_to"),
        deadBand: num(attr(advice, "dead_band_c")),
        minHours: num(attr(advice, "min_hours")),
      },
      adjustment: {
        total: num(adj?.state),
        outdoor: num(attr(adj, "outdoor_c")),
        // The measured air temperature the trims are read at. `outdoor` above
        // is the outdoor *term* (K, clamped ±1), not a temperature.
        outdoorTemp: num(attr(adj, "outdoor_temp_c")),
        solar: num(attr(adj, "solar_c")),
        cop: num(attr(adj, "cop_c")),
        precharge: num(attr(adj, "precharge_c")),
        // The only term that reads the house's outcome; on by default and
        // one-sided downward, so a value here is how much of the standing
        // offset the proportional room loop leaves.
        roomIntegral: num(attr(adj, "room_integral_c")),
        roomMean: num(attr(dev, "indoor_margin_mean_c")),
        wind: num(attr(adj, "wind_c")),
        // Which terms are switched on, and what the wind term applied: since v26
        // a pair whose own gate refused it still acts through the shrinkage
        // toward the fleet prior, so "on but idle" must not be judged by
        // `wind_valid` alone.
        terms: attr(adj, "terms") || {},
        windApplied: num(attr(adj, "wind_c")) || 0,
        windValid: attr(adj, "wind_valid") === true,
        // Any usable coefficient: a winter pair can act while `wind_valid` is
        // false, so the chip must not be gated on the coupled fit alone.
        windIdentifiable: attr(adj, "wind_identifiable") === true,
        windCold: num(attr(adj, "wind_cold_hours")),
        windRequired: num(attr(adj, "wind_required_cold_hours")),
        windDays: num(attr(adj, "wind_evidence_days")),
        windDaysRequired: num(attr(adj, "wind_required_days")),
        load: num(attr(adj, "load_c")),
        internalGain: num(attr(adj, "internal_gain_c")),
        internalGainValid: attr(adj, "internal_gain_valid") === true,
        trims: attr(adj, "trims"),
        clamped: attr(adj, "clamped") === true,
        capped: attr(adj, "capped_by_indoor") === true,
        loadMean: num(attr(adj, "load_power_mean_w")),
        writeJournal: attr(adj, "write_journal") || [],
        loadCoverage: num(attr(adj, "load_power_coverage_hours")),
      },
      extrapolated: points
        .filter((p) => p.extrapolated)
        .map((p) => p.outdoor),
      trimEvidence: attr(coverage, "trim_evidence"),
      capArmed: attr(dev, "indoor_cap_armed") === true,
      ready: attr(dev, "ready") === true,
      shadow: attr(dev, "shadow") === true,
      blocker: attr(dev, "blocker"),
      writeBlockedBy: attr(dev, "write_blocked_by"),
      baselineAuto: attr(dev, "baseline_auto") === true,
      learnedHours: num(attr(dev, "baseline_learned_hours")),
      learnedMin: num(attr(dev, "baseline_outdoor_min_c")),
      learnedMax: num(attr(dev, "baseline_outdoor_max_c")),
      trust: num(solar?.state),
      active: sw?.state === "on",
      operating: op,
    };
  }

  _operatingPoint() {
    const conf = this._config.operating_point;
    if (!conf || !conf.outdoor || !conf.supply) return null;
    const outdoor = num(this._hass.states[conf.outdoor]?.state);
    const supply = num(this._hass.states[conf.supply]?.state);
    if (outdoor === null || supply === null) return null;
    return { outdoor, supply };
  }

  _style() {
    return `
      :host { display: block; }
      ha-card { overflow: hidden; }
      .content { padding: 12px 16px 16px; }
      .pad { padding: 24px 16px; }
      .muted { color: var(--secondary-text-color); }
      .waiting, .notfound { text-align: center; }
      ha-card.user-curve {
        border: 1px solid var(--warning-color, #fbbf24);
        box-shadow: inset 0 0 0 1px var(--warning-color, #fbbf24);
      }
      .user-curve-note {
        margin: 0 0 8px; padding: 6px 10px; border-radius: 8px;
        border-left: 3px solid var(--warning-color, #fbbf24);
        background: rgba(251, 191, 36, 0.14);
        color: var(--primary-text-color);
        font-size: 0.8rem; line-height: 1.35;
      }
      .header {
        display: flex; align-items: baseline; justify-content: space-between;
        flex-wrap: wrap; gap: 6px 16px; margin-bottom: 6px;
      }
      .title { font-size: 1.05rem; font-weight: 500; color: var(--primary-text-color); }
      .legend {
        display: flex; flex-wrap: wrap; gap: 4px 12px;
        font-size: 0.75rem; color: var(--secondary-text-color);
      }
      .legend span { display: inline-flex; align-items: center; gap: 5px; }
      .swatch { width: 14px; height: 0; border-top-width: 3px; border-top-style: solid; }
      .swatch.dash { border-top-style: dashed; }
      .swatch.dot { width: 9px; height: 9px; border: 0; border-radius: 50%; }
      svg { display: block; width: 100%; height: auto; }
      .axis { fill: var(--secondary-text-color); font-size: 11px; }
      .axis-title { fill: var(--secondary-text-color); font-size: 11px; }
      .status {
        display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px;
        font-size: 0.8rem;
      }
      .chip {
        display: inline-flex; align-items: center; gap: 5px;
        padding: 2px 8px; border-radius: 12px;
        background: var(--secondary-background-color, rgba(127,127,127,0.12));
        color: var(--primary-text-color); white-space: nowrap;
      }
      .chip.ok { background: rgba(67,160,71,0.18); }
      .chip.warn { background: rgba(251,192,45,0.24); }
      .chip.bad { background: rgba(229,57,53,0.18); }
      .chip .dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; }
      .terms { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
      .term.idle { opacity: 0.6; }
      .term {
        display: inline-flex; flex-direction: column; align-items: center;
        min-width: 54px; padding: 4px 8px; border-radius: 8px;
        background: var(--secondary-background-color, rgba(127,127,127,0.12));
      }
      .term .label { font-size: 0.68rem; color: var(--secondary-text-color); }
      .term .value { font-size: 0.85rem; color: var(--primary-text-color); font-variant-numeric: tabular-nums; }
      .term.total { background: color-mix(in srgb, var(--primary-color, #03a9f4) 18%, transparent); }
      .footer {
        margin-top: 8px; font-size: 0.72rem; color: var(--secondary-text-color);
        display: flex; flex-wrap: wrap; gap: 4px 14px;
      }
    `;
  }

  _legend(model, t) {
    const items = [];
    if (this._config.show_baseline)
      items.push(
        `<span><i class="swatch dash" style="border-color:var(--secondary-text-color)"></i>${esc(
          t.baseline,
        )}</span>`,
      );
    if (this._config.show_shadow)
      items.push(
        `<span><i class="swatch" style="border-color:var(--primary-color,#03a9f4)"></i>${esc(
          t.shadow,
        )}</span>`,
      );
    if (this._config.show_pump && model.pump.length)
      items.push(
        `<span><i class="swatch dot" style="background:var(--error-color,#db4437)"></i>${esc(
          t.pump,
        )}</span>`,
      );
    if (this._config.show_band && model.pointCount)
      items.push(
        `<span><i class="swatch" style="border-color:color-mix(in srgb, var(--primary-color,#03a9f4) 40%, transparent)"></i>${esc(
          t.band(this._config.band),
        )}</span>`,
      );
    if (model.operating)
      items.push(
        `<span><i class="swatch dot" style="background:var(--accent-color,#ff9800)"></i>${esc(
          t.operating,
        )}</span>`,
      );
    return `<div class="legend">${items.join("")}</div>`;
  }

  _yDomain(model) {
    const values = [];
    for (const p of model.allPoints) {
      if (p.value !== null) values.push(p.value);
      if (p.baseline !== null) values.push(p.baseline);
    }
    for (const p of model.pump) values.push(p.value);
    if (model.operating) values.push(model.operating.supply);
    if (this._config.min_supply !== null) values.push(this._config.min_supply);
    if (this._config.max_supply !== null) values.push(this._config.max_supply);
    if (!values.length) return [10, 80];
    let lo = Math.min(...values);
    let hi = Math.max(...values);
    lo -= 3;
    hi += 3;
    return [lo, hi];
  }

  _svg(model) {
    const W = Math.max(280, Math.round(this._width || 520));
    const H = 260;
    const pad = { l: 44, r: 14, t: 12, b: 34 };
    const plotW = W - pad.l - pad.r;
    const plotH = H - pad.t - pad.b;
    const xmin = num(this._config.min_outdoor) ?? -30;
    const xmax = num(this._config.max_outdoor) ?? 30;
    const [ymin, ymax] = this._yDomain(model);
    const X = (o) => pad.l + ((o - xmin) / (xmax - xmin)) * plotW;
    const Y = (v) => pad.t + ((ymax - v) / (ymax - ymin)) * plotH;

    const parts = [];
    parts.push(
      `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img">`,
    );

    const grid = this._config.show_grid;
    const yTicks = niceTicks(ymin, ymax, 6);
    for (const v of yTicks) {
      const y = Y(v);
      if (y < pad.t - 1 || y > pad.t + plotH + 1) continue;
      if (grid)
        parts.push(
          `<line x1="${pad.l}" y1="${y.toFixed(
            1,
          )}" x2="${pad.l + plotW}" y2="${y.toFixed(
            1,
          )}" stroke="var(--divider-color, rgba(127,127,127,0.3))" stroke-width="1"/>`,
        );
      parts.push(
        `<text class="axis" x="${pad.l - 6}" y="${(y + 3.5).toFixed(
          1,
        )}" text-anchor="end">${v}</text>`,
      );
    }
    const xTicks = niceTicks(xmin, xmax, 7);
    for (const v of xTicks) {
      const x = X(v);
      if (x < pad.l - 1 || x > pad.l + plotW + 1) continue;
      if (grid)
        parts.push(
          `<line x1="${x.toFixed(1)}" y1="${pad.t}" x2="${x.toFixed(
            1,
          )}" y2="${pad.t + plotH}" stroke="var(--divider-color, rgba(127,127,127,0.3))" stroke-width="1"/>`,
        );
      parts.push(
        `<text class="axis" x="${x.toFixed(1)}" y="${
          pad.t + plotH + 15
        }" text-anchor="middle">${v}</text>`,
      );
    }
    parts.push(
      `<text class="axis-title" x="${pad.l + plotW / 2}" y="${
        H - 4
      }" text-anchor="middle">${esc(this._strings().outdoorAxis)}</text>`,
    );

    const line = (pts, accessor) =>
      pts
        .filter((p) => accessor(p) !== null)
        .map(
          (p, i) =>
            `${i ? "L" : "M"}${X(p.outdoor).toFixed(1)},${Y(
              accessor(p),
            ).toFixed(1)}`,
        )
        .join(" ");

    // Write band around the shadow curve.
    if (this._config.show_band && model.points.length) {
      const band = num(this._config.band) ?? 1;
      const upper = model.points.map(
        (p) => `${X(p.outdoor).toFixed(1)},${Y(p.value + band).toFixed(1)}`,
      );
      const lower = [...model.points]
        .reverse()
        .map(
          (p) => `${X(p.outdoor).toFixed(1)},${Y(p.value - band).toFixed(1)}`,
        );
      parts.push(
        `<polygon points="${upper.concat(lower).join(" ")}" fill="color-mix(in srgb, var(--primary-color, #03a9f4) 14%, transparent)" stroke="none"/>`,
      );
    }

    // Frozen baseline.
    if (this._config.show_baseline) {
      parts.push(
        `<path d="${line(model.allPoints, (p) => p.baseline)}" fill="none" stroke="var(--secondary-text-color)" stroke-width="1.6" stroke-dasharray="5 4"/>`,
      );
    }

    // Pump's written table.
    if (this._config.show_pump) {
      for (const p of model.pump) {
        parts.push(
          `<rect x="${(X(p.outdoor) - 3).toFixed(1)}" y="${(
            Y(p.value) - 3
          ).toFixed(1)}" width="6" height="6" transform="rotate(45 ${X(
            p.outdoor,
          ).toFixed(1)} ${Y(p.value).toFixed(
            1,
          )})" fill="var(--error-color, #db4437)"/>`,
        );
      }
    }

    // Computed shadow curve.
    if (this._config.show_shadow && model.points.length) {
      parts.push(
        `<path d="${line(model.points, (p) => p.value)}" fill="none" stroke="var(--primary-color, #03a9f4)" stroke-width="2.4" stroke-linejoin="round"/>`,
      );
      for (const p of model.points) {
        parts.push(
          `<circle cx="${X(p.outdoor).toFixed(1)}" cy="${Y(p.value).toFixed(
            1,
          )}" r="3.4" fill="var(--primary-color, #03a9f4)"/>`,
        );
      }
    }

    // Operating point.
    if (model.operating) {
      const ox = X(model.operating.outdoor);
      const oy = Y(model.operating.supply);
      parts.push(
        `<circle cx="${ox.toFixed(1)}" cy="${oy.toFixed(
          1,
        )}" r="5.5" fill="none" stroke="var(--accent-color, #ff9800)" stroke-width="2.4"/>`,
        `<circle cx="${ox.toFixed(1)}" cy="${oy.toFixed(
          1,
        )}" r="1.8" fill="var(--accent-color, #ff9800)"/>`,
      );
    }

    parts.push("</svg>");
    return `<div class="chart">${parts.join("")}</div>`;
  }

  _status(model, t) {
    const chips = [];
    chips.push(
      model.known.switch
        ? `<span class="chip ${model.active ? "ok" : ""}"><i class="dot"></i>${esc(
            model.active ? t.active : t.shadowMode,
          )}</span>`
        : `<span class="chip">${esc(t.noData)}</span>`,
    );
    // The verdict first: it is the only chip that says what to do, and the
    // rest describe why. `unknown` until a day of room error exists, so it is
    // absent rather than neutralised on a fresh installation.
    if (model.known.advice && model.advice.state) {
      const label = t.advice[model.advice.state];
      if (label) {
        const detail = [];
        if (model.advice.median !== null)
          detail.push(`${t.adviceMedian} ${fmt(model.advice.median, 2)} °C`);
        if (model.advice.samples !== null)
          detail.push(`${fmt(model.advice.samples, 0)} ${t.hours}`);
        chips.push(
          `<span class="chip ${model.advice.state === "ok" ? "ok" : "warn"}"${
            detail.length ? ` title="${esc(detail.join(" · "))}"` : ""
          }>${esc(label)}</span>`,
        );
      }
    }
    if (model.known.deviation) {
      // The gate is a pre-activation question and is only assessed in shadow.
      // While the curve writes the module reports `active`, and a chip that
      // says "not assessed" every day would take space without ever carrying
      // information — so it is omitted rather than neutralised.
      if (model.blocker !== "active") {
        chips.push(
          `<span class="chip ${model.ready ? "ok" : "warn"}">${esc(
            model.ready ? t.ready : t.notReady,
          )}${model.blocker ? `: ${esc(t.blocker)} ${esc(model.blocker)}` : ""}</span>`,
        );
      }
      chips.push(
        `<span class="chip ${
          model.active ? "ok" : model.shadow ? "" : "warn"
        }">${esc(model.shadow ? t.pumpAuto : t.pumpUser)}</span>`,
      );
    }
    const blocked = writeBlockedChip(model, t);
    if (blocked) {
      chips.push(`<span class="chip warn">${esc(blocked)}</span>`);
    }
    if (model.known.adjustment && model.adjustment.clamped)
      chips.push(`<span class="chip warn">${esc(t.clamped)}</span>`);
    // Shown above the clamped chip in importance: a clamped knot is refused by
    // the pump's limits, an extrapolated one has no measurement behind it at
    // all. Several of seven knots is the common case while the season is
    // narrower than the 60 K table.
    if (model.extrapolated.length)
      chips.push(
        `<span class="chip warn">${fmt(model.extrapolated.length, 0)}/7 ${esc(
          t.extrapolated,
        )}</span>`,
      );
    if (model.known.adjustment && model.adjustment.capped)
      chips.push(`<span class="chip warn">${esc(t.capped)}</span>`);
    if (model.known.solar && model.trust !== null)
      chips.push(
        `<span class="chip">${esc(t.trust)} ${fmt(model.trust, 0)} %</span>`,
      );
    return `<div class="status">${chips.join("")}</div>`;
  }

  _terms(model, t) {
    const a = model.adjustment;
    // The trim **in force**, not the sum of the knots. Each knot applies at its
    // own outdoor temperature, so a sum over the axis has no physical meaning:
    // measured 2026-11-17 the card read "+4.5 K" while the trim actually acting
    // at 1.7 °C was +2.00 (0 °C and +10 °C both at the cap, +20 °C at 0.51).
    const trimNow = trimInForce(model.allPoints, num(a.outdoorTemp));
    const term = (label, value, cls = "", note = "") =>
      `<span class="term ${cls}"><span class="label">${esc(
        label,
      )}</span><span class="value">${esc(note || (value === null ? "–" : `${signed(value)} K`))}</span></span>`;
    // Solar is on by default; the other three are opt-in. An enabled term is
    // shown even while idle (+0.0 K), so "switched on but no effect" is
    // distinguishable from "switched off" — and the wind chip reads "–" when
    // the column could not be identified, rather than claiming calm.
    const optional = (enabled, label, value, valid = true) =>
      enabled ? [term(label, valid ? value : null, valid ? "" : "idle")] : [];
    // Wind is the one term worth showing while switched off: whether the
    // coefficient is identifiable is a property of the house and its weather,
    // and knowing that is exactly what decides whether to switch it on. "Off
    // and not identifiable" stays quiet — there is nothing to see or act on.
    // Enabled but unidentifiable: say *how far off* the evidence is, rather
    // than a bare "–". The counts come from the adjustment sensor.
    // Two bars: hours are the volume the fit needs, days are its degrees of
    // freedom. A window with 250 h on three days is still not identifiable, so
    // showing only the hours would read as "why is this idle?".
    const windEvidence =
      a.windCold !== null && a.windRequired !== null
        ? `${fmt(a.windCold, 0)}/${fmt(a.windRequired, 0)} ${t.hours}` +
          (a.windDays !== null && a.windDaysRequired !== null
            ? ` · ${fmt(a.windDays, 0)}/${fmt(a.windDaysRequired, 0)} ${t.days}`
            : "")
        : null;
    // "Idle" means the term is on but applies nothing; `wind_valid` alone can no
    // longer answer that, because a pair its own gate refused still acts through
    // the shrinkage toward the fleet prior (v26).
    const windChip = a.terms.wind
      ? a.windApplied
        ? term(t.tWind, a.wind)
        : term(t.tWind, null, "idle", windEvidence)
      : a.windIdentifiable
        ? term(`${t.tWind} (${t.off})`, null, "idle")
        : "";
    const terms = [
      term(t.tOutdoor, a.outdoor),
      term(t.tSolar, a.solar),
      ...optional(a.terms.cop_feedback, t.tCop, a.cop),
      ...optional(a.terms.precharge, t.tPrecharge, a.precharge),
      // On by default, like the solar term, so the chip is always there. While
      // it is still zero the 24 h mean says what it is waiting for — a bare
      // "+0.0 K" would read as "off" (measured 2026-11-28: the window is
      // cleared by a setpoint change, so the term is silent for the first
      // hours after one).
      a.terms.room_integral
        ? term(
            t.tRoomIntegral,
            a.roomIntegral,
            "",
            a.roomIntegral !== null &&
              Math.abs(a.roomIntegral) < 0.05 &&
              a.roomMean !== null
              ? `${signed(a.roomMean)} K · ${t.roomError}`
              : "",
          )
        : term(`${t.tRoomIntegral} (${t.off})`, null, "idle"),
      ...(windChip ? [windChip] : []),
      // The load term is gated on 30 minutes of observed evidence, so a bare
      // "+0.0 K" hides whether it balances or is still filling after a restart.
      // The coverage says which, and the mean says what it is balancing.
      // Off is a switch state like the room integral: show it instead of a
      // zero that would read as an observed balance.
      a.terms.load
        ? term(
            t.tLoad,
            a.load,
            "",
            a.loadCoverage !== null && Math.abs(a.load ?? 0) < 0.05
              ? `${fmt(a.loadCoverage, 1)} ${t.hours}`
              : "",
          )
        : term(`${t.tLoad} (${t.off})`, null, "idle"),
      (() => {
        const gain = internalGainChip(
          Boolean(a.terms.internal_gain),
          a.internalGainValid,
          a.internalGain,
          t,
        );
        return gain.idle
          ? term(gain.label, null, "idle")
          : term(gain.label, null, "", gain.text);
      })(),
      term(t.tTrims, trimNow),
      term(t.tTotal, a.total, "total"),
    ];
    const footer = [];
    if (model.learnedHours !== null) {
      let learned = `${esc(t.learned)}: ${fmt(model.learnedHours, 0)} ${esc(
        t.hours,
      )}`;
      if (model.learnedMin !== null && model.learnedMax !== null) {
        learned += ` (${fmt(model.learnedMin, 0)}…${fmt(
          model.learnedMax,
          0,
        )} °C)`;
      }
      // Its own flex item: the footer lays items out with a gap, and a bare
      // string would run into the next one.
      footer.push(`<span>${learned}</span>`);
    }
    // The per-knot detail the chip cannot carry: the trim and the hours behind
    // it, so a knot resting on 151 measured hours is distinguishable from one
    // the line fit produced with none.
    const evidence = model.trimEvidence;
    const evidenceHours = (p) =>
      num(evidence?.[trimKey(p.outdoor)]) ?? p.evidence ?? 0;
    {
      const parts = model.allPoints
        .filter((p) => evidenceHours(p) > 0 || p.trim)
        .sort((a, b) => b.outdoor - a.outdoor)
        .map((p) => {
          const hours = evidenceHours(p);
          // The arrow and the indicated residual are what make the hours
          // readable: an indication of 0 beside a trim means the knot is
          // pinned, not that the loop is still pushing it.
          const indicated =
            p.indicated === null || p.indicated === undefined
              ? ""
              : ` → ${signed(p.indicated)} K`;
          return `${fmt(p.outdoor, 0)} °C ${signed(p.trim ?? 0)} K (${fmt(hours, 0)} ${t.hours}${indicated})`;
        });
      if (parts.length)
        footer.push(
          `<span>${esc(t.trimPerKnot)}: ${parts.join(" · ")}</span>`,
        );
    }
    // The indoor cap is a band whose edges follow the 24 h room error; showing
    // it while the cap is only *armed* answers "how close is it?" before the
    // warn chip ever appears.
    const lastWrite = lastWriteLine(model, t);
    if (lastWrite) footer.push(`<span>${esc(lastWrite)}</span>`);
    const roomMean = model.adjustment?.roomMean ?? null;
    if (model.capArmed && roomMean !== null && !model.adjustment?.capped) {
      footer.push(
        `<span>${esc(t.capBand)}: ${esc(t.roomError)} ${signed(
          roomMean,
        )} K</span>`,
      );
    }
    return `<div class="terms">${terms.join("")}</div>${
      footer.length ? `<div class="footer">${footer.join("")}</div>` : ""
    }`;
  }
}

if (typeof customElements !== "undefined" && !customElements.get("qvantum-curve-card")) {
  customElements.define("qvantum-curve-card", QvantumCurveCard);
}

if (typeof window !== "undefined") {
  window.customCards = window.customCards || [];
  if (!window.customCards.some((card) => card.type === "qvantum-curve-card")) {
    window.customCards.push({
      type: "qvantum-curve-card",
      name: "Qvantum Curve Card",
      description:
        "Adaptive Qvantum heating curve: baseline, shadow, pump table and adjustment terms.",
      preview: false,
    });
  }
}

export { niceTicks, trimInForce, writeBlockedChip, lastWriteLine, internalGainChip };

console.info(
  `%c QVANTUM-CURVE-CARD %c v${CARD_VERSION} `,
  "color: white; background: #03a9f4; font-weight: 700;",
  "color: #03a9f4; background: white; font-weight: 700;",
);
