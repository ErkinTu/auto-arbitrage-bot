from app.services.confidence import confidence_parts, confidence_score, level_of


def test_levels_match_spec():
    assert [level_of(s) for s in (100, 90, 89, 70, 69, 40, 39, 0)] == [
        "high", "high", "good", "good", "medium", "medium", "low", "low",
    ]


def test_many_samples_tight_spread_mileage_is_high():
    assert confidence_score(samples=40, spread=0.3, mileage_accounted=True) == (100, "high")


def test_few_samples_is_low():
    score, level = confidence_score(samples=5, spread=1.0, mileage_accounted=False)
    assert level == "low" and score < 40


def test_mileage_not_accounted_costs_20():
    a = confidence_score(samples=30, spread=0.4, mileage_accounted=True)[0]
    b = confidence_score(samples=30, spread=0.4, mileage_accounted=False)[0]
    assert a - b == 20


def test_unknown_spread_gives_no_spread_points():
    assert confidence_parts(samples=10, spread=None, mileage_accounted=True)["spread"] == 0
