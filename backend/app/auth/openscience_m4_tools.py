"""Translate the workspace's advertised M3 prediction tool to the pinned Qwen chat template."""

from dataclasses import dataclass
import json
import re

from fastapi import HTTPException

from app.models import PredictRequest
from app.services.prediction_property_names import PROPERTY_ALIASES, PROPERTY_GROUP_ALIASES

PREDICT = "capability_gateway_predict_polymer_properties"
TOOL_OPEN = "<tool_call>"
TOOL_CLOSE = "</tool_call>"
TOOL_PREFIX = TOOL_OPEN + '\n{"name": "' + PREDICT + '", "arguments": '


# This base model has the Qwen tool template but needs an example of a complete
# response. Its wording and example affect the first tokens of a real call.
# The example grants no authority. Automatic calls must match the current user's inputs.
PREDICTION_GUIDANCE = """
Use the available function when its description matches the user's request. For a prediction, copy the user's SMILES
string (including literal asterisks) and property labels exactly. Report actual tool results unchanged.
Example of the wire format only:
User: Predict Density for SMILES `*OCCO*`.
Assistant:
<tool_call>
{"name":"capability_gateway_predict_polymer_properties","arguments":{"smiles":"*OCCO*","properties":["Density"]}}
</tool_call>
""".strip()


# The native predictor validates chemistry. Here we only recognize structure notation
# in the user's own words and bind a generated call to that exact supplied input.
_ATOM = r"(?:\[[A-Za-z0-9@+:*#-]+\]|Br|Cl|[BCNOPSFIbcnops*])"
_STRUCTURE = re.compile(_ATOM + r"(?:" + _ATOM + r"|[0-9%=#:/\\().+-])*")
_WORD = re.compile(r"[A-Za-z0-9_*@%=#:/\\().+\[\]-]+")
_PROPERTY_NAMES = {name: {name} for name in PROPERTY_ALIASES.values()}
for alias, name in PROPERTY_ALIASES.items():
    _PROPERTY_NAMES.setdefault(alias, set()).add(name)
for alias, names in PROPERTY_GROUP_ALIASES.items():
    _PROPERTY_NAMES.setdefault(alias, set()).update(names)
_PROPERTY_NAMES = {alias.casefold(): names for alias, names in _PROPERTY_NAMES.items()}
_PROPERTY = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(re.escape(s) for s in sorted(_PROPERTY_NAMES, key=len, reverse=True))
    + r")(?![a-z0-9])"
)
_PREDICT_REQUEST = re.compile(
    r"\b(?:predict|estimate|calculate|compute)\b|\b(?:use|call|run|invoke)\b[^.!?;\n]{0,50}\bprediction tool\b"
    r"|\b(?:give|report|return|show)\b[^.!?;\n]{0,40}\bvalues?\b|预测|估算|估计|计算|是多少|为多少", re.I
)
_NO_PREDICTION = re.compile(
    r"\b(?:do not|don't|don’t|never|without|avoid|no need to|no)\b[^.!?;\n]{0,65}\b(?:predict|estimat|calculat|tool)"
    r"|(?:不要|无需|不需要|不用|禁止|别)[^。！？；\n]{0,32}(?:预测|估算|计算|工具)", re.I
)
_GENERIC_PROPERTIES = re.compile(
    r"\b(?:predict|estimate|calculate|compute)\s+(?:the\s+)?(?:(?:all|available|supported|polymer|material)\s+)*properties\b"
    r"|\ball\s+(?:(?:available|supported|polymer)\s+)*properties\b"
    r"|(?:预测|估算|计算)\s*(?:(?:所有|全部|支持的|可预测的|该|这个|的|聚合物|材料)\s*)*(?:性质|性能)"
    r"|(?:所有|全部)(?:支持的|可预测的)?(?:性质|性能)", re.I
)
_REFERENCE = re.compile(
    r"\b(?:same|previous|above|this|that)\s+(?:polymer|structure|material|molecule|smiles)\b"
    r"|(?:同一|上面|前面|上述|之前|这个|该)(?:个|种|的)?(?:聚合物|结构|分子|材料)", re.I
)


def supplied_structures(text):
    values = set()
    for match in _WORD.finditer(text):
        token = match.group().rstrip(".")
        marked = re.search(r"\bsmiles\s*[:=]?\s*[`'\"“‘]?$", text[max(0, match.start() - 24):match.start()], re.I)
        if token.lower().startswith(("smiles:", "smiles=")):
            token, marked = token[7:], True
        if token.startswith("(") and token.endswith(")"):
            token = token[1:-1]
        if not 1 <= len(token) <= 2048 or not _STRUCTURE.fullmatch(token) or not re.search(r"[A-Za-z]", token):
            continue
        # O2/CO2 in a permeability label describes the gas, not the polymer.
        if not marked and token.casefold() in _PROPERTY_NAMES:
            continue
        chemical = any(c in token for c in "*[]()=#/\\0123456789")
        if marked or chemical or ("C" in token and len(token) >= 2 and token.isupper()):
            values.add(token)
    return values


@dataclass(frozen=True)
class PredictionScope:
    structures: frozenset[str]
    properties: frozenset[str]


def auto_prediction_scope(messages):
    users = (row["content"] for row in reversed(messages) if row["role"] == "user")
    current = next(users, "").strip()
    if not current or _NO_PREDICTION.search(current):
        return None
    folded = current.casefold()
    properties = {name for match in _PROPERTY.finditer(folded) for name in _PROPERTY_NAMES[match.group()]}
    structures = supplied_structures(current)
    if not structures and _REFERENCE.search(current):
        previous = supplied_structures(next(users, ""))
        if len(previous) == 1:
            structures = previous
    if not structures:
        return None
    wording = current
    for value in sorted(structures, key=len, reverse=True):
        wording = wording.replace(value, " ")
    if not properties and _GENERIC_PROPERTIES.search(wording):
        properties = set(PROPERTY_ALIASES.values())
    if not properties:
        return None
    # Accept compact notation such as "*CC* Tg?" independently of request
    # language. Free-form explanation or negation alone is not a prediction.
    numeric_question = re.search(r"\bwhat(?:'s| is| are)\s+(?:(?:the|its|their|predicted)\s+)*@", _PROPERTY.sub("@", folded))
    if not _PREDICT_REQUEST.search(current) and not numeric_question:
        if re.search(r"\w", _PROPERTY.sub("", wording.casefold())):
            return None
    return PredictionScope(frozenset(structures), frozenset(properties))


def prediction_offer(body, protocol):
    definitions = body.get("tools") or []
    if not isinstance(definitions, list):
        raise HTTPException(422, "Invalid function catalog")
    published = []
    for entry in definitions:
        if not isinstance(entry, dict) or entry.get("type") != "function":
            continue
        func = entry.get("function") if protocol == "chat.completions" else entry
        if isinstance(func, dict) and func.get("name") == PREDICT:
            if published or not isinstance(func.get("parameters"), dict):
                raise HTTPException(422, "Invalid prediction function definition")
            published.append({"type": "function", "function": {
                key: func[key] for key in ("name", "description", "parameters") if key in func
            }})
    choice = body.get("tool_choice", "auto")
    if choice == "none":
        return [], False
    if choice == "auto" or choice is None:
        return published, False
    if isinstance(choice, dict) and choice.get("type") == "function":
        named = choice.get("function") if protocol == "chat.completions" else choice
        if isinstance(named, dict) and named.get("name") == PREDICT and published:
            return published, True
    if choice == "required" and published:
        return published, True
    raise HTTPException(422, "Requested function is unavailable")


def historical_call(func):
    if not isinstance(func, dict) or not isinstance(func.get("name"), str):
        raise HTTPException(422, "Invalid historical function")
    args = func.get("arguments")
    try:
        args = json.loads(args) if isinstance(args, str) else args
    except ValueError:
        raise HTTPException(422, "Invalid historical function arguments") from None
    if not isinstance(args, dict):
        raise HTTPException(422, "Invalid historical function arguments")
    return {"function": {"name": func["name"], "arguments": args}}


def messages_for_model(rows, protocol):
    messages = []
    for row in rows:
        if not isinstance(row, dict):
            raise HTTPException(422, "Unknown model message")
        if protocol == "responses" and row.get("type") == "function_call":
            messages.append({"role": "assistant", "content": "", "tool_calls": [historical_call(row)]})
            continue
        if protocol == "responses" and row.get("type") == "function_call_output":
            role, content = "tool", row.get("output")
        else:
            role, content = row.get("role"), row.get("content")
        if not isinstance(role, str) or role not in {"developer", "system", "user", "assistant", "tool"}:
            raise HTTPException(422, "Unknown model message role")
        message = {"role": role, "content": content}
        if role == "assistant" and row.get("tool_calls"):
            calls = row["tool_calls"]
            if not isinstance(calls, list) or not all(isinstance(c, dict) for c in calls):
                raise HTTPException(422, "Invalid historical function calls")
            message["tool_calls"] = [historical_call(c.get("function")) for c in calls]
            if content is None:
                content = ""
        if isinstance(content, list):
            if not all(isinstance(p, dict) and p.get("type") in {"text", "input_text", "output_text"}
                       and isinstance(p.get("text"), str) for p in content):
                raise HTTPException(422, "Local model accepts text messages")
            content = "\n".join(p["text"] for p in content)
        if not isinstance(content, str):
            raise HTTPException(422, "Local model accepts text messages")
        message["content"] = content
        messages.append(message)
    return messages


_CURRENT = "$current"
_TG = "Glass transition temperature"


def current_structure_tool(messages, scope):
    """Advertise a per-request reference only for one explicit, unambiguous Tg input."""
    current = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    if (scope is None or len(scope.structures) != 1 or scope.properties != {_TG}
            or supplied_structures(current) != scope.structures or _CURRENT in current):
        raise HTTPException(422, "Expected one explicit structure and property")
    function = {
        "name": PREDICT,
        "description": (
            "Predict the requested Tg for the submitted polymer. ALWAYS use the literal string $current "
            "as smiles, even when the user supplied a SMILES."
        ),
        "parameters": {
            "type": "object", "additionalProperties": False, "required": ["smiles", "properties"],
            "properties": {
                "smiles": {"type": "string", "enum": [_CURRENT],
                           "description": "Use the literal reference $current for the submitted structure."},
                "properties": {"type": "array", "minItems": 1, "maxItems": 1,
                               "items": {"type": "string", "enum": [_TG]}},
            },
        },
    }
    guidance = (
        "Use the provided prediction function for a prediction request. Its smiles argument is "
        "a reference. Use the literal string $current to select the user's submitted structure. "
        "Do not transcribe the molecular string. Supply the requested property name in properties."
    )
    return [{"type": "function", "function": function}], guidance


def prediction_call(text, *, forced=False, scope=None, current_structure=False):
    envelope = text.strip()
    if envelope.startswith(TOOL_OPEN):
        payload = envelope[len(TOOL_OPEN):].strip()
        if payload.endswith(TOOL_CLOSE):
            payload = payload[:-len(TOOL_CLOSE)]
        elif not forced:
            return None
    elif envelope.startswith("{"):
        # The base checkpoint can emit the function object directly. Require the
        # entire completion to be precisely one valid call with the advertised name.
        payload = envelope
    else:
        return None
    try:
        call = json.loads(payload)
        if not isinstance(call, dict) or set(call) != {"name", "arguments"} or call["name"] != PREDICT:
            return None
        args = PredictRequest.model_validate(call["arguments"], strict=True).model_dump()
    except ValueError:
        return None
    if current_structure:
        # This alias exists only in the model-facing catalog. Never substitute
        # a different proposed SMILES or carry a binding between turns.
        if (not scope or len(scope.structures) != 1 or scope.properties != {_TG}
                or args != {"smiles": _CURRENT, "properties": [_TG]} or forced):
            return None
        args["smiles"], = scope.structures
    if scope is not None:
        if args["smiles"] not in scope.structures:
            return None
        properties = []
        for value in args["properties"]:
            names = _PROPERTY_NAMES.get(value.casefold())
            if not names or not scope.properties.issuperset(names):
                return None
            properties.extend(sorted(names))
        args["properties"] = list(dict.fromkeys(properties))
    return {"name": PREDICT, "arguments": json.dumps(args, ensure_ascii=False, separators=(",", ":"))}
