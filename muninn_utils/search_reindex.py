"""Rebuild and publish the muninn.austegard.com search index in one call.

The site search reads a BM25+dense index from Cloudflare KV, which does NOT
update on publish, so reindexing after every blog/perch/scratch publish is a
step of publishing (the CI workflow that once did it was removed 2026-06-26).
Since 2026-11-05 the index is embedded with Ettin-17m on the CPU
(scripts/ettin_embedder.py in the site repo: onnxruntime + tokenizers, model
downloaded once and checked by sha256), so no embedding API or gateway is called.

This module collapses that step - previously pip installs + a fresh clone +
a subprocess + a hand-rolled verify - into:

    from muninn_utils.search_reindex import reindex_search
    reindex_search(verify_query="candy from strangers",
                   verify_expect="blog/no-server-at-all")

or, wired into a publish so it runs detached after deploy:

    publish_and_announce(..., reindex=lambda: reindex_search(
        verify_query="<distinctive phrase from the new post>",
        verify_expect="blog/<slug>"))

Requires GH_TOKEN (clone) and CF_ACCOUNT_ID / CF_API_TOKEN (KV publish) in
the environment - source GitHub.env and proxy.env before calling, as with every
other credentialed utility. CF_GATEWAY_ID is no longer needed: it was for the
Gemini embeddings the index used before 2026-11-05.

Verification notes learned the hard way (2026-07-06):
- The worker's response key is ``hits`` (each with a ``chunk_id``), NOT
  ``results``. Parsing the wrong key reports a false miss.
- KV is eventually consistent: a freshly published index can take ~60s to
  serve. A single immediate query is indistinguishable from failure, so
  verification polls with retries instead.

Two more (2026-12-17, memory 2bade24b):
- A chunk id coming back does not show its text is current. remax_kb < 0.6.1
  kept the superseded row live on every incremental update, so an edited post
  answered under its old ids with its old text. Verification now compares the
  served chunk's sha256 against the chunk the fresh clone builds for that id.
- remax_kb is pinned to the release with that fix, and an installed copy older
  than the pin is reinstalled: a probe that only checks the import succeeds
  keeps the old writer forever.

And one (2026-12-22): tokenizers 1.0 removed Tokenizer.no_padding, enable_truncation
and encode, which both copies of EttinEmbedder call. It is pinned below 1.0, and an
installed 1.x is replaced, because the CCotw base layer shipped 1.0.0 and an import
probe passed on it.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

SITE_REPO = "oaustegard/muninn.austegard.com"
SEARCH_ENDPOINT = "https://muninn-search.austegard.workers.dev/api/search"
# The index builder needs at least this remax_kb: 0.6.1 fixed an incremental update that kept the
# superseded row live, so an edited post served its old text until a --rebuild.
REMAX_KB_MIN = (0, 6, 1)
# tokenizers 1.0 moved encoding to a compiled tokenizer and dropped the methods EttinEmbedder uses.
# To move to 1.x, port EttinEmbedder here and in the site repo, then check the token ids are unchanged.
TOKENIZERS_SPEC = "tokenizers==0.23.3"
TOKENIZERS_BELOW = (1,)
_PIP_DEPS = [
    "remax_kb @ git+https://github.com/oaustegard/remax_kb.git@v0.6.1",
    "bm25s",
    "beautifulsoup4",
    "numpy",
    "onnxruntime",   # Ettin-17m document embedder (site scripts/ettin_embedder.py)
    TOKENIZERS_SPEC,
]
# import-name probes for the pip specs above (repo name != module name for remax_kb)
_IMPORT_PROBES = ["remax_kb", "bm25s", "bs4", "numpy", "onnxruntime", "tokenizers"]


def _version_tuple(v: str) -> tuple[int, ...]:
    """Leading numeric release parts of a version string: '0.6.1.dev3' -> (0, 6, 1)."""
    parts = []
    for piece in v.split("."):
        digits = re.match(r"\d+", piece)
        if not digits:
            break
        parts.append(int(digits.group()))
        if digits.group() != piece:
            break
    return tuple(parts)


def _remax_kb_stale() -> bool:
    """True when an installed remax_kb is older than REMAX_KB_MIN (or has no readable version)."""
    try:
        installed = importlib.metadata.version("remax_kb")
    except importlib.metadata.PackageNotFoundError:
        return False  # not installed at all: the missing-import probe handles it
    return _version_tuple(installed) < REMAX_KB_MIN


def tokenizers_too_new() -> bool:
    """True when the installed tokenizers is a release EttinEmbedder cannot use (1.0 or later)."""
    try:
        installed = importlib.metadata.version("tokenizers")
    except importlib.metadata.PackageNotFoundError:
        return False  # not installed at all: the missing-import probe handles it
    return _version_tuple(installed) >= TOKENIZERS_BELOW


def ensure_tokenizers() -> None:
    """Replace an installed tokenizers 1.x with the pinned release."""
    if not tokenizers_too_new():
        return
    print(f"  tokenizers {importlib.metadata.version('tokenizers')} lacks the API the Ettin embedder"
          f" uses; installing {TOKENIZERS_SPEC}")
    subprocess.run([sys.executable, "-m", "pip", "install", "--break-system-packages", "-q",
                    TOKENIZERS_SPEC], check=True)
    if tokenizers_too_new():
        raise RuntimeError(f"tokenizers is still 1.0 or later after installing {TOKENIZERS_SPEC}")


def _ensure_deps() -> None:
    """Install the index-builder's dependencies iff any are missing, and replace a stale remax_kb
    or a tokenizers release the embedder cannot use."""
    pip = [sys.executable, "-m", "pip", "install", "--break-system-packages", "-q"]
    missing = [p for p in _IMPORT_PROBES if importlib.util.find_spec(p) is None]
    if missing:
        print(f"  installing index deps (missing: {', '.join(missing)})...")
        subprocess.run([*pip, *_PIP_DEPS], check=True)
    if _remax_kb_stale():
        want = ".".join(map(str, REMAX_KB_MIN))
        print(f"  remax_kb {importlib.metadata.version('remax_kb')} < {want}; reinstalling")
        subprocess.run([*pip, "--force-reinstall", "--no-deps", _PIP_DEPS[0]], check=True)
        if _remax_kb_stale():
            raise RuntimeError(f"remax_kb is still older than {want} after reinstall")
    ensure_tokenizers()


def _fresh_clone(repo: str, workdir: str) -> str:
    """Shallow-clone the site repo so the index sees the just-committed change."""
    token = os.environ.get("GH_TOKEN")
    if not token:
        raise RuntimeError("GH_TOKEN not set - source /mnt/project/GitHub.env first")
    dest = os.path.join(workdir, "site")
    # The token reaches git through a one-shot credential helper that reads GH_TOKEN from the
    # environment, never through the URL or argv: a URL token is stored in the clone's
    # .git/config, and a failed clone's CalledProcessError prints the argv (and so the token)
    # into the traceback that publish_and_announce files under detached_failures.
    helper = '!f() { echo "username=x-access-token"; echo "password=$GH_TOKEN"; }; f'
    subprocess.run(
        ["git", "-c", f"credential.helper={helper}", "clone", "-q", "--depth", "1",
         f"https://github.com/{repo}.git", dest],
        check=True,
    )
    return dest


def search_hits(query: str, endpoint: str = SEARCH_ENDPOINT) -> list[dict]:
    """POST a query to the search worker and return its ``hits`` list.

    (The response key is ``hits`` - see module docstring.)
    """
    req = urllib.request.Request(
        endpoint,
        data=json.dumps({"query": query}).encode(),
        # the worker 403s the default Python-urllib UA; identify as ours
        headers={"Content-Type": "application/json", "User-Agent": "muninn-raven"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read()).get("hits", [])


_EXPECTED_SHAS = r"""
import json, sys
from pathlib import Path
site, prefix = Path(sys.argv[1]), sys.argv[2]
sys.path.insert(0, str(site / "scripts"))
from build_muninn_kb import walk_corpus
print(json.dumps({c.id: c.sha256 for c in walk_corpus(site) if prefix in c.id}))
"""


def expected_chunk_shas(site: str, expect_substring: str) -> dict[str, str] | None:
    """sha256 of every chunk the site checkout builds whose id contains ``expect_substring``.

    Runs the site's own corpus walker (scripts/build_muninn_kb.py) in a child,
    so the ids and texts are exactly what the index build saw. Returns None when
    the walker cannot run, so the caller can say the text went unchecked.
    """
    proc = subprocess.run([sys.executable, "-c", _EXPECTED_SHAS, site, expect_substring],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"  verify: could not compute expected chunk text: {proc.stderr.strip()[-300:]}")
        return None
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _hit_matches(hit: dict, expect_substring: str, expected_shas: dict[str, str] | None) -> bool:
    cid = hit.get("chunk_id", "")
    if expect_substring not in cid:
        return False
    return expected_shas is None or expected_shas.get(cid) == hit.get("sha256")


def verify_indexed(query: str, expect_substring: str,
                   timeout: int = 120, interval: int = 10,
                   expected_shas: dict[str, str] | None = None) -> bool:
    """Poll the worker until a hit's chunk_id contains ``expect_substring``.

    With ``expected_shas`` ({chunk_id: sha256}, from expected_chunk_shas), the
    hit must also carry the sha256 expected for its id: an id answering with
    stale text is a miss. Retries absorb KV propagation lag (~60s observed),
    during which the previous index legitimately serves the old text; returns
    False only after ``timeout`` seconds of misses.
    """
    deadline = time.time() + timeout
    while True:
        try:
            hits = search_hits(query)
            if any(_hit_matches(h, expect_substring, expected_shas) for h in hits):
                return True
            stale = [h["chunk_id"] for h in hits
                     if expect_substring in h.get("chunk_id", "")
                     and not _hit_matches(h, expect_substring, expected_shas)]
            if stale:
                print(f"  verify: {stale[0]} is served with text other than the checkout's (retrying)")
        except Exception as e:  # worker hiccup: retry until deadline
            print(f"  verify poll error (retrying): {e}")
        if time.time() >= deadline:
            return False
        time.sleep(interval)


def reindex_search(repo: str = SITE_REPO,
                   verify_query: str | None = None,
                   verify_expect: str | None = None,
                   verify_timeout: int = 120) -> dict:
    """Clone fresh, rebuild the search index, publish it to KV, optionally verify.

    Returns {"index_version": str|None, "verified": bool|None,
    "text_checked": bool|None, "elapsed_s": float}. ``verified`` requires the
    expected page's chunk to come back with the text the fresh clone builds for
    it; ``text_checked`` is False when that text could not be computed and only
    the chunk id was matched. Raises on clone/build/publish failure; a
    verification miss does NOT raise (the index may simply still be
    propagating) but is reported as verified=False for the caller to decide about.
    """
    for var in ("CF_ACCOUNT_ID", "CF_API_TOKEN"):
        if not os.environ.get(var):
            raise RuntimeError(f"{var} not set - source /mnt/project/proxy.env first")

    t0 = time.time()
    _ensure_deps()
    with tempfile.TemporaryDirectory() as workdir:
        site = _fresh_clone(repo, workdir)
        proc = subprocess.run(
            [sys.executable, os.path.join(site, "scripts", "publish_index_to_kv.py"),
             "--site-root", site],
            capture_output=True, text=True,
        )
        sys.stdout.write(proc.stdout[-500:])
        if proc.returncode != 0:
            raise RuntimeError(f"publish_index_to_kv failed:\n{proc.stderr[-800:]}")
        m = re.search(r"index-version=(\S+)", proc.stdout)
        version = m.group(1) if m else None
        expected = (expected_chunk_shas(site, verify_expect)
                    if verify_query and verify_expect else None)

    verified = text_checked = None
    if verify_query and verify_expect:
        text_checked = expected is not None
        verified = verify_indexed(verify_query, verify_expect, timeout=verify_timeout,
                                  expected_shas=expected)
        print(f"  verify: {'FOUND' if verified else 'NOT FOUND after retries'}"
              f" ({verify_expect!r} via {verify_query!r}"
              f"{'' if text_checked else '; chunk id only, text unchecked'})")

    return {"index_version": version, "verified": verified, "text_checked": text_checked,
            "elapsed_s": round(time.time() - t0, 1)}
