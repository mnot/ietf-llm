# Nits by hand

Read from `nits.md` where idnits 3.x is not installed. Each section names its source; open the source
where a nit turns on the exact rule.

`authors.ietf.org` pages are the IETF's author guidance, which replaced the I-D Guidelines:
<https://authors.ietf.org/en/required-content>, and likewise `naming-your-internet-draft`,
`submitting-your-internet-draft`, `drafting-in-plaintext` and `example-addresses`.

Where the archive has the draft's XML, xml2rfc generated its boilerplate and text layout. On such a
draft, skip the checks marked *plaintext only*.

## Boilerplate

Source: *Required content*, and §6 of the IETF Trust Legal Provisions (TLP) 5.0, at
<https://trustee.ietf.org/documents/trust-legal-provisions/>.

- *Status of This Memo* carries the TLP §6.a submission-compliance statement, the Internet-Draft
  status paragraph, and the expiry statement. *Plaintext only*: the text matches exactly.
- *Copyright Notice* carries the TLP §6.b notice. A §6.c addition that limits modification or
  derivative works is not used on a Standards Track document or on most WG documents.
- On XML, the `ipr` attribute of `<rfc>` selects that text; check its value fits the document.

## Name, revision and dates

Source: *Naming your Internet-Draft* and *Submitting your Internet-Draft*.

- The name starts `draft-`, and uses only lowercase letters, digits and hyphens.
- The second component is `ietf`, `irtf` or `iab` only on a draft that stream has adopted.
- After `draft-`, the name does not imply a status: no "standard", "proposed", "draft",
  "experimental", "historic", "required", "recommended", "elective" or "restricted".
- The revision is two digits, starts at `00` and goes up by one. A draft renamed at adoption starts
  again at `00`.
- The name and revision on the first page match the filename.
- The expiry statement gives 185 days after posting. `draft_status` returns the expiry date.
- The first-page date is the posting date. idnits v3 allows three days either side.

## Required sections

Source: *Required content*; *Drafting in plaintext* for the ordering and numbering.

- Present: Abstract, Status of This Memo, Copyright Notice, Introduction, Security Considerations,
  IANA Considerations, References, Authors' Addresses.
- References split into normative and informative.
- Where the header carries `Obsoletes:` or `Updates:`, the abstract names each RFC listed.
- *Plaintext only*: Abstract, Status of This Memo, Copyright Notice and the Table of Contents are
  unnumbered, and the Table of Contents sits between the Copyright Notice and the Introduction.
- *Plaintext only*: Contributors and Acknowledgments are unnumbered, after the References and any
  appendices.
- *Plaintext only*: no footnotes.

## Citations against the reference list

- Every citation in the body has an entry in the References.
- Every entry in the References is cited in the body.

List the reference anchors, then grep the body for each one, and the body's citations against the
list.

## Reference status

Source: RFC 3967 §3, as updated by RFC 8067 §2, for downrefs.

These need `ietf-llm`. Without it, record them for *Could not obtain*.

- No cited RFC is obsoleted, unless the text needs the older one. `get_rfc_info` gives *Obsoleted by*.
- No cited draft is superseded. `draft_status` gives the current revision, and whether it was
  Replaced or published as an RFC.
- On a Standards Track or BCP document, a normative reference at a lower level than the intended
  status is a downref. `get_rfc_info` gives the level. Check the registry per *References* in
  `nits.md`.

## RFC 8174 boilerplate

Source: RFC 8174 §2.

- Where the draft uses BCP 14 keywords in capitals, its Requirements Language text is the RFC 8174
  §2 form, including NOT RECOMMENDED, and cites both RFC 2119 and RFC 8174.
- Both are in the References.
- Where the draft uses none, it carries no such text.

## Text layout

Source: *Drafting in plaintext*, and RFC 7994 §2 and §4.3. Run on the `.txt`, whether or not there is XML.

- No line runs past column 72; source code stays within column 69. On XML, a wide line is
  artwork or source code, and the finding is against that figure.
- Control characters other than CR, LF and FF are absent. Tabs count.
- Non-ASCII characters appear only where needed, most often in names, per RFC 7997.
- *Plaintext only*: the right margin is ragged, and no word is hyphenated across a line break.

```
tr -d '\r\f' < FILE | LC_ALL=en_US.UTF-8 grep -n -E '^.{73,}'   # past column 72
tr -d '\r\f' < FILE | LC_ALL=C grep -n '[^ -~]'                  # tabs, controls, non-ASCII
```

## Examples and authors

Source: *Example addresses*; RFC 7322 §4.1.1 for authors.

- Example domains, addresses and telephone numbers per *Examples* in `nits.md`.
- No more than five authors or editors on the first page, each with an entry in Authors' Addresses.
