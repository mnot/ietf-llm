"""The gather source entry points, end to end.

Each runs against canned upstream answers (`upstream_fake`), then the result is
read back through the tool that serves it
(`list_drafts`, `get_draft`, `list_meetings`, `read_file_section`,
`grep_corpus`), so the writer and the reader are tested against each other.
The outage side is in `test_gather_outage_invariants.py`.
"""

from __future__ import annotations

import argparse
import imaplib
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest
from dulwich import porcelain

from conftest import write_eml
from ietf_llm import config, mcp
from ietf_llm.gather.sequencer import SCOPE, _gather_dynamic_drafts
from ietf_llm.gather.sources import author, drafts, mbox, recent_drafts, transcripts
from ietf_llm.gather.sources.documents_manifest import load_documents_manifest
from ietf_llm.gather.sources.meetings import MeetingCluster
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_cache_dir
from upstream_fake import Upstream, files_dir, forget_groups, install, page

Q = Verbosity.QUIET
DT = "https://datatracker.ietf.org/api/v1"
ARCHIVE = "https://www.ietf.org/archive/id"


@pytest.fixture
def upstream(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Upstream]:
    yield install(monkeypatch)
    forget_groups()


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _drafts_in(wg: str) -> List[str]:
    directory = os.path.join(files_dir(wg), "drafts")
    return sorted(os.listdir(directory)) if os.path.isdir(directory) else []


def _doc_route(up: Upstream, name: str, rev: str) -> None:
    """Datatracker knows `name` at `rev`, and the archive serves 00..rev."""
    up.know_draft(name, rev)
    up.route(f"{ARCHIVE}/{name}-", lambda url: f"text of {url.rsplit('/', 1)[-1]}\n")


# --- process_documents + documents.json -> list_drafts -----------------------


def _listing(up: Upstream, wg: str = "wg1") -> None:
    up.route(
        "/group/group/", page([{"type": f"{DT}/name/grouptypename/wg/"}])
    )
    up.route(
        "/doc/state/",
        page(
            [
                {"resource_uri": f"{DT}/doc/state/1/", "slug": "active"},
                {"resource_uri": f"{DT}/doc/state/2/", "slug": "expired"},
                {"resource_uri": f"{DT}/doc/state/9/", "slug": "rfc"},
            ]
        ),
    )
    up.route(
        "type=draft",
        page(
            [
                {"name": f"draft-ietf-{wg}-a", "rev": "00", "expires": "2027-01-01T00:00:00Z",
                 "states": [f"{DT}/doc/state/1/"]},
                # The same draft at a later revision: the highest wins.
                {"name": f"draft-ietf-{wg}-a", "rev": "02", "expires": "2027-02-02T00:00:00Z",
                 "states": [f"{DT}/doc/state/1/"]},
                # Only the draft-type state is kept; the IESG state is not in the map.
                {"name": f"draft-ietf-{wg}-b", "rev": "01", "expires": "",
                 "states": [f"{DT}/doc/state/77/", f"{DT}/doc/state/2/"]},
                # Not an adopted draft of this group, or no usable revision.
                {"name": "draft-someone-wg1-c", "rev": "00"},
                {"name": f"draft-ietf-{wg}-d", "rev": "x1"},
                {"name": f"draft-ietf-{wg}-e"},
            ]
        ),
    )
    up.route("type=rfc", page([{"name": "rfc9000"}, {"name": "rfc-index"}]))
    up.route(f"{ARCHIVE}/", lambda url: f"text of {url.rsplit('/', 1)[-1]}\n")
    up.route("rfc-editor.org/rfc/", lambda url: f"text of {url.rsplit('/', 1)[-1]}\n")


def test_process_documents_writes_the_manifest_and_only_the_latest_revisions(
    upstream: Upstream,
) -> None:
    _listing(upstream)

    written = drafts.process_documents("wg1", files_dir("wg1"), Q)

    assert sorted(os.path.basename(p) for p in written) == [
        "draft-ietf-wg1-a-02.txt",
        "draft-ietf-wg1-b-01.txt",
    ]
    assert _drafts_in("wg1") == ["draft-ietf-wg1-a-02.txt", "draft-ietf-wg1-b-01.txt"]
    assert load_documents_manifest("wg1") == {
        "draft-ietf-wg1-a": {"expires": "2027-02-02T00:00:00Z", "state": "active"},
        "draft-ietf-wg1-b": {"expires": "", "state": "expired"},
        "rfc9000": {"expires": "", "state": "rfc"},
    }
    assert upstream.requested("rfc-editor.org") == []


def test_process_documents_is_idempotent_and_refetches_an_empty_file(
    upstream: Upstream,
) -> None:
    _listing(upstream)
    drafts.process_documents("wg1", files_dir("wg1"), Q)
    empty = os.path.join(files_dir("wg1"), "drafts", "draft-ietf-wg1-b-01.txt")
    open(empty, "w").close()
    upstream.requests.clear()

    written = drafts.process_documents("wg1", files_dir("wg1"), Q)

    assert [os.path.basename(p) for p in written] == ["draft-ietf-wg1-b-01.txt"]
    assert len(upstream.requested(ARCHIVE)) == 1
    with open(empty, encoding="utf-8") as fh:
        assert fh.read() == "text of draft-ietf-wg1-b-01.txt\n"


def test_process_documents_fetches_rfc_bodies_only_when_asked(upstream: Upstream) -> None:
    _listing(upstream)

    written = drafts.process_documents("wg1", files_dir("wg1"), Q, include_rfc_bodies=True)

    assert "rfc9000.txt" in {os.path.basename(p) for p in written}
    # A name that is not `rfc<digits>` is not an RFC.
    assert "rfc-index.txt" not in _drafts_in("wg1")


def test_process_documents_related_drafts_need_the_group_in_second_position(
    upstream: Upstream,
) -> None:
    active = lambda name, rev="00": {  # noqa: E731
        "name": name, "rev": rev, "expires": "2027-03-03T00:00:00Z",
        "states": [f"{DT}/doc/state/1/"],
    }
    upstream.route(
        "name__contains",
        page(
            [
                active("draft-alice-wg1-topic"),
                active("draft-ietf-other-wg1-foo"),  # another group's adoption
                active("draft-wg1-leading"),  # too short / wrong position
            ]
        ),
    )
    _listing(upstream)  # routes match in order, so the narrower one goes first

    drafts.process_documents("wg1", files_dir("wg1"), Q, include_related=True)

    assert "draft-alice-wg1-topic-00.txt" in _drafts_in("wg1")
    assert not [n for n in _drafts_in("wg1") if "other-wg1" in n or "wg1-leading" in n]
    assert "draft-alice-wg1-topic" in load_documents_manifest("wg1")


def test_process_documents_without_related_does_not_ask_for_them(upstream: Upstream) -> None:
    _listing(upstream)

    drafts.process_documents("wg1", files_dir("wg1"), Q)

    assert upstream.requested("name__contains") == []


def test_documents_round_trip_through_list_drafts(upstream: Upstream) -> None:
    _listing(upstream)
    drafts.process_documents("wg1", files_dir("wg1"), Q)

    listing = mcp.drafts.tool_list_drafts("wg1")
    assert "draft-ietf-wg1-a" in listing and "active I-D" in listing
    assert "2027-02-02T00:00:00Z" in listing
    assert "draft-ietf-wg1-b" in listing and "expired" in listing
    assert "rfc9000" in listing and "published RFC" in listing
    assert "draft-someone-wg1-c" not in listing

    only_active = mcp.drafts.tool_list_drafts("wg1", state="active")
    assert "draft-ietf-wg1-a" in only_active and "draft-ietf-wg1-b" not in only_active

    assert "text of draft-ietf-wg1-a-02.txt" in mcp.drafts.tool_get_draft("draft-ietf-wg1-a")


# --- process_extra_drafts: the revision lookup, then the download ------------


def _revs(*objects: Dict[str, Any], next_url: Optional[str] = None) -> Dict[str, Any]:
    return page(list(objects), next_url=next_url)


@pytest.mark.parametrize(
    "answer, expected",
    [
        (_revs({"name": "draft-x-y", "rev": "02"}), ["00", "01", "02"]),
        (_revs({"name": "draft-x-y", "rev": "00"}), ["00"]),
        (_revs(), []),  # Datatracker does not know it
        (_revs({"name": "draft-x-y", "rev": 2}), []),
        (_revs({"name": "draft-x-y", "rev": "2a"}), []),
        (_revs({"name": "draft-x-y", "rev": "-1"}), []),
        # An incomplete answer is not a revision.
        ({"objects": [{"name": "draft-x-y", "rev": "02"}]}, []),
        (_revs({"name": "draft-x-y", "rev": "02"}, next_url=f"{DT}/next"), []),
        (["draft-x-y"], []),
        ("<html>not json</html>", []),
        (404, []),
        (503, []),
    ],
)
def test_extra_drafts_download_only_what_datatracker_confirms(
    upstream: Upstream, answer: Any, expected: List[str]
) -> None:
    upstream.route("name__in=", answer)
    upstream.route(f"{ARCHIVE}/", lambda url: f"text of {url.rsplit('/', 1)[-1]}\n")

    drafts.process_extra_drafts(["draft-x-y"], files_dir("wg"), Q)

    assert upstream.requested("name__in=")
    assert _drafts_in("wg") == [f"draft-x-y-{rev}.txt" for rev in expected]


def test_process_extra_drafts_fetches_every_revision_of_each_known_draft(
    upstream: Upstream,
) -> None:
    _doc_route(upstream, "draft-foo-bar", "02")
    _doc_route(upstream, "draft-baz", "00")
    # Cached already: left alone, not refetched.
    _write(os.path.join(files_dir("wg"), "drafts", "draft-foo-bar-01.txt"), "mine\n")

    written = drafts.process_extra_drafts(
        # A versioned file name, a non-draft, a draft Datatracker has not heard of.
        ["draft-foo-bar-07.txt", "bar", "draft-baz.txt", "draft-unknown"],
        files_dir("wg"),
        Q,
    )

    assert _drafts_in("wg") == [
        "draft-baz-00.txt",
        "draft-foo-bar-00.txt",
        "draft-foo-bar-01.txt",
        "draft-foo-bar-02.txt",
    ]
    assert sorted(os.path.basename(p) for p in written) == [
        "draft-baz-00.txt",
        "draft-foo-bar-00.txt",
        "draft-foo-bar-02.txt",
    ]
    with open(os.path.join(files_dir("wg"), "drafts", "draft-foo-bar-01.txt")) as fh:
        assert fh.read() == "mine\n"
    assert upstream.requested(f"{ARCHIVE}/draft-unknown") == []
    assert upstream.requested("/bar") == []
    assert upstream.requested("-07") == []  # asked about `draft-foo-bar`, not the file name


def test_process_extra_drafts_with_no_names_does_nothing(upstream: Upstream) -> None:
    assert drafts.process_extra_drafts([], files_dir("wg"), Q) == []
    assert upstream.requests == []


def test_validate_draft_names_keeps_known_names_as_typed(upstream: Upstream) -> None:
    upstream.know_draft("draft-known", "03")  # and nothing else

    assert drafts.validate_draft_names(["draft-known-03.txt", "draft-typo", "nonsense"], Q) == [
        "draft-known-03.txt"
    ]


# --- fetch_new_draft_names / fetch_author_draft_names ------------------------


def test_fetch_new_draft_names_pages_and_dedupes_newest_first(upstream: Upstream) -> None:
    upstream.route(
        "page2",
        page([{"name": "draft-three"}, {"name": "draft-one"}]),
    )
    upstream.route(
        "/submit/submission/",
        page(
            [{"name": "draft-one"}, {"name": "draft-two"}, {"name": ""}, {}],
            next_url=f"{DT}/submit/submission/?page2=1",
        ),
    )

    assert recent_drafts.fetch_new_draft_names(6, Q) == ["draft-one", "draft-two", "draft-three"]

    first = upstream.requested("/submit/submission/")[0]
    cutoff = (datetime.now() - timedelta(days=180)).strftime("%Y-%m-%d")
    assert "rev=00" in first and "state=posted" in first
    assert "order_by=-id" in first and "limit=200" in first
    assert f"submission_date__gte={cutoff}" in first


def test_fetch_author_draft_names_pages_dedupes_and_keeps_only_drafts(
    upstream: Upstream,
) -> None:
    def row(doc: str) -> Dict[str, Any]:
        return {"document": f"{DT}/doc/document/{doc}/"}

    upstream.route("page2", page([row("draft-b"), row("draft-a")]))
    upstream.route(
        "/doc/documentauthor/",
        page(
            [row("draft-a"), row("rfc9000"), {"document": None}, {}],
            next_url=f"{DT}/doc/documentauthor/?page2=1",
        ),
    )

    assert author.fetch_author_draft_names(42, Q) == ["draft-a", "draft-b"]
    assert "person=42" in upstream.requested("/doc/documentauthor/")[0]


# --- _gather_dynamic_drafts: what the rolling window keeps -------------------

DWG = "dwg"


def _dynamic(args: argparse.Namespace, persisted: Optional[Dict[str, Any]] = None) -> None:
    _gather_dynamic_drafts(args, files_dir(DWG), persisted or {}, Q)


def _dyn_args(**overrides: Any) -> argparse.Namespace:
    fields: Dict[str, Any] = {
        "wg": DWG, "author": None, "new_drafts": True, "months": 12, "draft": None,
    }
    fields.update(overrides)
    return argparse.Namespace(**fields)


def test_the_window_prunes_only_what_nothing_asks_to_keep(upstream: Upstream) -> None:
    base = os.path.join(files_dir(DWG), "drafts")
    for name in (
        "draft-new-one-00", "draft-stale-00", "draft-stale-01", "draft-pinned-00",
        "draft-mine-00", "draft-mentioned-00", "rfc9999",
    ):
        _write(os.path.join(base, f"{name}.txt"), "old\n")
    _write(os.path.join(base, "draft-stale-notes.md"), "not a draft text file\n")
    upstream.route(
        "/submit/submission/", page([{"name": "draft-new-one"}, {"name": "draft-new-two"}])
    )
    upstream.route("/person/person/42/", {"name": "A. Author"})
    upstream.route(
        "/doc/documentauthor/", page([{"document": f"{DT}/doc/document/draft-mine/"}])
    )
    _doc_route(upstream, "draft-new-two", "00")
    _doc_route(upstream, "draft-mine", "00")

    _dynamic(
        _dyn_args(author="42", draft=["draft-pinned-00.txt"]),
        {"mentioned_drafts": ["draft-mentioned"]},
    )

    assert _drafts_in(DWG) == [
        "draft-mentioned-00.txt",
        "draft-mine-00.txt",
        "draft-new-one-00.txt",
        "draft-new-two-00.txt",
        "draft-pinned-00.txt",
        "draft-stale-notes.md",
        "rfc9999.txt",
    ]
    assert config.load(DWG, SCOPE).get("author_name") == "A. Author"
    assert "text of draft-new-two-00.txt" in mcp.drafts.tool_get_draft("draft-new-two")


def test_an_author_without_new_drafts_adds_and_never_prunes(upstream: Upstream) -> None:
    base = os.path.join(files_dir(DWG), "drafts")
    _write(os.path.join(base, "draft-unrelated-00.txt"), "old\n")
    upstream.route("/person/person/42/", {"name": "A. Author"})
    upstream.route(
        "/doc/documentauthor/", page([{"document": f"{DT}/doc/document/draft-mine/"}])
    )
    _doc_route(upstream, "draft-mine", "01")

    _dynamic(_dyn_args(author="42", new_drafts=False))

    assert _drafts_in(DWG) == ["draft-mine-00.txt", "draft-mine-01.txt", "draft-unrelated-00.txt"]
    assert upstream.requested("/submit/submission/") == []


# --- process_transcripts -> list_meetings / read_file_section ----------------


class _Repo:
    """What `porcelain.clone` returns; the caller only closes it."""

    def close(self) -> None:
        pass


def _clone_of(files: Dict[str, str], calls: Optional[Dict[str, Any]] = None) -> Any:
    """A `porcelain.clone` that checks out `files` under `transcripts/`. Like
    dulwich's, it refuses a target that already holds anything."""

    def clone(url: str, target: str, **kw: Any) -> _Repo:
        if os.path.isdir(target) and os.listdir(target):
            raise FileExistsError(target)
        if calls is not None:
            calls.update(url=url, branch=kw.get("branch"), depth=kw.get("depth"))
        for name, text in files.items():
            _write(os.path.join(target, "transcripts", name), text)
        return _Repo()

    return clone


def _plant(**files: str) -> None:
    for name, text in files.items():
        _write(os.path.join(get_cache_dir(), "transcripts-repo", "transcripts", name), text)


def _no_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(porcelain, "pull", lambda *_a, **_kw: None)


def _stamp(days_ago: int) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y%m%d")


def test_transcripts_land_under_their_meeting_and_read_back(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_sync(monkeypatch)
    cluster = MeetingCluster(
        code="interim20260414", start=datetime(2026, 4, 14), end=datetime(2026, 4, 16)
    )
    _plant(
        **{
            "IETF125-TWG-20260316-0330.md": "numbered\n",
            "IETF-TWG-20260415-1315.md": "interim in a cluster\n",
            "IETF-TWG-20260101-1000.md": "interim, no meeting\n",
            "ietf126-twg-20260720-0900.md": "lower case still matches\n",
            "IETF125-OTHER-20260316-0330.md": "another group\n",
            "IETF125-TWG-20260316-0330.txt": "wrong suffix\n",
            "README.md": "x\n",
        }
    )

    written = transcripts.process_transcripts(
        "twg", files_dir("twg"), Q, meeting_clusters=[cluster]
    )

    root = files_dir("twg")
    rel = sorted(os.path.relpath(p, root) for p in written)
    assert rel == [
        "meetings/_orphans/transcripts/202601011000.md",
        "meetings/ietf125/transcripts/202603160330.md",
        "meetings/ietf126/transcripts/202607200900.md",
        "meetings/interim20260414/transcripts/202604151315.md",
    ]
    listing = mcp.meetings.tool_list_meetings("twg")
    assert "ietf125" in listing and "1 transcript" in listing
    assert "interim20260414" in listing
    row = next(ln for ln in listing.splitlines() if ln.startswith("ietf125"))
    assert "2026-03-16" in row
    out = mcp.chunks.tool_read_file_section(
        "twg", "meetings/interim20260414/transcripts/202604151315.md"
    )
    assert "interim in a cluster" in out


def test_transcripts_window_existing_copies_and_orphan_migration(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_sync(monkeypatch)
    recent, old = _stamp(10), _stamp(400)
    _plant(
        **{
            f"IETF-TWG-{recent}-1000.md": "recent\n",
            f"IETF-TWG-{old}-1000.md": "old\n",
            f"IETF999-TWG-{recent}-0900.md": "from the repo\n",
        }
    )
    root = files_dir("twg")
    existing = os.path.join(root, "meetings", "ietf999", "transcripts", f"{recent}0900.md")
    _write(existing, "edited locally\n")
    # Filed under `_orphans` by an earlier gather; the meeting now resolves.
    orphan = os.path.join(root, "meetings", "_orphans", "transcripts", f"{recent}1000.md")
    _write(orphan, "recent\n")
    cluster = MeetingCluster(
        code=f"interim{recent}",
        start=datetime.strptime(recent, "%Y%m%d"),
        end=datetime.strptime(recent, "%Y%m%d"),
    )

    written = transcripts.process_transcripts(
        "twg", root, Q, months=3, meeting_clusters=[cluster]
    )

    assert [os.path.relpath(p, root) for p in written] == [
        f"meetings/interim{recent}/transcripts/{recent}1000.md"
    ]
    assert not os.path.exists(orphan)  # migrated, not duplicated
    with open(existing, encoding="utf-8") as fh:
        assert fh.read() == "edited locally\n"  # an existing copy is not overwritten
    assert not [p for p in written if old in p]  # outside the --months window


def test_transcripts_first_sync_clones_the_data_repo(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: Dict[str, Any] = {}
    clone = _clone_of({"IETF125-TWG-20260316-0330.md": "cloned\n"}, calls)
    monkeypatch.setattr(porcelain, "clone", clone)

    written = transcripts.process_transcripts("twg", files_dir("twg"), Q)

    assert [os.path.basename(p) for p in written] == ["202603160330.md"]
    assert calls == {
        "url": "https://github.com/ietf-minutes/ietf-minutes-data.git",
        "branch": b"cache",
        "depth": 1,
    }


def test_transcripts_diverged_branch_is_recloned(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plant(**{"IETF125-TWG-20260316-0330.md": "stale tip\n"})

    def pull(*_a: Any, **_kw: Any) -> None:
        raise porcelain.DivergedBranches(b"a", b"b")

    monkeypatch.setattr(porcelain, "pull", pull)
    monkeypatch.setattr(
        porcelain, "clone", _clone_of({"IETF125-TWG-20260316-0330.md": "rebuilt\n"})
    )

    written = transcripts.process_transcripts("twg", files_dir("twg"), Q)

    with open(written[0], encoding="utf-8") as fh:
        assert fh.read() == "rebuilt\n"


def test_transcript_window_includes_its_first_day_and_excludes_undatable_files(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_sync(monkeypatch)

    class Midnight(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "Midnight":
            return cls(2026, 6, 30)

    monkeypatch.setattr(transcripts, "datetime", Midnight)
    _plant(
        **{
            "IETF-TWG-20260531-1000.md": "on the cutoff day\n",
            "IETF-TWG-20260530-1000.md": "a day before\n",
            "IETF-TWG-20261399-1000.md": "no such date\n",
        }
    )

    windowed = transcripts.process_transcripts("twg", files_dir("twg"), Q, months=1)
    unbounded = transcripts.process_transcripts("twg", files_dir("twg"), Q)

    assert [os.path.basename(p) for p in windowed] == ["202605311000.md"]
    assert sorted(os.path.basename(p) for p in unbounded) == [
        "202605301000.md",
        "202613991000.md",
    ]


def test_an_orphaned_transcript_that_still_has_no_meeting_is_left_alone(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_sync(monkeypatch)
    _plant(**{"IETF-TWG-20260101-1000.md": "from the repo\n"})
    orphan = os.path.join(
        files_dir("twg"), "meetings", "_orphans", "transcripts", "202601011000.md"
    )
    _write(orphan, "edited locally\n")

    written = transcripts.process_transcripts("twg", files_dir("twg"), Q)

    assert written == []
    with open(orphan, encoding="utf-8") as fh:
        assert fh.read() == "edited locally\n"


# --- process_cache / _folder_freshness / the year dumps ----------------------


def _eml(root: Path, uid: int, subject: str, date: str, body: str = "hello there") -> None:
    write_eml(root, "mwg", "lst", uid, subject, "a@example.org", date, body)


def _cache(root: Path) -> str:
    return str(root / ".cache" / "ietf-llm" / "imap-cache" / "mwg" / "lst")


def test_process_cache_groups_messages_by_the_year_of_their_date(isolated_home: Path) -> None:
    _eml(isolated_home, 3, "later year", "Tue, 05 Jan 2027 10:00:00 +0000")
    _eml(isolated_home, 10, "tenth", "Tue, 03 Mar 2026 10:00:00 +0000")
    _eml(isolated_home, 2, "second", "Mon, 02 Mar 2026 10:00:00 +0000")

    by_year = mbox.process_cache(_cache(isolated_home), verbose=Q)

    assert sorted(by_year) == [2026, 2027]
    # UID order, not filename order ("10.eml" sorts before "2.eml" as text).
    assert by_year[2026].index("second") < by_year[2026].index("tenth")
    assert "later year" in by_year[2027] and "later year" not in by_year[2026]
    assert "From: a@example.org" in by_year[2027]


def test_process_cache_honours_the_uid_list_and_skips_what_it_cannot_use(
    isolated_home: Path,
) -> None:
    _eml(isolated_home, 1, "wanted", "Mon, 02 Mar 2026 10:00:00 +0000")
    _eml(isolated_home, 2, "outside the window", "Mon, 02 Mar 2026 10:00:00 +0000")
    _eml(isolated_home, 3, "undated", "not a date")
    _eml(isolated_home, 4, "(No Subject)", "Mon, 02 Mar 2026 10:00:00 +0000", body="")

    by_year = mbox.process_cache(_cache(isolated_home), ["1", "3", "4", "99"], Q)

    assert list(by_year) == [2026]
    assert "wanted" in by_year[2026]
    assert "outside the window" not in by_year[2026]  # not in `uids`
    assert "undated" not in by_year[2026]  # no year to file it under
    assert by_year[2026].count("Subject:") == 1  # empty and subject-less: dropped; 99 absent


class _Mail:
    """A selected IMAP folder answering `uid(...)`."""

    def __init__(self, search: Any, fetch: Any = None) -> None:
        self._search, self._fetch = search, fetch
        self.fetched: List[Any] = []

    def uid(self, command: str, *args: Any) -> Any:
        outcome = self._search if command == "search" else self._fetch
        if command == "fetch":
            self.fetched.append(args[0])
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


INTERNALDATE = b'3 (INTERNALDATE "17-Jul-2026 12:00:00 +0000")'


@pytest.mark.parametrize(
    "mail, expected_total, has_date",
    [
        (_Mail(("OK", [b"1 2 3"]), ("OK", [INTERNALDATE])), 3, True),
        (_Mail(("OK", [b"1 2 3"]), ("OK", [(INTERNALDATE, b"")])), 3, True),
        (_Mail(("OK", [b"1 2 3"]), ("NO", [b""])), 3, False),
        (_Mail(("OK", [b"1 2 3"]), ("OK", [b"garbage", None])), 3, False),
        (_Mail(("OK", [b"1 2 3"]), imaplib.IMAP4.error("x")), None, False),
        (_Mail(("OK", [b""])), 0, False),
        (_Mail(("OK", [])), 0, False),
        (_Mail(("NO", [b""])), None, False),
        (_Mail(OSError("reset")), None, False),
    ],
)
def test_folder_freshness(mail: _Mail, expected_total: Optional[int], has_date: bool) -> None:
    result = mbox._folder_freshness(mail)  # type: ignore[arg-type]

    if expected_total is None:
        assert result is None
        return
    assert result is not None and result.total == expected_total
    if has_date:
        assert result.newest is not None
        assert (result.newest.year, result.newest.month) == (2026, 7)
        assert mail.fetched == [b"3"]  # the highest UID is the newest message
    else:
        assert result.newest is None


def test_mail_year_dump_round_trips_through_grep_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def attempt(list_name: str, _months: Any, _cache_dir: str, *_rest: Any) -> Any:
        for uid, subject, date in (
            (1, "quicstream proposal", "Mon, 02 Mar 2026 10:00:00 +0000"),
            (2, "year-end review", "Tue, 05 Jan 2027 10:00:00 +0000"),
        ):
            write_eml(isolated_home, "mwg", list_name, uid, subject, "a@example.org", date)
        return ["1", "2"], 2, None

    monkeypatch.setattr(mbox, "_imap_sync_attempt", attempt)

    written = mbox.sync_mailing_list(
        "mwg", files_dir("mwg"), extra_lists=["lst"], auto_discover=False, verbose=Q
    )

    assert sorted(os.path.basename(p) for p in written) == [
        "mail-archive-2026.txt", "mail-archive-2027.txt",
    ]
    hit = mcp.grep.tool_grep_corpus("mwg", "quicstream", file_pattern="raw/*")
    assert "mail-archive-2026.txt" in hit and "mail-archive-2027.txt" not in hit


def test_mail_year_dumps_are_left_alone_until_new_mail_arrives(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dated = "Mon, 02 Mar 2026 10:00:00 +0000"
    messages = [(1, "first message", dated)]

    def attempt(list_name: str, _months: Any, _cache_dir: str, *_rest: Any) -> Any:
        for uid, subject, date in messages:
            write_eml(isolated_home, "mwg", list_name, uid, subject, "a@example.org", date)
        return [str(uid) for uid, _s, _d in messages], 0, None

    monkeypatch.setattr(mbox, "_imap_sync_attempt", attempt)

    def sync() -> List[str]:
        return mbox.sync_mailing_list(
            "mwg", files_dir("mwg"), extra_lists=["lst"], auto_discover=False, verbose=Q
        )

    dump = os.path.join(files_dir("mwg"), "raw", "mail-archive-2026.txt")
    assert sync() == [dump]
    with open(dump, "a", encoding="utf-8") as fh:
        fh.write("kept as is\n")

    assert sync() == []  # nothing new: no rebuild
    with open(dump, encoding="utf-8") as fh:
        assert "kept as is" in fh.read()

    messages.append((2, "second message", dated))
    assert sync() == [dump]
    with open(dump, encoding="utf-8") as fh:
        rebuilt = fh.read()
    assert "second message" in rebuilt and "kept as is" not in rebuilt

    # Mail that arrives but cannot be filed under a year rebuilds to the same
    # bytes: a rebuild that changed nothing is not reported as a write.
    messages.append((3, "undated message", "not a date"))
    assert sync() == []
    with open(dump, encoding="utf-8") as fh:
        assert fh.read() == rebuilt


def _two_list_attempt(isolated_home: Path) -> Any:
    def attempt(list_name: str, _months: Any, _cache_dir: str, *_rest: Any) -> Any:
        write_eml(
            isolated_home, "mwg", list_name, 1, f"{list_name} subject", "a@example.org",
            "Mon, 02 Mar 2026 10:00:00 +0000",
        )
        return ["1"], 1, None

    return attempt


def test_mail_year_dump_merges_lists_with_a_record_separator(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mbox, "_imap_sync_attempt", _two_list_attempt(isolated_home))

    mbox.sync_mailing_list(
        "mwg", files_dir("mwg"), extra_lists=["one", "two"], auto_discover=False, verbose=Q
    )

    with open(os.path.join(files_dir("mwg"), "raw", "mail-archive-2026.txt")) as fh:
        dump = fh.read()
    assert dump.index("one subject") < dump.index("\n=====\n\n") < dump.index("two subject")


def test_suppressing_raw_dumps_removes_only_the_mail_year_dumps(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mbox, "_imap_sync_attempt", _two_list_attempt(isolated_home))
    raw = os.path.join(files_dir("mwg"), "raw")
    _write(os.path.join(raw, "mail-archive-2025.txt"), "stale dump\n")
    _write(os.path.join(raw, "github-x-y.txt"), "kept\n")
    _write(os.path.join(raw, "notes.md"), "kept\n")

    written = mbox.sync_mailing_list(
        "mwg", files_dir("mwg"), extra_lists=["one"], auto_discover=False, verbose=Q,
        suppress_raw=True,
    )

    assert written == []
    assert sorted(os.listdir(raw)) == ["github-x-y.txt", "notes.md"]
