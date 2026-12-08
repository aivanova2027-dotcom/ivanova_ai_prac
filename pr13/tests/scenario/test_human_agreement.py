import pytest

from eval.agreement import agreement


def test_agreement_reports_raw_and_cohens_kappa() -> None:
    report = agreement([0, 1, 2, 2], [0, 1, 1, 2])
    assert report["n"] == 4
    assert report["raw_agreement"] == 0.75
    assert report["cohens_kappa"] == pytest.approx(7 / 11)


def test_agreement_rejects_mismatched_samples() -> None:
    with pytest.raises(ValueError):
        agreement([1], [])
