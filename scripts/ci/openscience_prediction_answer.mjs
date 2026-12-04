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

const property = /\bglass[\s-]+transition[\s-]+temperature\b|\bT[_\s]?g\b|玻璃化转变温度/iu;
const otherProperty = /\b(?:boiling|melting|decomposition|density|viscosity|permeability|tensile strength|elongation at break|Tm|Td|another property)\b|沸点|熔点|密度|黏度|分解温度|渗透性/iu;
const uncertain = /\b(?:not|rather than|instead of|either|or|between|above|below|less than|greater than)\b|[<>≤≥]|并非|不是|并不|可能为|或者|高于|低于/iu;
const sourcePrecision = /\b(?:(?:raw|exact|unrounded|elongated|full)(?:[ -]+(?:value|precision))?|tool[ -]+value)\b|原始值?|原值|精确值|完整精度/iu;
const roundedPrecision = /\brounded(?:\s+value|\s+to\s+two\s+decimal\s+places)?\b|四舍五入(?:后)?|保留两位(?:小数)?/iu;
const celsius = /^\s*(?:°\s*C(?![A-Za-z])|degrees?\s+Celsius\b|摄氏度)/iu;

function withoutMaterial(text, expectedSmiles) {
  if (!expectedSmiles) return text;
  // Identifiers can contain digits, parentheses and literal Markdown asterisks.
  // Recognize a declared material before consuming its characters as prose.
  const declaration = /(?:(?:\b(?:for|of)\s+(?:the\s+)?)?(?:\b(?:polymer\s+)?SMILES\s*[:=]?\s*|\bpolymer\s+(?=`|\*(?=[A-Za-z\[])))|\b(?:for|of)\s+(?=`|\*(?=[A-Za-z\[])))(?:`([^`\n]+)`|([^\s]+))/giu;
  return text.replace(declaration, (_match, quoted, plain) => {
    if (quoted !== undefined) {
      assert.equal(quoted, expectedSmiles, "The answer names a different polymer");
      return " ";
    }
    assert.ok(plain.startsWith(expectedSmiles) && /^[,.;:，。；：)]*$/u.test(plain.slice(expectedSmiles.length)),
      "The answer names a different polymer");
    return " " + plain.slice(expectedSmiles.length);
  });
}

export function readPredictionAnswer(source, nativeValue, finish, expectedSmiles) {
  assert.equal(finish, "stop", "Prediction answer did not finish normally");
  assert.ok(Number.isFinite(nativeValue), "Missing numeric native prediction");
  let text = source.normalize("NFKC").replaceAll("−", "-");
  assert.doesNotMatch(text, /[{}]|```|<\/?tool[\s_>]|capability_gateway_|query_time_ms/i, "Prediction answer echoed the tool protocol");
  text = withoutMaterial(text, expectedSmiles).replace(/\*\*|__|`/gu, "");
  // A stated display precision or a single invocation is metadata, not a measurement.
  text = text.replace(/\b2(?=\s+decimal places\b)/giu, "two").replace(/保留\s*2\s*位/gu, "保留两位")
    .replace(/\b1(?=\s+(?:(?:property[ -])?prediction\s+|tool\s+)?calls?\b)/giu, "one");
  assert.doesNotMatch(text, /\b(?:twice|(?:two|three|multiple|several)\s+(?:(?:property[ -])?prediction\s+|tool\s+)?calls?)\b|两次|多次/iu,
    "The answer claims repeated tool invocation");

  const numbers = [...text.matchAll(/[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?/gi)];
  assert.ok(numbers.length >= 1 && numbers.length <= 2, "Expected one Tg reading, optionally at a second precision");
  let primary, previousEnd = 0;
  for (const {0: value, index} of numbers) {
    const before = text.slice(previousEnd, index);
    assert.doesNotMatch(before, /[A-Za-z0-9_.+-]$/, "Temperature is embedded in another token");
    const unit = celsius.exec(text.slice(index + value.length));
    assert.ok(unit, "Each temperature must be explicitly in degrees Celsius");
    const precision = precisionOf(value, nativeValue);
    const descriptor = primary ? before : before.split(/[.!?;。！？；]/u).at(-1);
    assert.doesNotMatch(descriptor, otherProperty, "The reading names another property");
    assert.doesNotMatch(descriptor, uncertain, "The reading is negated, qualified as a limit, or ambiguous");
    if (!primary) {
      assert.match(descriptor, property, "Missing glass transition temperature label on the reading");
    } else {
      // The bridge connects representations of a single quantity. Disallow alternatives,
      // ranges, and new claims even when both numeric strings happen to match.
      const connection = descriptor.replace(property, "").replace(sourcePrecision, "").replace(roundedPrecision, "")
        .replace(/\b(?:and|is|was|value|approximately)\b|(?:约为|即为|约|即|为|和)/giu, "");
      assert.match(connection, /^[\s():;,.=|/，、。；：]*$/u, "Ambiguous or differently qualified second temperature");
    }
    if (sourcePrecision.test(descriptor)) assert.equal(precision, "exact", "Source precision must equal the native result");
    if (roundedPrecision.test(descriptor)) assert.match(value, /^[+-]?\d+\.\d{2}$/, "Rounded reading requires two decimal places");
    primary ??= { value, precision };
    previousEnd = index + value.length + unit[0].length;
  }
  const suffix = text.slice(previousEnd).replace(/^[\s),，]+/u, "").split(/[.!?;。！？；]/u)[0];
  if (/^(?:is|was|for|as|represents|denotes|actually|corresponds to)\b|^(?:是|为|对应|并非|不是)/iu.test(suffix)) {
    assert.doesNotMatch(suffix, otherProperty, "The reading is attributed to another property");
    assert.doesNotMatch(suffix, uncertain, "The trailing text contradicts the reading");
  }
  return primary;
}
