"""Calculate inter-rater agreement from manually entered ordinal rubric scores."""


def agreement(first: list[int], second: list[int]) -> dict[str, float | int]:
    if len(first) != len(second) or not first:
        raise ValueError("Rater lists must have the same non-zero length")
    if any(score not in (0, 1, 2) for score in first + second):
        raise ValueError("Scores must be 0, 1, or 2")
    observed = sum(left == right for left, right in zip(first, second)) / len(first)
    categories = (0, 1, 2)
    first_counts = [first.count(score) / len(first) for score in categories]
    second_counts = [second.count(score) / len(second) for score in categories]
    expected = sum(a * b for a, b in zip(first_counts, second_counts))
    kappa = 1.0 if expected == 1 and observed == 1 else (0.0 if expected == 1 else (observed - expected) / (1 - expected))
    return {"n": len(first), "raw_agreement": observed, "cohens_kappa": kappa}
