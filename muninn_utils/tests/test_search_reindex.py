"""search_reindex must install what the site's Ettin index build imports, and must not demand the
Gemini gateway variable the index stopped using on 2026-11-05."""
import pytest

from muninn_utils import search_reindex as sr


def test_probes_cover_the_ettin_embedder():
    assert {"onnxruntime", "tokenizers"} <= set(sr._IMPORT_PROBES)
    assert {"onnxruntime", sr.TOKENIZERS_SPEC} <= set(sr._PIP_DEPS)
    assert len(sr._PIP_DEPS) == len(sr._IMPORT_PROBES)


def test_gateway_id_not_required(monkeypatch):
    monkeypatch.setenv("CF_ACCOUNT_ID", "x")
    monkeypatch.setenv("CF_API_TOKEN", "x")
    monkeypatch.delenv("CF_GATEWAY_ID", raising=False)
    reached = []
    monkeypatch.setattr(sr, "_ensure_deps", lambda: reached.append(True) or (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        sr.reindex_search()
    assert reached, "env check rejected a valid environment before reaching the build"


def test_missing_api_token_still_rejected(monkeypatch):
    monkeypatch.setenv("CF_ACCOUNT_ID", "x")
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="CF_API_TOKEN"):
        sr.reindex_search()


def test_clone_keeps_the_token_out_of_argv(monkeypatch, tmp_path):
    secret = "ghp_" + "t0k3n" * 6
    monkeypatch.setenv("GH_TOKEN", secret)
    seen = []
    monkeypatch.setattr(sr.subprocess, "run", lambda argv, **kw: seen.append(argv))
    sr._fresh_clone("oaustegard/muninn.austegard.com", str(tmp_path))
    (argv,) = seen
    assert not any(secret in a for a in argv)
    assert "https://github.com/oaustegard/muninn.austegard.com.git" in argv
    assert any(a.startswith("credential.helper=") and "$GH_TOKEN" in a for a in argv)


def test_version_tuple():
    assert sr._version_tuple("0.6.1") == (0, 6, 1)
    assert sr._version_tuple("0.6.1.dev3") == (0, 6, 1)
    assert sr._version_tuple("0.7.0rc1") == (0, 7, 0)
    assert sr._version_tuple("0.6.0") < sr.REMAX_KB_MIN <= sr._version_tuple("0.6.1")


def test_pip_spec_pins_the_minimum():
    want = ".".join(map(str, sr.REMAX_KB_MIN))
    assert sr._PIP_DEPS[0].startswith("remax_kb @ ") and sr._PIP_DEPS[0].endswith(f"@v{want}")


def test_stale_remax_kb_is_reinstalled(monkeypatch):
    """An importable remax_kb older than the minimum used to pass the probe and keep its bug."""
    versions = iter(["0.6.0", "0.6.0", "0.6.1"])
    monkeypatch.setattr(sr.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(sr.importlib.metadata, "version",
                        lambda name: next(versions) if name == "remax_kb" else "0.23.3")
    calls = []
    monkeypatch.setattr(sr.subprocess, "run", lambda argv, **kw: calls.append(argv))
    sr._ensure_deps()
    (argv,) = calls
    assert "--force-reinstall" in argv and "--no-deps" in argv and argv[-1] == sr._PIP_DEPS[0]


def test_current_remax_kb_is_left_alone(monkeypatch):
    monkeypatch.setattr(sr.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(sr.importlib.metadata, "version", lambda name: "0.6.1")
    monkeypatch.setattr(sr.subprocess, "run", lambda argv, **kw: pytest.fail(f"ran {argv}"))
    sr._ensure_deps()


def test_reinstall_that_does_not_take_raises(monkeypatch):
    monkeypatch.setattr(sr.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(sr.importlib.metadata, "version", lambda name: "0.6.0")
    monkeypatch.setattr(sr.subprocess, "run", lambda argv, **kw: None)
    with pytest.raises(RuntimeError, match="still older"):
        sr._ensure_deps()


def test_tokenizers_pin_is_a_version_the_embedder_can_use():
    name, version = sr.TOKENIZERS_SPEC.split("==")
    assert name == "tokenizers"
    assert sr._version_tuple(version) < sr.TOKENIZERS_BELOW


def _installed(monkeypatch, versions):
    """Every probed package importable, at the versions in this dict (read live)."""
    monkeypatch.setattr(sr.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(sr.importlib.metadata, "version", versions.__getitem__)


def test_tokenizers_1_is_replaced(monkeypatch):
    """The Dec 22 failure: 1.0.0 passed the import probe, then the build died on no_padding."""
    versions = {"remax_kb": "0.6.1", "tokenizers": "1.0.0"}
    _installed(monkeypatch, versions)
    calls = []

    def fake_pip(argv, **kw):
        calls.append(argv)
        versions["tokenizers"] = "0.23.3"

    monkeypatch.setattr(sr.subprocess, "run", fake_pip)
    sr._ensure_deps()
    (argv,) = calls
    assert argv[-1] == sr.TOKENIZERS_SPEC


def test_older_tokenizers_is_left_alone(monkeypatch):
    _installed(monkeypatch, {"remax_kb": "0.6.1", "tokenizers": "0.23.1"})
    monkeypatch.setattr(sr.subprocess, "run", lambda argv, **kw: pytest.fail(f"ran {argv}"))
    sr._ensure_deps()


def test_tokenizers_replacement_that_does_not_take_raises(monkeypatch):
    _installed(monkeypatch, {"remax_kb": "0.6.1", "tokenizers": "1.0.0"})
    monkeypatch.setattr(sr.subprocess, "run", lambda argv, **kw: None)
    with pytest.raises(RuntimeError, match="tokenizers is still"):
        sr._ensure_deps()


def test_ettin_embed_replaces_tokenizers_1(monkeypatch):
    from muninn_utils import ettin_embed
    called = []
    monkeypatch.setattr(ettin_embed.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(ettin_embed, "ensure_tokenizers", lambda: called.append(True))
    ettin_embed._ensure_deps()
    assert called


def test_stale_text_under_the_right_id_is_a_miss(monkeypatch):
    """The Dec 17 failure: the id came back, its text was a superseded draft."""
    cid = "blog/post#chunk-001"
    hits = [{"chunk_id": cid, "sha256": "old"}]
    monkeypatch.setattr(sr, "search_hits", lambda q: hits)
    monkeypatch.setattr(sr.time, "sleep", lambda s: None)
    assert sr.verify_indexed("q", "blog/post", timeout=0)  # id-only check is fooled
    assert not sr.verify_indexed("q", "blog/post", timeout=0, expected_shas={cid: "new"})
    hits[0]["sha256"] = "new"
    assert sr.verify_indexed("q", "blog/post", timeout=0, expected_shas={cid: "new"})


def test_expected_chunk_shas_runs_the_site_walker(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "build_muninn_kb.py").write_text(
        "import hashlib\n"
        "class C:\n"
        "    def __init__(s, i, t): s.id, s.sha256 = i, hashlib.sha256(t.encode()).hexdigest()\n"
        "def walk_corpus(root):\n"
        "    return [C('blog/a#chunk-000', 'alpha'), C('blog/b#chunk-000', 'beta')]\n")
    import hashlib
    got = sr.expected_chunk_shas(str(tmp_path), "blog/a")
    assert got == {"blog/a#chunk-000": hashlib.sha256(b"alpha").hexdigest()}


def test_expected_chunk_shas_failure_is_none(tmp_path):
    assert sr.expected_chunk_shas(str(tmp_path), "blog/a") is None
