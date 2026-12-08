# Checking a quote against the text

Read this at Step 8 of `SKILL.md`, when checking what a finding rests on, and again at Step 11
while writing the case. Each check below is separate.

## Checking the passage is present

A wrapped quote will not match a raw grep -- the text is there, the newline is not in your quote.
Flatten first:

```
tr -s ' \n\f' ' ' < FILE | grep -o -F 'the quoted passage'
```

Use it as written rather than improvising something that also strips page headers and footers.

Watch for these failures in the recipe:

- **Double spacing.** `-s` squeezes runs, so the two spaces after a full stop collapse to one. A
  quote copied verbatim from a double-spaced source then fails -- squeeze the quote the same way.
- **A hyphenated compound wrapped at the hyphen.** `non-empty` flattens to `non- empty`. Where the
  term under review is itself hyphenated -- a field name, usually -- every wrapped quote of it
  fails. Expect that before doubting the return.
- **A quote spanning a page boundary.** Most of the bundled reference texts carry page furniture, as
  does every paginated draft. Quote within a paragraph.
- **A line prefix** -- an ASCII table's cell delimiters, the `|` of an indented note block -- which
  survives the flatten inline. Locate that content by line range instead.

Re-check by hand before doubting a return: a failed match here reads as a fabricated quote, and
usually is not.

Where a case quotes more than one document -- the draft and an RFC it extends, say -- check each
quote against the right file, not just against some file on disk. Both are present, so a match
proves the string exists somewhere and not that you attributed it correctly.

## Checking the section number

Prefer using `get_rfc_section` to verify that the quoted text is in the identified RFC section.

If that is not available, bound the section by its heading (`grep -n '^4\.1\.'`), then locate the
quote inside that range by four to six words taken from the middle of a line.

## Checking what the quote covers

Where the quote turns on *if*, *unless*, *prior to*, *where*, or an enumeration, read the sentence
and the one either side of it, and write down what the quote excludes before building on it. Carry
the excluded cases into the finding's basis.

Requirements matter as much as disclaimers: *a server that has received X MUST Y* is not *servers
MUST Y*.

Pay particular attention to the target of requirements: *a proxy MUST N* does not apply to gateways.

Then test the claim against the exclusion. A claim covering an excluded case is wrong rather than
merely broad: narrow it to what the quote carries, or drop it.

Read each quote for what it concedes, not only for what it supports. A quote fetched to establish
one thing routinely settles another, and a finding whose own evidence answers it is the cheapest
kind to catch.
