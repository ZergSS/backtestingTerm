from decimal import Decimal
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.backtest.reporting import build_report
from app.backtest.runner import BacktestCancelled
from app.strategies.optimization import (
    OptimizationResult, OptimizationSpec, ParameterAxis, candidate_definition, optimize_visual,
)
from app.strategies.visual import VisualStrategyDefinition, run_visual
from benchmarks.strategy_optimization import example


@pytest.fixture(scope="module")
def prepared():
    return example(1)


def axis(values=(5, 9), indicator_id="fast", field="period"):
    return ParameterAxis(indicator_id=indicator_id, field=field, values=values)


def test_grid_and_random_indices():
    axes = (axis(), axis((18, 21, 30), "slow"))
    grid = OptimizationSpec(axes=axes)
    assert grid.indices() == tuple(range(6))
    assert grid.values_at(4) == (9, 21)
    random = OptimizationSpec(axes=axes, method="random", seed=42, max_trials=3)
    assert random.indices() == (0, 4, 5)
    assert len(set(random.indices())) == 3
    assert random.indices() == OptimizationSpec.model_validate_json(random.model_dump_json()).indices()
    with pytest.raises(ValueError):
        grid.values_at(6)
    with pytest.raises(ValidationError, match="Grid exceeds"):
        OptimizationSpec(axes=axes, max_trials=5)


def test_invalid_space_and_large_random():
    with pytest.raises(ValidationError, match="Duplicate parameter"):
        axis((1, "1.00"))
    with pytest.raises(ValidationError):
        axis(("NaN",))
    with pytest.raises(ValidationError, match="Duplicate optimization target"):
        OptimizationSpec(axes=(axis(), axis()))
    with pytest.raises(ValidationError, match="Unsupported"):
        axis(field="kind")
    large = OptimizationSpec(method="random", max_trials=4, axes=tuple(
        axis(tuple(range(1, 65)), str(i)) for i in range(8)))
    assert large.cardinality == 64**8
    assert len(set(large.indices())) == 4


def test_actual_runs_reproducibility_and_report_parity(prepared):
    inputs, template = prepared
    original = template.model_dump_json()
    spec = OptimizationSpec(axes=(axis(), axis((18, 21), "slow")))
    progress = []
    result = optimize_visual(inputs, template, spec, progress=lambda a,b: progress.append((a,b)))
    assert progress == [(i, 4) for i in range(5)]
    assert result == optimize_visual(inputs, template, spec)
    assert result == OptimizationResult.model_validate_json(result.model_dump_json())
    assert result.input_id == inputs.input_id
    assert template.model_dump_json() == original
    assert len(result.ranking) == 4
    assert len({trial.run_id for trial in result.trials}) == 4
    for trial in result.trials:
        run = run_visual(inputs, candidate_definition(template, spec, trial.index))
        stats = build_report(run).statistics
        assert trial.run_id == run.run_id
        assert trial.return_pct == stats["return_pct"]
        assert trial.max_drawdown_pct == stats["max_drawdown_pct"]
        assert trial.net_profit == stats["overall"]["net_profit"]
        assert trial.score == trial.return_pct
    assert result.ranking == tuple(t.index for t in sorted(
        result.trials, key=lambda t: (-t.score, t.index)))


def test_invalid_candidates_and_undefined_objective(prepared):
    inputs, template = prepared
    spec = OptimizationSpec(axes=(axis((5, "1.5", 501)),))
    result = optimize_visual(inputs, template, spec)
    assert [t.status for t in result.trials] == ["completed", "invalid", "invalid"]
    assert result.ranking == (0,)
    with pytest.raises(ValueError, match="Unknown optimization target"):
        optimize_visual(inputs, template, OptimizationSpec(axes=(axis(indicator_id="typo"),)))
    # Less than two daily returns, Sharpe is undefined, never silently zero.
    result = optimize_visual(inputs, template, OptimizationSpec(axes=(axis((5,)),),
                                                               objective="sharpe_ratio"))
    assert not result.ranking
    assert result.trials[0].status == "unranked"
    assert result.trials[0].score is None


def test_risk_parameters_and_minimize(prepared):
    inputs, template = prepared
    spec = OptimizationSpec(axes=(axis((5, 10, 20), None, "margin"),),
                            objective="max_drawdown_pct")
    result = optimize_visual(inputs, template, spec)
    assert result.ranking == tuple(t.index for t in sorted(
        result.trials, key=lambda t: (t.max_drawdown_pct, t.index)))
    assert candidate_definition(template, spec, 0).risk.margin == Decimal("5")
    spec = OptimizationSpec(axes=(axis((5,), None, "margin"),), min_trades=100000)
    assert optimize_visual(inputs, template, spec).trials[0].status == "unranked"


def test_related_macd_parameters(prepared):
    inputs, template = prepared
    payload = template.model_dump(mode="python")
    payload["indicators"] = [{"id":"fast","kind":"macd","fast":5,"slow":10},
                             {"id":"slow","kind":"ema","period":8}]
    for group in ("long_entry", "long_exit"):
        payload[group]["conditions"][0]["left"]["line"] = "macd"
    definition = VisualStrategyDefinition.model_validate(payload)
    spec = OptimizationSpec(axes=(axis((5, 15), field="fast"),))
    result = optimize_visual(inputs, definition, spec)
    assert result.trials[0].run_id is not None
    assert result.trials[1].status == "invalid"


def test_budget_cancellation_and_unexpected_failure(prepared):
    inputs, template = prepared
    spec = OptimizationSpec(axes=(axis(),))
    with patch("app.strategies.optimization.MAX_BAR_EVALUATIONS", 1):
        with pytest.raises(ValueError, match="budget"):
            optimize_visual(inputs, template, spec)
    calls = []
    with pytest.raises(BacktestCancelled):
        optimize_visual(inputs, template, spec, cancelled=lambda: bool(calls),
                        progress=lambda n, _: calls.append(n) if n else None)
    assert calls == [1]
    with patch("app.strategies.optimization.run_visual", side_effect=ValueError("broken data")):
        with pytest.raises(ValueError, match="broken data"):
            optimize_visual(inputs, template, spec)
