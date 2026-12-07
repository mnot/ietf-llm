"""Tests for the `--draft` and `--mailing-list` CLI flags.

Focus is on the normalisation helpers and the persistence integration
with `config.merge` — the actual gather network paths are exercised
elsewhere with their existing mocks.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace

import requests

from ietf_llm import config
from ietf_llm.gather.sources import datatracker, github
from ietf_llm.gather.sources.drafts import normalize_draft_name
from ietf_llm.gather.sources.github import normalize_repo_short, validate_github_repos
from ietf_llm.gather.sources.mbox import normalize_list_name
from ietf_llm.log import Verbosity

# The real function, captured before conftest's autouse fixture stubs it.
_REAL_GET_JSON = datatracker._get_json


# --- normalize_draft_name -------------------------------------------------


def test_normalize_draft_name_strips_version_suffix() -> None:
    assert normalize_draft_name("draft-foo-bar-07") == "draft-foo-bar"


def test_normalize_draft_name_strips_txt_extension() -> None:
    assert normalize_draft_name("draft-foo-bar.txt") == "draft-foo-bar"


def test_normalize_draft_name_strips_both() -> None:
    assert normalize_draft_name("draft-foo-bar-07.txt") == "draft-foo-bar"


def test_normalize_draft_name_passthrough_already_clean() -> None:
    assert normalize_draft_name("draft-foo-bar") == "draft-foo-bar"


def test_normalize_draft_name_does_not_strip_two_digit_topic_suffix() -> None:
    # A draft whose topic legitimately ends in two digits (rare but
    # possible) shouldn't lose them. We only strip the "-NN" form
    # where the digits are revision-shaped. The regex is `-\d{2}$`
    # so a topic ending in `-2024` (4 digits) stays intact.
    assert normalize_draft_name("draft-ietf-foo-2024") == "draft-ietf-foo-2024"


# --- normalize_list_name --------------------------------------------------


def test_normalize_list_name_strips_ietf_domain() -> None:
    assert normalize_list_name("httpbis@ietf.org") == "httpbis"


def test_normalize_list_name_strips_irtf_domain() -> None:
    # IRTF RG lists are on irtf.org but share the IMAP server.
    assert normalize_list_name("cfrg@irtf.org") == "cfrg"


def test_normalize_list_name_passthrough_already_bare() -> None:
    assert normalize_list_name("httpbis") == "httpbis"


def test_normalize_list_name_lowercases_and_trims() -> None:
    assert normalize_list_name("  Httpbis@IETF.org  ") == "httpbis"


# --- config integration ---------------------------------------------------


def test_draft_and_mailing_list_persist_across_runs(isolated_home: Path) -> None:
    # First call: user passes --draft and --mailing-list explicitly.
    args = argparse.Namespace(
        draft=["draft-foo-bar"],
        mailing_list=["foo@ietf.org"],
        github=None, github_label=None, exclude_github_label=None,
        months=12, summarize=False, summarize_model=None,
        no_embed=False, embed_model=None,
    )
    merged = config.merge(
        vars(args), wg="wg", scope="gather",
        scalars=("months", "summarize", "summarize_model", "no_embed", "embed_model"),
        lists=(
            "github", "github_label", "exclude_github_label",
            "draft", "mailing_list",
        ),
        defaults={"months": 12, "summarize": False, "no_embed": False},
    )
    # Persisted-after-merge value is the union; same as input here.
    assert merged["draft"] == ["draft-foo-bar"]
    assert merged["mailing_list"] == ["foo@ietf.org"]

    # Second call: user omits both flags. Persistence fills them in.
    args2 = argparse.Namespace(
        draft=None, mailing_list=None,
        github=None, github_label=None, exclude_github_label=None,
        months=12, summarize=False, summarize_model=None,
        no_embed=False, embed_model=None,
    )
    merged = config.merge(
        vars(args2), wg="wg", scope="gather",
        scalars=("months", "summarize", "summarize_model", "no_embed", "embed_model"),
        lists=(
            "github", "github_label", "exclude_github_label",
            "draft", "mailing_list",
        ),
        defaults={"months": 12, "summarize": False, "no_embed": False},
    )
    assert merged["draft"] == ["draft-foo-bar"]
    assert merged["mailing_list"] == ["foo@ietf.org"]


def test_validate_draft_names_drops_unresolved(
    isolated_home: Path, monkeypatch: object,
) -> None:
    # validate_draft_names should drop names that Datatracker doesn't
    # know, returning only the valid subset.
    from ietf_llm.gather.sources import drafts
    from ietf_llm.log import Verbosity

    def fake_get(url: str, **_kwargs: object) -> object:
        return _DtResp(200, {"meta": {"next": None}, "objects": [{"name": "draft-real-thing", "rev": "07"}]})

    _patch_dt(monkeypatch, fake_get)
    valid = drafts.validate_draft_names(
        ["draft-real-thing", "draft-typo-name", "not-a-draft"],
        verbose=Verbosity.QUIET,
    )
    assert valid == ["draft-real-thing"]


def test_draft_names_with_path_or_query_make_no_request(
    isolated_home: Path, monkeypatch: object,
) -> None:
    # A name that would not stay one path segment never reaches the network,
    # from either the validator or the downloader.
    from ietf_llm.gather.sources import drafts
    from ietf_llm.log import Verbosity

    def boom(*_a: object, **_k: object) -> object:
        raise AssertionError("should not request a malformed draft name")

    _patch_dt(monkeypatch, boom)
    bad = [
        "draft-x/../../y", "draft-x?a=b", "draft-x#frag", "draft-x/y",
        "draft-x\\y", "draft-x%2fy", "draft-x y", "draft-x\ny", "draft-",
    ]
    assert drafts.validate_draft_names(bad, verbose=Verbosity.QUIET) == []
    long = "draft-" + "x" * 250
    assert drafts.fetch_current_revs(["draft-x/../../y", "draft-x,y", long]) == {
        "draft-x/../../y": None, "draft-x,y": None, long: None,
    }
    assert drafts.validate_draft_names([long], verbose=Verbosity.QUIET) == []
    assert drafts.valid_draft_name(long[:255])
    assert drafts.process_extra_drafts(
        bad, str(isolated_home), verbose=Verbosity.QUIET
    ) == []


def test_legacy_draft_names_are_still_looked_up(
    isolated_home: Path, monkeypatch: object,
) -> None:
    # Real Datatracker names include uppercase, `_` and `+`; they must pass
    # validation and reach the API percent-encoded, in one sorted batch.
    from ietf_llm.gather.sources import drafts
    from ietf_llm.log import Verbosity

    urls: list[str] = []

    legacy = [
        "draft-ietf-dnsind-dynDNS",
        "draft-ietf-kille-x_400mapping",
        "draft-foo-c++-bar",
    ]

    def fake_get(url: str, *_a: object, **_k: object) -> object:
        urls.append(url)
        return _DtResp(200, {"meta": {"next": None}, "objects": [{"name": n, "rev": "03"} for n in legacy]})

    _patch_dt(monkeypatch, fake_get)
    assert drafts.validate_draft_names(legacy, verbose=Verbosity.QUIET) == legacy
    assert urls == [
        "https://datatracker.ietf.org/api/v1/doc/document/?name__in="
        "draft-foo-c%2B%2B-bar,draft-ietf-dnsind-dynDNS,"
        "draft-ietf-kille-x_400mapping&limit=100&format=json"
    ]


def _patch_dt(monkeypatch: object, fake_get: object) -> None:
    # Stub the shared session's GET, below governed_get, so the tests hold
    # whichever helper issues the Datatracker request. The draft lookup goes
    # through the real `_get_json`, with a fresh, empty ETag store.
    from ietf_llm.gather.sources import drafts
    from ietf_llm.gather.sources.http_cache import HttpCache

    monkeypatch.setattr(  # type: ignore[attr-defined]
        "ietf_llm.net.transport.http_session",
        lambda retrying=True: SimpleNamespace(get=fake_get),
    )
    monkeypatch.setattr(drafts, "_get_json", _REAL_GET_JSON)  # type: ignore[attr-defined]
    store = HttpCache(datatracker.http_cache_path(), persist_at_exit=False)
    monkeypatch.setattr(datatracker, "_DEFAULT_CACHE", store)  # type: ignore[attr-defined]


class _DtResp:
    content = b""
    headers: "dict[str, str]" = {}

    def __init__(self, status: int, body: object) -> None:
        self.status_code = status
        self._body = body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)  # type: ignore[arg-type]

    def json(self) -> object:
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


def test_validate_draft_names_keeps_on_unavailable(
    isolated_home: Path, monkeypatch: object,
) -> None:
    # A Datatracker outage (5xx, transport error, non-JSON body) is not
    # evidence the name is wrong: keep it so it is persisted and retried.
    from ietf_llm.gather.sources import drafts
    from ietf_llm.log import Verbosity

    def boom(url: str, **_kwargs: object) -> object:
        raise requests.ConnectionError("network down")

    for fake in (
        lambda url, **kw: _DtResp(503, {}),
        lambda url, **kw: _DtResp(429, {}),
        lambda url, **kw: _DtResp(200, None),
        boom,
    ):
        _patch_dt(monkeypatch, fake)
        valid = drafts.validate_draft_names(
            ["draft-ietf-foo-bar-07"], verbose=Verbosity.QUIET,
        )
        assert valid == ["draft-ietf-foo-bar-07"]


def test_validate_draft_names_drops_a_name_the_answer_omits(
    isolated_home: Path, monkeypatch: object,
) -> None:
    # The batch answer lists the drafts it knows; one it omits is a typo,
    # whereas an error status on the batch says nothing about any one name.
    from ietf_llm.gather.sources import drafts
    from ietf_llm.log import Verbosity

    _patch_dt(monkeypatch, lambda url, **kw: _DtResp(200, {"meta": {"next": None}, "objects": []}))
    assert drafts.validate_draft_names(
        ["draft-ietf-foo-bar"], verbose=Verbosity.QUIET,
    ) == []
    _patch_dt(monkeypatch, lambda url, **kw: _DtResp(400, {}))
    assert drafts.validate_draft_names(
        ["draft-ietf-foo-bar"], verbose=Verbosity.QUIET,
    ) == ["draft-ietf-foo-bar"]


def test_validate_draft_names_keeps_on_an_incomplete_answer(
    isolated_home: Path, monkeypatch: object,
) -> None:
    # A 200 that is not one complete page of results (an error body, a
    # paged reply) never looked at the omitted names: keep them.
    from ietf_llm.gather.sources import drafts
    from ietf_llm.log import Verbosity

    for body in (
        {"name": "x"},
        {"error": "maintenance"},
        {"meta": {"next": "/api/v1/doc/document/?offset=100"}, "objects": []},
    ):
        _patch_dt(monkeypatch, lambda url, body=body, **kw: _DtResp(200, body))
        assert drafts.validate_draft_names(
            ["draft-ietf-foo-bar"], verbose=Verbosity.QUIET,
        ) == ["draft-ietf-foo-bar"], body


def test_validate_draft_names_drops_on_unusable_rev(
    isolated_home: Path, monkeypatch: object,
) -> None:
    from ietf_llm.gather.sources import drafts
    from ietf_llm.log import Verbosity

    # A non-ASCII "digit" is not a revision (and int() would raise on it).
    _patch_dt(
        monkeypatch,
        lambda url, **kw: _DtResp(
            200, {"meta": {"next": None}, "objects": [{"name": "draft-ietf-foo-bar", "rev": "\u00b2"}]}
        ),
    )
    assert drafts.validate_draft_names(
        ["draft-ietf-foo-bar"], verbose=Verbosity.QUIET,
    ) == []


def test_process_extra_drafts_unavailable_is_not_unknown(
    isolated_home: Path, monkeypatch: object, capsys: object,
) -> None:
    # An outage skips the draft for this gather but must not say Datatracker
    # does not know it.
    from ietf_llm.gather.sources import drafts
    from ietf_llm.log import Verbosity

    _patch_dt(monkeypatch, lambda url, **kw: _DtResp(503, {}))
    out = drafts.process_extra_drafts(
        ["draft-ietf-foo-bar"], str(isolated_home / "dest"), Verbosity.STATUS,
    )
    assert out == []
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    text = captured.out + captured.err
    assert "unavailable" in text
    assert "doesn't know" not in text


class _StatusResp:
    def __init__(self, status: int) -> None:
        self.status_code = status


def test_validate_list_names_drops_only_on_404(
    isolated_home: Path, monkeypatch: object,
) -> None:
    from ietf_llm.gather.sources import mbox
    from ietf_llm.log import Verbosity

    def fake_get(url: str, **_kwargs: object) -> _StatusResp:
        # Simulate mailarchive: `httpbis` exists (200); `ghost` is a real 404.
        return _StatusResp(200 if "/arch/browse/httpbis/" in url else 404)

    monkeypatch.setattr(  # type: ignore[attr-defined]
        "ietf_llm.gather.sources.mbox.governed_get", fake_get,
    )
    valid = mbox.validate_list_names(
        ["httpbis@ietf.org", "ghost@ietf.org"],
        verbose=Verbosity.QUIET,
    )
    assert valid == ["httpbis@ietf.org"]


def test_validate_list_names_keeps_on_transient_failure(
    isolated_home: Path, monkeypatch: object,
) -> None:
    # Regression: a network blip (RequestException) must NOT drop a list the
    # user explicitly passed — only a definitive 404 does.
    from ietf_llm.gather.sources import mbox
    from ietf_llm.log import Verbosity

    def boom(url: str, **_kwargs: object) -> object:
        raise requests.ConnectionError("network down")

    monkeypatch.setattr(  # type: ignore[attr-defined]
        "ietf_llm.gather.sources.mbox.governed_get", boom,
    )
    valid = mbox.validate_list_names(["foo@ietf.org"], verbose=Verbosity.QUIET)
    assert valid == ["foo@ietf.org"]


def test_draft_and_mailing_list_union_across_runs(isolated_home: Path) -> None:
    # First call adds one draft; second call adds another. Both persist.
    for value in ("draft-foo-bar", "draft-baz-qux"):
        args = argparse.Namespace(
            draft=[value],
            mailing_list=None,
            github=None, github_label=None, exclude_github_label=None,
            months=12, summarize=False, summarize_model=None,
            no_embed=False, embed_model=None,
        )
        merged = config.merge(
            vars(args), wg="wg", scope="gather",
            scalars=("months", "summarize", "summarize_model", "no_embed", "embed_model"),
            lists=(
                "github", "github_label", "exclude_github_label",
                "draft", "mailing_list",
            ),
            defaults={"months": 12, "summarize": False, "no_embed": False},
        )
    # Final state has both.
    assert set(merged["draft"]) == {"draft-foo-bar", "draft-baz-qux"}


# --- normalize_repo_short -------------------------------------------------


def test_normalize_repo_short_passthrough_owner_repo() -> None:
    # An owner that starts with "http" must NOT be mistaken for a URL.
    assert normalize_repo_short("httpwg/drafts") == "httpwg/drafts"


def test_normalize_repo_short_strips_github_url() -> None:
    assert normalize_repo_short("https://github.com/httpwg/drafts") == "httpwg/drafts"


def test_normalize_repo_short_strips_trailing_slash_and_git() -> None:
    assert normalize_repo_short("https://github.com/httpwg/drafts/") == "httpwg/drafts"
    assert normalize_repo_short("httpwg/drafts.git") == "httpwg/drafts"


# --- validate_github_repos ------------------------------------------------


class _Resp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code

    def close(self) -> None:
        pass


def test_validate_github_repos_keeps_real_drops_missing(
    monkeypatch: object,
) -> None:
    # 200 for the real repo, 404 for the typo'd one.
    def fake_get(url: str, **_kwargs: object) -> _Resp:
        return _Resp(200 if "httpwg/drafts" in url else 404)

    monkeypatch.setattr(github, "governed_get", fake_get)  # type: ignore[attr-defined]
    valid = validate_github_repos(
        ["httpwg/drafts", "httpwg/typodrafts"], verbose=Verbosity.QUIET,
    )
    assert valid == ["httpwg/drafts"]


def test_validate_github_repos_drops_non_owner_repo(monkeypatch: object) -> None:
    # A value with no "owner/repo" shape is dropped without a network call.
    def boom(*_a: object, **_k: object) -> object:
        raise AssertionError("should not probe a malformed value")

    monkeypatch.setattr(github, "governed_get", boom)  # type: ignore[attr-defined]
    assert validate_github_repos(["just-a-name"], verbose=Verbosity.QUIET) == []


def test_validate_github_repos_drops_path_and_query_values(
    monkeypatch: object,
) -> None:
    # Traversal, query and extra-slash values would reach other api.github.com
    # paths with the token attached; they are dropped without a request.
    def boom(*_a: object, **_k: object) -> object:
        raise AssertionError("should not probe a malformed value")

    monkeypatch.setattr(github, "governed_get", boom)  # type: ignore[attr-defined]
    bad = [
        "x/../../user",
        "a/b/../../../orgs/private-org/members?x=",
        "owner/repo?x=1",
        "owner/repo#frag",
        "owner/repo/extra",
    ]
    assert validate_github_repos(bad, verbose=Verbosity.QUIET) == []


def test_validate_github_repos_keeps_on_network_error(monkeypatch: object) -> None:
    # An ambiguous failure (rate limit, outage) must keep the value rather
    # than discard working config.
    def fake_get(*_a: object, **_k: object) -> object:
        raise requests.RequestException("boom")

    monkeypatch.setattr(github, "governed_get", fake_get)  # type: ignore[attr-defined]
    assert validate_github_repos(["httpwg/drafts"], verbose=Verbosity.QUIET) == [
        "httpwg/drafts"
    ]


def test_download_github_issues_owner_starting_with_http(
    monkeypatch: object, tmp_path: Path,
) -> None:
    # Regression: an 'owner/repo' whose owner starts with "http"
    # (e.g. httpwg) must be treated as a short name, not a raw URL.
    seen: list = []

    def fake_get(url: str, **_kwargs: object) -> _Resp:
        seen.append(url)
        return _Resp(404)  # no gh-pages archive; falls through to the API

    monkeypatch.setattr(github, "governed_get", fake_get)  # type: ignore[attr-defined]
    monkeypatch.setattr(  # type: ignore[attr-defined]
        github, "_fetch_all_issues", lambda *a, **k: [],
    )
    dest = tmp_path / "drafts.json"
    ok = github.download_github_issues(
        "httpwg/drafts", str(dest), verbose=Verbosity.QUIET,
    )
    assert ok
    # The bug sent the bare 'httpwg/drafts' to requests.get; the fix resolves
    # it to the gh-pages archive URL instead.
    assert seen == ["https://httpwg.github.io/drafts/archive.json"]


class _JsonResp:
    def __init__(self, data: object) -> None:
        self.status_code = 200
        self._data = data

    def json(self) -> object:
        return self._data


def test_fetch_issue_comments_paginates(monkeypatch: object) -> None:
    # Regression: GitHub returns issue comments 30-at-a-time (we request 100);
    # without paging, an issue with >100 comments silently lost the rest —
    # including the closing comment used as the resolution downstream.
    pages = {
        1: [
            {"user": {"login": f"u{i}"}, "created_at": "t", "body": f"c{i}"}
            for i in range(100)
        ],
        2: [{"user": {"login": "closer"}, "created_at": "t", "body": "final"}],
    }
    seen_pages: list = []

    def fake_get(url: str, **kwargs: object) -> _JsonResp:
        page = kwargs["params"]["page"]  # type: ignore[index]
        seen_pages.append(page)
        return _JsonResp(pages.get(page, []))

    monkeypatch.setattr(github, "governed_get", fake_get)  # type: ignore[attr-defined]
    out = github._fetch_issue_comments(
        "https://api.github.com/repos/o/r/issues/1/comments", {}
    )
    assert len(out) == 101
    assert out[-1]["author"] == "closer"
    # Stopped after the short second page; did not request a third.
    assert seen_pages == [1, 2]
