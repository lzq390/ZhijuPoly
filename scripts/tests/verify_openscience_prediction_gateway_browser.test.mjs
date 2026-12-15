import assert from "node:assert/strict";
import test from "node:test";
import { readPredictionAnswer } from "../ci/openscience_prediction_answer.mjs";

const answer = value => `The predicted glass transition temperature is ${value} °C.`;

test("verifies the value and Celsius unit in the same Markdown or rendered table row", () => {
  const expected = { value: "73.71", precision: "rounded_2dp" };
  const check = text => readPredictionAnswer(text, 73.70632, "stop", "*CCCCC*");
  const header = "| Property | Value | Unit |\n|---|---|---|";
  const row = "| Glass transition temperature | 73.70632 | °C |";
  const markdown = `**Glass transition temperature for \`*CCCCC*\`: 73.71 °C**

Tool result (single call, only that property requested):

${header}
${row}

Rounded to two decimals: **73.71 °C**`;
  const rendered = markdown.replaceAll("**", "").replaceAll("`", "")
    .replace(header, "Property\tValue\tUnit").replace(row, "Glass transition temperature\t73.70632\t°C");
  assert.deepEqual(check(markdown), expected);
  assert.deepEqual(check(rendered), expected);
  assert.deepEqual(check("Unit | Value | Property\n:---|---:|---\n°C | 73.71 | Tg"), expected);
  for (const source of [markdown, rendered]) {
    const data = source === markdown ? row : "Glass transition temperature\t73.70632\t°C";
    for (const invalid of [
      data.replace("Glass transition temperature", "Boiling point"), data.replace("°C", "°F"),
      data.replace("°C", "°C / °F"), data.replace("73.70632", "73.71632"), data.replace("73.70632", ""),
      data.replace("73.70632", "73.71 °C (full value 73.70632)"),
      data.replace("°C", "\n°C"), data.replace("°C", "") + "\n°C",
    ]) assert.throws(() => check(source.replace(data, invalid)), assert.AssertionError, invalid);
  }
  assert.throws(() => check(markdown.replace("| Value | Unit |", "| Unit | Value |")), assert.AssertionError);
  assert.throws(() => check(markdown.replace(header + "\n", "")), assert.AssertionError);
});

test("allows full native precision and correct decimal rounding, including a trailing zero", () => {
  for (const [native, shown, precision] of [
    [70.4328, "70.4328", "exact"], [70.4328, "70.432800", "exact"],
    [70.4328, "70.43", "rounded_2dp"], [74.6038, "74.60", "rounded_2dp"],
    [1.005, "1.01", "rounded_2dp"], [-1.005, "-1.01", "rounded_2dp"],
    [9.995, "10.00", "rounded_2dp"], [-0.004, "0.00", "rounded_2dp"],
  ]) {
    assert.deepEqual(readPredictionAnswer(answer(shown), native, "stop"), { value: shown, precision });
  }
  assert.equal(readPredictionAnswer("玻璃化转变温度为 **−1.01 ℃**。", -1.005, "stop").value, "-1.01");
});

test("checks both source and display precision when the same temperature is annotated", () => {
  const text = "Glass transition temperature for *CC*: 70.43 °C (tool value 70.4328 °C).";
  assert.deepEqual(readPredictionAnswer(text, 70.4328, "stop"), { value: "70.43", precision: "rounded_2dp" });
  assert.equal(readPredictionAnswer("Tg: 74.6038 °C (rounded: 74.60 °C)", 74.6038, "stop").value, "74.6038");
  assert.deepEqual(readPredictionAnswer("Glass transition temperature for *CCC*: 74.60 °C (74.6038 °C).", 74.6038, "stop"),
    { value: "74.60", precision: "rounded_2dp" });
  const qualified = "The tool returned a glass transition temperature of 70.43 °C for the polymer SMILES `*CC*` (exact value: 70.4328 °C).";
  assert.equal(readPredictionAnswer(qualified, 70.4328, "stop", "*CC*").value, "70.43");
  assert.equal(readPredictionAnswer(qualified.replace("*CC*", "C1CC1"), 70.4328, "stop", "C1CC1").value, "70.43");
  assert.throws(() => readPredictionAnswer(qualified, 70.4328, "stop", "*CO*"), assert.AssertionError);
  const attributed = "The predicted glass transition temperature for polymer SMILES *CCC* is 74.60 °C (74.6038 °C, from a single property-prediction call).";
  assert.equal(readPredictionAnswer(attributed, 74.6038, "stop", "*CCC*").value, "74.60");
  for (const wrong of ["74.6039 °C, from a single property-prediction call", "74.6038 °C, from 2 calls", "74.6038 °C, or 90 °C"]) {
    assert.throws(() => readPredictionAnswer(attributed.replace("74.6038 °C, from a single property-prediction call", wrong),
      74.6038, "stop", "*CCC*"), assert.AssertionError);
  }
  for (const invalid of [
    text.replace("70.4328", "70.4300"), text.replace("70.43 °C", "70.44 °C"),
    text.replace("70.4328 °C", "70.4328 K"), text.replace("tool value", "boiling point"),
    text.replace("tool value", "rounded"), text.replace("70.4328", "70.43"),
    text.replace("(tool", "or another property (tool"),
    text.replace("tool value 70.4328", "71.4328"), text.replace("tool value 70.4328 °C", "70.4328 K"),
  ]) assert.throws(() => readPredictionAnswer(invalid, 70.4328, "stop"), assert.AssertionError);
});

test("accepts binary64 display noise only in the annotation of a verified two-decimal answer", () => {
  const native = 73.48111999999999;
  const reply = "Glass transition temperature for `*CCCC*`: **73.48 °C** (tool value 73.48112 °C, rounded to two decimals).";
  assert.equal(readPredictionAnswer(reply, native, "stop", "*CCCC*").value, "73.48");
  const separate = "Glass transition temperature: 73.71 °C (rounded to two decimal places; raw value 73.70632 °C).";
  assert.equal(readPredictionAnswer(separate, 73.70632, "stop").value, "73.71");
  assert.throws(() => readPredictionAnswer(separate.replace("raw value", "rounded value"), 73.70632, "stop"));
  for (const bad of [reply.replace("73.48112", "73.48113"), reply.replace("73.48 °C", "73.49 °C"),
    reply.replace("73.48112", "73.481120000000001"), answer("73.48112")]) {
    assert.throws(() => readPredictionAnswer(bad, native, "stop", "*CCCC*"), assert.AssertionError);
  }
});

test("rejects close values, partial numbers, ambiguous readings and missing units", () => {
  for (const s of [
    answer("70.44"), answer("70.432"), answer("70.4300"), answer("170.43"),
    answer("70.432800000000001"), answer("7.043e0"), answer("X70.43"),
    "The glass transition temperature is 70.43.", "Tg: 70.43 K.",
    "The glass transition temperature is 70.43 °C or 72.00 °C.",
    "The glass transition temperature is missing. The boiling point is 70.43 °C.",
    "The glass transition temperature is not 70.43 °C.",
    "The density is 70.43 °C.",
  ]) {
    assert.throws(() => readPredictionAnswer(s, 70.4328, "stop"), assert.AssertionError);
  }
  assert.throws(() => readPredictionAnswer(answer("74.6"), 74.6038, "stop"), assert.AssertionError);
  assert.throws(() => readPredictionAnswer(answer("-1.00"), -1.005, "stop"), assert.AssertionError);
});

test("rejects truncated replies and serialized tool output even when they contain an allowed numeral", () => {
  assert.throws(() => readPredictionAnswer(answer("74.60"), 74.6038, "length"), /finish normally/);
  for (const s of [
    '<tool_response>{"predictions":{"Glass transition temperature":74.60',
    '{"Glass transition temperature":"74.60 °C"}',
    "capability_gateway_predict_polymer_properties returns glass transition temperature 74.60 °C.",
  ]) {
    assert.throws(() => readPredictionAnswer(s, 74.6038, "stop"), /tool protocol/);
  }
});

test("checks each Celsius measurement independently of a trailing material or provenance note", () => {
  const deployed = "The tool returned a glass transition temperature of **70.43 °C** (elongated value 70.4328 °C) for the polymer SMILES `*CC*`, queried once with only that property requested.";
  const expected = { value: "70.43", precision: "rounded_2dp" };
  assert.deepEqual(readPredictionAnswer(deployed, 70.4328, "stop", "*CC*"), expected);
  assert.deepEqual(readPredictionAnswer("玻璃化转变温度为 **70.43 ℃**，原值：7.04328e1 摄氏度。", 70.4328, "stop"), expected);
  assert.deepEqual(readPredictionAnswer("| Tg | 70.43 °C | 70.4328 ℃ |", 70.4328, "stop"), expected);
  assert.deepEqual(readPredictionAnswer("Tg: 70.43 °C. Other properties were not requested.", 70.4328, "stop"), expected);
  for (const invalid of [
    deployed.replace("70.43 °C", "70.44 °C"), deployed.replace("70.4328", "70.4329"),
    deployed.replace("70.4328 °C", "70.4328 K"), deployed.replace("elongated value", "boiling point"),
    deployed.replace("elongated value", "or another value"), deployed.replace("once", "twice"),
    deployed.replace("70.4328", "70.43"), deployed.replace("*CC*", "*CO*"),
    "Tg: 70.43 °C to 70.4328 °C", "Tg: 70.43 °C; viscosity: 70.4328 °C",
    "Tg: 70.43 °C is the boiling point", "Tg: <70.43 °C",
  ]) assert.throws(() => readPredictionAnswer(invalid, 70.4328, "stop", "*CC*"), assert.AssertionError);
});

test("accepts equivalent Tg readings with free-form attribution in either language", () => {
  const expected = { value: "74.60", precision: "rounded_2dp" };
  const check = text => assert.deepEqual(readPredictionAnswer(text, 74.6038, "stop", "*CCC*"), expected);
  for (const source of [
    "tool output:", "the inference service reported", "according to the entry in the run log,",
    "copied from the instrument record shared with the reader:", "供核对，预测记录中的数值为",
  ]) check(`Glass transition temperature for polymer SMILES \`*CCC*\`: **74.60 °C** (${source} 74.6038 °C).`);
  check("Tg: 74.60 °C. The service returned 74.6038 degrees Celsius; the reader sees 74.60 ℃.");
  check("玻璃化转变温度为 74.60 ℃（预测记录显示 7.46038e1 摄氏度）。");
  check("*CCC* has a Tg of 74.60 °C according to the raw data source (the recorded reading is 74.6038 °C).");
});

test("rejects conflicting claims even when both displayed numbers agree with the native result", () => {
  const invalid = [
    "tool output: 74.6039 °C", "tool output: 74.6038 K", "Kelvin reading: 74.6038 °C",
    "the flash point was 74.6038 °C", "its Tm was 74.6038 °C", "the viscosity was 74.6038 °C",
    "for polymer SMILES \`*CO*\`, 74.6038 °C", "the value for another material is 74.6038 °C",
    "instead of 74.6038 °C", "alternatively 74.6038 °C", "the lower bound is 74.6038 °C",
    "through 74.6038 °C", "to approximately 74.6038 °C", "/ 74.6038 °C", "区间至 74.6038 ℃", "或 74.6038 ℃",
    "the measured value was not 74.6038 °C", "the rounded value was 74.6038 °C",
    "原始值为 74.60 ℃", "the result was 74.6038 °C, queried multiple times",
  ];
  for (const claim of invalid) {
    const text = `Tg: 74.60 °C (${claim}).`;
    assert.throws(() => readPredictionAnswer(text, 74.6038, "stop", "*CCC*"), assert.AssertionError, text);
  }
  for (const text of ["*CO* has a Tg of 74.60 °C.", "Tg: 74.60 °C / °F.", "Tg: 74.60 °C (not the actual reading)."]) {
    assert.throws(() => readPredictionAnswer(text, 74.6038, "stop", "*CCC*"), assert.AssertionError, text);
  }
});

test("distinguishes a rounding source from its display and from precision annotations", () => {
  const from = "Glass transition temperature: 115.68 °C (rounded to two decimal places from 115.67732 °C).";
  const source = 115.67731999999998;
  assert.equal(readPredictionAnswer(from, source, "stop").value, "115.68");
  const metadata = "Glass transition temperature: 92.68 °C. The tool returned 92.6839533333333 °C (reported with 2-decimal rounding).";
  assert.equal(readPredictionAnswer(metadata, 92.6839533333333, "stop").value, "92.68");
  for (const invalid of [
    from.replace("115.67732", "115.68"), from.replace("115.67732", "115.67733"),
    from.replace("115.67732 °C", "115.67732"), from.replace("115.68 °C", "115.69 °C"),
    from.replace("115.67732 °C", "115.67732 K"), from.replace("rounded to two decimal places from", "rounded value"),
  ]) assert.throws(() => readPredictionAnswer(invalid, source, "stop"), assert.AssertionError, invalid);
  assert.throws(() => readPredictionAnswer(metadata.replace("2-decimal", "3-decimal"), 92.6839533333333, "stop"));
});

test("recognizes one tool call and material attribution without accepting conflicting structures or counts", () => {
  const labeled = "Glass transition temperature: 73.71 °C (tool value: 73.70632 °C)\n\n- Polymer SMILES: *CCCCC*\n- Tool calls: 1";
  const note = "Glass transition temperature: 87.01 °C. The polymer SMILES was provided by you as the query input.";
  for (const text of [labeled, labeled.replaceAll("- ", "")])
    assert.equal(readPredictionAnswer(text, 73.70632, "stop", "*CCCCC*").value, "73.71");
  assert.equal(readPredictionAnswer(note, 87.01322000000002, "stop", "*CC*").value, "87.01");
  for (const bad of ["2", "11", "1.5", "1 or 2", "1 K"]) {
    assert.throws(() => readPredictionAnswer(labeled.replace("calls: 1", "calls: " + bad), 73.70632, "stop", "*CCCCC*"));
  }
  for (const bad of [note + " Polymer *CO*.", note.replace("was provided by you", "*CCC* was provided by you"),
    note.replace("query input", "query input: *CO*")]) {
    assert.throws(() => readPredictionAnswer(bad, 87.01322000000002, "stop", "*CC*"), assert.AssertionError);
  }
});

test("a correct primary answer does not excuse omitted units or a truncated raw reading", () => {
  for (const [text, native] of [
    ["Tg: 114.29 °C (raw 114.28545333333334).", 114.28545333333334],
    ["Tg: 87.01 °C (87.0132 °C as returned).", 87.01322000000002],
    ["Tg: 114.29 °C (114.28545… °C, °C).", 114.28545333333334],
    ["Tg: 86.02 °C (tool value 86.02085333… °C, units reported as °C).", 86.02085333333335],
    ["Tg: 90.77 °C (tool value 90.76775 °C, reported in °C as returned).", 90.76775333333333],
  ]) assert.throws(() => readPredictionAnswer(text, native, "stop"), assert.AssertionError, text);
});
