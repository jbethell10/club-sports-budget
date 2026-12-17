import pytest

from budget_app.db import connect
from budget_app.seed import create_club


@pytest.fixture
def conn():
    c = connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def club(conn):
    return create_club(conn, "Club A")


@pytest.fixture
def other_club(conn):
    return create_club(conn, "Club B")
