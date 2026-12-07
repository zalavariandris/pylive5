import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "examples" / "qt_integration"))

from async_eager_qdageditor3 import ComputedGraphModel, ConfigGraphModel  # noqa: E402
from graphcook.engine.eager_observable_engine import OperatorHandle, OperatorSignature  # noqa: E402


def source() -> int:
    return 1


def double(x: int) -> int:
    return x * 2


@pytest.fixture
def models() -> tuple[ConfigGraphModel, ComputedGraphModel]:
    config = ConfigGraphModel()
    computed = ComputedGraphModel(config)
    computed.setSignatures({
        OperatorHandle("source"): OperatorSignature.from_func(source, revision=0),
        OperatorHandle("double"): OperatorSignature.from_func(double, revision=0),
    })
    return config, computed


def test_link_to_declared_inlet_is_accepted(models) -> None:
    config, computed = models
    a = config.addNode(OperatorHandle("source"))
    b = config.addNode(OperatorHandle("double"))
    assert computed.addLinks([(a, "out", b, "x")])
    assert list(computed.inlets(b)) == ["x"]


def test_link_to_unknown_inlet_is_rejected_before_touching_the_source(models) -> None:
    config, computed = models
    a = config.addNode(OperatorHandle("source"))
    b = config.addNode(OperatorHandle("double"))
    with pytest.raises(ValueError, match="Inlet 'nope'"):
        computed.addLinks([(a, "out", b, "nope")])
    assert list(config.links()) == []
    # The model is still usable: nothing is left in its message queue.
    assert computed.addLinks([(a, "out", b, "x")])


def test_reset_is_forwarded_only_when_the_visible_inlets_change(models) -> None:
    config, computed = models
    b = config.addNode(OperatorHandle("double"))
    resets: list[object] = []
    computed.inletsReset.connect(resets.append)

    # "x" is declared, so setting its value changes the source's inlets but not ours.
    config.setInletData(b, "x", 3, 2)
    assert resets == []

    # An undeclared inlet is a visible change.
    config.setInletData(b, "extra", 1, 2)
    assert resets == [b]
