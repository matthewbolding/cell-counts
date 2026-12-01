import { describe, expect, it } from "vitest";

import { CellStore } from "../cellStore";
import type { Cell, CellCounts } from "../types";

const square = (id: number, x: number, status: Cell["status"] = "kept", edited = false): Cell => ({
  id, status, edited, area: 100, centroid: [x + 5, 5], source: "model", polygons: [[[x, 0], [x + 10, 0], [x + 10, 10], [x, 10]]],
});

const counts = (kept: number, filtered: number, filteredEdited = 0): CellCounts =>
  ({ kept, filtered, total: kept + filtered, edited: filteredEdited, filtered_edited: filteredEdited });

describe("hidden filtered cells", () => {
  it("can't be seen, clicked or selected unless shown", () => {
    const store = new CellStore("img", 1, [square(1, 0), square(2, 20, "filtered")]);
    expect(store.hitTest(25, 5, 1)).toBeNull();
    expect(store.inRect([0, 0, 40, 10]).map((c) => c.id)).toEqual([1]);
    store.showFiltered = true;
    expect(store.hitTest(25, 5, 1)?.id).toBe(2);
    expect(store.inRect([0, 0, 40, 10]).map((c) => c.id)).toEqual([1, 2]);
  });

  it("are counted and numbered around before the server sends them", () => {
    const store = new CellStore("img", 1, [square(1, 0), square(3, 20)],
      { show: "kept", counts: counts(2, 500, 4), max_id: 900 });
    expect(store.counts()).toEqual({ kept: 2, filtered: 500, total: 502, edited: 4 });
    expect(store.maxId()).toBe(900); // a new cell must not reuse a hidden one's number
    expect(store.filteredUnloaded).toBe(true);

    // Shown: the filtered ones arrive, once each.
    store.addFiltered([square(7, 40, "filtered"), square(1, 0)]);
    expect(store.filteredUnloaded).toBe(false);
    expect(store.counts()).toEqual({ kept: 2, filtered: 1, total: 3, edited: 0 });
  });

  it("marking a cell 'not a cell' moves it into the filtered count straight away", () => {
    const store = new CellStore("img", 1, [square(1, 0), square(2, 20)], { show: "kept", counts: counts(2, 10), max_id: 30 });
    store.setStatus(2, "filtered", true);
    expect(store.counts()).toEqual({ kept: 1, filtered: 11, total: 12, edited: 1 });
    expect(store.inRect([0, 0, 40, 10]).map((c) => c.id)).toEqual([1]); // and out of sight
  });
});
