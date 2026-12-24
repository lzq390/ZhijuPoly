"""Exact 9001 legacy source pins shared by the CPU fence and rollback portal."""

OLD_API = "3cbec96aebe90a3490160fa20bce0b4b1d949755"
OLD_TREE = "c1086c2168f56b95db4781a00f988e635e0d4333"
OLD_UI = "e06ca81ae088350a146e6eefbe98e4b750ab2880"

# Paths relative to frontend. SHA-256 of the original and the reviewed bytes.
# Do not derive the expected values from a live checkout or a submitted ticket.
NAV_FILES = {
    "src/App.monomerMd.test.tsx": (
        "3c5767e8850e8757f3539ee76d538d3196b766169118652909177c64c4bb72c6",
        "e69ba7f9985f69d5a8d9a5ae087d51682119d20e31add059a5cc2df4452527d9",
    ),
    "src/App.researchTools.test.tsx": (
        "4731e60380d15b429b9a6746f8afa2f4bf774b157d0f5f2acd5a4c9b17a0c1db",
        "91fb5623e8d714637a5b1d18e9606d07457b71ea2d7b710e8c8b10f2b54bccfe",
    ),
    "src/App.tsx": (
        "673fb14c795d2b246a7c4bd8c8d375673b923116538d32437f6e717762da0661",
        "8bb8c9c4dfaa602284689fc2b03645e639b4cf5921c1a53f83995a96eb06fdef",
    ),
    "src/routing.ts": (
        "f325781e44a75e1aef274756f3129f9863f277dd252b4b91e59ce6db32e2647f",
        "2c9502eefb3981fb9024b2be8cd4122a2275d222463d5f6e4647e2b3b91ef382",
    ),
}
