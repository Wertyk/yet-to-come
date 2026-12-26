import pytest

from tests.application.fakes import Desk


@pytest.fixture
def desk() -> Desk:
    return Desk()
