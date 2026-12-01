// regionMask.ts — a sample's region of interest while it's being painted.
//
// A mask canvas at 1/scale of the SNAP image, the same size the server keeps
// (projects/regions.py). Painted pixels are opaque white and the rest
// transparent, so erasing is "destination-out" and each overlay is one
// composite. It's painted with a round brush or filled with a lasso, and every
// stroke, fill or clear is one undoable step. Undo replays the steps over the
// mask as last loaded or saved.

import {
  BRUSH_MAX,
  BRUSH_MIN,
  BRUSH_STEP,
  MAX_MASK_SIDE,
  REGION_DIM,
  REGION_EDGE,
  REGION_PAINT_DIM_ALPHA,
  REGION_TINT,
} from "./constants";
import type { Point } from "./types";

export type RegionTool = "brush" | "lasso";

type BrushOp = { kind: "brush"; erase: boolean; radius: number; points: Point[] }; // mask px
type Op = BrushOp | { kind: "lasso"; erase: boolean; points: Point[] } | { kind: "fill" } | { kind: "clear" };

/** The mask for a width x height SNAP image: scale is the smallest power of two
 * that brings the long side to MAX_MASK_SIDE or less. */
export function maskSize(width: number, height: number): { scale: number; w: number; h: number } {
  let scale = 1;
  while (Math.max(width, height) > MAX_MASK_SIDE * scale) scale *= 2;
  return { scale, w: Math.ceil(width / scale), h: Math.ceil(height / scale) };
}

/** One [ or ] press: the brush radius (a fraction of the image's long side). */
export function stepBrush(fraction: number, up: boolean): number {
  return Math.min(BRUSH_MAX, Math.max(BRUSH_MIN, up ? fraction * BRUSH_STEP : fraction / BRUSH_STEP));
}

/** The size slider (0–100) is logarithmic: small brushes need fine control. */
export const brushToSlider = (fraction: number) =>
  Math.round((100 * Math.log(fraction / BRUSH_MIN)) / Math.log(BRUSH_MAX / BRUSH_MIN));
export const sliderToBrush = (value: number) => BRUSH_MIN * (BRUSH_MAX / BRUSH_MIN) ** (value / 100);

function canvas(w: number, h: number): HTMLCanvasElement {
  const c = document.createElement("canvas");
  c.width = w;
  c.height = h;
  return c;
}

export class RegionMask {
  readonly imageWidth: number;
  readonly imageHeight: number;
  readonly scale: number;
  readonly w: number;
  readonly h: number;
  /** The server's version this was loaded from or last saved as (0: none yet). */
  version: number;
  /** False while a saved region is still on its way from the server. */
  ready: boolean;
  /** The saved region's edge (image px of the SNAP image), traced by the server. */
  outline: Point[][] | null = null;
  private readonly mask: HTMLCanvasElement;
  private readonly ctx: CanvasRenderingContext2D;
  private base: HTMLCanvasElement | null = null;
  private ops: Op[] = [];
  private undone: Op[] = [];
  private live: BrushOp | null = null;
  private readonly tint: HTMLCanvasElement;
  private readonly dim: HTMLCanvasElement;
  private stale = true;

  constructor(imageWidth: number, imageHeight: number, version = 0) {
    this.imageWidth = imageWidth;
    this.imageHeight = imageHeight;
    ({ scale: this.scale, w: this.w, h: this.h } = maskSize(imageWidth, imageHeight));
    this.version = version;
    this.ready = version === 0;
    this.mask = canvas(this.w, this.h);
    this.ctx = this.mask.getContext("2d", { willReadFrequently: true })!;
    this.tint = canvas(this.w, this.h);
    this.dim = canvas(this.w, this.h);
  }

  /** Painting not saved yet. */
  get dirty(): boolean {
    return this.ops.length > 0 || this.live !== null;
  }

  get canUndo(): boolean {
    return this.ops.length > 0;
  }

  get canRedo(): boolean {
    return this.undone.length > 0;
  }

  /** A saved mask from the server (white = in the region) becomes what's painted over. */
  load(image: CanvasImageSource): void {
    this.ctx.globalCompositeOperation = "source-over";
    this.ctx.clearRect(0, 0, this.w, this.h);
    this.ctx.drawImage(image, 0, 0, this.w, this.h);
    const data = this.ctx.getImageData(0, 0, this.w, this.h);
    const px = data.data;
    for (let i = 0; i < px.length; i += 4) {
      const on = px[i] >= 128 && px[i + 3] >= 128;
      px[i] = px[i + 1] = px[i + 2] = 255;
      px[i + 3] = on ? 255 : 0;
    }
    this.ctx.putImageData(data, 0, 0);
    this.markSaved(this.version);
    this.ready = true;
  }

  // ------------------------------------------------------------------ //
  // Painting (coordinates in image px)
  // ------------------------------------------------------------------ //
  beginBrush(x: number, y: number, radius: number, erase: boolean): void {
    this.live = { kind: "brush", erase, radius: radius / this.scale, points: [[x / this.scale, y / this.scale]] };
    this.undone = [];
    this.stroke(this.live, 0);
  }

  extendBrush(x: number, y: number): void {
    const live = this.live;
    if (!live) return;
    live.points.push([x / this.scale, y / this.scale]);
    this.stroke(live, live.points.length - 2);
  }

  endBrush(): void {
    if (this.live) this.ops.push(this.live);
    this.live = null;
  }

  lasso(points: Point[], erase: boolean): void {
    if (points.length < 3) return;
    this.perform({ kind: "lasso", erase, points: points.map(([x, y]) => [x / this.scale, y / this.scale]) });
  }

  fillAll(): void {
    this.perform({ kind: "fill" });
  }

  clear(): void {
    this.perform({ kind: "clear" });
  }

  undo(): boolean {
    const op = this.ops.pop();
    if (!op) return false;
    this.undone.push(op);
    this.ctx.globalCompositeOperation = "source-over";
    this.ctx.clearRect(0, 0, this.w, this.h);
    if (this.base) this.ctx.drawImage(this.base, 0, 0);
    for (const o of this.ops) this.draw(o);
    this.stale = true;
    return true;
  }

  redo(): boolean {
    const op = this.undone.pop();
    if (!op) return false;
    this.ops.push(op);
    this.draw(op);
    return true;
  }

  private perform(op: Op): void {
    this.endBrush();
    this.ops.push(op);
    this.undone = [];
    this.draw(op);
  }

  private draw(op: Op): void {
    const ctx = this.ctx;
    if (op.kind === "brush") {
      this.stroke(op, 0);
      return;
    }
    if (op.kind === "clear") {
      ctx.clearRect(0, 0, this.w, this.h);
    } else if (op.kind === "fill") {
      ctx.globalCompositeOperation = "source-over";
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, this.w, this.h);
    } else {
      ctx.globalCompositeOperation = op.erase ? "destination-out" : "source-over";
      ctx.fillStyle = "#ffffff";
      ctx.beginPath();
      ctx.moveTo(op.points[0][0], op.points[0][1]);
      for (const [x, y] of op.points.slice(1)) ctx.lineTo(x, y);
      ctx.closePath();
      ctx.fill();
      ctx.globalCompositeOperation = "source-over";
    }
    this.stale = true;
  }

  /** Stroke `op` from point `from` on: the whole stroke on replay, the newest
   * segment while painting. A press without a move paints one dot. */
  private stroke(op: BrushOp, from: number): void {
    const ctx = this.ctx;
    const pts = op.points;
    ctx.globalCompositeOperation = op.erase ? "destination-out" : "source-over";
    ctx.fillStyle = ctx.strokeStyle = "#ffffff";
    if (pts.length === 1) {
      ctx.beginPath();
      ctx.arc(pts[0][0], pts[0][1], op.radius, 0, Math.PI * 2);
      ctx.fill();
    } else {
      ctx.lineWidth = op.radius * 2;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.beginPath();
      ctx.moveTo(pts[from][0], pts[from][1]);
      for (let i = from + 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
      ctx.stroke();
    }
    ctx.globalCompositeOperation = "source-over";
    this.stale = true;
  }

  // ------------------------------------------------------------------ //
  // Saving
  // ------------------------------------------------------------------ //
  isEmpty(): boolean {
    const px = this.ctx.getImageData(0, 0, this.w, this.h).data;
    for (let i = 3; i < px.length; i += 4) if (px[i] >= 128) return false;
    return true;
  }

  toPNG(): Promise<Blob> {
    return new Promise((resolve, reject) => {
      this.mask.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("Couldn't encode the region."))), "image/png");
    });
  }

  markSaved(version: number): void {
    this.endBrush();
    this.version = version;
    this.base = canvas(this.w, this.h);
    this.base.getContext("2d")!.drawImage(this.mask, 0, 0);
    this.ops = [];
    this.undone = [];
    this.stale = true;
  }

  // ------------------------------------------------------------------ //
  // Showing it (ctx in image coordinates of an image of the sample)
  // ------------------------------------------------------------------ //
  /** While painting: the painted area tinted, the rest a little darker. */
  drawPainting(ctx: CanvasRenderingContext2D, imageWidth: number, imageHeight: number): void {
    this.refresh();
    ctx.save();
    ctx.globalAlpha = REGION_PAINT_DIM_ALPHA;
    this.stretch(ctx, this.dim, imageWidth, imageHeight);
    ctx.globalAlpha = 1;
    this.stretch(ctx, this.tint, imageWidth, imageHeight);
    ctx.restore();
  }

  /** While reviewing: everything outside the region darkened, and its edge
   * drawn 2 screen px wide (dark images hide darkening alone). */
  drawOutside(ctx: CanvasRenderingContext2D, imageWidth: number, imageHeight: number, viewScale: number): void {
    this.refresh();
    this.stretch(ctx, this.dim, imageWidth, imageHeight);
    if (!this.outline || this.dirty) return;
    const sx = imageWidth / this.imageWidth;
    const sy = imageHeight / this.imageHeight;
    const path = new Path2D();
    for (const ring of this.outline) {
      path.moveTo(ring[0][0] * sx, ring[0][1] * sy);
      for (let i = 1; i < ring.length; i++) path.lineTo(ring[i][0] * sx, ring[i][1] * sy);
      path.closePath();
    }
    ctx.save();
    ctx.strokeStyle = REGION_EDGE;
    ctx.lineWidth = 2 / viewScale;
    ctx.lineJoin = "round";
    ctx.stroke(path);
    ctx.restore();
  }

  private refresh(): void {
    if (!this.stale) return;
    for (const [layer, color, op] of [[this.tint, REGION_TINT, "destination-in"], [this.dim, REGION_DIM, "destination-out"]] as const) {
      const c = layer.getContext("2d")!;
      c.globalCompositeOperation = "source-over";
      c.clearRect(0, 0, this.w, this.h);
      c.fillStyle = color;
      c.fillRect(0, 0, this.w, this.h);
      c.globalCompositeOperation = op;
      c.drawImage(this.mask, 0, 0);
      c.globalCompositeOperation = "source-over";
    }
    this.stale = false;
  }

  /** The channels of a sample share one field of view; stretch in case their sizes differ. */
  private stretch(ctx: CanvasRenderingContext2D, layer: HTMLCanvasElement, imageWidth: number, imageHeight: number): void {
    const sx = (imageWidth / this.imageWidth) * this.scale;
    const sy = (imageHeight / this.imageHeight) * this.scale;
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(layer, 0, 0, this.w * sx, this.h * sy);
  }
}
