import { describe, expect, it } from "vitest";

import { BRUSH_DEFAULT, BRUSH_MAX, BRUSH_MIN } from "../constants";
import { brushToSlider, maskSize, sliderToBrush, stepBrush } from "../regionMask";

describe("region masks", () => {
  it("are at most 2048 px on their long side, like the server's", () => {
    expect(maskSize(600, 400)).toEqual({ scale: 1, w: 600, h: 400 });
    expect(maskSize(2448, 2460)).toEqual({ scale: 2, w: 1224, h: 1230 });
    expect(maskSize(5088, 4192)).toEqual({ scale: 4, w: 1272, h: 1048 });
  });

  it("brush sizes step by [ and ] within limits, and the slider round-trips", () => {
    expect(stepBrush(BRUSH_DEFAULT, true)).toBeCloseTo(BRUSH_DEFAULT * 1.25);
    expect(stepBrush(BRUSH_DEFAULT, false)).toBeCloseTo(BRUSH_DEFAULT / 1.25);
    expect(stepBrush(BRUSH_MAX, true)).toBe(BRUSH_MAX);
    expect(stepBrush(BRUSH_MIN, false)).toBe(BRUSH_MIN);
    expect(brushToSlider(BRUSH_MIN)).toBe(0);
    expect(brushToSlider(BRUSH_MAX)).toBe(100);
    expect(sliderToBrush(brushToSlider(BRUSH_DEFAULT))).toBeCloseTo(BRUSH_DEFAULT, 3);
  });
});
