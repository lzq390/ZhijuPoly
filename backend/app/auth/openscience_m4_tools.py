"""Translate the workspace's advertised M3 prediction tool to the pinned Qwen chat template."""

import json

from fastapi import HTTPException

from app.models import PredictRequest

PREDICT = "capability_gateway_predict_polymer_properties"
TOOL_OPEN = "<tool_call>"
TOOL_CLOSE = "</tool_call>"
TOOL_PREFIX = TOOL_OPEN + '\n{"name": "' + PREDICT + '", "arguments": '


# This base model has the Qwen tool template but needs an example of a complete
# response. The example carries no execution authority; only generated output
# matching the actual turn's advertised function is emitted to the workspace.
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


def prediction_call(text, *, forced=False):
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
    return {"name": PREDICT, "arguments": json.dumps(args, ensure_ascii=False, separators=(",", ":"))}
