"""Throwaway failing test to verify CI backend check turns red."""


def test_red_proof_planted_failure() -> None:
    """Deliberate failure for MF-049 red proof."""
    assert False, "Planted backend failure for MF-049 red proof"
