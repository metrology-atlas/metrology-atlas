"""The value side, described as the time side is (schema 0.5, 23 Nov 2026): typed components in the variable's unit
('u', with the retired name 'u_s' still read), the bias as stored and the bias a correction removes, and the value
chain from the true value to the stored one."""

import math

import pytest

from metrology_atlas import AtlasError, load
from metrology_atlas.propagate import value_budget
from test_engine import _dataset


def _v(id_, **extra):
    return {f"variables/{id_}.yaml": {"id": id_, "name": id_.upper(), "summary": "S.", "type": "numeric", **extra}}


def _comp(**kw):
    return {"name": "noise", "type": "A", "distribution": "normal", "scope": "independent", **kw}


def test_u_and_the_retired_u_s_are_read_alike(tmp_path):
    ds = load(_dataset(tmp_path, **_v("a", value={"step": 1.0, "uncertainty": {"components": [_comp(u=0.3)]}}),
                       **_v("b", value={"step": 1.0, "uncertainty": {"components": [_comp(u_s=0.3)]}})))
    ca, _ = value_budget(ds.get("variable", "a"))
    cb, _ = value_budget(ds.get("variable", "b"))
    assert [c["u"] for c in ca] == [c["u"] for c in cb]
    assert ca[0] == {"name": "resolution", "u": 1 / math.sqrt(12), "shared_with": None, "type": "B",
                     "distribution": "rectangular"}
    assert ca[1]["type"] == "A" and ca[1]["u"] == 0.3


def test_both_names_is_a_problem(tmp_path):
    with pytest.raises(AtlasError, match="not both"):
        load(_dataset(tmp_path, **_v("a", value={"uncertainty": {"components": [_comp(u=0.3, u_s=0.3)]}})))


def test_a_component_needs_a_size(tmp_path):
    with pytest.raises(AtlasError, match="needs a standard uncertainty"):
        load(_dataset(tmp_path, **_v("a", value={"uncertainty": {"components": [_comp()]}})))


def test_a_removed_bias_needs_its_correction(tmp_path):
    with pytest.raises(AtlasError, match="needs the 'correction'"):
        load(_dataset(tmp_path, **_v("a", value={"bias": {"value": 2.0}, "removes_bias": {"value": 2.0}})))
    ds = load(_dataset(tmp_path / "ok", **_v("a", value={"bias": {"value": 2.0}, "removes_bias": {"value": 2.0},
                                                         "correction": "gain rescaled"})))
    assert ds.get("variable", "a")["value"]["correction"] == "gain rescaled"


def test_value_chain_ranges_are_checked(tmp_path):
    step = {"node": "Converter", "kind": "quantisation", "effect": "Truncates.", "status": "measured"}
    with pytest.raises(AtlasError, match="low, high"):
        load(_dataset(tmp_path, **_v("a", value={"chain": [{**step, "bias": [0.0, -0.5]}]})))
    load(_dataset(tmp_path / "ok", **_v("a", value={"chain": [{**step, "bias": [-0.5, -0.5], "span": [1, 1]}]})))


def test_a_measured_signal_without_a_value_block_is_reported(tmp_path):
    ds = load(_dataset(tmp_path, **_v("a"), **_v("g", tags=["generated"])))
    assert any("variables/a.yaml" in w and "no value block" in w for w in ds.warnings)
    assert not any("variables/g.yaml" in w for w in ds.warnings)
