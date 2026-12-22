/**
 * The card's pure helpers, run by `node --test`.
 *
 * The card is a single dependency-free file loaded by Home Assistant as a JS
 * module. Importing it needs `HTMLElement` (the element subclasses it at module
 * evaluation) and nothing else -- its `customElements`/`window` tail is guarded
 * -- so this test stubs the one global and imports the source through a data
 * URL (a `.js` file in this repo is CommonJS to node, while the card is ESM).
 * It covers the helpers, not the rendering: the element itself needs a DOM.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

globalThis.HTMLElement = class {};

const here = path.dirname(fileURLToPath(import.meta.url));
const source = readFileSync(
  path.join(here, "../../custom_components/qvantum/www/qvantum-curve-card.js"),
  "utf8",
);
const { niceTicks, trimInForce, writeBlockedChip, lastWriteLine, internalGainChip } = await import(
  "data:text/javascript;base64," + Buffer.from(source).toString("base64")
);

const KNOTS = [
  { outdoor: 30, trim: 0 },
  { outdoor: 20, trim: 0.5 },
  { outdoor: 10, trim: 2 },
  { outdoor: 0, trim: 1.272 },
  { outdoor: -10, trim: -2 },
  { outdoor: -20, trim: 0 },
  { outdoor: -30, trim: 0 },
];

test("the trim in force is read at the measured outdoor temperature", () => {
  // Live example: BT1 -2.6 C, between the 0 and -10 knots.
  assert.equal(trimInForce(KNOTS, -2.6).toFixed(3), "0.421");
  // The outdoor *term* can only sit within +-1 K, where the same table reads
  // ~1.24 -- which is why interpolating at it always landed on the 0 C knot.
  assert.equal(trimInForce(KNOTS, -0.098).toFixed(3), "1.240");
});

test("the edges, an empty table and a missing reading keep their answers", () => {
  // A knot is read through the warmer segment's interpolation, so compare to
  // its printed precision rather than bit equality.
  assert.equal(trimInForce(KNOTS, 0).toFixed(3), "1.272");
  assert.equal(trimInForce(KNOTS, 40), 0);
  assert.equal(trimInForce(KNOTS, -40), 0);
  assert.equal(trimInForce([], 3), 0);
  // No outdoor reading: the largest correction, signed by the sum.
  assert.equal(trimInForce(KNOTS, null), 2);
});

test("a reverting veto still renders its write-blocked chip in shadow", () => {
  const t = {
    writeBlocked: "No write",
    writeBlockedReason: {
      not_writable: "writes disabled",
      dead_band: "within write band",
    },
  };
  // The four vetoes that revert the curve land on a snapshot whose active is
  // false; an active gate would hide them. Neither the reason nor the shadow
  // state is part of the chip's decision.
  assert.equal(
    writeBlockedChip(
      { active: false, writeBlockedBy: "not_writable" },
      t,
    ),
    "No write: writes disabled",
  );
  assert.equal(
    writeBlockedChip({ active: true, writeBlockedBy: "dead_band" }, t),
    "No write: within write band",
  );
  assert.equal(
    writeBlockedChip({ active: true, writeBlockedBy: "other" }, t),
    "No write: other",
  );
  assert.equal(writeBlockedChip({ active: true, writeBlockedBy: null }, t), null);
});

test("niceTicks stays inside the domain and degenerates safely", () => {
  assert.deepEqual(niceTicks(5, 5, 6), [5]);
  assert.deepEqual(niceTicks(0, 1, 1), [0]);
  const ticks = niceTicks(0, 10, 6);
  assert.ok(ticks.length >= 2);
  assert.ok(ticks.every((value) => value >= 0 && value <= 10 + 1e-9));
});


test("the last write line names knot, move and driver", () => {
  const t = { lastWrite: "Last write" };
  assert.equal(lastWriteLine({ writeJournal: [] }, t), null);
  assert.equal(
    lastWriteLine(
      {
        writeJournal: [
          { knot: "curve_10", from_c: 36, to_c: 37, driver: "adjustment" },
          { knot: "curve_0", from_c: 42, to_c: 43, driver: "trim" },
        ],
      },
      t,
    ),
    "Last write: curve_0 42→43 (trim)",
  );
  // An unreadable knot has no from value.
  assert.equal(
    lastWriteLine(
      { writeJournal: [{ knot: "curve_0", from_c: null, to_c: 43, driver: "shape" }] },
      t,
    ),
    "Last write: curve_0 –→43 (shape)",
  );
});


test("an enabled internal-gain term without a valid profile does not read off", () => {
  const t = {
    tInternalGain: "Internal gains",
    off: "off",
    noGainProfile: "no valid profile",
  };
  // Enabled + invalid (away clears the profile and pauses fitting) must not
  // claim the switch is off, and must still show the kelvin correction.
  assert.deepEqual(internalGainChip(true, false, 0, t), {
    label: "Internal gains",
    text: "+0.0 K · no valid profile",
    idle: false,
  });
  assert.deepEqual(internalGainChip(true, true, -0.3, t), {
    label: "Internal gains",
    text: "-0.3 K",
    idle: false,
  });
  assert.deepEqual(internalGainChip(false, true, 0, t), {
    label: "Internal gains (off)",
    text: "–",
    idle: true,
  });
});
