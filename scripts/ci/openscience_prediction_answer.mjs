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

function precisionOf(value, nativeValue) {
  if (decimalKey(value) === decimalKey(String(nativeValue))) return "exact";
  if (/^[+-]?\d+\.\d{2}$/.test(value) && decimalKey(value) === decimalKey(twoPlaces.format(String(nativeValue)))) return "rounded_2dp";
  assert.fail("Temperature differs from both the native value and its two-decimal rounding");
}

export function readPredictionAnswer(source, nativeValue, finish) {
  assert.equal(finish, "stop", "Prediction answer did not finish normally");
  assert.ok(Number.isFinite(nativeValue), "Missing numeric native prediction");
  const text = source.normalize("NFKC").replaceAll("−", "-").replace(/\*\*|__/g, "");
  assert.doesNotMatch(text, /[{}]|```|<\/?tool[\s_>]|capability_gateway_|query_time_ms/i, "Prediction answer echoed the tool protocol");
  // An adjacent parenthetical can give another precision of the same reading.
  const annotation = /\s*\(\s*(?:(tool value|raw(?: value)?|exact(?: value)?|unrounded(?: value)?|rounded(?: value| to two decimal places)?)\s*[:=]?\s*)?([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?)\s*(?:°\s*C\b|degrees?\s+Celsius\b|摄氏度)\s*\)\s*[.。]?\s*$/iu.exec(text);
  const primary = annotation ? text.slice(0, annotation.index) : text;
  if (annotation) {
    const actualPrecision = precisionOf(annotation[2], nativeValue);
    if (/^rounded/i.test(annotation[1])) {
      assert.match(annotation[2], /^[+-]?\d+\.\d{2}$/, "The rounded annotation requires two decimal places");
    } else if (annotation[1]) {
      assert.equal(actualPrecision, "exact", "The stated source value must equal the native reading");
    }
  }
  const numbers = [...primary.matchAll(/[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?/gi)];
  assert.equal(numbers.length, 1, "Expected a single temperature reading");
  const [{ 0: value, index }] = numbers;
  const prefix = primary.slice(0, index);
  const clause = prefix.split(/[.!?;。！？；]/u).at(-1);
  assert.match(clause, /\bglass[\s-]+transition[\s-]+temperature\b|\bTg\b|玻璃化转变温度/iu, "Missing glass transition temperature label on the reading");
  assert.doesNotMatch(clause, /\bnot\b|不是|并非|并不/iu, "Temperature is negated");
  assert.doesNotMatch(prefix, /[A-Za-z0-9_.+-]$/, "Temperature is embedded in another token");
  const after = primary.slice(index + value.length);
  const unit = /^\s*(?:°\s*C\b|degrees?\s+Celsius\b|摄氏度)/iu.exec(after);
  assert.ok(unit, "Expected degrees Celsius after the temperature");
  if (annotation) assert.equal(after.slice(unit[0].length).trim(), "", "The annotation must directly follow the temperature");
  return { value, precision: precisionOf(value, nativeValue) };
}
