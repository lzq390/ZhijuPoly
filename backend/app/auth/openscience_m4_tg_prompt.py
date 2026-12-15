"""Narrow the DeepSeek prompt for an explicit, single-structure Tg tool request."""

from hashlib import sha256
import re

from app.auth.openscience_m4_provider import PUBLIC_RESEARCH_PROMPT_SHA256
from app.auth.openscience_m4_tools import PREDICT, auto_prediction_scope

_TG = "Glass transition temperature"
_END = "</system-reminder>"
# Pinned session/system.ts for the general workspace. These are SHA-256 of
# [environment, ...retrieval, slashSkillDirective].join("\n") with either
# kb_search alone or no retrieval. Only normalize the date and provider alias.
_WORKSPACE_SUFFIXES = {
    "4210f24427bd5e0ffe7afd567c447914e7294602944504fc303a475d7c9967df",
    "f94a2e0184415be336f36140766fe772121da52f868448e215dd8fce76696898",
}
_DATE = re.compile(r"^  Today's date: [A-Z][a-z]{2} [A-Z][a-z]{2} [0-9]{2} [0-9]{4}$", re.M)
# Only remove whole, unrelated routes from the immutable public agent prompt.
# Keep direct evidence rules, workspace boundaries, compute/data integrity,
# costs, permissions, skill safety, conclusion checks and budget policies.
_OMIT = (
    ("## Closed-Evidence Claim Audit", "## Bounded Data Analysis and Hypothesis Tasks"),
    ("### Stage 1: SCOPE", "### Stage 5: COMPUTE"),
    ("### Stage 6: ANALYZE", "## Skill Loading"),
    ("## Skill Toolkits", "## Conclusion consistency"),
    ("## Sub-Agent Output Filtering", "## Budget-Bounded Autonomous Mode"),
    ("## Write Agent Delegation", _END),
)

# The ordinary agent handles anything outside this complete command grammar.
# Recognizing a tool name and a structure alone cannot establish an unconditional request.
_STRUCTURE = r"""(?P<quote>["'\x60]?)(?P<smiles>[A-Za-z0-9_*@%=#:/\\().+\[\]-]{1,2048}?)(?P=quote)"""
_PROPERTY = r"""(?P<label>["'\x60]?)(?:Tg|glass transition(?: temperature)?|玻璃化(?:转变)?温度)(?P=label)"""
_EN_TOOL = (
    r"(?:please )?(?:use|call|run|invoke) (?:the )?(?:(?:polymer )?(?:property )?prediction tool"
    r"|(?:capability_gateway_)?predict_polymer_properties)(?: (?:exactly )?once)?"
)
_EN_INPUT = rf"(?:polymer )?(?:SMILES(?: |[:=] ?))?{_STRUCTURE}"
_EN_PRECISION = (
    r"(?:exactly|(?:exactly or )?(?:rounded )?to (?:one|two|three|four|[1-4]) decimal places?)"
)
_EN_REPORT = (
    r"(?:(?:[.,;] (?:report|return|give|show)(?: (?:its|the) (?:value|result))?)? "
    rf"(?:in (?:degrees Celsius|Celsius|°C)(?:,? {_EN_PRECISION})?|{_EN_PRECISION}))?[.!]?"
)
_ZH_TOOL = r"(?:请|麻烦)?(?:使用|调用|用|运行)(?:聚合物)?(?:性质|性能|属性)?预测工具(?:一次)?[，,]? ?"
_ZH_INPUT = rf"(?:聚合物)?(?:SMILES[:：=]? ?)?{_STRUCTURE}"
_ZH_PRECISION = r"(?:保留|四舍五入到|精确到)(?:小数点后)?[一二两三四1-4]位(?:小数)?"
_ZH_REPORT = (
    r"(?:[，,。；] ?(?:请)?(?:(?:(?:以|用)(?:摄氏度|°C)(?:报告|给出|返回|表示)(?:结果|数值)?|单位(?:为|用)?(?:摄氏度|°C))"
    rf"(?:[，,] ?{_ZH_PRECISION})?|{_ZH_PRECISION}))?[。！!.]?"
)
_COMMANDS = tuple(re.compile(pattern, re.I | re.ASCII) for pattern in (
    rf"{_EN_TOOL} to (?:predict|estimate|calculate) (?:only )?(?:the )?{_PROPERTY} (?:for|of) {_EN_INPUT}{_EN_REPORT}",
    rf"{_EN_TOOL} for {_EN_INPUT}[.,;] (?:request|predict|estimate|calculate) (?:only )?{_PROPERTY}{_EN_REPORT}",
    rf"{_ZH_TOOL}(?:只|仅)?(?:预测|估算|计算) ?{_ZH_INPUT} ?的 ?{_PROPERTY}{_ZH_REPORT}",
    rf"{_ZH_TOOL}(?:为|对) ?{_ZH_INPUT} ?(?:只|仅)?(?:预测|估算|计算) ?{_PROPERTY}{_ZH_REPORT}",
))


def _direct_request(text, structure):
    # Normalize spacing and quotation marks only for recognition. The provider
    # receives the original text. SMILES are case-sensitive even in English.
    command = " ".join(text.split()).translate(str.maketrans("“”‘’", "\"\"''"))
    for pattern in _COMMANDS:
        match = pattern.fullmatch(command)
        if match and match["smiles"] == structure:
            return True
    return False


def _pinned_parts(text):
    if not isinstance(text, str) or not text.startswith("<system-reminder>"):
        return None
    prefix, end, suffix = text.partition(_END)
    prefix += end
    if sha256((prefix + "\n").encode()).hexdigest() != PUBLIC_RESEARCH_PROMPT_SHA256:
        return None
    return prefix, suffix


def _standard_policy(messages):
    # Extra developer, memory, project or approval rules must still be able
    # to prevent a tool call. Leave the model's choice automatic in that case.
    if not messages:
        return True
    if len(messages) != 1 or messages[0].get("role") != "system":
        return False
    parts = _pinned_parts(messages[0].get("content"))
    if not parts:
        return False
    suffix = parts[1].strip()
    if not suffix:
        return True
    suffix = suffix.replace("m4local-responses/", "m4local/", 1)
    normalized, count = _DATE.subn("  Today's date: <date>", suffix)
    return count == 1 and sha256(normalized.encode()).hexdigest() in _WORKSPACE_SUFFIXES


def compress_research(messages) -> bool:
    """Edit only the pinned prefix. Never trim or regenerate any trailing instructions."""
    if not messages or messages[0].get("role") != "system":
        return False
    parts = _pinned_parts(messages[0].get("content"))
    if not parts:
        return False
    prefix, suffix = parts
    for start, stop in _OMIT:
        before, found, rest = prefix.partition(start)
        _, boundary, after = rest.partition(stop)
        if not found or not boundary:
            return False
        prefix = before + boundary + after
    messages[0]["content"] = prefix + suffix
    return True


def direct_tg_scope(messages):
    """Both the tool selection and its continuation must be standalone requests."""
    if not messages or messages[-1].get("role") != "user" or not _standard_policy(messages[:-1]):
        return None
    text = messages[-1].get("content")
    if not isinstance(text, str):
        return None
    scope = auto_prediction_scope(messages)
    if (scope is not None and scope.properties == {_TG} and len(scope.structures) == 1
            and _direct_request(text, next(iter(scope.structures)))):
        return scope
    return None


def tg_decimal_places(text):
    """Only used for a full command matched above. None requests the native reading."""
    command = " ".join(text.split()).casefold()
    if re.search(r"\bexactly[.!]?$", command):
        return None
    match = re.search(r"\b(one|two|three|four|[1-4]) decimal places?\b|([一二两三四1-4])位", command)
    if not match:
        return 2
    places = match[1] or match[2]
    if places.isdecimal():
        return int(places)
    return {"one": 1, "two": 2, "three": 3, "four": 4, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4}[places]


def optimize_tg_dispatch(messages, scope, offered) -> bool:
    """Return whether to select the existing tool, keeping the caller's original scope."""
    if (scope is None or len(offered) != 1 or offered[0].get("type") != "function"
            or direct_tg_scope(messages) != scope):
        return False
    func = offered[0].get("function")
    if not isinstance(func, dict) or func.get("name") != PREDICT or not isinstance(func.get("parameters"), dict):
        return False
    compress_research(messages)
    # Narrow a simple array schema without editing shared SDK definitions,
    # replacing a custom schema or relaxing the server-side argument checks.
    schema = func["parameters"]
    fields = schema.get("properties")
    props = fields.get("properties") if isinstance(fields, dict) else None
    if (isinstance(props, dict) and props.get("type") == "array" and props.get("items") == {"type": "string"}
            and props.get("minItems", 1) == 1 and "maxItems" not in props):
        narrowed = {**props, "items": {"type": "string", "enum": [_TG]}, "minItems": 1, "maxItems": 1}
        func["parameters"] = {**schema, "properties": {**fields, "properties": narrowed}}
    return True
