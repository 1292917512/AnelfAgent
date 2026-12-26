import { describe, expect, it } from "vitest";
import { importBatch, importCandidates } from "./remote-models-query";

describe("remote model import", () => {
  it("recognizes aliases and removals with a cached list and uses the server suggestion", () => {
    const entry = { id: "a/model", owned_by: "", created: null, already_added: false, suggested_id: "two/a/model" };
    const configured = [{ id: "alias", model: "a/model" }];
    expect(importCandidates([entry], configured, "two", false)[0]).toMatchObject({ added: true });
    expect(importCandidates([{ ...entry, already_added: true }], [], "two", false)[0])
      .toMatchObject({ added: false, localId: "two/a/model" });
    expect(importCandidates([{ ...entry, suggested_id: undefined }], [], "two", true)[0]?.localId).toBe("two/a/model");
  });

  it("reports completed work monotonically even when earlier items finish later", async () => {
    const progress: number[] = [];
    let release = () => {};
    const blocked = new Promise<void>(resolve => { release = resolve; });
    await importBatch([1, 2, 3, 4], async i => {
      if (i === 1) await blocked;
      if (i === 4) release();
    }, n => progress.push(n));
    expect(progress).toEqual([1, 2, 3, 4]);
  });
});
