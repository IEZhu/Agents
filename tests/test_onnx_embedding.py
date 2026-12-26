"""Dense ONNX boundary regressions without model downloads or inference."""
import io
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from types import SimpleNamespace
import weakref
import zlib

import numpy as np
import pytest
from tokenizers import Tokenizer, models

from src.engine import onnx_embedding as runtime


@pytest.fixture
def model_dir(tmp_path):
    tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "[PAD]": 1, "hello": 2}, unk_token="[UNK]"))
    tokenizer.save(str(tmp_path / "tokenizer.json"))
    (tmp_path / "tokenizer_config.json").write_text(json.dumps({"model_max_length": 8, "pad_token": "[PAD]"}))
    return tmp_path


def test_catalog_preserves_all_dense_model_variants():
    catalog = runtime.TextEmbedding.list_supported_models()
    assert len(catalog) == 37
    assert len({m["model"].lower() for m in catalog}) == 37
    assert runtime.TextEmbedding.get_embedding_size("INTFLOAT/MULTILINGUAL-E5-LARGE") == 1024
    assert runtime.TextEmbedding.get_embedding_size("google/embeddinggemma-300m") == 768
    assert runtime.TextEmbedding.get_embedding_size("Qwen/Qwen3-Embedding-0.6B-Q") == 1024
    catalog[0]["sources"]["hf"] = "mutated"
    assert runtime.TextEmbedding.list_supported_models()[0]["sources"]["hf"] != "mutated"
    with pytest.raises(ValueError, match="not supported"):
        runtime.TextEmbedding._spec("missing/model")


def _field(number, value):
    """One protobuf field: a small integer, or bytes with their length."""
    if isinstance(value, int):
        return bytes([number << 3, value])
    assert len(value) < 128
    return bytes([number << 3 | 2, len(value)]) + value


def _smallest_model():
    """An ONNX model that hands `input_ids` through, by the field numbers of onnx.proto."""
    tensor = _field(2, _field(1, _field(1, 7) + _field(2, _field(1, _field(2, b"n")))))  # int64, one free dimension
    node = _field(1, b"input_ids") + _field(2, b"out") + _field(4, b"Identity")
    graph = (_field(1, node) + _field(2, b"g") + _field(11, _field(1, b"input_ids") + tensor)
             + _field(12, _field(1, b"out") + tensor))
    return _field(1, 8) + _field(7, graph) + _field(8, _field(2, 13))


#: The watcher sees the switch at the first request for the library, before any of its code runs. Then a
#: session is created, by which time the library has written what it writes.
_A_SESSION = """
import importlib.abc, json, os, sys

class Watch(importlib.abc.MetaPathFinder):
    seen = []
    def find_spec(self, name, path, target=None):
        if name == "onnxruntime":
            self.seen.append(os.environ.get("ORT_DISABLE_TELEMETRY"))

sys.meta_path.insert(0, Watch())
from src.engine import onnx_embedding
assert not Watch.seen
model = onnx_embedding.TextEmbedding(specific_model_path=sys.argv[1], cache_dir=sys.argv[2], local_files_only=True)
assert model._input_names == {"input_ids"}
print(json.dumps(Watch.seen))
"""
#: The variables by which the library knows a CI runner or its own unit tests, and stays silent by
#: itself (telemetry_environment.h of 1.32.0). The child gets none of them.
_SILENT_BY_ITSELF = {"CI", "TF_BUILD", "GITHUB_ACTIONS", "GITLAB_CI", "CIRCLECI", "TRAVIS", "JENKINS_URL",
                     "CODEBUILD_BUILD_ID", "BUILDKITE", "TEAMCITY_VERSION", "APPVEYOR", "BITBUCKET_BUILD_NUMBER",
                     "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI", "ORT_RUNNING_UNIT_TESTS"}


def test_a_session_starts_with_the_telemetry_off_and_leaves_no_file(tmp_path, model_dir):
    # Through the constructor that the product uses, in a process of its own: this one has the switch
    # from tests/conftest.py.
    profile, cache = tmp_path / "profile", tmp_path / "cache"
    model = model_dir / runtime.TextEmbedding._spec("BAAI/bge-small-en-v1.5")["model_file"]
    for directory in (profile, cache, model.parent):
        directory.mkdir(parents=True, exist_ok=True)
    model.write_bytes(_smallest_model())
    env = {name: value for name, value in os.environ.items() if name not in {*_SILENT_BY_ITSELF, "ORT_DISABLE_TELEMETRY"}}
    env.update(dict.fromkeys(("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CACHE_HOME", "XDG_DATA_HOME",
                              "XDG_CONFIG_HOME", "XDG_STATE_HOME", "TMPDIR", "TEMP", "TMP"), str(profile)))
    child = subprocess.run([sys.executable, "-B", "-c", _A_SESSION, str(model_dir), str(cache)], env=env,
                           cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=120)
    assert child.returncode == 0 and json.loads(child.stdout) == ["1"], child.stdout + child.stderr
    # On Windows the library's identifier is a registry value, which this does not see.
    assert [path.relative_to(profile).as_posix() for path in profile.rglob("*")] == []


def test_nothing_else_in_the_product_imports_the_runtime():
    root = Path(__file__).resolve().parents[1]
    importers = [path.relative_to(root).as_posix() for top in ("src", "scripts", "evals", "bridge", "plugins")
                 for path in (root / top).rglob("*.py")
                 if re.search(r"^\s*(?:import|from)\s+onnxruntime\b", path.read_text(encoding="utf-8"), re.M)]
    assert importers == ["src/engine/onnx_embedding.py"]
    source = (root / importers[0]).read_text(encoding="utf-8")
    assert re.findall(r"^\s*import onnxruntime.*$", source, re.M) == ["    import onnxruntime"]  # in _onnxruntime()


@pytest.mark.parametrize("chosen, kept", [("0", "0"), ("false", "false"), (" Off ", " Off "), ("no", "no"),
                                          ("1", "1"), ("", "1"), (" ", "1"), ("enabled", "1"), ("2", "1")])
def test_only_a_plain_choice_of_the_user_keeps_the_telemetry(monkeypatch, chosen, kept):
    calls = []  # a stand-in, since the import itself would start it
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(disable_telemetry_events=lambda: calls.append(1)))
    monkeypatch.setenv("ORT_DISABLE_TELEMETRY", chosen)
    runtime._onnxruntime()
    assert os.environ["ORT_DISABLE_TELEMETRY"] == kept
    assert calls == ([1] if kept == "1" else [])  # what Windows builds before 1.31 listen to


# The dense catalog is a class-level list, so a registration outlives the test that made it
# unless tests/conftest.py restores it. These two run in file order: the second one fails if
# that fixture is removed, which is how the full-run-only catalog failure reached dev. A
# selection or a shard can run the second one without the first, and then it skips rather
# than pass an assertion it never exercised; tests/ci_shard.py shards by node id, so demanding
# the order instead would fail there without protecting anything.
_LEAK_PROBE = "tests/leak-probe"
_probe_registered = False


def test_a_custom_model_registers_into_the_catalog():
    global _probe_registered
    runtime.TextEmbedding.add_custom_model(
        model=_LEAK_PROBE, pooling=runtime.PoolingType.DISABLED, normalization=True,
        sources=runtime.ModelSource(hf=_LEAK_PROBE), dim=8)
    _probe_registered = True
    assert any(m["model"] == _LEAK_PROBE for m in runtime.TextEmbedding.list_supported_models())


def test_the_previous_registration_did_not_leak_into_this_test():
    if not _probe_registered:
        pytest.skip("needs the registration above in this process: undoing it is what this asserts")
    assert all(m["model"] != _LEAK_PROBE for m in runtime.TextEmbedding.list_supported_models())


@pytest.mark.parametrize("pooling,normalized,expected", [
    (runtime.PoolingType.CLS, False, [[3, 4], [2, 0]]),
    (runtime.PoolingType.MEAN, False, [[4, 2], [4, 0]]),
    (runtime.PoolingType.LAST_TOKEN, False, [[5, 0], [6, 0]]),
    (runtime.PoolingType.CLS, True, [[0.6, 0.8], [1, 0]]),
])
def test_pooling_and_masking_match_model_conventions(pooling, normalized, expected):
    output = np.array([[[3, 4], [5, 0], [999, 999]], [[2, 0], [4, 0], [6, 0]]], dtype=np.float32)
    mask = np.array([[1, 1, 0], [1, 1, 1]], dtype=np.int64)
    np.testing.assert_allclose(runtime._postprocess(output, mask, pooling, normalized), expected)


def test_last_token_pooling_handles_left_padding_and_zero_norm():
    output = np.array([[[999, 999], [3, 4], [0, 0]]], dtype=np.float32)
    mask = np.array([[0, 1, 1]])
    np.testing.assert_array_equal(runtime._postprocess(output, mask, runtime.PoolingType.LAST_TOKEN, True), [[0, 0]])


def test_tokenizer_adds_special_tokens_before_resolving_pad_id(model_dir):
    (model_dir / "special_tokens_map.json").write_text(json.dumps({"additional_special_tokens": ["[EXTRA]"], "pad_token": "[PAD]"}))
    tokenizer = runtime._load_tokenizer(model_dir)
    assert tokenizer.padding["pad_id"] == 1
    assert tokenizer.token_to_id("[EXTRA]") is not None
    assert tokenizer.truncation["max_length"] == 8
    assert tokenizer.padding["length"] is None


@pytest.mark.parametrize("limit", [0, None, True, -1, 1.5, "8", {}, []])
def test_tokenizer_rejects_unknown_context(model_dir, limit):
    (model_dir / "tokenizer_config.json").write_text(json.dumps({"model_max_length": limit, "pad_token": "[PAD]"}))
    with pytest.raises(ValueError, match="maximum context"):
        runtime._load_tokenizer(model_dir)


@pytest.mark.parametrize("missing_config", [False, True])
def test_tokenizer_still_requires_context_metadata(model_dir, missing_config):
    path = model_dir / "tokenizer_config.json"
    if missing_config:
        path.unlink()
    else:
        path.write_text(json.dumps({"pad_token": "[PAD]"}))
    with pytest.raises(runtime.InvalidModelCache):
        runtime._load_tokenizer(model_dir)


@pytest.mark.parametrize("config", [
    {"model_max_length": 8, "max_length": 4},
    {"model_max_length": 10**30, "max_length": 4},
    {"max_length": 4},
])
def test_tokenizer_uses_the_smallest_finite_limit_and_preserves_caps(model_dir, config):
    from src.engine.embedding_prompts import cap_tokens

    (model_dir / "tokenizer_config.json").write_text(json.dumps({**config, "pad_token": "[PAD]"}))
    tokenizer = runtime._load_tokenizer(model_dir)
    model = SimpleNamespace(model=SimpleNamespace(tokenizer=tokenizer))
    assert tokenizer.truncation["max_length"] == 4
    cap_tokens(model, limit=6)
    assert tokenizer.truncation["max_length"] == 4
    cap_tokens(model, limit=3)
    assert tokenizer.truncation["max_length"] == 3


@pytest.fixture
def session(monkeypatch, model_dir):
    import onnxruntime
    calls = []

    class Session:
        def __init__(self, *args, **kwargs):
            calls.append((args, kwargs))

        def get_inputs(self):
            return [SimpleNamespace(name=n) for n in ("input_ids", "attention_mask", "token_type_ids")]

        def run(self, names, inputs):
            calls.append((names, inputs))
            batch, length = inputs["input_ids"].shape
            return [np.ones((batch, length, 1024), dtype=np.float32)]

    monkeypatch.setattr(onnxruntime, "InferenceSession", Session)
    monkeypatch.setattr(onnxruntime, "get_available_providers", lambda: ["CPUExecutionProvider"])
    return calls


@pytest.mark.parametrize("key", ["model_max_length", "max_length"])
def test_explicit_model_path_accepts_sentinel_context_before_input_cap(session, model_dir, key):
    from src.engine.embedding_prompts import cap_tokens

    (model_dir / "tokenizer_config.json").write_text(json.dumps({key: 10**30, "pad_token": "[PAD]"}))
    model = runtime.TextEmbedding(specific_model_path=str(model_dir), cache_dir=str(model_dir / "cache"),
                                  local_files_only=True)
    assert model.tokenizer.truncation is None
    cap_tokens(model, limit=6)
    assert model.tokenizer.truncation["max_length"] == 6
    assert (model_dir / "tokenizer_config.json").read_text() == json.dumps({key: 10**30, "pad_token": "[PAD]"})


def test_jina_query_and_passage_use_different_task_ids(session, model_dir):
    model = runtime.TextEmbedding("jinaai/jina-embeddings-v3", specific_model_path=str(model_dir))
    assert list(model.query_embed("hello"))[0].shape == (1024,)
    assert session[-1][1]["task_id"] == 0
    assert session[-1][1]["task_id"].shape == ()
    assert session[-1][1]["task_id"].dtype == np.int64
    assert list(model.passage_embed(["hello"]))[0].shape == (1024,)
    assert session[-1][1]["task_id"] == 1
    assert session[-1][1]["token_type_ids"].dtype == np.int64
    assert not session[-1][1]["token_type_ids"].any()
    assert session[0][1]["providers"] == ["CPUExecutionProvider"]


def test_siglip_keeps_fixed_padding_and_named_output(session, model_dir):
    model = runtime.TextEmbedding("google/siglip2-base-patch16-224", specific_model_path=str(model_dir))
    assert model.tokenizer.padding["length"] == 8
    assert model.output_names == ["pooler_output"]


@pytest.mark.parametrize("key", ["model_max_length", "max_length"])
def test_siglip_requires_a_finite_context_for_fixed_padding(session, model_dir, key):
    (model_dir / "tokenizer_config.json").write_text(json.dumps({key: 10**30, "pad_token": "[PAD]"}))
    with pytest.raises(runtime.InvalidModelCache, match="finite maximum context length") as error:
        runtime.TextEmbedding("google/siglip2-base-patch16-224", specific_model_path=str(model_dir),
                              cache_dir=str(model_dir / "cache"), local_files_only=True)
    assert error.value.model_dir == model_dir
    assert session == []


def test_gemma_uses_the_sentence_embedding_output(session, model_dir):
    model = runtime.TextEmbedding("google/embeddinggemma-300m", specific_model_path=str(model_dir))
    assert model.output_index == 1
    assert model.pooling == runtime.PoolingType.DISABLED and not model.normalization


@pytest.mark.parametrize("name,index,names,normalized", [
    ("Qdrant/clip-ViT-B-32-text", 0, None, False),
    ("google/embeddinggemma-300m", 1, None, False),
    ("google/siglip2-base-patch16-224", 0, ["pooler_output"], True),
])
def test_graph_output_selection_and_normalization(session, model_dir, name, index, names, normalized):
    model = runtime.TextEmbedding(name, specific_model_path=str(model_dir))
    vector = np.arange(1, model.embedding_size + 1, dtype=np.float32)[None, :]
    calls = []
    def run(output_names, inputs):
        calls.append(output_names)
        return [np.full_like(vector, 999), vector] if index == 1 else [vector]
    model._session.run = run
    actual = np.array(list(model.embed(["hello"])))
    expected = vector / np.linalg.norm(vector, axis=1, keepdims=True) if normalized else vector
    np.testing.assert_array_equal(actual, expected)
    assert calls == [names]


def test_dimension_mismatch_and_invalid_batches_are_rejected(session, model_dir):
    model = runtime.TextEmbedding("BAAI/bge-small-en-v1.5", specific_model_path=str(model_dir))
    with pytest.raises(ValueError, match="dimensions"):
        list(model.embed(["hello"]))
    with pytest.raises(ValueError, match="batch_size"):
        list(model.embed(["hello"], batch_size=0))


def test_unavailable_provider_is_rejected(session, model_dir):
    with pytest.raises(ValueError, match="not available"):
        runtime.TextEmbedding(specific_model_path=str(model_dir), providers=["CUDAExecutionProvider"])


def test_discarding_model_releases_its_native_session_without_cyclic_gc(session, model_dir):
    model = runtime.TextEmbedding(specific_model_path=str(model_dir))
    model_ref, session_ref = weakref.ref(model), weakref.ref(model._session)
    del model
    assert model_ref() is None and session_ref() is None


def test_offline_cache_uses_exact_hub_snapshot_without_network(monkeypatch, tmp_path):
    import huggingface_hub
    spec = runtime.TextEmbedding._spec("BAAI/bge-small-en-v1.5")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / spec["model_file"]).write_bytes(b"model")
    (snapshot / "tokenizer.json").write_text("{}")
    (snapshot / "tokenizer_config.json").write_text("{}")
    calls = []
    def download(**kwargs):
        calls.append(kwargs)
        return str(snapshot)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", download)
    assert runtime._model_directory(spec, tmp_path, True) == snapshot
    assert len(calls) == 1 and calls[0]["local_files_only"] is True
    assert calls[0]["repo_id"] == spec["sources"]["hf"]


def test_existing_archive_cache_can_be_used_offline(tmp_path):
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    target = tmp_path / "fast-bge-base-en"
    target.mkdir()
    (target / spec["model_file"]).write_bytes(b"model")
    (target / "tokenizer.json").write_text("{}")
    (target / "tokenizer_config.json").write_text("{}")
    assert runtime._archive_model(spec, tmp_path, True) == target


@pytest.mark.parametrize("failure", [
    OSError("503 service unavailable"), EOFError("truncated gzip"),
    zlib.error("corrupt gzip stream"), IncompleteRead(b"partial", 100),
])
def test_online_sources_retry_after_transient_archive_failure(tmp_path, monkeypatch, failure):
    import huggingface_hub
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    hub_calls, archive_calls, sleeps = [], [], []
    def hub(**kwargs):
        hub_calls.append(kwargs["local_files_only"])
        raise OSError("Hub unavailable")
    def archive(spec, cache, offline):
        archive_calls.append(offline)
        if len(archive_calls) == 1:
            raise failure
        return tmp_path / "complete"
    monkeypatch.setattr(huggingface_hub, "snapshot_download", hub)
    monkeypatch.setattr(runtime, "_archive_model", archive)
    monkeypatch.setattr(runtime.time, "sleep", sleeps.append)
    assert runtime._model_directory(spec, tmp_path, False) == tmp_path / "complete"
    assert hub_calls == [True, False, False]
    assert archive_calls == [False, False]
    assert sleeps == [3]


@pytest.mark.parametrize("hub_failure", ["os", "read", "timeout"])
def test_online_retry_budget_is_bounded_and_keeps_final_cause(tmp_path, monkeypatch, hub_failure):
    import httpx
    import huggingface_hub
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    hub_calls, archive_calls, sleeps = [], [], []
    def hub(**kwargs):
        hub_calls.append(kwargs["local_files_only"])
        failure = {"os": OSError, "read": httpx.ReadError, "timeout": httpx.ReadTimeout}[hub_failure]
        raise failure("Hub unavailable")
    def archive(*args):
        archive_calls.append(args[-1])
        raise OSError("archive unavailable")
    monkeypatch.setattr(huggingface_hub, "snapshot_download", hub)
    monkeypatch.setattr(runtime, "_archive_model", archive)
    monkeypatch.setattr(runtime.time, "sleep", sleeps.append)
    with pytest.raises(ValueError, match="from any source") as error:
        runtime._model_directory(spec, tmp_path, False)
    assert str(error.value.__cause__) == "archive unavailable"
    assert hub_calls == [True, False, False, False]
    assert archive_calls == [False, False, False]
    assert sleeps == [3, 9]


@pytest.mark.parametrize("missing_file", ["model.onnx_data", "tokenizer.json", "tokenizer_config.json"])
def test_partial_archive_target_is_replaced_with_complete_model_and_weights(tmp_path, monkeypatch, missing_file):
    """No weights-only or tokenizer-incomplete archive cache counts as usable."""
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    spec["additional_files"] = ["model.onnx_data"]
    name = "fast-bge-base-en"
    target = tmp_path / name
    target.mkdir()
    for filename in [spec["model_file"], "model.onnx_data", "tokenizer.json", "tokenizer_config.json"]:
        if filename != missing_file:
            (target / filename).write_bytes(b"old partial model")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for filename, data in [(spec["model_file"], b"new model"), ("model.onnx_data", b"weights"),
                               ("tokenizer.json", b"{}"), ("tokenizer_config.json", b"{}")]:
            member = tarfile.TarInfo(name + "/" + filename)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(archive.getvalue()))
    assert runtime._archive_model(spec, tmp_path, False) == target
    assert (target / spec["model_file"]).read_bytes() == b"new model"
    assert (target / "model.onnx_data").read_bytes() == b"weights"
    assert (target / "tokenizer.json").read_bytes() == b"{}"
    assert (target / "tokenizer_config.json").read_bytes() == b"{}"
    assert not list((tmp_path / "tmp").iterdir())


def test_archive_publication_failure_restores_partial_cache(tmp_path, monkeypatch):
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    spec["additional_files"] = ["model.onnx_data"]
    target = tmp_path / "fast-bge-base-en"
    target.mkdir()
    (target / spec["model_file"]).write_bytes(b"original")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for filename in [spec["model_file"], "model.onnx_data", "tokenizer.json", "tokenizer_config.json"]:
            member = tarfile.TarInfo(target.name + "/" + filename)
            member.size = 1
            tar.addfile(member, io.BytesIO(b"x"))
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(archive.getvalue()))
    rename = Path.rename
    def fail_publish(path, destination):
        if path.name == target.name and path.parent != tmp_path:
            raise OSError("cannot publish")
        return rename(path, destination)
    monkeypatch.setattr(Path, "rename", fail_publish)
    with pytest.raises(OSError, match="cannot publish"):
        runtime._archive_model(spec, tmp_path, False)
    assert (target / spec["model_file"]).read_bytes() == b"original"
    assert not list((tmp_path / "tmp").iterdir())


def test_legacy_python_extractall_receives_no_filter_keyword(tmp_path, monkeypatch):
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    class LegacyTar:
        fileobj = io.BytesIO()
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def getmembers(self):
            return []
        def extractall(self, path):  # Early Python 3.11 has no filter keyword.
            target = path / "fast-bge-base-en"
            target.mkdir()
            (target / spec["model_file"]).write_bytes(b"model")
            (target / "tokenizer.json").write_text("{}")
            (target / "tokenizer_config.json").write_text("{}")
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    monkeypatch.setattr(tarfile, "open", lambda *args, **kwargs: LegacyTar())
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO())
    assert runtime._archive_model(spec, tmp_path, False) == tmp_path / "fast-bge-base-en"


def test_offline_missing_snapshot_cannot_download_an_archive(tmp_path, monkeypatch):
    import huggingface_hub
    calls = []
    def download(**kwargs):
        calls.append(kwargs)
        raise OSError("not cached")
    def forbidden(*args, **kwargs):
        pytest.fail("offline mode attempted a network request")
    monkeypatch.setattr(huggingface_hub, "snapshot_download", download)
    monkeypatch.setattr(runtime.urllib.request, "urlopen", forbidden)
    with pytest.raises(ValueError, match="Could not find model"):
        runtime._model_directory(runtime.TextEmbedding._spec("BAAI/bge-base-en"), tmp_path, True)
    assert len(calls) == 1 and calls[0]["local_files_only"] is True


def test_malformed_cached_tokenizer_fails_clearly(session, model_dir):
    (model_dir / "tokenizer_config.json").write_text("{")
    with pytest.raises(runtime.InvalidModelCache, match="Malformed tokenizer_config.json") as error:
        runtime.TextEmbedding(specific_model_path=str(model_dir), local_files_only=True)
    assert isinstance(error.value.__cause__, json.JSONDecodeError)
    assert error.value.model_dir == model_dir


@pytest.mark.parametrize("filename", ["config.json", "tokenizer_config.json", "tokenizer.json", "special_tokens_map.json"])
def test_non_utf8_metadata_is_a_narrowly_classified_cache_fault(model_dir, filename):
    path = model_dir / filename
    path.write_bytes(b"\xff")
    with pytest.raises(runtime.InvalidModelCache, match=f"Malformed {filename}") as error:
        runtime._load_tokenizer(model_dir)
    assert isinstance(error.value.__cause__, UnicodeDecodeError)
    assert error.value.model_dir == model_dir
    assert path.read_bytes() == b"\xff"


@pytest.mark.parametrize("failure", [PermissionError, OSError, MemoryError])
def test_metadata_read_failures_are_not_misclassified_as_corrupt_cache(model_dir, monkeypatch, failure):
    path = model_dir / "tokenizer_config.json"
    original = path.read_bytes()
    error = failure("temporary metadata read failure")
    read_text = Path.read_text
    def broken(candidate, *args, **kwargs):
        if candidate == path:
            raise error
        return read_text(candidate, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", broken)
    with pytest.raises(failure) as raised:
        runtime._load_tokenizer(model_dir)
    assert raised.value is error
    assert path.read_bytes() == original


@pytest.mark.parametrize("member_name,is_link", [("../escape", False), ("C:/escape", False), ("link", True)])
def test_archive_download_rejects_escapes_and_links(tmp_path, monkeypatch, member_name, is_link):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        member = tarfile.TarInfo(member_name)
        if is_link:
            member.type = tarfile.SYMTYPE
            member.linkname = "../escape"
        tar.addfile(member)
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(archive.getvalue()))
    with pytest.raises(ValueError, match="Unsafe"):
        runtime._archive_model(runtime.TextEmbedding._spec("BAAI/bge-base-en"), tmp_path, False)
    assert not (tmp_path.parent / "escape").exists()
    assert not list((tmp_path / "tmp").iterdir())


@pytest.mark.parametrize("missing_file", ["tokenizer.json", "tokenizer_config.json"])
def test_offline_archive_cache_rejects_missing_tokenizer_without_network(tmp_path, monkeypatch, missing_file):
    """Offline lookup must reject partial caches without attempting a download."""
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    target = tmp_path / "fast-bge-base-en"
    target.mkdir()
    for filename in [spec["model_file"], "tokenizer.json", "tokenizer_config.json"]:
        if filename != missing_file:
            (target / filename).write_bytes(b"cached")
    def forbidden(*args, **kwargs):
        pytest.fail("offline mode attempted a network request")
    monkeypatch.setattr(runtime.urllib.request, "urlopen", forbidden)
    with pytest.raises(ValueError, match="Could not find model"):
        runtime._archive_model(spec, tmp_path, True)


def test_offline_partial_hub_snapshot_uses_complete_archive_cache(tmp_path, monkeypatch):
    """A weights-only Hub snapshot cannot mask a usable offline archive."""
    import huggingface_hub
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / spec["model_file"]).write_bytes(b"model")
    archive = tmp_path / "fast-bge-base-en"
    archive.mkdir()
    for filename in [spec["model_file"], "tokenizer.json", "tokenizer_config.json"]:
        (archive / filename).write_bytes(b"cached")
    calls = []
    def download(**kwargs):
        calls.append(kwargs)
        return str(snapshot)
    def forbidden(*args, **kwargs):
        pytest.fail("offline mode attempted a network request")
    monkeypatch.setattr(huggingface_hub, "snapshot_download", download)
    monkeypatch.setattr(runtime.urllib.request, "urlopen", forbidden)
    assert runtime._model_directory(spec, tmp_path, True) == archive
    assert len(calls) == 1 and calls[0]["local_files_only"] is True


@pytest.mark.parametrize("payload", ["{", "[]", "null"])
def test_malformed_tokenizer_json_is_a_narrowly_classified_cache_fault(session, model_dir, payload):
    """Only established JSON/object faults get the cache-recovery exception."""
    (model_dir / "tokenizer.json").write_text(payload)
    with pytest.raises(runtime.InvalidModelCache) as error:
        runtime.TextEmbedding(specific_model_path=str(model_dir), local_files_only=True)
    assert error.value.model_dir == model_dir
    assert (model_dir / "tokenizer.json").read_text() == payload


def test_invalid_onnx_protobuf_identifies_only_its_model_directory(session, model_dir, monkeypatch):
    """The dedicated ORT parse exception preserves its original cause."""
    import onnxruntime
    from onnxruntime.capi.onnxruntime_pybind11_state import InvalidProtobuf
    def broken(*args, **kwargs):
        raise InvalidProtobuf("invalid serialized model")
    monkeypatch.setattr(onnxruntime, "InferenceSession", broken)
    with pytest.raises(runtime.InvalidModelCache, match="Invalid ONNX protobuf") as error:
        runtime.TextEmbedding(specific_model_path=str(model_dir))
    assert error.value.model_dir == model_dir
    assert isinstance(error.value.__cause__, InvalidProtobuf)


@pytest.mark.parametrize("failure", [MemoryError, RuntimeError, OSError])
def test_session_resource_failure_is_not_misclassified_as_corrupt_cache(session, model_dir, monkeypatch, failure):
    """Unknown execution failures preserve the cache and their exception type."""
    import onnxruntime
    def broken(*args, **kwargs):
        raise failure("temporary session initialization failure")
    monkeypatch.setattr(onnxruntime, "InferenceSession", broken)
    with pytest.raises(failure, match="temporary session"):
        runtime.TextEmbedding(specific_model_path=str(model_dir))
    assert (model_dir / "tokenizer.json").is_file()


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("failure_name", ["read", "timeout"])
def test_hub_transport_errors_preserve_archive_fallback(tmp_path, monkeypatch, offline, failure_name):
    """Transport failures in either Hub lookup preserve the archive source."""
    import httpx
    import huggingface_hub
    spec = runtime.TextEmbedding._spec("BAAI/bge-base-en")
    failure = {"read": httpx.ReadError, "timeout": httpx.ReadTimeout}[failure_name]
    hub_calls, archive_calls = [], []
    def hub(**options):
        hub_calls.append(options["local_files_only"])
        raise failure("Hub stream failed")
    def archive(spec, cache, local_only):
        archive_calls.append(local_only)
        return tmp_path / "usable-archive"
    monkeypatch.setattr(huggingface_hub, "snapshot_download", hub)
    monkeypatch.setattr(runtime, "_archive_model", archive)

    assert runtime._model_directory(spec, tmp_path, offline) == tmp_path / "usable-archive"
    assert hub_calls == ([True] if offline else [True, False])
    assert archive_calls == [offline]


def test_explicit_model_path_with_a_sentinel_is_capped_without_rewriting(session, model_dir, monkeypatch):
    """AGENTS_MODEL_PATH bypasses downloads while retaining the normal input cap."""
    from src.engine import embedder
    from src.engine.embedding_prompts import MAX_INPUT_TOKENS

    config = model_dir / "tokenizer_config.json"
    config.write_text(json.dumps({"model_max_length": 10**30, "pad_token": "[PAD]"}))
    original = config.read_bytes()
    monkeypatch.setenv("AGENTS_MODEL_PATH", str(model_dir))
    monkeypatch.setattr(embedder, "EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
    monkeypatch.setattr(embedder, "FASTEMBED_CACHE_DIR", str(model_dir / "cache"))
    monkeypatch.setattr(embedder, "_model", None)
    monkeypatch.setattr(embedder, "_model_fingerprint", None)
    monkeypatch.setattr(embedder, "register_custom", lambda name: None)
    monkeypatch.setattr(embedder, "_loaded_fingerprint", lambda model: "explicit-test")
    monkeypatch.setattr(runtime, "_model_directory", lambda *a, **k: pytest.fail("unexpected download"))
    model = embedder._get_model()
    assert model._model_dir == model_dir
    assert model.tokenizer.truncation["max_length"] == MAX_INPUT_TOKENS
    assert config.read_bytes() == original


def test_successful_tokenizer_load_does_not_parse_vocabulary_in_python(model_dir, monkeypatch):
    """A successful native load must not build a second Python vocabulary graph."""
    vocabulary = model_dir / "tokenizer.json"
    read_text = Path.read_text

    def metadata_only(path, *args, **kwargs):
        if path == vocabulary:
            pytest.fail("successful native load parsed the vocabulary again")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", metadata_only)
    tokenizer = runtime._load_tokenizer(model_dir)
    assert tokenizer.token_to_id("hello") == 2
    assert tokenizer.truncation["max_length"] == 8
    assert tokenizer.padding["pad_id"] == 1


def test_native_tokenizer_failure_with_valid_json_preserves_the_error(model_dir, monkeypatch):
    """A valid JSON vocabulary does not turn an unknown native error into corruption."""
    import tokenizers

    vocabulary = model_dir / "tokenizer.json"
    original = vocabulary.read_bytes()
    error = RuntimeError("temporary native tokenizer failure")

    def broken(filename):
        raise error

    monkeypatch.setattr(tokenizers, "Tokenizer", SimpleNamespace(from_file=broken))
    with pytest.raises(RuntimeError) as raised:
        runtime._load_tokenizer(model_dir)
    assert raised.value is error
    assert vocabulary.read_bytes() == original


@pytest.mark.parametrize("failure", [OSError, PermissionError, MemoryError])
def test_typed_tokenizer_resource_failures_do_not_probe_vocabulary(model_dir, monkeypatch, failure):
    """Known resource failures propagate without another large artifact read."""
    import tokenizers

    vocabulary = model_dir / "tokenizer.json"
    original = vocabulary.read_bytes()
    read_text = Path.read_text
    error = failure("temporary tokenizer resource failure")

    def broken(filename):
        raise error

    def metadata_only(path, *args, **kwargs):
        if path == vocabulary:
            pytest.fail("resource failure triggered a vocabulary probe")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(tokenizers, "Tokenizer", SimpleNamespace(from_file=broken))
    monkeypatch.setattr(Path, "read_text", metadata_only)
    with pytest.raises(failure) as raised:
        runtime._load_tokenizer(model_dir)
    assert raised.value is error
    assert vocabulary.read_bytes() == original


def test_missing_tokenizer_vocabulary_is_classified_before_native_loading(model_dir, monkeypatch):
    """An absent vocabulary remains a positive artifact fault without native loading."""
    import tokenizers

    vocabulary = model_dir / "tokenizer.json"
    vocabulary.unlink()

    def forbidden(filename):
        pytest.fail("missing vocabulary reached native loading")

    monkeypatch.setattr(tokenizers, "Tokenizer", SimpleNamespace(from_file=forbidden))
    with pytest.raises(runtime.InvalidModelCache, match="Could not find tokenizer.json") as raised:
        runtime._load_tokenizer(model_dir)
    assert raised.value.model_dir == model_dir
    assert not vocabulary.exists()
