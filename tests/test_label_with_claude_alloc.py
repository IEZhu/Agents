"""Edge cases for ``evals.scripts.label_with_claude.resolve_alloc`` and
``cmd_preview`` allocation resolution.

Regression coverage for the falsy-zero bug reported on PR #48: ``--limit 0``
and ``--preview 0`` were silently ignored because the code used truthiness
(``if args.limit:``) instead of explicit ``is not None`` checks. The full
default allocation was returned, so the runner fetched 110 samples instead
of zero.
"""

from __future__ import annotations

import argparse

from evals.scripts.label_with_claude import (
    DEFAULT_ALLOC,
    cmd_preview,
    resolve_alloc,
)


def _ns(**kwargs) -> argparse.Namespace:
    base = {"source": None, "limit": None, "preview": None, "seed": 42}
    base.update(kwargs)
    return argparse.Namespace(**base)


class TestResolveAllocLimit:
    def test_limit_none_returns_default(self):
        alloc = resolve_alloc(_ns(limit=None))
        assert alloc == DEFAULT_ALLOC

    def test_limit_zero_returns_zero_allocation(self):
        alloc = resolve_alloc(_ns(limit=0))
        assert sum(alloc.values()) == 0
        assert set(alloc) == set(DEFAULT_ALLOC)

    def test_limit_negative_returns_zero_allocation(self):
        alloc = resolve_alloc(_ns(limit=-5))
        assert sum(alloc.values()) == 0

    def test_limit_positive_scales_proportionally(self):
        alloc = resolve_alloc(_ns(limit=10))
        assert sum(alloc.values()) == 10

    def test_limit_with_source_restricts_to_one_bucket(self):
        alloc = resolve_alloc(_ns(source="wildbench", limit=3))
        assert list(alloc) == ["wildbench"]
        assert sum(alloc.values()) == 3


class TestCmdPreview:
    """Smoke coverage for ``cmd_preview`` allocation handling.

    ``preview=0`` exercises the short-circuit branch (``alloc = {}`` →
    ``iter_samples`` yields nothing → no HF fetch). This works even without
    the optional ``datasets`` extra, which is the whole point of the
    short-circuit: zero rows means zero loads.
    """

    def test_preview_zero_short_circuits_with_no_samples(self, capsys):
        rc = cmd_preview(_ns(preview=0))
        assert rc == 0
        captured = capsys.readouterr()
        # Zero allocation → "samples: 0" in the human-readable summary.
        assert "samples: 0" in captured.out

    def test_preview_negative_short_circuits_with_no_samples(self, capsys):
        rc = cmd_preview(_ns(preview=-3))
        assert rc == 0
        captured = capsys.readouterr()
        assert "samples: 0" in captured.out

    def test_preview_with_source_not_in_default_alloc_does_not_crash(self, capsys, monkeypatch):
        """Regression: ``--source X --preview N`` for a source missing from
        ``DEFAULT_ALLOC`` previously crashed with ``StopIteration`` because
        the old code path called ``next(iter(resolve_alloc(args)))``, and
        ``resolve_alloc`` filtered out the zero-valued entry, leaving an
        empty dict to iterate over.

        The fix uses ``args.source`` directly — there is no read of
        ``DATASETS`` or ``DEFAULT_ALLOC`` in the new ``cmd_preview`` alloc-
        building branch — so this test passes any string and asserts that
        the resulting alloc contains exactly ``{args.source: args.preview}``,
        without crashing. We monkeypatch ``iter_samples`` to keep the test
        offline and away from HF I/O.
        """
        from evals.scripts import label_with_claude as mod

        captured_alloc: dict[str, int] = {}

        def _fake_iter_samples(alloc, seed):
            captured_alloc.update(alloc)
            return []

        monkeypatch.setattr(mod, "iter_samples", _fake_iter_samples)
        rc = cmd_preview(_ns(source="fakeset", preview=2))
        assert rc == 0
        assert captured_alloc == {"fakeset": 2}


class TestLabelerModel:
    """The labeler is the role anthropic.direct.eval.labeler: it keeps claude-opus-4-8 and its
    forced tool_choice, sends no sampling parameter, and stops on a retired model."""

    def test_the_request_forces_the_tool_and_sends_no_sampling_parameter(self):
        from unittest.mock import MagicMock

        from evals.scripts.label_with_claude import LABELER_MODEL, call_labeler

        block = MagicMock(type="tool_use", input={"expected_agent": "lawyer"})
        block.name = "assign_routing_label"
        client = MagicMock()
        client.messages.create.return_value = MagicMock(content=[block], stop_reason="tool_use")
        tool = {"name": "assign_routing_label", "input_schema": {"type": "object"}}
        assert call_labeler(client, "sys", tool, "q") == {"expected_agent": "lawyer"}
        kwargs = client.messages.create.call_args.kwargs
        assert kwargs["model"] == LABELER_MODEL == "claude-opus-4-8"
        assert kwargs["tool_choice"] == {"type": "tool", "name": "assign_routing_label"}
        assert not {"temperature", "top_p", "top_k"} & set(kwargs)

    def test_a_record_of_any_scope_stays_a_candidate_and_the_built_in_labels(self, service_state_dir, monkeypatch):
        import json

        from src import model_roles as roles
        from evals.scripts import label_with_claude as mod

        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        record = {"model": "claude-opus-4-9", "profile": "anthropic_tool_label", "scope": "team",
                  "checked_at": "2026-12-15T12:00:00Z", "candidate": None,
                  "source": "https://platform.claude.com/docs/en/about-claude/models/overview"}
        (service_state_dir / roles.FILE_NAME).write_text(json.dumps(
            {"schema_version": 1, "entries": {mod.LABELER_ROLE: record}, "retirements": {}}))
        assert mod.labeler_model(roles.standalone_root()) == "claude-opus-4-8"

    def test_a_retired_labeler_stops_the_run(self, service_state_dir, monkeypatch, capsys):
        import json

        from src import model_roles as roles
        from evals.scripts import label_with_claude as mod

        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        retirement = {"retires_at": "2026-12-01T00:00:00Z", "checked_at": "2026-12-01T00:00:00Z",
                      "source": "https://platform.claude.com/docs/en/about-claude/model-deprecations"}
        (service_state_dir / roles.FILE_NAME).write_text(json.dumps(
            {"schema_version": 1, "entries": {}, "retirements": {"anthropic": {"direct": {"claude-opus-4-8": retirement}}}}))
        assert mod.cmd_label(_ns(limit=0)) == 2
        error = capsys.readouterr().err
        # A consumer without a scope takes no record: only its own route could replace the model.
        assert "was retired" in error and error.strip().endswith(": the labeler takes no explicit model")
        (service_state_dir / roles.FILE_NAME).write_text("{")
        assert mod.cmd_label(_ns(limit=0)) == 2
        error = capsys.readouterr().err
        assert "is damaged" in error and error.strip().endswith("; the labeler takes no explicit model")

    def test_a_model_that_rejects_forced_tool_use_is_refused(self, monkeypatch):
        import pytest

        from src import model_roles as roles
        from evals.scripts import label_with_claude as mod

        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example")
        monkeypatch.setattr(mod, "LABELER_MODEL", "claude-sonnet-5-5")
        with pytest.raises(roles.RoleError, match="forced tool use"):
            mod.labeler_model(None)
