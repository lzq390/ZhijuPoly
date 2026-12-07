import { REVERSE_DESIGN_DEMO_SMILES } from "../../constants/reverseDesignDefaults";
import DEMO_PI_MOLFILE from "./demo-pi.mol?raw";
import { HOMOPOLYMER_EXAMPLES } from "../homopolymer-prediction/examples";
import type { StructureExample } from "../structure-workbench/StructureCanvasSurface";

const PMDA_ODA = HOMOPOLYMER_EXAMPLES.find((example) => example.abbr === "PI");

/**
 * Reference structures for a Tg search. The candidates come from a PI database, so both are
 * polyimide repeat units; the demo is the page's long-standing example. Both carry a static RDKit
 * drawing, like the homopolymer page's examples.
 *
 * Ketcher lays the demo's SMILES out as one long straight chain (33 × 7 bond lengths), which a laptop
 * canvas can only show at about 27%. The demo therefore also carries a molfile: Ketcher's own molfile for
 * this SMILES (same atoms, bonds and aromaticity) with RDKit 2D coordinates folded into a U (19 × 12),
 * the shape the candidate drawings use. The layout was picked from RDKit depictions of reordered SMILES
 * for the best fit in a laptop canvas with no crowded atoms; the thumbnail is RDKit's drawing of the
 * same coordinates, so the card and the canvas show the same picture.
 */
export const TG_STRUCTURE_EXAMPLES: readonly StructureExample[] = [
  {
    id: "demo",
    label: "演示 PI",
    description: "含酰亚胺与酯键的重复单元",
    smiles: REVERSE_DESIGN_DEMO_SMILES,
    image: "/samples/reverse-design/demo-pi.svg",
    molfile: DEMO_PI_MOLFILE
  },
  ...(PMDA_ODA
    ? [{ id: "pmda-oda", label: "PMDA-ODA", description: "芳香族聚酰亚胺", smiles: PMDA_ODA.smiles, image: PMDA_ODA.image }]
    : [])
];
