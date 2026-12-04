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

export function readPredictionAnswer(source, nativeValue, finish, expectedSmiles) {
  assert.equal(finish, "stop", "Prediction answer did not finish normally");
  assert.ok(Number.isFinite(nativeValue), "Missing numeric native prediction");
  let text = source.normalize("NFKC").replaceAll("−", "-").replace(/\*\*|__/g, "");
  assert.doesNotMatch(text, /[{}]|```|<\/?tool[\s_>]|capability_gateway_|query_time_ms/i, "Prediction answer echoed the tool protocol");
  // A SMILES may include digits. Remove a material qualifier only when its
  // case-sensitive identifier exactly matches the submitted tool input.
  if (expectedSmiles) {
    const material = /\b(?:for|of)\s+(?:(?:the\s+)?(?:polymer\s+SMILES|polymer|SMILES)\s*[:=]?\s+)?(?:`([^`\n]+)`|([^\s]+))/giu;
    text = text.replace(material, (mention, quoted, plain) => {
      if (quoted === expectedSmiles || plain === expectedSmiles) return "";
      if (plain?.startsWith(expectedSmiles)) {
        const punctuation = plain.slice(expectedSmiles.length);
        if (/^[.,:;]+$/.test(punctuation)) return punctuation;
      }
      return mention;
    });
  }
  // An adjacent parenthetical can give another precision of the same reading.
  const note = /\s*\(([^()]*)\)\s*[.。]?\s*$/u.exec(text);
  let primary = text;
  if (note && /\d/u.test(note[1])) {
    primary = text.slice(0, note.index);
    const [measurement, provenance, ...other] = note[1].trim().split(/\s*,\s*/u);
    assert.equal(other.length, 0, "Unexpected additional prediction annotations");
    if (provenance !== undefined) {
      assert.match(provenance, /^from (?:a |the )?(?:(?:single|one|1) )?(?:(?:property[ -])?prediction|tool)(?: (?:tool|call|output|result))+$/iu,
        "Expected attribution to the prediction tool");
    }
    const alternate = /^(?:(tool value|raw(?: value)?|exact(?: value)?|unrounded(?: value)?|rounded(?: value| to two decimal places)?)\s*[:=]?\s*)?([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?)\s*(?:°\s*C\b|degrees?\s+Celsius\b|摄氏度)$/iu.exec(measurement);
    assert.ok(alternate, "Expected a second Celsius representation of the same temperature");
    const [, label, value] = alternate;
    const actualPrecision = precisionOf(value, nativeValue);
    if (/^rounded/i.test(label)) {
      assert.match(value, /^[+-]?\d+\.\d{2}$/, "The rounded annotation requires two decimal places");
    } else if (label) {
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
  if (primary !== text) assert.equal(after.slice(unit[0].length).trim(), "", "The annotation must directly follow the temperature");
  return { value, precision: precisionOf(value, nativeValue) };
}
