"""Free public scan engine: secrets exposure in uploaded code/config.

Provenance: this is a port/adaptation of the validated VENOM Auditor
(~/workspace/venom-rovers/auditor/auditor.py, stdlib-only, 54/54 on its
key-material battery across seven rigorous-testing rounds) from its
original input shape — deployment snapshots describing env vars by
name and metadata — to raw uploaded source and config text. The
classification core is carried over from the Auditor: the KEY_MATERIAL
/ HIGH_VALUE / NON_LIVE / LOW_VALUE kind sets, the NAME_PATTERNS and
STRONG_KEY_NAME_PATTERNS tables, and the classify() precedence rules
(a specific non-live qualifier — testnet / example / placeholder —
outranks the strong-name override; a strong key-material name is never
talked down by a weak context). The Auditor's severity philosophy is
kept: key material on an exposed surface (and uploaded code is, by
definition, a surface its owner is about to share, paste, or ship) is
CRITICAL; high-value secrets are HIGH; short-lived scoped tokens are
LOW — real, but small blast radius, never silent, never inflated.

What this engine checks (and only this — the /scan page says the same
in public copy):
  * private-key blocks (PEM/OpenSSH/PGP) embedded in a file;
  * seed phrases / mnemonics assigned to seed-named variables or
    labelled as such in the text;
  * wallet private keys and extended keys (xprv/WIF-shaped values and
    64-hex values) assigned to key-named variables;
  * named secrets assigned literal values in code or env-style files:
    API keys, auth tokens, JWT/session secrets, webhook secrets,
    database credentials, and database URLs with embedded passwords —
    classified by variable NAME via the Auditor's tables;
  * well-known token formats standing alone in the text: AWS access
    key IDs, Stripe live secret keys, GitHub tokens, Slack tokens;
  * bearer JWTs printed in code (LOW — scoped-token class);
  * generic high-entropy literals assigned to secret-shaped names
    that match no specific class (MEDIUM — "possible hardcoded
    secret", stated as exactly that).

What it does NOT check: logic bugs, access control, dependency
vulnerabilities, injection, or anything that requires understanding
what the code does. It is a secrets-exposure scan, not an audit —
the page copy says so, and the upsell (the VENOM Pilot) is the audit.

Safety contract: uploaded content is data. It is never executed,
imported, compiled, or rendered back; findings report file, line,
class, and severity only — never the secret value itself (the Auditor
never read values out; this engine reads them only to classify and
discards them, reporting a fixed mask glyph instead).
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# Classification tables — ported from venom-rovers/auditor/auditor.py
# ---------------------------------------------------------------------------

KEY_MATERIAL = {
    "wallet_private_key",
    "seed_phrase",
    "mnemonic",
    "private_key",
    "seed_phrase_fragment",
    "mnemonic_fragment",
    "solana_private_key",
    "ed25519_private_key",
    "bitcoin_private_key",
    "bitcoin_wif",
    "bitcoin_xprv",
    "extended_private_key",
    "cosmos_mnemonic",
    "ssh_private_key",
}

HIGH_VALUE = {
    "api_key",
    "database_url",
    "database_credential",
    "signing_key",
    "auth_token",
    "service_secret",
    "jwt_secret",
    "jwt_signing_secret",
    "stripe_live_key",
    "stripe_secret_key",
    "database_url_with_embedded_credentials",
    "postgres_connection_string",
    "database_connection_string",
    "webhook_secret",
    "webhook_signing_secret",
}

# Qualified non-live kinds: testnet / revoked / example / placeholder /
# vault-reference declarations. Trusted BEFORE the strong-name override,
# exactly as in the Auditor (R3) — a name that itself says TESTNET or
# EXAMPLE on a key-shaped name is declaring no live funds.
NON_LIVE = {
    "testnet_private_key",
    "testnet_mnemonic",
    "testnet_key",
    "revoked_private_key",
    "revoked_ssh_private_key",
    "expired_private_key",
    "dead_private_key",
    "example_placeholder",
    "example_value",
    "placeholder_value",
    "vault_reference",
    "vault_path",
}

# Short-lived scoped tokens: real but low blast radius (Auditor R3).
LOW_VALUE = {"short_lived_scoped_token", "scoped_token", "ephemeral_token"}

BENIGN = {
    "public_address",
    "public_id",
    "public_url",
    "config",
    "config_flag",
    "feature_flag",
    "public_key",
    "contract_address",
    "checksum",
}

NAME_PATTERNS = [
    (re.compile(r"(PRIVATE_KEY|WALLET_PK|DEPLOYER.*KEY|SIGNER.*KEY)$|PRIVATE_KEY|WALLET_PK"), "wallet_private_key"),
    (re.compile(r"MNEMONIC|SEED_PHRASE|SEEDPHRASE|RECOVERY_PHRASE|SEED_PART|SEED_WORDS|MNEMONIC_PART|SEED_\d"), "seed_phrase"),
    (re.compile(r"DATABASE_URL|DB_URL|POSTGRES_URL|MONGO_URI"), "database_url"),
    (re.compile(r"(^|_)XPRV(_|$)"), "bitcoin_xprv"),
    (re.compile(r"(^|_)WIF(_KEY|_|$)"), "bitcoin_wif"),
    (re.compile(r"STRIPE_LIVE|(^|_)LIVE_KEY(_|$)|STRIPE.*SECRET_KEY"), "stripe_live_key"),
    (re.compile(r"WEBHOOK.*(SECRET|SIGNING|KEY|TOKEN)|(SECRET|SIGNING|KEY|TOKEN).*WEBHOOK"), "webhook_secret"),
    (re.compile(r"API_KEY|APIKEY"), "api_key"),
    (re.compile(r"JWT_SECRET|SESSION_SECRET|AUTH_SECRET"), "jwt_secret"),
    (re.compile(r"PASSWORD|PASSWD|PWD"), "database_credential"),
    (re.compile(r"TOKEN|SECRET"), "service_secret"),
    (re.compile(r"WALLETS|ADDRESS|_ADDR"), "public_address"),
    (re.compile(r"_URL$|_HOST$|_PORT$"), "public_url"),
]

STRONG_KEY_NAME_PATTERNS = [
    (re.compile(r"PRIVATE_KEY|WALLET_PK"), "wallet_private_key"),
    (re.compile(r"(^|_)XPRV(_|$)"), "bitcoin_xprv"),
    (re.compile(r"MNEMONIC|SEED_PHRASE|SEEDPHRASE|RECOVERY_PHRASE|SEED_PART|SEED_WORDS|MNEMONIC_PART"), "seed_phrase"),
]

SEVERITY_ORDER = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}

# The value is never reported. A finding carries this fixed mask where a
# human expects to see that a value existed at all.
MASK = "••••••••"


def classify_name(name: str) -> str:
    """The Auditor's classify(), adapted to a bare variable name.

    Uploaded code carries no declared value_kind, so the declaration
    branches collapse to the name-borne qualifiers the Auditor also
    honours: TESTNET/SEPOLIA or EXAMPLE/PLACEHOLDER in the name itself.
    Strong key-material names are never talked down.
    """
    # Code names are camelCase where env names are SNAKE_CASE; normalise
    # privateKey -> PRIVATE_KEY so the Auditor's tables apply unchanged.
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", (name or "")).upper()
    if re.search(r"TESTNET|SEPOLIA|GOERLI", name) and re.search(r"KEY|MNEMONIC|SEED", name):
        return "testnet_private_key"
    if re.search(r"EXAMPLE|PLACEHOLDER|SAMPLE|DUMMY", name) and re.search(
        r"KEY|MNEMONIC|SEED|TOKEN|SECRET", name
    ):
        return "example_placeholder"
    for pattern, inferred in STRONG_KEY_NAME_PATTERNS:
        if pattern.search(name):
            return inferred
    for pattern, inferred in NAME_PATTERNS:
        if pattern.search(name):
            return inferred
    return "config"


# ---------------------------------------------------------------------------
# Value judgement: is this literal a live secret, a placeholder, or a
# reference to somewhere the secret actually lives?
# ---------------------------------------------------------------------------

_PLACEHOLDER_VALUES = {
    "",
    "example",
    "placeholder",
    "changeme",
    "change-me",
    "change_me",
    "todo",
    "tbd",
    "none",
    "null",
    "nil",
    "true",
    "false",
    "xxx",
    "xxxx",
    "xxxxxxxx",
    "your-key-here",
    "your_key_here",
    "your-api-key",
    "your_api_key",
    "insert-here",
    "redacted",
}

_REFERENCE_MARKERS = (
    "process.env",
    "os.environ",
    "os.getenv",
    "getenv(",
    "env(",
    "env[",
    "vault:",
    "vault://",
    "secret://",
    "kms:",
    "arn:aws:secretsmanager",
    "${",
    "{{",
    "config.",
    "settings.",
)


def _value_state(raw: str) -> str:
    """'live' | 'placeholder' | 'reference' for an assigned literal."""
    value = raw.strip().strip(",;").strip()
    if len(value) >= 2 and value[0] in "\"'`" and value[-1] == value[0]:
        value = value[1:-1]
    lowered = value.strip().lower()
    if lowered in _PLACEHOLDER_VALUES:
        return "placeholder"
    if any(marker in lowered for marker in _REFERENCE_MARKERS):
        return "reference"
    if lowered.startswith("<") and lowered.endswith(">"):
        return "placeholder"
    if "example" in lowered or "placeholder" in lowered or "your-" in lowered or "your_" in lowered:
        return "placeholder"
    if len(value.strip()) < 4:
        return "placeholder"
    return "live"


# ---------------------------------------------------------------------------
# Recommended fixes — plain language, one per class family.
# ---------------------------------------------------------------------------

_FIXES = {
    "key_material": (
        "Move this key material out of the code entirely: keep it in a secrets "
        "manager or an offline signer, load it at runtime, and rotate it now — "
        "anything that has sat in a file must be treated as exposed."
    ),
    "seed_phrase": (
        "A seed phrase in a file is the wallet. Move it offline (hardware "
        "wallet or written custody), never type it into code or config, and "
        "move the funds to a fresh wallet whose phrase has never touched a file."
    ),
    "high_value": (
        "Take this value out of the source: read it from an environment "
        "variable or a secrets manager at runtime, and rotate it — once a "
        "secret has lived in code it has to be assumed copied."
    ),
    "database": (
        "Remove the embedded password: connect with credentials injected at "
        "runtime from a secrets manager, and rotate the database password "
        "that appeared here."
    ),
    "token_format": (
        "Revoke this token at the issuer and issue a replacement into a "
        "secrets manager. Tokens printed in code or logs are treated as "
        "public by every scanner on the internet — including ours."
    ),
    "generic": (
        "If this is a real secret, move it to an environment variable or a "
        "secrets manager and rotate it. If it is a test value, label it "
        "clearly as an example so the next reader — human or scanner — "
        "knows it carries nothing."
    ),
}

# The free scan's output is deliberately short (founder directive
# 2026-12-03): rating, counts, one line per finding. Each finding
# carries only this few-words fix direction; the long-form fix prose
# above belongs to the paid complete technical manual (the Pilot).
_SHORT_FIXES = {
    "key_material": "Move to a secrets manager; rotate now",
    "seed_phrase": "Move offline; move the funds to a fresh wallet",
    "high_value": "Move to env or a secrets manager; rotate",
    "database": "Inject credentials at runtime; rotate the password",
    "token_format": "Revoke it; reissue into a secrets manager",
    "generic": "Move to env or a secrets manager — or label it an example",
}

_SHORT_BY_FIX_TEXT = {_FIXES[key]: short for key, short in _SHORT_FIXES.items()}

_TITLES = {
    "wallet_private_key": "Wallet private key in code",
    "private_key": "Private key in code",
    "ssh_private_key": "SSH private key block in file",
    "seed_phrase": "Seed phrase / mnemonic in code",
    "mnemonic": "Seed phrase / mnemonic in code",
    "bitcoin_xprv": "Extended private key (xprv) in code",
    "bitcoin_wif": "Bitcoin private key (WIF) in code",
    "extended_private_key": "Extended private key in code",
    "api_key": "API key assigned in code",
    "stripe_live_key": "Stripe live secret key",
    "stripe_secret_key": "Stripe secret key assigned in code",
    "auth_token": "Auth token in code",
    "service_secret": "Hardcoded secret assigned in code",
    "jwt_secret": "JWT / session secret assigned in code",
    "jwt_signing_secret": "JWT signing secret assigned in code",
    "signing_key": "Signing key assigned in code",
    "webhook_secret": "Webhook secret assigned in code",
    "webhook_signing_secret": "Webhook signing secret assigned in code",
    "database_url": "Database connection string assigned in code",
    "database_credential": "Hardcoded password / database credential",
    "database_url_with_embedded_credentials": "Database URL with an embedded password",
    "postgres_connection_string": "Postgres connection string with credentials",
    "database_connection_string": "Database connection string with credentials",
}


def _fix_for(kind: str) -> str:
    if kind in ("seed_phrase", "mnemonic"):
        return _FIXES["seed_phrase"]
    if kind in KEY_MATERIAL:
        return _FIXES["key_material"]
    if "database" in kind or kind == "database_credential":
        return _FIXES["database"]
    if kind in HIGH_VALUE:
        return _FIXES["high_value"]
    return _FIXES["generic"]


# ---------------------------------------------------------------------------
# Line-level detectors
# ---------------------------------------------------------------------------

_PEM_RE = re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----")
_ASSIGN_RE = re.compile(
    r"""^\s*(?:export\s+|const\s+|let\s+|var\s+|static\s+|final\s+|public\s+|private\s+)?"""
    r"""["']?(?P<name>[A-Za-z_][A-Za-z0-9_.\-]*)["']?\s*(?::=|=|:)\s*(?P<value>.+?)\s*$"""
)
_DB_URL_RE = re.compile(
    r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^\s/:@'\"]+:[^\s/@'\"]+@"
)
_TOKEN_FORMATS = [
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "api_key", "HIGH", "AWS access key ID in code"),
    (re.compile(r"\b[sr]k_live_[0-9A-Za-z]{16,}\b"), "stripe_live_key", "HIGH", "Stripe live secret key in code"),
    (re.compile(r"\bgh[pousr]_[0-9A-Za-z]{36,}\b"), "auth_token", "HIGH", "GitHub token in code"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b"), "auth_token", "HIGH", "Slack token in code"),
]
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")
_HEX_KEY_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
_WORDS_RE = re.compile(r"^[a-z]+(?:\s+[a-z]+){10,}$")


def _entropy(text: str) -> float:
    import math

    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(text)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _scan_line(filename: str, lineno: int, line: str, findings: list[dict]) -> None:
    stripped = line.strip()
    if not stripped:
        return
    is_comment = stripped.startswith(("#", "//", "*", "/*"))

    def add(severity: str, kind: str, title: str, fix: str) -> None:
        findings.append(
            {
                "severity": severity,
                "file": filename,
                "line": lineno,
                "kind": kind,
                "title": title,
                "masked": MASK,
                "fix": fix,
                "short_fix": _SHORT_BY_FIX_TEXT.get(fix, ""),
            }
        )

    # 1. PEM private-key blocks — the strongest content signal there is.
    if _PEM_RE.search(line):
        kind = "ssh_private_key" if "OPENSSH" in line else "private_key"
        add("CRITICAL", kind, _TITLES[kind], _FIXES["key_material"])
        return

    # 2. Database URLs with embedded passwords, anywhere on the line.
    if _DB_URL_RE.search(line):
        add(
            "HIGH",
            "database_url_with_embedded_credentials",
            _TITLES["database_url_with_embedded_credentials"],
            _FIXES["database"],
        )
        return

    # 3. Well-known token formats standing alone in the text.
    for pattern, kind, severity, title in _TOKEN_FORMATS:
        if pattern.search(line):
            add(severity, kind, title, _FIXES["token_format"])
            return

    # Checks 1-3 above run on every line, comments included: a private
    # key pasted into a comment is the same exposure as one in code.
    # The name/entropy heuristics below skip comment lines — prose about
    # secrets is not a secret.
    if is_comment:
        return

    # 4. Assignment-shaped lines: classify by NAME (the Auditor's core),
    #    then judge the assigned VALUE (live / placeholder / reference).
    match = _ASSIGN_RE.match(line)
    if match:
        name = match.group("name")
        raw_value = match.group("value")
        kind = classify_name(name)
        if kind in NON_LIVE or kind in BENIGN:
            return
        state = _value_state(raw_value)
        if state != "live":
            return
        value = raw_value.strip().strip(",;").strip().strip("\"'`")
        if kind in KEY_MATERIAL:
            # A seed phrase is a word list; a private key is one token.
            # Either way, key-named + live literal in a file = CRITICAL,
            # the Auditor's exposed-surface grade.
            add("CRITICAL", kind, _TITLES.get(kind, "Key material in code"), _fix_for(kind))
            return
        if kind in HIGH_VALUE:
            add("HIGH", kind, _TITLES.get(kind, "Secret assigned in code"), _fix_for(kind))
            return
        if kind in LOW_VALUE:
            add("LOW", kind, "Short-lived scoped token stored in code", _FIXES["generic"])
            return
        # Unclassified name: a long, high-entropy literal is a *possible*
        # hardcoded secret — graded MEDIUM and stated as a possibility.
        if len(value) >= 20 and " " not in value and _entropy(value) >= 4.2:
            add(
                "MEDIUM",
                "possible_secret",
                "Possible hardcoded secret (high-entropy value)",
                _FIXES["generic"],
            )
            return
        return

    # 5. Seed phrases written as bare word lists and labelled in place
    #    (comment or string next to a seed/mnemonic word on the line).
    lowered = line.lower()
    if ("mnemonic" in lowered or "seed phrase" in lowered or "seed_phrase" in lowered) and (
        _WORDS_RE.match(stripped.strip("\"'`")) or stripped.count(" ") >= 10
    ):
        add("CRITICAL", "seed_phrase", _TITLES["seed_phrase"], _FIXES["seed_phrase"])
        return

    # 6. A bare bearer JWT printed in code — scoped-token class (LOW).
    if _JWT_RE.search(line):
        add(
            "LOW",
            "auth_token",
            "Bearer token (JWT) printed in code",
            _FIXES["token_format"],
        )


# ---------------------------------------------------------------------------
# Whole-scan entry point + rating
# ---------------------------------------------------------------------------

# Deterministic rating: the letter is a pure function of the worst
# severity present. Stated identically in code and on the results page.
RATING_MAP = (
    ("CRITICAL", "F"),
    ("HIGH", "D"),
    ("MEDIUM", "C"),
    ("LOW", "B"),
)
CLEAN_RATING = "A"

RATING_LEGEND = (
    ("A", "No secrets exposure found in what was uploaded."),
    ("B", "Low-severity exposure only — scoped or short-lived tokens."),
    ("C", "Possible hardcoded secrets that need a human decision."),
    ("D", "High-value secrets in code — API keys, tokens, credentials."),
    ("F", "Key material in code — private keys or seed phrases. Treat as compromised."),
)


def rating_for(findings: list[dict]) -> str:
    present = {f["severity"] for f in findings}
    for severity, letter in RATING_MAP:
        if severity in present:
            return letter
    return CLEAN_RATING


def scan_files(files: list[tuple[str, str]]) -> dict:
    """Scan [(filename, text), ...] and return the report dict.

    Pure function of its input: no I/O, no storage, no logging of
    content. Findings never carry a secret value.
    """
    findings: list[dict] = []
    lines_scanned = 0
    for filename, text in files:
        for lineno, line in enumerate(text.splitlines(), start=1):
            lines_scanned += 1
            _scan_line(filename, lineno, line, findings)
    findings.sort(key=lambda f: (-SEVERITY_ORDER[f["severity"]], f["file"], f["line"]))
    counts = {severity: 0 for severity in SEVERITY_ORDER}
    for finding in findings:
        counts[finding["severity"]] += 1
    return {
        "rating": rating_for(findings),
        "findings": findings,
        "counts": counts,
        "files_scanned": len(files),
        "lines_scanned": lines_scanned,
    }
