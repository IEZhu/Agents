"""conftest.py's patient_git keeps library sync's git limit raised for the whole of a test on Windows."""
import os

import pytest

from src.user_sync import gitcmd
from tests import conftest


class _WindowsOs:
    """``os`` with the name it has on Windows."""
    name = "nt"

    def __getattr__(self, attribute):
        return getattr(os, attribute)


@pytest.fixture(autouse=True, scope="module")
def product_limit():
    """The limit that patient_git finds, whatever ran earlier in this process, and has to leave behind: pytest
    tears a module's fixture down after every fixture of its tests, ``monkeypatch`` included."""
    limit = 10
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gitcmd, "LOCAL_TIMEOUT", limit)
        yield limit
        assert gitcmd.LOCAL_TIMEOUT == limit


@pytest.fixture
def patient_git(request):
    """The fixture of conftest.py as Windows runs it, on every platform."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(conftest, "os", _WindowsOs())
        request.getfixturevalue("patient_git")


def test_undoing_monkeypatch_midway_keeps_the_raised_limit(monkeypatch, product_limit):
    raised = gitcmd.LOCAL_TIMEOUT
    assert raised > product_limit
    monkeypatch.undo()
    assert gitcmd.LOCAL_TIMEOUT == raised
