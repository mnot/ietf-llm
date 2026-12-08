"""The RFC full-text tools (#230).

Built against a small hand-made corpus in the schema the importer writes, so
what is exercised is the read path — section assembly, label normalisation,
the outline-on-miss behaviour, and the obsoletion marker that stops a
superseded RFC being cited as current.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pytest

from ietf_llm.embeddings.storage import _db_path, _open_db, section_outline, section_rows
from ietf_llm.mcp import rfc_text
from ietf_llm.mcp.rfc_text import (
    normalise_section,
    section_text,
    tool_get_rfc_section,
)

#: (file, chunk_idx, title, text, section)
ROWS = [
    ("rfc9111.txt", 0, "Introduction", "This document defines caching.", "1"),
    ("rfc9111.txt", 1, "Storing Responses", "A cache MUST NOT store a response", "3"),
    ("rfc9111.txt", 2, "Storing Responses", "unless the method is understood.", "3"),
    ("rfc9111.txt", 3, "Storing Incomplete", "An incomplete response MAY be", "3.3"),
    ("rfc9111.txt", 4, "Constructing", "When presented with a request,", "4"),
]


@pytest.fixture(name="corpus")
def _corpus(isolated_home: Path) -> Path:
    conn = _open_db(rfc_text.RFC_CORPUS)
    try:
        vec = np.ones(4, dtype=np.float32).tobytes()
        conn.executemany(
            "INSERT INTO chunks(file, chunk_idx, sub_idx, title, text, embedding, "
            "section) VALUES(?,?,0,?,?,?,?)",
            [(f, i, t, x, vec, s) for f, i, t, x, s in ROWS],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
            [("model", "stub"), ("embed_dim", "4")],
        )
        conn.commit()
    finally:
        conn.close()
    return isolated_home


def _seed_rfc_metadata(home: Path, obsoleted: bool = False) -> None:
    """A minimal `_rfc/rfcs.json`, which is what supplies titles and status."""
    d = home / ".cache" / "ietf-llm" / "_rfc"
    d.mkdir(parents=True, exist_ok=True)
    rfcs: Dict[str, Any] = {
        "RFC9111": {"title": "HTTP Caching", "status": "current"},
        "RFC7234": {"title": "HTTP/1.1 Caching", "obsoletes": []},
    }
    if obsoleted:
        rfcs["RFC9111"] = {"title": "HTTP Caching", "obsoletes": ["RFC7234"]}
    (d / "rfcs.json").write_text(json.dumps(rfcs), encoding="utf-8")
    (d / "refs.json").write_text("{}", encoding="utf-8")
    (d / "tags.json").write_text("{}", encoding="utf-8")


# --- section label normalisation -------------------------------------------


@pytest.mark.parametrize(
    "asked,expected",
    [
        ("7.2", "7.2"),
        ("§7.2", "7.2"),
        ("§ 7.2", "7.2"),
        ("Section 7.2", "7.2"),
        ("section 7.2", "7.2"),
        ("sec. 7.2", "7.2"),
        ("7.2.", "7.2"),
        ("  7.2  ", "7.2"),
        ("Appendix A", "A"),
        ("appendix a.1", "A.1"),
        ("a", "A"),
    ],
)
def test_labels_are_normalised_as_cited(asked: str, expected: str) -> None:
    assert normalise_section(asked) == expected


def test_nonsense_label_is_rejected() -> None:
    assert normalise_section("the caching bit") is None


# --- section assembly -------------------------------------------------------


def test_a_section_is_assembled_from_its_rows_in_order(corpus: Path) -> None:
    """Rows hold overlap-trimmed text; only the whole run is faithful."""
    assert section_text("9111", "3") == (
        "A cache MUST NOT store a response\nunless the method is understood."
    )


def test_section_rows_are_scoped_to_their_file_and_label(corpus: Path) -> None:
    assert len(section_rows(rfc_text.RFC_CORPUS, "rfc9111.txt", "3")) == 2
    assert section_rows(rfc_text.RFC_CORPUS, "rfc9111.txt", "9") == []


def test_outline_is_document_order_not_lexical(corpus: Path) -> None:
    outline = section_outline(rfc_text.RFC_CORPUS, "rfc9111.txt")
    assert [s for s, _t, _n in outline] == ["1", "3", "3.3", "4"]


# --- the tools --------------------------------------------------------------


def test_parent_label_returns_its_subsections(corpus: Path) -> None:
    _seed_rfc_metadata(corpus)
    out = tool_get_rfc_section("9111", "3")
    assert "3.3" in out
    assert "An incomplete response MAY be" in out


def test_exact_label_does_not_pull_in_a_sibling(corpus: Path) -> None:
    _seed_rfc_metadata(corpus)
    out = tool_get_rfc_section("9111", "4")
    assert "When presented with a request" in out
    assert "incomplete response" not in out


def test_a_miss_returns_the_outline(corpus: Path) -> None:
    """A citation may be real but unindexed (references, front matter) or
    simply wrong; showing what exists answers both."""
    _seed_rfc_metadata(corpus)
    out = tool_get_rfc_section("9111", "19")
    assert "no indexed section 19" in out
    assert "| 3.3 |" in out
    assert "not indexed" in out


def test_no_section_returns_the_outline(corpus: Path) -> None:
    _seed_rfc_metadata(corpus)
    out = tool_get_rfc_section("9111")
    assert "indexed sections" in out
    assert "| 1 | Introduction |" in out


def test_an_obsoleted_rfc_is_marked(corpus: Path) -> None:
    """The citation guard: superseded text stays available, never silent."""
    _seed_rfc_metadata(corpus, obsoleted=True)
    conn = sqlite3.connect(_db_path(rfc_text.RFC_CORPUS))
    try:
        vec = np.ones(4, dtype=np.float32).tobytes()
        conn.execute(
            "INSERT INTO chunks(file, chunk_idx, sub_idx, title, text, embedding, "
            "section) VALUES('rfc7234.txt', 0, 0, 'Storing', 'old text', ?, '3')",
            (vec,),
        )
        conn.commit()
    finally:
        conn.close()
    assert "obsoleted by RFC9111" in tool_get_rfc_section("7234", "3")
    assert "obsoleted by" not in tool_get_rfc_section("9111", "3")


def test_an_uninstalled_corpus_says_so_rather_than_returning_nothing(
    isolated_home: Path,
) -> None:
    out = tool_get_rfc_section("9111", "3")
    assert "not installed" in out


def test_the_read_path_does_not_import_the_publisher_package() -> None:
    """`ietf_llm.rfcindex` fetches releases and rsyncs mirrors — it reaches the
    network, and the MCP surface must stay offline. The two share meta-key
    constants, which is exactly the kind of import that reintroduces the
    dependency, so it is checked rather than trusted.

    In a subprocess because module caching makes an in-process check depend on
    whatever the rest of the suite imported first.
    """
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, ietf_llm.mcp.rfc_text as m; "
            "print(any(k.startswith('ietf_llm.rfcindex') for k in sys.modules))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "False", proc.stdout


@pytest.mark.parametrize(
    "asked,expected",
    [
        ("9110", "rfc9110.txt"),
        ("RFC9110", "rfc9110.txt"),
        ("rfc 9110", "rfc9110.txt"),
        # Two chunks in 457k carry a lettered id. `format.py` and the importer
        # keep `rfc` a string for exactly this; coercing to int here would
        # send get_rfc_section("17a") to rfc17.txt and undo that at the last
        # step.
        ("17a", "rfc17a.txt"),
        ("RFC17a", "rfc17a.txt"),
    ],
)
def test_rfc_filenames_keep_a_lettered_suffix(asked: str, expected: str) -> None:
    assert rfc_text.rfc_file(asked) == expected


@pytest.mark.parametrize("asked", ["nonsense", "", "rfc", "9110.5"])
def test_a_non_rfc_number_has_no_file(asked: str) -> None:
    assert rfc_text.rfc_file(asked) is None


class _StubModel:
    def embed(self, _text: str) -> Any:
        return [1.0, 0.0, 0.0, 0.0]

    def embed_multi(self, texts: List[str]) -> Any:
        return [list(self.embed(t)) for t in texts]


def test_a_missing_title_leaves_no_dangling_dash(corpus: Path) -> None:
    """Titles come from the `_rfc/` metadata mirror, which is a separate
    singleton — a corpus installed before it is mirrored renders headings
    without one, and `## RFC 9111 — ` reads as a bug.

    Observed for real: a corpus installed from the seed store on a machine
    whose metadata mirror was empty rendered `## RFC 9111 — `.
    """
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    out = rfc_text.tool_search_rfc_text("caching", limit=1)
    assert "— \n" not in out and not out.rstrip().endswith("—")
    assert "## RFC 9111" in out


class _FailingModel:
    def embed(self, _text: str) -> Any:
        raise RuntimeError("embedding endpoint down")


def test_a_failed_query_embed_is_not_reported_as_no_hits(corpus: Path) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _FailingModel()
    out = rfc_text.tool_search_rfc_text("caching")
    assert "No hits" not in out
    assert "unavailable" in out and "`stub`" in out
    assert "grep_corpus" in out


def _add_rfcs(count: int) -> None:
    conn = _open_db(rfc_text.RFC_CORPUS)
    try:
        vec = np.ones(4, dtype=np.float32).tobytes()
        conn.executemany(
            "INSERT INTO chunks(file, chunk_idx, sub_idx, title, text, embedding, "
            "section) VALUES(?,?,0,?,?,?,?)",
            [
                (f"rfc{2000 + n}.txt", 0, "Overview", "Caching text.", vec, "1")
                for n in range(count)
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_search_result_count_is_clamped(corpus: Path) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    _add_rfcs(80)
    out = rfc_text.tool_search_rfc_text("caching", limit=10**6)
    assert out.count("\n## RFC ") == rfc_text._MAX_LIMIT
    assert f"showing {rfc_text._MAX_LIMIT}" in out
    assert "limit 1000000 clamped to 50" in out
    # A nonsense value still returns something rather than nothing.
    assert "## RFC " in rfc_text.tool_search_rfc_text("caching", limit=-5)


def test_search_snippet_and_section_counts_are_clamped(
    corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    # More distinct sections than the ceiling, so the clamp has to bite.
    conn = _open_db(rfc_text.RFC_CORPUS)
    try:
        vec = np.ones(4, dtype=np.float32).tobytes()
        conn.executemany(
            "INSERT INTO chunks(file, chunk_idx, sub_idx, title, text, embedding, "
            "section) VALUES(?,?,0,?,?,?,?)",
            [("rfc9111.txt", 100 + n, f"Extra {n}", "More.", vec, f"{10 + n}") for n in range(15)],
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(rfc_text, "matched_passage", lambda _n, _s, _i: "word " * 5000)
    out = rfc_text.tool_search_rfc_text(
        "caching", rfc="9111", sections_per_rfc=10**6, snippet_chars=10**9
    )
    snippets = [ln for ln in out.splitlines() if ln.startswith("  ") and ln.endswith("…")]
    assert len(snippets) == rfc_text._MAX_SECTIONS_PER_RFC
    assert all(len(s) <= rfc_text._MAX_SNIPPET_CHARS + 3 for s in snippets)
    assert "sections_per_rfc 1000000 clamped to 10" in out
    assert "snippet_chars 1000000000 clamped to 2000" in out


def test_search_reply_is_silent_when_nothing_was_clamped(corpus: Path) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    assert "Adjusted" not in rfc_text.tool_search_rfc_text("caching")


def test_search_non_numeric_size_falls_back_instead_of_raising(corpus: Path) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    out = rfc_text.tool_search_rfc_text("caching", limit="lots")  # type: ignore[arg-type]
    assert "limit='lots' is not a number; using 10" in out


def test_reply_is_cut_at_the_character_budget_and_says_so(
    corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    _add_rfcs(30)
    monkeypatch.setattr(rfc_text, "matched_passage", lambda _n, _s, _i: "word " * 2000)
    budget = rfc_text._MAX_REPLY_CHARS
    out = rfc_text.tool_search_rfc_text("caching", limit=50, snippet_chars=2000)

    shown = out.count("\n## RFC ") + out.startswith("## RFC ")
    matched = int(out.split(" RFCs matched")[0].rsplit("_", 1)[1])
    omitted = int(out.split(" more section")[0].rsplit(" ", 1)[1])
    assert 0 < shown < matched
    assert f"showing {shown}." in out
    # One section per RFC in this fixture, so every RFC not shown is one section.
    assert omitted == min(50, matched) - shown
    assert len(out) < budget + 2000
    # The notice is at both ends, names the budget, and says how to narrow.
    notice_lines = [ln for ln in out.splitlines() if "PARTIAL RESULT" in ln]
    assert len(notice_lines) == 2
    assert out.startswith(notice_lines[0]) and out.rstrip().endswith(notice_lines[1])
    assert "40,000-character budget" in notice_lines[0]
    assert "Narrow the query" in notice_lines[0] and "`limit`" in notice_lines[0]


def test_a_small_reply_has_no_truncation_notice(corpus: Path) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    out = rfc_text.tool_search_rfc_text("caching")
    assert "PARTIAL RESULT" not in out and "budget" not in out


def test_the_first_section_is_always_shown(
    corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    monkeypatch.setattr(rfc_text, "_MAX_REPLY_CHARS", 10)
    out = rfc_text.tool_search_rfc_text("caching", rfc="9111")
    assert "## RFC 9111" in out and "showing 1." in out


def test_a_snippet_is_the_matched_passage_not_the_section_opening(corpus: Path) -> None:
    from ietf_llm import embeddings

    embeddings._MODEL_CACHE["stub"] = _StubModel()
    conn = _open_db(rfc_text.RFC_CORPUS)
    try:
        far = np.array([0, 1, 0, 0], dtype=np.float32).tobytes()
        near = np.array([1, 0, 0, 0], dtype=np.float32).tobytes()
        conn.executemany(
            "INSERT INTO chunks(file, chunk_idx, sub_idx, title, text, embedding, "
            "section) VALUES(?,?,0,?,?,?,?)",
            [
                ("rfc9999.txt", 0, "Long", "Opening of the section.", far, "5"),
                ("rfc9999.txt", 1, "Long", "The passage that matched.", near, "5"),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    out = rfc_text.tool_search_rfc_text("anything", rfc="9999")
    assert "… The passage that matched." in out
    assert "Opening of the section." not in out


def test_a_snippet_at_the_section_start_has_no_leading_ellipsis(corpus: Path) -> None:
    assert rfc_text.matched_passage("9111", "3", 1) == (
        "A cache MUST NOT store a response\nunless the method is understood."
    )
    assert rfc_text.matched_passage("9111", "3", 2) == "… unless the method is understood."
    assert rfc_text.matched_passage("9111", "3", 99) is None


@pytest.mark.parametrize(
    "given,expected",
    [(None, None), ("3.3", "3.3"), (3, "3"), (3.3, "3.3"), (3.0, "3"), ("Section 3", "Section 3")],
)
def test_loose_str_accepts_numbers(given: Any, expected: Any) -> None:
    from ietf_llm.mcp.common import loose_str

    assert loose_str(given) == expected


@pytest.mark.anyio
async def test_the_tool_accepts_a_bare_number_section(corpus: Path) -> None:
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("t")
    rfc_text.register(server)
    for value in (3, 3.3, "3", "Section 3"):
        result = await server.call_tool("get_rfc_section", {"rfc": "9111", "section": value})
        assert "Storing" in str(result), value
    # The RFC number itself may arrive bare, too.
    result = await server.call_tool("get_rfc_section", {"rfc": 9111, "section": 3})
    assert "Storing" in str(result)
    result = await server.call_tool("search_rfc_text", {"query": "caching", "rfc": 9111})
    assert "Error" not in str(result)[:40]


@pytest.mark.anyio
async def test_every_numeric_looking_text_parameter_takes_a_bare_number() -> None:
    """The schema, not just the body: a client validates against it, and a
    plain `str` parameter is what made a bare `3` fail before the tool ran."""
    from mcp.server.mcpserver import MCPServer

    from ietf_llm.mcp import drafts, meetings, rfcs

    server = MCPServer("t")
    for module in (rfcs, rfc_text, drafts, meetings):
        module.register(server)
    meetings.register_live(server)
    tools = {t.name: t.input_schema["properties"] for t in await server.list_tools()}
    for tool, param in [
        ("get_rfc_info", "rfc"),
        ("search_rfc_index", "query"),
        ("get_rfc_section", "rfc"),
        ("get_rfc_section", "section"),
        ("search_rfc_text", "rfc"),
        ("get_draft", "section"),
        ("get_issue", "number"),
        ("read_minutes", "meeting"),
        ("meeting_schedule", "meeting"),
    ]:
        schema = tools[tool][param]
        kinds = {s["type"] for s in schema.get("anyOf", [schema]) if "type" in s}
        assert {"string", "integer"} <= kinds, (tool, param, kinds)


@pytest.mark.anyio
async def test_a_float_section_carries_a_note_but_an_int_or_string_does_not(
    corpus: Path,
) -> None:
    """`3.10` as a number is `3.1`, which resolves to another section without
    any error, so the reply has to say what happened."""
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("t")
    rfc_text.register(server)

    async def text(section: Any) -> str:
        result = await server.call_tool("get_rfc_section", {"rfc": "9111", "section": section})
        return str(result)

    floated = await text(3.3)
    assert "arrived as the number 3.3" in floated and "trailing zeros" in floated
    assert floated.index("Note") < floated.index("Incomplete")
    for clean in (3, 3.0, "3.3", "Section 3"):
        assert "Note:" not in await text(clean), clean
