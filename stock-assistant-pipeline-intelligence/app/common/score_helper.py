def compute_abs_final_score(signed_base_rule_score: float, stock_impact_score: float) -> float:
    """Return the Event's final score magnitude, fusing its rule score with the LLM's stock
    impact."""
    return abs(signed_base_rule_score * 0.67 + stock_impact_score * 0.33 * 2)
