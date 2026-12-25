"""
Sensitive Data Masker — Universal Log Sanitizer for LLM Safety

Masks sensitive data in log messages BEFORE they are sent to external LLMs.
Uses generic data-format patterns (not site-specific rules), so it works
universally across all business lines without per-site configuration.

Masking strategy (ordered by specificity):
  1. Key-value pairs: JSON/log keys like "phone_no", "access_token" → mask values
  2. Standalone data formats: phone numbers, ID cards, emails, IPs, etc.

Design principles:
  - Pattern-based, not field-name-based: detects data shape, not log structure
  - Preserves diagnostic value: keeps first/last chars for correlation
  - Zero configuration: works out-of-the-box for any business line
  - Idempotent: masking already-masked text produces the same result
"""

import json
import re

from logmind.core.logging import get_logger

logger = get_logger(__name__)

REDACTED = "[REDACTED]"
_CREDENTIAL_KEY_RE = re.compile(
    r"(?i)(?:.*(?:password|passwd|pwd|salt|secret|token|apikey|api_key|credential|signature).*"
    r"|sign|session_?id|bearer|jwt|private_?key|authorization|proxy-authorization|cookie|set-cookie)"
)
_QUOTED_VALUE = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
_CREDENTIAL_TEXT_RE = re.compile(
    r"""(?i)(?<![\w.-])["']?([\w.-]{2,64})["']?\s*[:=]\s*("""
    + _QUOTED_VALUE
    + r"|\[REDACTED\]|(?:(?!\s+[\w.-]+\s*[:=])[^,;\r\n}&)\]])+)"
)
_HEADER_RE = re.compile(
    r"(?im)(?<![\w-])(authorization|proxy-authorization|cookie|set-cookie)\s*[:=]\s*"
    r"[^\r\n]+"
)
_BASIC_AUTH_URL_RE = re.compile(r"(?i)(https?://)([^\s/:@]+):([^\s/@]+)@")
_CREDENTIAL_FAST_GATE_RE = re.compile(
    r"(?i)(?:password|passwd|pwd|salt|secret|token|apikey|api_key|credential"
    r"|sign|session|bearer|jwt|private|authorization|cookie)"
)


def _mask_credentials(text: str) -> str:
    if "://" in text and "@" in text:
        text = _BASIC_AUTH_URL_RE.sub(
            lambda m: m.group(1) + REDACTED + ":" + REDACTED + "@",
            text,
        )
    if not _CREDENTIAL_FAST_GATE_RE.search(text):
        return text
    text = _HEADER_RE.sub(lambda m: m.group(1) + ": " + REDACTED, text)

    def replace(match):
        key = match.group(1)
        if _CREDENTIAL_KEY_RE.fullmatch(key):
            return key + "=" + REDACTED
        return match.group(0)

    return _CREDENTIAL_TEXT_RE.sub(replace, text)


# ── Sensitive key names (case-insensitive, used in key-value pair detection) ──
# These are generic field names that commonly appear across systems.
# Derived from real production logs (tong-kernel, interface.security, actionv3).
_SENSITIVE_KEYS = frozenset(
    {
        # Authentication tokens & credentials
        "access_token",
        "accesstoken",
        "refresh_token",
        "refreshtoken",
        "token",
        "auth_token",
        "authtoken",
        "bearer",
        "jwt",
        "session_id",
        "sessionid",
        "session_token",
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "secretkey",
        "app_secret",
        "appsecret",
        "client_secret",
        "clientsecret",
        "password",
        "passwd",
        "pwd",
        "userpwd",
        "user_pwd",
        "loginpwd",
        "login_pwd",
        "oldpwd",
        "newpwd",
        "triencryptpwd",
        "encryptpwd",
        "encrypt_pwd",
        "salt",
        "bisalt",
        "usersalt",
        "passwordsalt",
        "sign",
        "signature",
        "private_key",
        "privatekey",
        # Personal identifiers
        "phone",
        "phone_no",
        "phoneno",
        "phone_number",
        "phonenumber",
        "mobile",
        "mobile_no",
        "mobileno",
        "cellphone",
        "tel",
        "id_card",
        "idcard",
        "id_number",
        "idnumber",
        "identity",
        "email",
        "mail",
        "e_mail",
        # Account / user identifiers
        "account",
        "account_no",
        "accountno",
        "user_id",
        "userid",
        "member_id",
        "memberid",
        "device_id",
        "deviceid",
        "device_token",
        "devicetoken",
        "unique_id",
        "uniqueid",
        "uid",
        "openid",
        "unionid",
        "imei",
        "imsi",
        "mac_address",
        "macaddress",
        # Financial
        "bank_card",
        "bankcard",
        "card_no",
        "cardno",
    }
)


def _mask_value_by_length(value: str) -> str:
    """
    Mask a sensitive value, preserving first/last chars for correlation.

    Strategy based on value length:
      - <= 4 chars: full mask (****)
      - 5-8 chars: keep first 1, last 1
      - 9-16 chars: keep first 3, last 4
      - > 16 chars: keep first 4, last 4
    """
    length = len(value)
    if length <= 4:
        return "****"
    elif length <= 8:
        return value[0] + "****" + value[-1]
    elif length <= 16:
        return value[:3] + "****" + value[-4:]
    else:
        return value[:4] + "****" + value[-4:]


# ── Phone number format detector (for KV replacer) ──────────
_PHONE_VALUE_RE = re.compile(r"^1[3-9]\d{9}$")


# ── Pattern 1: Key-Value Pairs ──────────────────────────────
# Matches: "key":"value", "key": "value", key=value, key: value
# Works for JSON, log4j MDC, Spring properties, URL params, etc.


_CREDENTIAL_SUBSTR_RE = re.compile(
    r"(?i)(?:password|passwd|pwd|salt|secret|token|apikey|api_key|credential|signature)"
)


def _build_kv_pattern() -> re.Pattern:
    """Build a linear-time O(N) KV regex; key membership is checked in _kv_replacer."""
    return re.compile(
        r"(?i)"
        r"(?<![a-zA-Z0-9_.])"  # Anchor to identifier start to prevent O(N^2) backtracking
        r'(?:"|\')?'
        r"([a-zA-Z0-9_.]{2,64})"  # Group 1: candidate key name
        r'(?:"|\')?'
        r"\s*[:=]\s*"  # Separator (: or =)
        r'(?:"|\')?'
        r'([^"\',}\s&\])]{3,})'  # Group 2: value (at least 3 chars, non-delimiter)
        r'(?:"|\')?',
    )


_KV_PATTERN = _build_kv_pattern()


def _kv_replacer(match: re.Match) -> str:
    """
    Replace the value portion of a key-value pair while preserving the key.

    Special handling:
      - Phone-like values (11 digits, 1[3-9]x): standard phone mask (keep first 3 + last 4)
      - All others: generic length-based masking
    """
    full = match.group(0)
    key = match.group(1)
    if key.lower() not in _SENSITIVE_KEYS and not _CREDENTIAL_SUBSTR_RE.search(key):
        return full

    value = match.group(2)
    if value.startswith("[REDACTED"):
        return full

    # Phone number detection: apply standard phone masking
    if _CREDENTIAL_KEY_RE.fullmatch(key):
        masked = REDACTED
    elif "****" in value or value == REDACTED:
        masked = value
    elif _PHONE_VALUE_RE.match(value):
        masked = value[:3] + "****" + value[-4:]
    else:
        masked = _mask_value_by_length(value)

    start = match.start(2) - match.start()
    return full[:start] + masked + full[start + len(value) :]


# ── Pattern 2: Standalone Data Formats ──────────────────────
# Detects sensitive data by their format, regardless of key names.

# Chinese mainland phone numbers: 1[3-9]X-XXXX-XXXX
_PHONE_RE = re.compile(
    r"(?<![0-9a-fA-F-])"  # Not preceded by hex/dash (avoid UUID fragments)
    r"(1[3-9]\d)\d{4}(\d{4})"
    r"(?![0-9a-fA-F-])"  # Not followed by hex/dash
)

# Chinese ID card numbers: 18 digits (last may be X)
_IDCARD_RE = re.compile(
    r"(?<![0-9])"
    r"(\d{6})\d{8}(\d{3}[0-9Xx])"
    r"(?![0-9])"
)

# Email addresses (anchored to avoid O(N^2) backtracking on long alphanumeric tokens)
_EMAIL_RE = re.compile(
    r"(?<![a-zA-Z0-9._%+-])"
    r"([a-zA-Z0-9._%+-]{1,3})[a-zA-Z0-9._%+-]*"
    r"(@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})"
)

# Bank card numbers: 16-19 consecutive digits
_BANKCARD_RE = re.compile(
    r"(?<![0-9a-fA-F-])"
    r"(\d{4})\d{8,11}(\d{4})"
    r"(?![0-9a-fA-F-])"
)

# One-time verification codes should never leave the platform in notifications
# or prompts. Restrict this rule to explicit Chinese labels so ordinary counts,
# timestamps and status codes retain their diagnostic meaning.
_VERIFICATION_CODE_RE = re.compile(
    r"(?P<label>(?:待校验|输入|当前|短信)?(?:动态码|验证码|乾坤码)"
    r"(?:输入错误|错误|不正确|已失效|已过期)?\s*[：:=]?\s*)"
    r"(?P<value>\d{4,8})(?!\d)",
    re.IGNORECASE,
)


def _verification_code_replacer(match: re.Match) -> str:
    return f"{match.group('label')}******"


# IPv4 internal addresses with port (mask the port is unnecessary, but mask IP)
# We DON'T mask IPs — they have diagnostic value and are not PII.

# UUID/Token values in isolation: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
# Only mask when they appear as standalone values (not as ES _id, log IDs, etc.)
# We handle these via the KV pattern above (key=token, value=uuid).


_JSON_DECODER = json.JSONDecoder()
_MAX_JSON_DECODE_ATTEMPTS = 32


def _mask_text_regexes(text: str) -> str:
    """Apply non-JSON regex masking passes to a plain text segment."""
    if not text:
        return text
    result = _mask_credentials(text)
    result = _KV_PATTERN.sub(_kv_replacer, result)
    result = _PHONE_RE.sub(r"\1****\2", result)
    result = _IDCARD_RE.sub(r"\1********\2", result)
    if "@" in result:
        result = _EMAIL_RE.sub(r"\1****\2", result)
    result = _BANKCARD_RE.sub(r"\1********\2", result)
    result = _VERIFICATION_CODE_RE.sub(_verification_code_replacer, result)
    return result


def mask_sensitive(text: str) -> str:
    """
    Mask sensitive data in a log message using universal pattern matching.

    This is the main entry point. Apply to any log text before sending to LLMs.
    Works across all business lines without site-specific configuration.

    Args:
        text: Raw log message text

    Returns:
        Sanitized text with sensitive values masked
    """
    if not text:
        return text

    try:
        # Iteratively locate and mask embedded JSON objects/arrays in O(N) time
        # without slicing text[start:] or recursively rescanning the tail.
        def clean(value):
            if isinstance(value, dict):
                return {
                    k: REDACTED
                    if _CREDENTIAL_KEY_RE.fullmatch(k)
                    else _mask_value_by_length(str(v))
                    if k.lower() in _SENSITIVE_KEYS and v is not None
                    else clean(v)
                    for k, v in value.items()
                }
            if isinstance(value, list):
                return [clean(v) for v in value]
            return mask_sensitive(value) if isinstance(value, str) else value

        parts: list[str] | None = None
        cursor = 0
        pos = 0
        attempts = 0
        text_len = len(text)

        while pos < text_len and attempts < _MAX_JSON_DECODE_ATTEMPTS:
            next_brace = text.find("{", pos)
            next_bracket = text.find("[", pos)
            if next_brace == -1 and next_bracket == -1:
                break
            if next_brace == -1:
                start = next_bracket
            elif next_bracket == -1:
                start = next_brace
            else:
                start = next_brace if next_brace < next_bracket else next_bracket

            # Fast-skip bracketed log tags like [ERROR], [GET], [http://...], [pool-1]
            if text[start] == "[":
                idx = start + 1
                while idx < text_len and text[idx] in " \t\r\n":
                    idx += 1
                if idx >= text_len or text[idx] not in '{["-0123456789tfn]':
                    pos = start + 1
                    continue

            attempts += 1
            try:
                obj, end = _JSON_DECODER.raw_decode(text, start)
            except ValueError:
                pos = start + 1
                continue

            if not isinstance(obj, (dict, list)):
                pos = end
                continue
            if isinstance(obj, list) and not any(
                isinstance(x, (dict, list, str)) for x in obj
            ):
                pos = end
                continue

            if parts is None:
                parts = []
            if start > cursor:
                parts.append(_mask_text_regexes(text[cursor:start]))
            parts.append(json.dumps(clean(obj), ensure_ascii=False))
            cursor = end
            pos = end

        if parts is not None:
            if cursor < text_len:
                parts.append(_mask_text_regexes(text[cursor:]))
            return "".join(parts)

        return _mask_text_regexes(text)

    except Exception as e:
        # Never swallow Celery soft time limit signals — swallowing them causes
        # silent hash mismatches and downstream KeyErrors.
        if type(e).__name__ == "SoftTimeLimitExceeded":
            raise
        # Masking failure should NEVER break the pipeline
        logger.warning("sensitive_mask_error", error=type(e).__name__)
        return REDACTED


def mask_sensitive_bulk(texts: list[str]) -> list[str]:
    """Mask sensitive data in a list of log messages."""
    return [mask_sensitive(t) for t in texts]
