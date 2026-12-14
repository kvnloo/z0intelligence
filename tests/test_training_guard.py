import pytest

from z0int.training.guard import RestrictedTrainingViolation, verify_packet
from z0int.training.queue import digest


def test_guard(tmp_path):
    p = tmp_path / "packet"
    p.write_text("{}")
    sha = digest(p)
    with pytest.raises(RestrictedTrainingViolation):
        verify_packet(p, sha, uris=["gs://test-ple-eval-only/input"])
    p.write_text('{"password":"unit-test"}')
    with pytest.raises(ValueError, match="digest"):
        verify_packet(p, sha)
    with pytest.raises(ValueError, match="secret"):
        verify_packet(p, digest(p))
