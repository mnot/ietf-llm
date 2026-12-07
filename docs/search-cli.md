# Search from the command line

**For:** anyone who wants ranked excerpts from a gathered corpus on stdout, with no MCP client.
**You end up with:** `ietf-llm-search` returning hits you can read or pipe.

1. Install and [gather a corpus](gathering.md). `ietf-llm-search` needs the same embedding backend the
   corpus was indexed with, so either install `ietf-llm[local-embeddings]` or set a
   [remote endpoint](embeddings.md).

2. Search.

   ```bash
   ietf-llm-search httpbis "skepticism about cookie partitioning" -k 8
   ```

Each hit shows its score, source file, line range, title and a snippet. With no match it prints
`(no results)` to stderr and exits non-zero.

`--format tsv` gives one tab-separated row per hit. `--file '%threads/%'` limits the search to
files matching a SQL `LIKE` pattern (mailing-list threads here; `%issues/%` is GitHub issues and
`%drafts/%` is drafts), and `--since` and `--until` take ISO dates. [Reference](reference.md#ietf-llm-search)
lists every option.

## Next steps

- [Gathering](gathering.md) to add corpora.
- [Quick start](stdio.md) to query them from an MCP client.
