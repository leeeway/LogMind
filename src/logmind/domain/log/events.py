"""Conservative, language-independent event identity and evidence metadata."""

import hashlib
import re
from dataclasses import asdict, dataclass

from logmind.domain.log.csharp import parse_dotnet

NORMALIZATION_VERSION = "event-v3"
_TIMESTAMP = re.compile(
    r"^\[?\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\]?\s*"
)
_THREAD = re.compile(
    r"^(?:\[(?:\d+|(?:http|https|pool|Thread|thread|nio|grpc|worker)[\w.:/-]*)\]\s*)+"
)
_CONTEXT = re.compile(r"^\[[^\]\n]*\b(?:request_?id|trace_?id|span_?id)=[^\]\n]*\]\s*", re.I)
_VOLATILE = re.compile(
    r"""(?i)(?<![\w])(["']?(?:request_?id|trace_?id|span_?id|correlation_?id|(?:owner_)?user_?id|account|user_?name|merchant_?id|order_?id|task_?id|canvas_?id|client_?ip|object_?key|storage_?key|logTime|timestamp)["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,&;\]}]+)"""
)
_ENVELOPE = re.compile(
    r"^\[[^\]\n]+\]\s*\[(?:ERROR|WARN|WARNING|FATAL|CRITICAL|UNKNOWN|INFO|DEBUG)\](?:\s*\[(?:domain:|host:|branch:|occurrences:)[^\]]*\])*\s*"
)
_SPACED_TRACE_ID_RE = re.compile(r"(?i)(\b(?:request|trace|span|correlation)\s+id\s*[:=]\s*)[^\s,;\]}]+")
_FILE_NAME_RE = re.compile(r"(?i)(\bfile_?name\s*[:=]\s*)[^\s,;\]}]+")
_OBJECT_KEY_RE = re.compile(r"(?i)(\bkey\s*[:=]\s*)[^\s,;\]}]*/[^\s,;\]}]+")
_CN_ORDER_ID_RE = re.compile(r"((?:订单号|流水号|交易号|商户单号)\s*[：:=]\s*)[\w-]+")
_METRIC_NUM_RE = re.compile(r"(?i)(\b(?:count|duration(?:_?ms)?|elapsed(?:_?ms)?|max_execution_time)\s*[:=]\s*)\d+(?:\.\d+)?")
_SHARD_TABLE_RE = re.compile(r"(?i)(\btable\s*[:=]\s*[\w.-]+_shard_)\d+")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IP_PORT_ARROW_RE = re.compile(r"(<ip>):\d+(?=->)")
_GOROUTINE_RE = re.compile(r"\bgoroutine\s+\d+")
_SRC_LINE_RE = re.compile(r"(\.(?:go|cs|java|py)):\d+\b")
_PY_FILE_LINE_RE = re.compile(r'(File\s+"[^"\n]+",\s+line)\s+\d+')
_JVM_GENERATED_ACCESSOR_RE = re.compile(r"\bGenerated(?:Method|Constructor|SerializationConstructor)Accessor\d+\b")
_HORIZONTAL_WS_RE = re.compile(r"[ \t]+")


def normalize_message(message: str) -> str:
    from logmind.domain.analysis.sensitive_masker import mask_sensitive

    text = _ENVELOPE.sub("", message)
    text = _TIMESTAMP.sub("", text)
    text = _THREAD.sub("", text)
    text = _CONTEXT.sub("", text)
    text = parse_dotnet(text).message
    if len(text) > 4096:
        from logmind.domain.analysis.stages.log_preprocess import _fold_stack_trace

        text = _fold_stack_trace(text)
    # Normalize identifiers before masking, so partial PII masks cannot alter
    # identity. Never normalize unlabelled numbers/status codes/SQL codes.
    text = _VOLATILE.sub(lambda m: m.group(1) + "<id>", text)
    text = _SPACED_TRACE_ID_RE.sub(r"\1<id>", text)
    text = _FILE_NAME_RE.sub(lambda m: m.group(1) + "<file>" + _file_suffix(m.group(0)), text)
    text = _OBJECT_KEY_RE.sub(lambda m: m.group(1) + "<object>" + _file_suffix(m.group(0)), text)
    text = _CN_ORDER_ID_RE.sub(r"\1<id>", text)
    text = _METRIC_NUM_RE.sub(r"\1<n>", text)
    text = _SHARD_TABLE_RE.sub(r"\1<n>", text)
    # The endpoint port and surrounding exception remain diagnostic; host
    # addresses are evidence metadata, not semantic event identity.
    text = _IPV4_RE.sub("<ip>", text)
    text = _IP_PORT_ARROW_RE.sub(r"\1:<port>", text)
    text = _GOROUTINE_RE.sub("goroutine <id>", text)
    text = _SRC_LINE_RE.sub(r"\1:<line>", text)
    text = _PY_FILE_LINE_RE.sub(r"\1 <line>", text)
    text = _JVM_GENERATED_ACCESSOR_RE.sub("GeneratedAccessor<n>", text)
    text = mask_sensitive(text)
    # Preserve full stack and trailing error details. Whitespace only is benign.
    return _HORIZONTAL_WS_RE.sub(" ", text).strip()


def _file_suffix(value: str) -> str:
    match = re.search(r"(\.[A-Za-z0-9]{1,10})(?:[?\s,;\]}]|$)", value)
    return match.group(1).lower() if match else ""


def event_key(message: str) -> str:
    return hashlib.sha256(normalize_message(message).encode()).hexdigest() if message else ""


def is_concrete_fault(message: str) -> bool:
    """Require an exception plus stack/method evidence; a level word is insufficient."""
    from logmind.domain.log.business_noise import classify_line

    scan = message.replace("\\n", "\n").replace('\\"', '"')
    is_noise, noise_rule = classify_line(scan)
    if is_noise and noise_rule and noise_rule.get("force"):
        return False
    event = parse_dotnet(scan)
    if event.concrete_fault:
        return True
    status = re.search(
        r"(?i)(?:\b(?:status(?:_code)?|http_status)\s*[:=]\s*|\bHTTP\s+)(5\d\d)\b",
        scan,
    )
    if status and re.search(r"(?i)\b(?:failed|failure|bad gateway)\b|失败", scan):
        return True
    has_exception = bool(event.exceptions)
    if not has_exception:
        return False
    if "Traceback (most recent call last):" in scan and re.search(
        r'\n\s*File\s+"[^"\n]+\.py",\s+line\s+\d+',
        scan,
    ):
        return True
    if "Caused by:" in scan or re.search(r"\bat\s+[\w.$]+\([^\n]*\.java:\d+\)", scan):
        return True
    return bool("panic:" in scan and ("goroutine " in scan or re.search(r"\.go:\d+", scan)))


def metadata(source: dict) -> dict:
    def obj(key):
        value = source.get(key)
        return value if isinstance(value, dict) else {}

    gy, image, host, agent = (obj(k) for k in ("gy", "image", "host", "agent"))
    k8s = obj("kubernetes")
    k8s_pod = k8s.get("pod")
    k8s_deploy = k8s.get("deployment")
    pod = gy.get("podname") or (k8s_pod.get("name", "") if isinstance(k8s_pod, dict) else "")
    deploy_name = k8s_deploy.get("name", "") if isinstance(k8s_deploy, dict) else ""
    version = image.get("version") or ""
    version_source = "image.version" if version else ""
    suffix = re.search(r"_(v?\d+(?:\.\d+)+(?:[-+][\w.-]+)?)$", str(pod))
    if not version and suffix:
        version, version_source = suffix.group(1), "gy.podname"
    return {
        "domain": gy.get("domain") or gy.get("service") or deploy_name or "",
        "branch": gy.get("branch", ""),
        "filetype": gy.get("filetype", ""),
        "pod_name": pod,
        "image_version": version,
        "version_source": version_source,
        "host_name": host.get("name") or agent.get("name", ""),
        "host_source": "host.name"
        if host.get("name")
        else "agent.name"
        if agent.get("name")
        else "",
    }


@dataclass
class EventEvidence:
    key: str
    level: str
    exceptions: list[str]
    methods: list[str]
    status_codes: list[str]
    error_codes: list[str]
    language: str | None
    source: dict


def evidence(source: dict, language: str | None = None, precomputed_key: str | None = None) -> dict:
    from logmind.domain.log.service import LogService

    message = LogService._extract_message(source)
    event = parse_dotnet(message)
    scan_msg = message if len(message) <= 8192 else message[:8192]
    return asdict(
        EventEvidence(
            key=precomputed_key or event_key(message),
            level=LogService._extract_level(source),
            exceptions=list(event.exceptions)[:20],
            methods=list(event.frames)[:20] or ([event.method] if event.method else []),
            status_codes=re.findall(
                r"(?i)\b(?:status|status_code|http_status)\s*[:=]\s*(\d{3})", scan_msg
            ),
            error_codes=re.findall(
                r"(?i)\b(?:sqlstate|error_?code|errno)\s*[:=]\s*([\w-]+)", scan_msg
            ),
            language=language,
            source=metadata(source),
        )
    )
