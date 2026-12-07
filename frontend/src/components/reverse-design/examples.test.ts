import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { TG_STRUCTURE_EXAMPLES } from "./examples";

const PUBLIC_DIR = resolve(__dirname, "../../../public");

describe("TG_STRUCTURE_EXAMPLES", () => {
  it("gives every example a static drawing, as on the homopolymer page", () => {
    expect(TG_STRUCTURE_EXAMPLES.map((example) => example.id)).toEqual(["demo", "pmda-oda"]);
    for (const example of TG_STRUCTURE_EXAMPLES) {
      expect(example.image, example.id).toMatch(/^\/samples\/.+\.svg$/);
      const file = resolve(PUBLIC_DIR, `.${example.image}`);
      expect(existsSync(file), file).toBe(true);
      expect(readFileSync(file, "utf8")).toMatch(/^<svg[\s\S]*<\/svg>\s*$/);
    }
  });

  it("gives the demo a folded layout that Ketcher loads instead of its straight chain", () => {
    const demo = TG_STRUCTURE_EXAMPLES.find((example) => example.id === "demo")!;
    const lines = demo.molfile!.split("\n");
    const atomCount = Number(lines[3].slice(0, 3));
    expect(atomCount).toBe(72);
    const atoms = lines.slice(4, 4 + atomCount);
    // Same atoms as the SMILES (two attachment points), in a folded U rather than a 33 × 7 chain.
    expect(atoms.filter((line) => line.slice(31, 34).trim() === "*")).toHaveLength(2);
    const xs = atoms.map((line) => Number(line.slice(0, 10)));
    const ys = atoms.map((line) => Number(line.slice(10, 20)));
    expect(Math.max(...xs) - Math.min(...xs)).toBeLessThan(20);
    expect(Math.max(...ys) - Math.min(...ys)).toBeLessThan(14);
    // The thumbnail has no chlorine (it once came from a chlorinated analogue).
    const svg = readFileSync(resolve(PUBLIC_DIR, "samples/reverse-design/demo-pi.svg"), "utf8");
    expect(svg).not.toMatch(/#00CC00/i);
  });
});
