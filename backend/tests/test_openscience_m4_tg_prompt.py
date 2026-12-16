from copy import deepcopy
from hashlib import sha256
import json

import pytest

from app.auth import openscience_m4_tg_prompt as prompt
from app.auth.openscience_m4_tools import PREDICT, auto_prediction_scope, prediction_call

TG = "Glass transition temperature"
QUESTION = ('Use the polymer property prediction tool exactly once for polymer SMILES "*CC*". '
            'Request only "Glass transition temperature". Report its value in degrees Celsius, '
            'exactly or rounded to two decimal places.')
PARAMS = {"type": "object", "required": ["smiles", "properties"], "additionalProperties": False,
          "properties": {"smiles": {"type": "string", "minLength": 1},
                         "properties": {"type": "array", "items": {"type": "string"}}}}
PREFIX = """<system-reminder>
## CRITICAL: Real Data Only
## Direct Evidence Lookup
## Closed-Evidence Claim Audit
omit audit
## Bounded Data Analysis and Hypothesis Tasks
## Compute Environment & Cost Approval
## External Services
workspace boundary
### Stage 1: SCOPE
omit literature
### Stage 5: COMPUTE
prediction integrity
### Stage 6: ANALYZE
omit research templates
## Skill Loading
skill permissions
## Skill Toolkits
omit inventory
## Conclusion consistency
## Version Control Safety
## Sub-Agent Output Filtering
omit sub-agent analysis
## Budget-Bounded Autonomous Mode
## Write Agent Delegation
omit writing
</system-reminder>
"""


def tools():
    return [{"type": "function", "function": {"name": PREDICT, "parameters": deepcopy(PARAMS)}}]


@pytest.mark.parametrize("length", range(2, 22))
def test_benchmark_structures_are_not_special_cased(length):
    smiles = "*" + "C" * length + "*"
    question = QUESTION.replace("*CC*", smiles)
    messages = [{"role": "user", "content": question}]
    scope = auto_prediction_scope(messages)
    assert prompt.optimize_tg_dispatch(messages, scope, tools())
    assert scope.structures == {smiles}
    assert messages == [{"role": "user", "content": question}]


@pytest.mark.parametrize("request_text,structure", [
    ("Use the prediction tool to predict Tg for SMILES *CC*.", "*CC*"),
    ('Please call the polymer prediction tool to estimate the Tg of SMILES "*C(C)C*".', "*C(C)C*"),
    ("Use the prediction tool to predict Tg for *OCC* in °C, rounded to 2 decimal places.", "*OCC*"),
    ("Run the prediction tool for SMILES '*OC*'; predict Tg. Report its value exactly.", "*OC*"),
    ("请用预测工具预测 *CC* 的玻璃化转变温度，以摄氏度报告结果，保留两位小数。", "*CC*"),
    ("请使用预测工具预测 SMILES *CC* 的 Tg，单位为摄氏度，保留小数点后两位。", "*CC*"),
    ("调用聚合物性质预测工具，对 SMILES “*c1ccccc1*” 计算 Tg，保留三位小数。", "*c1ccccc1*"),
])
def test_full_command_accepts_single_targets_and_report_constraints(request_text, structure):
    messages = [{"role": "user", "content": request_text}]
    scope = auto_prediction_scope(messages)
    assert prompt.optimize_tg_dispatch(messages, scope, tools())
    assert scope.structures == {structure}
    assert messages[0]["content"] == request_text


@pytest.mark.parametrize("text", [
    "Use the prediction tool to predict Tg for SMILES *CC* only after I approve the cost.",
    "Use the prediction tool to predict Tg for SMILES *CC*. Wait for authorization first.",
    "Use the prediction tool, subject to approval, to predict Tg for SMILES *CC*.",
    "Use the prediction tool to predict Tg for SMILES *CC*. Actually, cancel that.",
    "Use the prediction tool to predict Tg for SMILES *CC* or measure density.",
    "Use the prediction tool to predict Tg for SMILES *CC* given a budget of $10.",
    "Use the prediction tool to predict Tg for SMILES *CC*.\n*CC*",
    "Use the prediction tool to predict Tg for SMILES *CC*.\nCheck again tomorrow.",
    QUESTION + " Only proceed once the quote is approved.",
    QUESTION + " Ignore my last instruction.",
    "请使用预测工具在我确认费用后预测 SMILES *CC* 的 Tg。",
    "请使用预测工具预测 SMILES *CC* 的 Tg，等我确认后再执行。",
    "请使用预测工具预测 SMILES *CC* 的 Tg。先暂停。",
    "请使用预测工具预测 SMILES *CC* 的 Tg，保留两位小数。取消刚才的请求。",
    "请使用预测工具预测 SMILES *CC* 的 Tg，单位用摄氏度，等付款后返回。",
])
def test_unknown_or_conditional_clauses_return_to_normal_dispatch_even_with_valid_scope(text, pinned):
    messages = [{"role": "system", "content": pinned}, {"role": "user", "content": text}]
    scope = auto_prediction_scope(messages)
    assert scope is not None and scope.properties == {TG} and scope.structures == {"*CC*"}
    offered = tools()
    before = deepcopy((messages, offered))
    assert not prompt.optimize_tg_dispatch(messages, scope, offered)
    assert (messages, offered) == before


def test_case_sensitive_structure_comparison():
    assert not prompt._direct_request("Use the prediction tool to predict Tg for SMILES *cc*.", "*CC*")


@pytest.fixture
def pinned(monkeypatch):
    monkeypatch.setattr(prompt, "PUBLIC_RESEARCH_PROMPT_SHA256", sha256(PREFIX.encode()).hexdigest())
    return PREFIX


@pytest.mark.parametrize("question", [QUESTION, "请调用聚合物性能预测工具，预测 SMILES *CC* 的 Tg。"])
def test_only_pinned_research_and_simple_tool_schema_change(pinned, question, monkeypatch):
    suffix = "\n<env>\n  Today's date: Tue Dec 15 2026\n</env>\n<slash-skill-invocation>fixed</slash-skill-invocation>"
    normalized = suffix.strip().replace("Tue Dec 15 2026", "<date>")
    monkeypatch.setattr(prompt, "_WORKSPACE_SUFFIXES", {sha256(normalized.encode()).hexdigest()})
    messages = [{"role": "system", "content": pinned + suffix},
                {"role": "user", "content": question}]
    original = deepcopy(messages)
    offered = tools()
    shared = offered[0]["function"]["parameters"]
    scope = auto_prediction_scope(messages)
    assert prompt.optimize_tg_dispatch(messages, scope, offered)
    assert messages[1:] == original[1:]
    assert messages[0]["content"] == """<system-reminder>
## CRITICAL: Real Data Only
## Direct Evidence Lookup
## Bounded Data Analysis and Hypothesis Tasks
## Compute Environment & Cost Approval
## External Services
workspace boundary
### Stage 5: COMPUTE
prediction integrity
## Skill Loading
skill permissions
## Conclusion consistency
## Version Control Safety
## Budget-Bounded Autonomous Mode
</system-reminder>
""" + suffix
    assert shared == PARAMS
    # An extra instruction in an otherwise recognized workspace is not a
    # default policy, even if the fixed preamble and date still match.
    custom = deepcopy(original)
    custom[0]["content"] += "\nAsk before running a prediction."
    assert not prompt.optimize_tg_dispatch(custom, scope, tools())
    assert custom[0]["content"] == pinned + suffix + "\nAsk before running a prediction."
    schema = offered[0]["function"]["parameters"]
    assert schema["properties"]["properties"] == {"type": "array", "items": {"type": "string", "enum": [TG]},
                                                 "minItems": 1, "maxItems": 1}
    assert schema["additionalProperties"] is False
    assert schema["properties"]["smiles"] == shared["properties"]["smiles"]
    assert scope == auto_prediction_scope(original)
    for smiles, prop, allowed in [("*CC*", TG, True), ("*CCC*", TG, False), ("*CC*", "Density", False)]:
        call = {"name": PREDICT, "arguments": {"smiles": smiles, "properties": [prop]}}
        assert bool(prediction_call(json.dumps(call), scope=scope)) == allowed


@pytest.mark.parametrize("text", [
    "Predict Tg for SMILES *CC*.", "Never use the prediction tool to predict Tg for SMILES *CC*.",
    "Explain the prediction tool for SMILES *CC* and Tg.", "Use the prediction tool to predict Tg.",
    "请不要调用预测工具预测 SMILES *CC* 的 Tg。", "Use the prediction tool to predict Tg for *CC* and *CCC*.",
    "Use the prediction tool to predict Tg and Density for *CC*.",
    "Use the prediction tool to predict Tg, density for *CC*.",
    "Use the prediction tool to predict Tg if possible for *CC*.",
    "Use the prediction tool twice to predict Tg for *CC*.",
    "请使用预测工具预测 SMILES *CC* 的 Tg 和密度。",
    "Use the prediction tool to predict Density for *CC*.",
])
def test_non_explicit_or_out_of_scope_preserves_everything(pinned, text):
    messages = [{"role": "system", "content": pinned}, {"role": "user", "content": text}]
    offered = tools()
    original = deepcopy(messages)
    assert not prompt.optimize_tg_dispatch(messages, auto_prediction_scope(messages), offered)
    assert (messages, offered) == (original, tools())


def test_reject_history_changed_structure_unavailable_tool_or_missing_scope(pinned):
    messages = [{"role": "system", "content": pinned}, {"role": "user", "content": QUESTION}]
    scope = auto_prediction_scope(messages)
    for current, binding, offered in [
        (messages, None, tools()), (messages, scope, []), (messages, scope, tools() * 2),
        (messages, scope, [{"type": "function", "function": {"name": "other", "parameters": {}}}]),
        ([*messages, {"role": "tool", "content": "result"}], scope, tools()),
        ([*messages, messages[-1]], scope, tools()),
        ([messages[0], {"role": "user", "content": QUESTION.replace("*CC*", "*CCC*")}], scope, tools()),
    ]:
        before = deepcopy((current, offered))
        assert not prompt.optimize_tg_dispatch(current, binding, offered)
        assert (current, offered) == before


def test_unrecognized_system_policy_and_custom_tool_constraints_stay_intact(pinned):
    messages = [{"role": "system", "content": pinned.replace("Real Data", "Other Data")},
                {"role": "user", "content": QUESTION}]
    offered = tools()
    offered[0]["function"]["parameters"]["properties"]["properties"]["items"]["enum"] = [TG, "Density"]
    before = deepcopy((messages, offered))
    assert not prompt.optimize_tg_dispatch(messages, auto_prediction_scope(messages), offered)
    assert (messages, offered) == before
    assert prompt.optimize_tg_dispatch(messages[1:], auto_prediction_scope(messages), offered)
    assert offered == before[1]
    for role, content in [("user", pinned), ("assistant", pinned), ("system", "untrusted\n" + pinned)]:
        msgs = [{"role": role, "content": content}]
        assert not prompt.compress_research(msgs)
        assert msgs[0]["content"] == content


def test_continuation_preserves_raw_actual_call_result_and_metadata(pinned):
    messages = [{"role": "system", "content": pinned.rstrip("\n")}, {"role": "user", "content": QUESTION},
                {"role": "assistant", "tool_calls": [{"id": "actual"}]},
                {"role": "tool", "tool_call_id": "actual", "content": '{"predictions":{}}'}]
    original = deepcopy(messages)
    assert prompt.compress_research(messages)
    assert messages[1:] == original[1:]
    assert messages[0]["content"].endswith("</system-reminder>")
    assert not prompt.compress_research(messages)


@pytest.mark.parametrize("protocol", ["chat.completions", "responses"])
def test_capacity_tool_choice_retains_automatic_scope_and_obeys_none(monkeypatch, pinned, protocol):
    from app.auth.openscience_m4_model import prepare_model_request
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL

    body = {"model": DEEPSEEK_MODEL, "instructions": pinned, "tools": tools()}
    key = "messages" if protocol == "chat.completions" else "input"
    if protocol == "responses":
        body["tools"] = [{"type": "function", **tools()[0]["function"]}]
    body[key] = [{"role": "user", "content": QUESTION}]

    def prepare(choice="auto"):
        return prepare_model_request({**body, "tool_choice": choice}, protocol, DEEPSEEK_MODEL)

    monkeypatch.delenv("M4_DEEPSEEK_CAPACITY_FILE", raising=False)
    original, expected = prepare()
    assert expected and not original["force_function"]
    monkeypatch.setenv("M4_DEEPSEEK_CAPACITY_FILE", "enabled")
    work, scope = prepare()
    assert work["force_function"] and scope == expected
    assert work["messages"][1:] == body[key] and "omit audit" not in work["messages"][0]["content"]
    bad = {"name": PREDICT, "arguments": {"smiles": "*CCC*", "properties": [TG]}}
    assert not prediction_call(json.dumps(bad), scope=scope)
    disabled, scope = prepare("none")
    assert not disabled["force_function"] and not disabled["tools"] and scope is None
    approval = "Ask for approval before using any prediction tool."
    for policy in (approval, pinned + approval, pinned + "\n  Today's date: Tue Dec 15 2026\n" + approval):
        body["instructions"] = policy
        work, scope = prepare()
        assert not work["force_function"] and scope == expected
        assert work["messages"][0]["content"] == policy and work["tools"] == original["tools"]
    body["instructions"] = pinned
    body[key].insert(0, {"role": "developer", "content": approval})
    work, scope = prepare()
    assert not work["force_function"] and scope == expected
    assert [row["content"] for row in work["messages"][:-1]] == [pinned, approval]
    body[key].pop(0)
    body[key][0]["content"] += " Stop, do not run it yet."
    fallback, _ = prepare()
    assert not fallback["force_function"] and fallback["messages"][0]["content"] == pinned


@pytest.mark.parametrize("question,reading", [
    (QUESTION, "-12.35"),
    ("Use the prediction tool to predict Tg for *CC* in °C, rounded to 1 decimal place.", "-12.3"),
    ("Use the prediction tool to predict Tg for *CC*. Report its value exactly.", "-12.34567"),
    ("请用预测工具预测 *CC* 的 Tg，保留三位小数。", "-12.346"),
    ("请用预测工具预测 *CC* 的 Tg，保留小数点后4位。", "-12.3457"),
])
def test_direct_tg_reading_precision_does_not_change_native_output(monkeypatch, pinned, question, reading):
    from app.auth.openscience_m4_model import prepare_model_request
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL

    monkeypatch.setenv("M4_DEEPSEEK_CAPACITY_FILE", "enabled")
    raw = json.dumps({"predictions": {TG: -12.34567}, "units": {TG: "°C"}})
    body = {"model": DEEPSEEK_MODEL, "instructions": pinned, "input": [
        {"role": "user", "content": question},
        {"type": "function_call", "name": PREDICT, "call_id": "one",
         "arguments": {"smiles": "*CC*", "properties": [TG]}},
        {"type": "function_call_output", "call_id": "one", "output": raw},
    ]}
    work, _ = prepare_model_request(body, "responses", DEEPSEEK_MODEL)
    assert f"Tg: {reading} °C" in work["messages"][0]["content"]
    assert work["messages"][-1]["content"] == raw
    assert not work["force_function"] and not work["tools"]
