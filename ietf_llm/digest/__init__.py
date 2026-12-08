"""Read the digest files a gather wrote.

  query.py     -- filter and render the `_*.md` digest tables
  overview.py  -- the `overview` tool's structured summary

The generators that write those files run at gather time and live in
`ietf_llm.gather.digest`; nothing here imports `ietf_llm.gather`.
"""
