"""Bounded RDKit evidence and validation for whole-structure canvas proposals."""
from __future__ import annotations

from collections import Counter
from itertools import combinations
import re

from rdkit import Chem
from rdkit.Chem import Descriptors, Fragments, rdMolDescriptors

from app.services.smiles_utils import standardize_smiles


class CanvasChemistryError(ValueError):
    pass


def parse_structure(smiles: str) -> Chem.Mol:
    if not smiles or len(smiles) > 8000 or any(ch.isspace() for ch in smiles):
        raise CanvasChemistryError("请输入一条完整的 SMILES。")
    params = Chem.SmilesParserParams()
    params.allowCXSMILES = False
    params.parseName = False
    mol = Chem.MolFromSmiles(smiles, params)
    if mol is None or not 1 <= mol.GetNumAtoms() <= 512:
        raise CanvasChemistryError("当前结构无法解析或超出助手支持的结构大小。")
    return mol


def parse_canvas_structure(smiles: str) -> Chem.Mol:
    """Accept Ketcher's redundant star labels without losing chemical annotations."""
    if not smiles or len(smiles) > 8000 or not any(ch.isspace() for ch in smiles):
        return parse_structure(smiles)
    match = re.fullmatch(r"(\S+) \|([^|\x00-\x1f\x7f]+)\|", smiles)
    if not match:
        raise CanvasChemistryError("画布含有暂不支持的扩展结构标注，请核对原图。")
    base = parse_structure(match[1])
    star_labels = re.fullmatch(r"\$((?:star_e|;)*)\$", match[2])
    if star_labels is None:
        parser = Chem.SmilesParserParams()
        parser.allowCXSMILES, parser.strictCXSMILES, parser.parseName = True, True, False
        annotated = Chem.MolFromSmiles(smiles, parser)
        if annotated is None or not 1 <= annotated.GetNumAtoms() <= 512:
            raise CanvasChemistryError("画布扩展标注无法解析，请核对原图。")
        annotated.SetBoolProp("_workbenchExtendedAnnotations", True)
        return annotated
    labels = star_labels[1].split(";")
    if len(labels) > base.GetNumAtoms() or any(
        label and (label != "star_e" or base.GetAtomWithIdx(idx).GetAtomicNum() != 0)
        for idx, label in enumerate(labels)
    ):
        raise CanvasChemistryError("画布连接点标注与结构不一致，请核对原图。")
    return base


def structure_facts(mol: Chem.Mol) -> dict:
    groups = {
        "醇羟基": Fragments.fr_Al_OH, "酚羟基": Fragments.fr_Ar_OH,
        "酰胺": Fragments.fr_amide, "羧酸": Fragments.fr_COO,
        "酯": Fragments.fr_ester, "醚": Fragments.fr_ether,
    }
    attachments = sum(atom.GetAtomicNum() == 0 for atom in mol.GetAtoms())
    facts = {
        "canonical_smiles": Chem.MolToSmiles(mol, isomericSmiles=True),
        "graph_atoms": mol.GetNumAtoms(), "bonds": mol.GetNumBonds(),
        "rings": rdMolDescriptors.CalcNumRings(mol), "attachment_points": attachments,
        "formal_charge": Chem.GetFormalCharge(mol),
        "functional_group_matches": {name: count for name, fn in groups.items() if (count := fn(mol))},
    }
    if mol.HasProp("_workbenchExtendedAnnotations"):
        facts["extended_annotations_omitted"] = True
    if not attachments:
        facts.update(molecular_formula=rdMolDescriptors.CalcMolFormula(mol),
                     molecular_weight=round(Descriptors.MolWt(mol), 3))
    return facts


def _fragment(mol, atoms):
    return Chem.MolFragmentToSmiles(mol, atomsToUse=sorted(atoms), isomericSmiles=True)


def _protected_sites(mol):
    anchors = []
    signatures = Counter()
    for atom in mol.GetAtoms():
        dummy = atom.GetAtomicNum() == 0
        if dummy:
            anchors.append(atom.GetIdx())
        if dummy or atom.GetChiralTag() != Chem.ChiralType.CHI_UNSPECIFIED:
            shell = {atom.GetIdx(), *(neighbor.GetIdx() for neighbor in atom.GetNeighbors())}
            signatures[("attachment" if dummy else "stereocenter", _fragment(mol, shell))] += 1
    if len(anchors) > 16:
        raise CanvasChemistryError("连接点较多，请在画布中明确编辑位置。")
    for a, b in combinations(anchors, 2):
        path = Chem.GetShortestPath(mol, a, b)
        if path:
            signatures[("backbone", _fragment(mol, path))] += 1
    for bond in mol.GetBonds():
        stereo = bond.GetStereo()
        if stereo not in {Chem.BondStereo.STEREONONE, Chem.BondStereo.STEREOANY}:
            shell = {bond.GetBeginAtomIdx(), bond.GetEndAtomIdx(), *bond.GetStereoAtoms()}
            signatures[("stereobond", _fragment(mol, shell), str(stereo))] += 1
    return signatures


def _atom_identity(atom):
    return (atom.GetAtomicNum(), atom.GetIsotope(), atom.GetFormalCharge(), atom.GetNumRadicalElectrons(),
            atom.GetAtomMapNum(), atom.GetIsAromatic())


def _bond_from(bond, atom_idx):
    kind = bond.GetBondType()
    # Dative bonds also encode the direction of electron donation.
    direction = bond.GetBeginAtomIdx() == atom_idx if kind == Chem.BondType.DATIVE else None
    return kind, bond.GetIsAromatic(), direction


def _same_tetrahedral_site(before, after, mapped_neighbors):
    old_tag, new_tag = before.GetChiralTag(), after.GetChiralTag()
    if old_tag == Chem.ChiralType.CHI_UNSPECIFIED:
        return new_tag == old_tag
    tetra = (Chem.ChiralType.CHI_TETRAHEDRAL_CW, Chem.ChiralType.CHI_TETRAHEDRAL_CCW)
    if old_tag not in tetra or new_tag not in tetra or before.GetDegree() != after.GetDegree():
        return False
    old_neighbors = [atom.GetIdx() for atom in before.GetNeighbors()]
    # One replaced ligand has a unique correspondence. Several would be ambiguous.
    if mapped_neighbors.count(None) > 1:
        return False
    missing = set(old_neighbors).difference(mapped_neighbors)
    order = [old_neighbors.index(idx if idx is not None else next(iter(missing))) for idx in mapped_neighbors]
    odd = sum(left > right for left, right in combinations(order, 2)) % 2
    return (old_tag != new_tag) == bool(odd)


def _preserves_edit_boundary(source, candidate, retained, match):
    """Verify the induced retained graph and every bond leaving it under this mapping."""
    new_to_old = dict(zip(match, retained))
    old_indices = set(retained)
    deletion = len(match) == candidate.GetNumAtoms()
    removed_edges = 0
    for old_idx, new_idx in zip(retained, match):
        before = source.GetAtomWithIdx(old_idx)
        after = candidate.GetAtomWithIdx(new_idx)
        if _atom_identity(before) != _atom_identity(after):
            return False
        old_cut = Counter(_bond_from(bond, old_idx) for bond in before.GetBonds()
                          if bond.GetOtherAtomIdx(old_idx) not in old_indices)
        new_cut = Counter()
        for bond in after.GetBonds():
            other_old = new_to_old.get(bond.GetOtherAtomIdx(new_idx))
            if other_old is None:
                new_cut[_bond_from(bond, new_idx)] += 1
            else:
                old_bond = source.GetBondBetweenAtoms(old_idx, other_old)
                if old_bond is None or _bond_from(old_bond, old_idx) != _bond_from(bond, new_idx):
                    return False
        if deletion:
            removed_edges += old_cut.total()
        elif old_cut != new_cut:
            return False
        if not (deletion and old_cut) and before.GetTotalNumHs() != after.GetTotalNumHs():
            return False
        neighbors = [new_to_old.get(atom.GetIdx()) for atom in after.GetNeighbors()]
        if not _same_tetrahedral_site(before, after, neighbors):
            return False
    if deletion:
        return removed_edges == 1
    # A connected edit site can only be replaced with one connected group.
    outside = set(range(candidate.GetNumAtoms())).difference(match)
    visited = set()
    pending = [next(iter(outside))]
    while pending:
        idx = pending.pop()
        if idx not in visited:
            visited.add(idx)
            pending.extend(atom.GetIdx() for atom in candidate.GetAtomWithIdx(idx).GetNeighbors()
                           if atom.GetIdx() in outside and atom.GetIdx() not in visited)
    return visited == outside


def validate_candidate(smiles, source, *, edit_site=None, local_edit=False):
    """Return canonical isomeric SMILES only after an unambiguous local edit."""
    parse_structure(smiles)
    try:
        canonical = standardize_smiles(smiles)
    except ValueError as exc:
        raise CanvasChemistryError("候选结构未通过 RDKit 标准化，请说明希望得到的结构。") from exc
    candidate = parse_structure(canonical)
    if all(atom.GetAtomicNum() == 0 for atom in candidate.GetAtoms()):
        raise CanvasChemistryError("候选结构只含连接点，请补充实际原子。")
    if source is None:
        if local_edit:
            raise CanvasChemistryError("需要先提供可解析的原始结构，才能定位修改位点。")
        return canonical
    if source.HasProp("_workbenchExtendedAnnotations"):
        raise CanvasChemistryError("当前画布含有不能随 SMILES 草案保留的扩展标注，请在编辑器中手动修改。")
    if standardize_smiles(Chem.MolToSmiles(source)) == canonical:
        raise CanvasChemistryError("候选结构与当前画布等价，请说明希望修改的部分。")
    if not local_edit:
        return canonical
    # Restrict site patterns to bounded, non-recursive local atom/bond queries.
    # Explicit H counts distinguish a terminal methyl from the rest of a backbone.
    if not edit_site or not re.fullmatch(r"[A-Za-z0-9@#+=:\-\[\]()*/\\]{1,100}", edit_site):
        raise CanvasChemistryError("请说明需要修改的侧链或连接位置。")
    anchor = Chem.MolFromSmarts(edit_site)
    if anchor is None or not 1 <= anchor.GetNumAtoms() <= min(16, source.GetNumAtoms() - 1):
        raise CanvasChemistryError("请说明需要修改的侧链或连接位置。")
    matches = source.GetSubstructMatches(anchor, useChirality=True, maxMatches=257)
    ranks = Chem.CanonicalRankAtoms(source, breakTies=False)
    environments = {tuple(ranks[idx] for idx in match) for match in matches}
    if len(matches) > 256 or len(environments) != 1:
        raise CanvasChemistryError("请明确需要修改哪个化学位点，或提供带定位信息的结构。")
    site = set(matches[0])
    retained = [idx for idx in range(source.GetNumAtoms()) if idx not in site]
    remainder = Chem.RWMol(source)
    for idx in sorted(site, reverse=True):
        remainder.RemoveAtom(idx)
    # Different embeddings of a symmetric retained graph can have different cut edges.
    embeddings = candidate.GetSubstructMatches(remainder, uniquify=False, maxMatches=256)
    if not any(_preserves_edit_boundary(source, candidate, retained, match) for match in embeddings):
        raise CanvasChemistryError("候选还改变了指定部位以外的原子或键，请缩小修改范围。")
    if _protected_sites(source) != _protected_sites(candidate):
        raise CanvasChemistryError("候选改变了连接点、聚合物主链或已有立体标记，请明确需保留的结构。")
    if len(Chem.GetMolFrags(source)) != len(Chem.GetMolFrags(candidate)):
        raise CanvasChemistryError("候选改变了原结构的独立组分，请确认修改范围。")
    return canonical
