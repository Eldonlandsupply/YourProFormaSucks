import pytest

import app as application


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    application.reset_rate_limits()
    yield
    application.reset_rate_limits()
