# AUD-01: Evidence Bundle Export

SKU: AUD-01 Agent Forensic Audit. Tool: evidence_bundle.py, in this
folder.

Status: delivery standard. METHODOLOGY.md sections 4 and 8 use this
standard. Appendix A of REPORT-TEMPLATE.md also uses this standard.
Version 1.0, 2026-12-06.

## Purpose

An AUD-01 report cites exhibits. The evidence bundle is the sealed
copy of those exhibits. The bundle manifest lets the client verify
that nothing changed after delivery. Every report ships with one
bundle.

## Bundle layout

The bundle is one folder named for the engagement ID. The folder
holds manifest.json at the top level. The folder holds an artifacts
folder with one file per exhibit. Exhibit files carry the exhibit ID
as a filename prefix, such as EX-001-audit-trail.jsonl. The folder can
also hold a report folder with the delivered report file.

Exhibit IDs are assigned in collection order. IDs are never reused
inside one engagement. The report cites exhibits by ID. The manifest
maps each ID to its file and hash.

## Manifest schema

The manifest is one JSON object with these fields.

1. schema_version (string). The value is "1.0" for this standard.
2. engagement_id (string). The value matches the report header.
3. sku (string). The value is "AUD-01".
4. created_at (string). The value is the ISO 8601 UTC timestamp of
   bundle creation.
5. created_by (string). The value names the individual who built the
   bundle.
6. client (string). The value is the client name from the report
   header.
7. agent_identifier (string). The value is the agent ID from the
   report header.
8. scope_window (object). The object holds a start field and an end
   field. Each field is an ISO 8601 timestamp.
9. artifacts (array). The array holds one entry per exhibit.
10. chain_of_custody (array). The array holds one entry per handling
    event.
11. redaction_log (array). The array holds one entry per redaction.
12. bundle_hash (string). The value is the SHA-256 described below.

Each artifacts entry holds these fields.

1. exhibit_id (string). The value is an "EX-001" style ID cited by
   the report.
2. path (string). The value is the path inside the bundle, under
   artifacts or report.
3. source_name (string). The value is the original filename at
   collection.
4. sha256 (string). The value is the SHA-256 of the file bytes.
5. size_bytes (integer). The value is the file size in bytes.
6. collected_at (string). The value is the ISO 8601 UTC timestamp of
   collection.
7. collected_by (string). The value names the individual who
   collected the exhibit.
8. description (string). The value is one line on what the exhibit
   shows.

Each chain_of_custody entry holds these fields.

1. timestamp (string). The value is an ISO 8601 UTC timestamp.
2. actor (string). The value names an individual.
3. action (string). The value is one of collected, copied, redacted,
   bundled, verified, or delivered.
4. detail (string). The value states what changed hands or changed
   state.

Each redaction_log entry holds these fields.

1. exhibit_id (string). The value names the exhibit that was
   redacted.
2. location (string). The value names the page, line, or field that
   was redacted.
3. reason (string). The value is one of secret, third party data, or
   out of scope.
4. applied_by (string). The value names the individual who applied
   the redaction.
5. timestamp (string). The value is an ISO 8601 UTC timestamp.

A redacted exhibit is hashed after redaction. The redaction log
records that the delivered bytes differ from the collected bytes. The
log also records why.

## Bundle hash

The bundle hash covers the artifact list. The hash input is one line
per artifact, in exhibit ID order. Each line holds the exhibit ID, a
colon, and the artifact SHA-256, and each line ends with a newline.
The bundle hash is the SHA-256 of that full text.

The report header carries this hash. The delivery receipt also
carries this hash. Any change to any artifact changes the hash.

## Build and verify

Build a bundle from an engagement folder. The engagement folder holds
one file per exhibit. The folder can also hold two sidecar files.
The redactions.json file holds redaction_log entries. The
custody.json file holds extra chain_of_custody entries.

Run the build with the engagement ID, client, and agent as flags.
The script help lists every required flag.

    python3 evidence_bundle.py build --engagement-dir DIR --out DIR

Verify a delivered bundle before citing it. Verify also runs on
receipt.

    python3 evidence_bundle.py verify --bundle DIR

Verify recomputes every artifact hash. Verify also recomputes the
bundle hash. Those self-consistency checks are only the first layer:
the script exits 0 only when the external anchor check below also
passes.

## External anchor (W-243 fix, L-16 section 2.2 adapted to a bundle)

Self-consistency alone is not verification. A bundle holder can
delete an exhibit and its manifest entry, or replace an exhibit's
bytes, recompute every hash in the manifest, and produce a bundle
that is perfectly consistent with a manifest they rewrote. The
anchor closes that hole.

At build time the script computes a commitment and writes an anchor
record OUTSIDE the bundle directory. By default the record is the
file <bundle>.anchor.json next to the bundle folder; --anchor or
--anchors-dir can place it elsewhere, but never inside the bundle —
the script refuses an anchor path inside the bundle directory. The
delivery process must record the anchor (or at least its commitment)
separately from the bundle itself, for example on the delivery
receipt or in a separate message, so the bundle holder alone does
not hold the only copy.

The commitment is the SHA-256 of a canonical JSON encoding of:

1. the bundle identifier (engagement_id);
2. the exhibit count;
3. the bundle hash;
4. the head exhibit hash (the SHA-256 of the last exhibit in
   exhibit-ID order);
5. the previous anchor's commitment, when bundles are chained with
   --previous-anchor (empty otherwise), so a missing link in a chain
   of bundles is visible; and
6. the UTC time the commitment was computed.

The anchor record holds those fields plus the commitment itself. No
exhibit content is included in or derivable from the commitment —
only hashes, counts, and identifiers.

Verify loads the anchor record and recomputes the commitment from
the bundle as presented. Verify FAILS CLOSED — it reports VERIFY
FAILED and exits nonzero — when the anchor is missing, unreadable,
malformed, or mismatched in any field, including when an exhibit was
deleted or replaced and the manifest was rewritten to match. An
anchor copy placed inside the bundle directory is never trusted as a
substitute for the external record.

What anchoring does NOT prove (L-16 section 2.2, item 5): it does
not prove an exhibit was true when it was written or collected, it
does not prove that nothing was omitted before the bundle was
anchored, and it does not prove who authored an exhibit. It proves
only that the bundle existed in this exact form at the anchor time
and has not changed since. Changes made before the first anchor is
recorded are outside what anchoring can detect, so bundles are
anchored at delivery time, before or with delivery.
