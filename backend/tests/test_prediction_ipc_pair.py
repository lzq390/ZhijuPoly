"""Compare real RDKit descriptor vectors without reading any serialized model."""
import json
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from rdkit import Chem, rdBase
from rdkit.Chem import GraphDescriptors as graph
from rdkit.Chem.EState import EState
from threadpoolctl import threadpool_limits

from app.services import predictor
from app.utils.exceptions import InvalidSmilesError


FLAG = "RF_PREDICTION_REUSE_IPC_POLYNOMIAL"
NINE_PROFILE = (FLAG, "DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_MIXED", "DEV9001_CHAIN_NINE",
                "DEV9001_CHAIN_PARALLEL_METERING", "NEXPOLY_CAPACITY20_CATALOG",
                "NEXPOLY_CAPACITY20_RF_START", "NEXPOLY_CAPACITY20_PIPELINE")
LONG = ("CC" * 84, "CCO" * 56, "CC(C)" * 56, "CO" * 84, "CC(C)C" * 42)
SHORT = ("CCC", "CCO", "CCCC", "CCOC", "CCCO")
EXAMPLES = (
    "C", "O", "CC(=O)O", "N#N", "CC(C)(C)O", "C1CCCCC1", "c1ccccc1", "c1ccc2ccccc2c1",
    "CCO.CC", "[Na+].[Cl-]", "CC(=O)[O-]", "C[N+](C)(C)C", "C[C@H](O)F", "*CC*", "*CCO*",
)


@pytest.fixture(scope="module", autouse=True)
def single_thread_blas():
    with threadpool_limits(limits=1, user_api="blas"):
        yield


def test_ipc_layout_and_station_examples():
    assert rdBase.rdkitVersion == "2023.09.1"
    assert predictor.DESCRIPTOR_COUNT == 210
    assert predictor.DESCRIPTOR_FUNCS[26] is graph.AvgIpc
    assert predictor.DESCRIPTOR_FUNCS[42] is graph.Ipc
    # Keep the cases runnable in the backend-only CI image as well.
    source = Path(__file__).resolve().parents[2] / "scripts/tests/fixtures/station-rf-reference.json"
    if source.is_file():
        reference = json.loads(source.read_bytes())
        assert set(reference["oligomer_nine"]) == set(LONG)
        assert set(reference["original_single"]) == set(SHORT)


def assert_same_features(before, after):
    assert before.shape == after.shape == (1, 210)
    assert before.dtype == after.dtype == np.float64
    assert np.isfinite(before).all()
    np.testing.assert_array_equal(before.view(np.uint64), after.view(np.uint64))


@pytest.mark.parametrize("smiles", [
    *(pytest.param(value, id=f"long-{i}") for i, value in enumerate(LONG)), *SHORT, *EXAMPLES,
])
def test_isolated_atom_indices_preserve_all_descriptor_bits(monkeypatch, smiles):
    monkeypatch.delenv(FLAG, raising=False)
    original = predictor.smiles_to_features(smiles)
    for key in NINE_PROFILE:
        monkeypatch.setenv(key, "1")
    assert predictor._native_estate_prefix()
    assert_same_features(original, predictor.smiles_to_features(smiles))


@pytest.mark.parametrize("missing", [None, *NINE_PROFILE])
def test_derive_atom_indices_on_a_fresh_molecule_for_every_request(monkeypatch, missing):
    for key in NINE_PROFILE:
        monkeypatch.setenv(key, "1")
    if missing:
        monkeypatch.delenv(missing)
    indices = Mock(wraps=EState.EStateIndices)
    monkeypatch.setattr(EState, "EStateIndices", indices)
    predictor.smiles_to_features("CCO")
    predictor.smiles_to_features("CCO")
    calls = indices.call_args_list
    assert len(calls) == 8
    assert [bool(c.args[1]) for c in calls] == ([True, False, False, False] * 2 if not missing else [True] * 8)
    assert calls[0].args[0] is not calls[4].args[0]
    for group in (calls[:4], calls[4:]):
        assert all(c.args[0] is group[0].args[0] for c in group)


@pytest.mark.parametrize("drift", ["version", "size", 0, 1, 2, 3])
def test_atom_index_reuse_requires_exact_prefix(monkeypatch, drift):
    for key in NINE_PROFILE:
        monkeypatch.setenv(key, "1")
    funcs = list(predictor.DESCRIPTOR_FUNCS)
    if drift == "version":
        monkeypatch.setattr(rdBase, "rdkitVersion", "unknown")
    elif drift == "size":
        funcs.pop()
    else:
        funcs[drift] = Mock(wraps=funcs[drift])
    monkeypatch.setattr(predictor, "DESCRIPTOR_FUNCS", tuple(funcs))
    assert not predictor._native_estate_prefix()


@pytest.mark.parametrize("failure", [1, 2, 3, 4])
def test_atom_index_error_falls_back_to_independent_native_calls(monkeypatch, failure):
    original = predictor.smiles_to_features("CCO")
    for key in NINE_PROFILE:
        monkeypatch.setenv(key, "1")
    forced = []
    native = EState.EStateIndices

    def run(mol, force):
        forced.append(bool(force))
        if len(forced) == failure:
            raise ArithmeticError("unavailable")
        return native(mol, force)

    monkeypatch.setattr(EState, "EStateIndices", run)
    result = predictor.smiles_to_features("CCO")
    if failure == 1:
        original[0, 0] = 0.0  # Independent descriptor failure keeps its original normalization.
        assert forced == [True] * 4
    else:
        assert forced == [True] + [False] * (failure - 1) + [True] * (5 - failure)
    assert_same_features(original, result)


@pytest.mark.parametrize("smiles", [
    *(pytest.param(value, id=f"long-{i}") for i, value in enumerate(LONG)), *SHORT, *EXAMPLES,
])
def test_reuse_one_polynomial_preserves_every_feature_bit(monkeypatch, smiles):
    polynomial = Mock(wraps=graph.Graphs.CharacteristicPolynomial)
    monkeypatch.setattr(graph.Graphs, "CharacteristicPolynomial", polynomial)
    monkeypatch.delenv(FLAG, raising=False)
    native = predictor.smiles_to_features(smiles)
    assert polynomial.call_count == 2
    polynomial.reset_mock()
    monkeypatch.setenv(FLAG, "1")
    optimized = predictor.smiles_to_features(smiles)
    polynomial.assert_called_once()
    assert_same_features(native, optimized)


@pytest.mark.parametrize("smiles", LONG, ids=[f"long-{i}" for i in range(len(LONG))])
def test_unclipped_ipc_pair_matches_rdkit_for_long_chains(smiles):
    # The normalized Ipc column saturates for long chains and can hide
    # differences in summation order. Also compare the original scalars.
    mol = Chem.MolFromSmiles(smiles)
    expected = np.array([graph.AvgIpc(mol), graph.Ipc(mol)], dtype=np.float64)
    actual = np.array(predictor._ipc_pair(Chem.MolFromSmiles(smiles)), dtype=np.float64)
    assert expected[1] > predictor.FEATURE_CLIP_ABS
    np.testing.assert_array_equal(actual.view(np.uint64), expected.view(np.uint64))


def test_pair_keeps_native_order_and_is_local_to_each_molecule(monkeypatch):
    # Adjacent RDKit descriptors can populate or inspect the molecule's matrix
    # caches. Run the pair where AvgIpc originally ran, including on a repeat.
    trace = Mock()
    functions = list(predictor.DESCRIPTOR_FUNCS)
    for index, label in ((25, "before"), (27, "after")):
        functions[index] = Mock(wraps=functions[index])
        trace.attach_mock(functions[index], label)
    monkeypatch.setattr(predictor, "DESCRIPTOR_FUNCS", tuple(functions))
    polynomial = Mock(wraps=graph.Graphs.CharacteristicPolynomial)
    trace.attach_mock(polynomial, "polynomial")
    monkeypatch.setattr(graph.Graphs, "CharacteristicPolynomial", polynomial)
    monkeypatch.setenv(FLAG, "1")
    for value in ("CCO", "c1ccccc1", "CCO"):
        predictor.smiles_to_features(value)
    assert [call[0] for call in trace.mock_calls] == ["before", "polynomial", "after"] * 3
    assert len({id(call.args[0]) for call in polynomial.call_args_list}) == 3


@pytest.mark.parametrize("smiles", ["", "   ", "not-a-smiles", "C1CC", "C(C)(C)(C)(C)C"])
def test_invalid_input_never_reaches_the_pair(monkeypatch, smiles):
    pair = Mock(wraps=predictor._ipc_pair)
    monkeypatch.setattr(predictor, "_ipc_pair", pair)
    monkeypatch.setenv(FLAG, "0")
    with pytest.raises(InvalidSmilesError) as original:
        predictor.smiles_to_features(smiles)
    monkeypatch.setenv(FLAG, "1")
    with pytest.raises(InvalidSmilesError) as optimized:
        predictor.smiles_to_features(smiles)
    assert original.value.args == optimized.value.args
    pair.assert_not_called()


@pytest.mark.parametrize("case", ["disabled", "unrecognized", "version", "count", "avg", "ipc", "swapped"])
def test_only_explicit_opt_in_and_native_layout_allow_reuse(monkeypatch, case):
    functions = list(predictor.DESCRIPTOR_FUNCS)
    if case == "avg":
        functions[26] = lambda mol: 8.5
    elif case == "ipc":
        functions[42] = lambda mol: 9.5
    elif case == "swapped":
        functions[26], functions[42] = functions[42], functions[26]
    elif case == "count":
        functions.append(lambda mol: 7.5)
    elif case == "version":
        monkeypatch.setattr(rdBase, "rdkitVersion", "other")
    monkeypatch.setattr(predictor, "DESCRIPTOR_FUNCS", tuple(functions))
    pair = Mock(wraps=predictor._ipc_pair)
    monkeypatch.setattr(predictor, "_ipc_pair", pair)
    monkeypatch.delenv(FLAG, raising=False)
    original = predictor.smiles_to_features("CCO")
    monkeypatch.setenv(FLAG, {"disabled": "0", "unrecognized": "true"}.get(case, "1"))
    actual = predictor.smiles_to_features("CCO")
    np.testing.assert_array_equal(original.view(np.uint64), actual.view(np.uint64))
    pair.assert_not_called()


@pytest.mark.parametrize("failed_calls", [{1}, {1, 2}, {1, 3}, {1, 2, 3}])
def test_pair_failure_retries_native_descriptors_independently(monkeypatch, failed_calls):
    monkeypatch.setenv(FLAG, "0")
    expected = predictor.smiles_to_features("CCO")
    assert expected[0, 26] > 0 and expected[0, 42] > 0
    original = graph.Graphs.CharacteristicPolynomial
    calls = 0

    def fail_selected(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls in failed_calls:
            raise ArithmeticError("descriptor unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(graph.Graphs, "CharacteristicPolynomial", fail_selected)
    monkeypatch.setenv(FLAG, "1")
    actual = predictor.smiles_to_features("CCO")
    assert calls == 3
    # The original descriptor loop normalizes each failed value to zero.
    for call, position in ((2, 26), (3, 42)):
        if call in failed_calls:
            expected[0, position] = 0.0
    assert_same_features(expected, actual)
