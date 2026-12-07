import { useMemo } from "react";
import { cn } from "../lib/utils";

type StructureSvgProps = {
  svg: string;
  alt?: string;
  className?: string;
  imageClassName?: string;
  fillContainer?: boolean;
  transparentBackground?: boolean;
  /**
   * Crop the empty bands above and below the drawing. The canvas width is kept, so the
   * drawing never grows past what fitting the original canvas to the width would give.
   * Needs layout (getBBox); where that is missing the SVG is left as it is.
   */
  cropToDrawingHeight?: boolean;
};

function parseSvgLength(value: string | null) {
  if (value == null) return null;
  const parsed = Number.parseFloat(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function isWhiteSvgFill(value: string) {
  const normalized = value.toLowerCase().replace(/\s+/g, "");
  return ["white", "#fff", "#ffffff", "rgb(255,255,255)", "rgba(255,255,255,1)"].includes(normalized);
}

function readCanvas(root: Element) {
  const viewBox = (root.getAttribute("viewBox") ?? "")
    .trim()
    .split(/[\s,]+/)
    .map(Number)
    .filter(Number.isFinite);
  return {
    x: viewBox.length === 4 ? viewBox[0] : 0,
    y: viewBox.length === 4 ? viewBox[1] : 0,
    width: viewBox.length === 4 ? viewBox[2] : parseSvgLength(root.getAttribute("width")),
    height: viewBox.length === 4 ? viewBox[3] : parseSvgLength(root.getAttribute("height"))
  };
}

/** Margin kept around the drawing when cropping, in SVG user units. */
const CROP_MARGIN = 6;

function cropStructureSvgToDrawingHeight(svg: string) {
  if (typeof DOMParser === "undefined" || typeof XMLSerializer === "undefined" || typeof document === "undefined") {
    return svg;
  }
  const parsed = new DOMParser().parseFromString(svg, "image/svg+xml");
  const root = parsed.documentElement;
  if (root.localName !== "svg" || parsed.querySelector("parsererror")) return svg;
  const canvas = readCanvas(root);
  if (canvas.width == null || canvas.height == null) return svg;

  // Measure a copy off screen; a drawing still on a full-canvas background measures as the whole canvas.
  const probe = document.importNode(root, true) as unknown as SVGGraphicsElement;
  if (typeof probe.getBBox !== "function") return svg;
  const host = document.createElement("div");
  host.style.cssText = "position:fixed;left:-10000px;top:0;visibility:hidden;pointer-events:none";
  host.appendChild(probe);
  document.body.appendChild(host);
  let box: { y: number; height: number } | null = null;
  try {
    box = probe.getBBox();
  } catch {
    box = null;
  } finally {
    host.remove();
  }
  if (!box || !(box.height > 0)) return svg;

  const top = Math.max(canvas.y, box.y - CROP_MARGIN);
  const bottom = Math.min(canvas.y + canvas.height, box.y + box.height + CROP_MARGIN);
  const height = Math.round((bottom - top) * 100) / 100;
  if (!(height > 0) || height >= canvas.height - 1) return svg;

  const unit = /px\s*$/i.test(root.getAttribute("height") ?? "") ? "px" : "";
  root.setAttribute("viewBox", `${canvas.x} ${Math.round(top * 100) / 100} ${canvas.width} ${height}`);
  root.setAttribute("width", `${canvas.width}${unit}`);
  root.setAttribute("height", `${height}${unit}`);
  return new XMLSerializer().serializeToString(root);
}

function makeStructureSvgBackgroundTransparent(svg: string) {
  if (typeof DOMParser === "undefined" || typeof XMLSerializer === "undefined") return svg;

  const document = new DOMParser().parseFromString(svg, "image/svg+xml");
  const root = document.documentElement;
  if (root.localName !== "svg" || document.querySelector("parsererror")) return svg;

  const background = Array.from(root.children).find(
    (child) => !["defs", "metadata", "title"].includes(child.localName)
  );
  if (!background || background.localName !== "rect") return svg;

  const inlineStyle = background.getAttribute("style") ?? "";
  const styleFill = inlineStyle.match(/(?:^|;)\s*fill\s*:\s*([^;]+)/i)?.[1] ?? "";
  const fill = background.getAttribute("fill") ?? styleFill;
  if (!isWhiteSvgFill(fill)) return svg;

  const {
    x: canvasX,
    y: canvasY,
    width: canvasWidth,
    height: canvasHeight
  } = readCanvas(root);
  const rectX = parseSvgLength(background.getAttribute("x")) ?? 0;
  const rectY = parseSvgLength(background.getAttribute("y")) ?? 0;
  const rectWidth = parseSvgLength(background.getAttribute("width"));
  const rectHeight = parseSvgLength(background.getAttribute("height"));
  const nearlyEqual = (left: number, right: number) => Math.abs(left - right) < 0.01;

  if (
    canvasWidth == null ||
    canvasHeight == null ||
    rectWidth == null ||
    rectHeight == null ||
    !nearlyEqual(rectX, canvasX) ||
    !nearlyEqual(rectY, canvasY) ||
    !nearlyEqual(rectWidth, canvasWidth) ||
    !nearlyEqual(rectHeight, canvasHeight)
  ) {
    return svg;
  }

  background.remove();
  return new XMLSerializer().serializeToString(root);
}

export function StructureSvg({
  svg,
  alt = "2D structure",
  className,
  imageClassName,
  fillContainer = false,
  transparentBackground = false,
  cropToDrawingHeight = false
}: StructureSvgProps) {
  const src = useMemo(() => {
    const trimmedSvg = svg.trim();
    let renderedSvg = transparentBackground
      ? makeStructureSvgBackgroundTransparent(trimmedSvg)
      : trimmedSvg;
    if (cropToDrawingHeight) renderedSvg = cropStructureSvgToDrawingHeight(renderedSvg);
    return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(renderedSvg)}`;
  }, [svg, transparentBackground, cropToDrawingHeight]);

  return (
    <div className={cn(fillContainer && "relative", className)}>
      <img
        src={src}
        alt={alt}
        className={cn(
          "mx-auto block max-h-full w-full max-w-full object-contain",
          fillContainer ? "absolute inset-0 h-full" : "h-auto",
          imageClassName
        )}
        decoding="async"
        draggable={false}
        loading="lazy"
        referrerPolicy="no-referrer"
      />
    </div>
  );
}
