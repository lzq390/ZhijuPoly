import assert from "node:assert/strict";

const twoPlaces = new Intl.NumberFormat("en-US", {
  useGrouping: false, minimumFractionDigits: 2, maximumFractionDigits: 2, roundingMode: "halfExpand",
});

// Compare decimals without converting the displayed string back to a binary float.
function decimalKey(token) {
  const [, sign, whole, fraction = "", exponent = "0"] = /^([+-]?)(\d*)(?:\.(\d+))?(?:e([+-]?\d+))?$/i.exec(token);
  const digits = (whole + fraction).replace(/^0+/, "");
  if (!digits) return "0";
  const significant = digits.replace(/0+$/, "");
  const power = Number(exponent) - fraction.length + digits.length - significant.length;
  return (sign === "-" ? "-" : "") + significant + "e" + power;
}

export function readPredictionAnswer(source, nativeValue, finish) {
  assert.equal(finish, "stop", "Prediction answer did not finish normally");
  assert.ok(Number.isFinite(nativeValue), "Missing numeric native prediction");
  const text = source.normalize("NFKC").replaceAll("−", "-").replace(/\*\*|__/g, "");
  assert.doesNotMatch(text, /[{}]|```|<\/?tool[\s_>]|capability_gateway_|query_time_ms/i, "Prediction answer echoed the tool protocol");
  const numbers = [...text.matchAll(/[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?/gi)];
  assert.equal(numbers.length, 1, "Expected a single temperature reading");
  const [{ 0: value, index }] = numbers;
  const prefix = text.slice(0, index);
  const clause = prefix.split(/[.!?;。！？；]/u).at(-1);
  assert.match(clause, /\bglass[\s-]+transition[\s-]+temperature\b|\bTg\b|玻璃化转变温度/iu, "Missing glass transition temperature label on the reading");
  assert.doesNotMatch(clause, /\bnot\b|不是|并非|并不/iu, "Temperature is negated");
  assert.doesNotMatch(prefix, /[A-Za-z0-9_.+-]$/, "Temperature is embedded in another token");
  assert.match(text.slice(index + value.length), /^\s*(?:°\s*C\b|degrees?\s+Celsius\b|摄氏度)/iu, "Expected degrees Celsius after the temperature");
  const exact = decimalKey(value) === decimalKey(String(nativeValue));
  const rounded = /^[+-]?\d+\.\d{2}$/.test(value) && decimalKey(value) === decimalKey(twoPlaces.format(String(nativeValue)));
  assert.ok(exact || rounded, "Temperature differs from both the native value and its two-decimal rounding");
  return { value, precision: exact ? "exact" : "rounded_2dp" };
}
