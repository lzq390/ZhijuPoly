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

function precisionOf(value, nativeValue, primary) {
  if (decimalKey(value) === decimalKey(String(nativeValue))) return "exact";
  if (/^[+-]?\d+\.\d{2}$/.test(value) && decimalKey(value) === decimalKey(twoPlaces.format(String(nativeValue)))) return "rounded_2dp";
  // A tool may serialize the adjacent binary64 value to a simple decimal
  // (e.g. 73.48111999999999 -> 73.48112). Only allow it as an annotation
  // of an already verified two-decimal answer, and only within one ULP.
  if (primary?.precision === "rounded_2dp" && nativeValue !== 0 &&
      decimalKey(value) === decimalKey(nativeValue.toPrecision(15)) &&
      Math.abs(Number(value) - nativeValue) <= 2 ** (Math.floor(Math.log2(Math.abs(nativeValue))) - 52))
    return "native_display";
  assert.fail("Temperature differs from both the native value and its two-decimal rounding");
}

const property = /\bglass[\s-]+transition[\s-]+temperature\b|\bT[_\s]?g\b|玻璃化转变温度/iu;
const otherProperty = /\b(?:boiling|melting|crystalli[sz]ation|softening|freezing|decomposition|degradation|flash point|density|viscosity|permeability|tensile (?:stress|strength)|elongation at break|Tm|Td|(?:another|different|alternative) (?:property|polymer|material))\b|沸点|熔点|密度|黏度|分解温度|结晶温度|渗透性|另一(?:性质|属性|材料)/iu;
const uncertain = /\b(?:not|isn['’]t|wasn['’]t|(?:might|may|could) be|rather than|instead of|either|or|alternatively|versus|vs|compared (?:to|with)|between|range[ds]?|ranging|interval|minimum|maximum|upper bound|lower bound|at most|at least|above|below|less than|greater than)\b|[<>≤≥±]|并非|不是|并不|可能为|或|区间|范围|高于|低于|不超过|至少|至多/iu;
const otherUnit = /°\s*[FK]\b|\b(?:fahrenheit|kelvins?)\b|华氏|开尔文/iu;
// A bare connector can make two equivalent-looking numbers the endpoints of a
// range. Words inside source descriptions such as "according to" are unrelated.
const rangeConnector = /^[\s([,，]*(?:(?:to|through|up to|down to|至|到)(?:\s+(?:about|exactly|approximately))?|[-–—~～/])[\s)\],，]*$/iu;
const sourcePrecision = /\b(?:(?:raw|exact|unrounded|elongated|full)[ -]+(?:value|precision|reading|result|temperature|Tg)|tool[ -]+value)\b|\b(?:raw|exact|unrounded)\s*[:=]\s*$|原始值|原值|精确值|完整精度/iu;
const roundedPrecision = /\brounded(?:\s+value|\s+to\s+two\s+decimal\s+places)?\b|四舍五入(?:后)?|保留两位(?:小数)?/iu;
const roundedFrom = /\brounded\s+to\s+two\s+decimal\s+places\s+from\s*$/iu;
const celsius = /^\s*(?:°\s*C(?![A-Za-z])|degrees?\s+Celsius\b|摄氏度)/iu;

function joinTemperatureTableCells(text) {
  const lines = text.split("\n");
  for (let i = 0; i < lines.length; i++) {
    const delimiter = lines[i].includes("|") ? "|" : "\t";
    if (!lines[i].includes(delimiter)) continue;
    const cells = line => (delimiter === "|" ? line.trim().replace(/^\||\|$/g, "") : line)
      .split(delimiter).map(cell => cell.trim());
    const header = cells(lines[i]).map(label => label.toLowerCase());
    const valueColumn = header.indexOf("value"), unitColumn = header.indexOf("unit"), propertyColumn = header.indexOf("property");
    if (header.length !== 3 || [valueColumn, unitColumn, propertyColumn].includes(-1)) continue;
    if (delimiter === "|") {
      const divider = cells(lines[i + 1] ?? "");
      if (divider.length !== 3 || !divider.every(cell => /^:?-{3,}:?$/.test(cell))) continue;
      i++;
    }
    // A rendered table separates cells with tabs. In Markdown the pipes must
    // only join a number to the declared unit column of that same data row.
    while (lines[i + 1]?.includes(delimiter)) {
      const row = cells(lines[++i]);
      assert.equal(row.length, 3, "Prediction table row does not match its header");
      const label = row[propertyColumn], unit = row[unitColumn];
      assert.equal(label.match(property)?.[0], label, "Prediction table row names another property");
      assert.equal(unit.match(celsius)?.[0], unit, "Prediction table row must specify degrees Celsius");
      assert.match(row[valueColumn], /^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?$/iu,
        "Prediction table row must contain one numeric measurement");
      lines[i] = `${label}: ${row[valueColumn]} ${unit}`;
    }
  }
  return lines.join("\n");
}

function withoutMaterial(text, expectedSmiles) {
  if (!expectedSmiles) return text;
  // Identifiers can contain digits, parentheses and literal Markdown asterisks.
  // Recognize a declared material before consuming its characters as prose.
  const declaration = /(?:(?:\b(?:for|of)\s+(?:the\s+)?)?(?:\b(?:polymer\s+)?SMILES\s*[:=]?\s*|\bpolymer\s+(?=`|\*(?=[A-Za-z\[])))|\b(?:for|of)\s+(?=`|\*(?=[A-Za-z\[])))(?:`([^`\n]+)`|([^\s]+))/giu;
  const unlabelled = /(?<!\*)\*(?:(?:Cl|Br|Si|[BCNOPSFIbcnops])|\[[^\[\]*\s]+\]|[0-9=()#@+\-\\/%:])+\*(?!\*)/gu;
  // A sentence about who supplied the input does not declare a SMILES string.
  // Keep checking any actual structure mentioned elsewhere in the answer.
  const attribution = /\b(?:polymer\s+)?SMILES\s+(?:was|is)\s+(?:provided|supplied)\s+by\s+(?:you|the user)(?:\s+as\s+(?:the\s+)?(?:query\s+)?input)?(?=\s*(?:[.!?]|$))/giu;
  return text.replace(attribution, "input").replace(declaration, (_match, quoted, plain) => {
    if (quoted !== undefined) {
      assert.equal(quoted, expectedSmiles, "The answer names a different polymer");
      return " ";
    }
    assert.ok(plain.startsWith(expectedSmiles) && /^[,.;:，。；：)]*$/u.test(plain.slice(expectedSmiles.length)),
      "The answer names a different polymer");
    return " " + plain.slice(expectedSmiles.length);
  }).replace(unlabelled, smiles => {
    assert.equal(smiles, expectedSmiles, "The answer names a different polymer");
    return " ";
  });
}

export function readPredictionAnswer(source, nativeValue, finish, expectedSmiles) {
  assert.equal(finish, "stop", "Prediction answer did not finish normally");
  return readPredictionReading(source, nativeValue, expectedSmiles);
}

// An independently visible reading does not certify a completed model answer.
export function readPredictionReading(source, nativeValue, expectedSmiles) {
  assert.ok(Number.isFinite(nativeValue), "Missing numeric native prediction");
  let text = source.normalize("NFKC").replaceAll("−", "-");
  assert.doesNotMatch(text, /[{}]|```|<\/?tool[\s_>]|capability_gateway_|query_time_ms/i, "Prediction answer echoed the tool protocol");
  text = withoutMaterial(text, expectedSmiles).replace(/\*\*|__|`/gu, "");
  text = joinTemperatureTableCells(text);
  // A stated display precision or a single invocation is metadata, not a measurement.
  text = text.replace(/\b2(?=\s+decimal places\b|-decimal rounding\b)/giu, "two").replace(/保留\s*2\s*位/gu, "保留两位")
    .replace(/^([ \t]*(?:[-*+][ \t]+)?tool[ \t]+calls?[ \t]*:[ \t]*)1(?=[ \t]*$)/gimu, "$1one")
    .replace(/\b1(?=\s+(?:(?:property[ -])?prediction\s+|tool\s+)?calls?\b)/giu, "one");
  assert.doesNotMatch(text, /\b(?:twice|(?:two|three|multiple|several)\s+(?:(?:(?:property[ -])?prediction\s+|tool\s+)?calls?|times)|(?:queried|invoked|called) again)\b|两次|多次/iu,
    "The answer claims repeated tool invocation");

  const numbers = [...text.matchAll(/[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?/gi)];
  assert.ok(numbers.length, "Expected the Tg reading");
  let primary, previousEnd = 0;
  for (const {0: value, index} of numbers) {
    const before = text.slice(previousEnd, index);
    assert.doesNotMatch(before, /[A-Za-z0-9_.+-]$/, "Temperature is embedded in another token");
    const unit = celsius.exec(text.slice(index + value.length));
    assert.ok(unit, "Each temperature must be explicitly in degrees Celsius");
    const precision = precisionOf(value, nativeValue, primary);
    const descriptor = primary ? before : before.split(/[.!?;。！？；]/u).at(-1);
    assert.doesNotMatch(descriptor, otherProperty, "The reading names another property");
    assert.doesNotMatch(descriptor, uncertain, "The reading is negated, qualified as a limit, or ambiguous");
    assert.doesNotMatch(descriptor, otherUnit, "The reading is attributed to a different unit");
    if (!primary) {
      assert.match(descriptor, property, "Missing glass transition temperature label on the reading");
    } else {
      // Every stated temperature has independently matched the native result.
      // Prose attributing it to a source does not change the property, unit or value.
      assert.doesNotMatch(before, rangeConnector, "Two endpoints cannot confirm a scalar temperature");
    }
    const precisionClause = descriptor.split(/[;；.!?。！？]/u).at(-1);
    if (sourcePrecision.test(precisionClause)) assert.ok(["exact", "native_display"].includes(precision), "Source precision must equal the native result");
    if (roundedFrom.test(precisionClause)) {
      // In "X °C (rounded to two decimal places from Y °C)", X is the
      // displayed value and Y must independently match the source precision.
      assert.match(primary?.value ?? "", /^[+-]?\d+\.\d{2}$/, "Rounded reading requires two decimal places");
      assert.ok(["exact", "native_display"].includes(precision), "Rounding source must match the native result");
    } else if (roundedPrecision.test(precisionClause)) {
      assert.match(value, /^[+-]?\d+\.\d{2}$/, "Rounded reading requires two decimal places");
    }
    primary ??= { value, precision };
    previousEnd = index + value.length + unit[0].length;
  }
  const suffix = text.slice(previousEnd).replace(/^[\s(),，]+/u, "").split(/[.!?;。！？；]/u)[0];
  assert.doesNotMatch(suffix, /^\s*(?:\/|or\b|或)\s*(?:°?\s*[FK]\b|kelvin|fahrenheit|华氏|开尔文)/iu, "The final reading has conflicting units");
  if (/^(?:is|was|not|either|or|for|as|represents|denotes|actually|corresponds to)\b|^(?:是|为|或|对应|并非|不是)/iu.test(suffix)) {
    assert.doesNotMatch(suffix, otherProperty, "The reading is attributed to another property");
    assert.doesNotMatch(suffix, uncertain, "The trailing text contradicts the reading");
  }
  return primary;
}
