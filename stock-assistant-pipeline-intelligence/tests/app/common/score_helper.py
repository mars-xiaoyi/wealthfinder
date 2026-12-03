import pytest

from app.common import score_helper


@pytest.mark.parametrize(
    ("signed_base_rule_score", "stock_impact_score", "expected"),
    [
        pytest.param(6.0, 3.0, 6.0, id="same_direction"),
        pytest.param(-6.0, -1.0, 4.68, id="negative"),
        pytest.param(-6.0, 3.0, 2.04, id="opposite_direction"),
        pytest.param(4.0, 0.0, 2.68, id="no_stock_impact"),
    ],
)
def compute_abs_final_score_success(signed_base_rule_score, stock_impact_score, expected):
    result = score_helper.compute_abs_final_score(signed_base_rule_score, stock_impact_score)

    assert result == pytest.approx(expected)
