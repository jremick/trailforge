import { describe, expect, it } from "vitest";
import {
  GPS_ACCURACY_MAX_DISPLAY_M,
  GPS_LOCATE_DEFAULT_ZOOM,
  type UserLocationFix,
  buildAccuracyCircleGeoJson,
  computeLocateTargetZoom,
  computeScreenHeadingDeg,
  formatGpsErrorMessage,
  formatLocationAccuracy,
  getLocateButtonMeta,
  isValidGpsCoordinate,
  resolveLocateButtonClickAction,
  shouldAutoPanOnFix,
  shouldShowHeadingCone,
} from "./locationHelpers";
import { haversineDistanceM } from "./offline/recorderEngine";

const SAMPLE_FIX: UserLocationFix = {
  lat: -36.612,
  lon: 148.124,
  accuracy_m: 18,
  elev_m: 1210,
  speed_mps: 3.5,
  heading_deg: 135,
  timestamp: "2026-11-29T00:00:00.000Z",
};

describe("GPS locate helpers", () => {
  it("validates coordinates and computes locate target zoom without zooming out", () => {
    expect(isValidGpsCoordinate(-36.612, 148.124)).toBe(true);
    expect(isValidGpsCoordinate(-91, 148)).toBe(false);
    expect(isValidGpsCoordinate(-36, 181)).toBe(false);
    expect(isValidGpsCoordinate(Number.NaN, 148)).toBe(false);

    expect(computeLocateTargetZoom(6.5)).toBe(GPS_LOCATE_DEFAULT_ZOOM);
    expect(computeLocateTargetZoom(14.5)).toBe(14.5);
    expect(computeLocateTargetZoom(16.2)).toBe(16.2);
    expect(computeLocateTargetZoom(Number.NaN)).toBe(GPS_LOCATE_DEFAULT_ZOOM);
  });

  it("builds a meter-scaled GeoJSON accuracy circle and suppresses invalid or tiny radii", () => {
    expect(buildAccuracyCircleGeoJson(null).features).toHaveLength(0);
    expect(
      buildAccuracyCircleGeoJson({ ...SAMPLE_FIX, accuracy_m: null }).features
    ).toHaveLength(0);
    expect(
      buildAccuracyCircleGeoJson({ ...SAMPLE_FIX, accuracy_m: 3 }).features
    ).toHaveLength(0);

    const fc = buildAccuracyCircleGeoJson({ ...SAMPLE_FIX, accuracy_m: 100 }, 32);
    expect(fc.features).toHaveLength(1);
    const ring = fc.features[0]!.geometry.coordinates[0]!;
    expect(ring).toHaveLength(33);
    expect(ring[0]).toEqual(ring[ring.length - 1]);

    // Every vertex should lie ~100m from the GPS fix
    for (const [lon, lat] of ring) {
      const dist = haversineDistanceM(SAMPLE_FIX.lat, SAMPLE_FIX.lon, lat!, lon!);
      expect(dist).toBeGreaterThan(95);
      expect(dist).toBeLessThan(105);
    }

    // Clamps very coarse cell-tower fixes so the accuracy polygon stays bounded
    const clamped = buildAccuracyCircleGeoJson(
      { ...SAMPLE_FIX, accuracy_m: 25_000 },
      16
    );
    const clampedRing = clamped.features[0]!.geometry.coordinates[0]!;
    const distClamped = haversineDistanceM(
      SAMPLE_FIX.lat,
      SAMPLE_FIX.lon,
      clampedRing[0]![1]!,
      clampedRing[0]![0]!
    );
    expect(distClamped).toBeLessThan(GPS_ACCURACY_MAX_DISPLAY_M + 50);
  });

  it("suppresses jitter below 2m when auto-panning and shows heading cone only while moving", () => {
    expect(shouldAutoPanOnFix(null, SAMPLE_FIX)).toBe(true);
    expect(
      shouldAutoPanOnFix(SAMPLE_FIX, {
        lat: SAMPLE_FIX.lat + 0.000005, // ~0.55m
        lon: SAMPLE_FIX.lon,
      })
    ).toBe(false);
    expect(
      shouldAutoPanOnFix(SAMPLE_FIX, {
        lat: SAMPLE_FIX.lat + 0.0001, // ~11m
        lon: SAMPLE_FIX.lon,
      })
    ).toBe(true);

    expect(shouldShowHeadingCone(SAMPLE_FIX)).toBe(true);
    expect(shouldShowHeadingCone({ ...SAMPLE_FIX, speed_mps: 0.2 })).toBe(false);
    expect(shouldShowHeadingCone({ ...SAMPLE_FIX, speed_mps: null })).toBe(false);
    expect(shouldShowHeadingCone({ ...SAMPLE_FIX, heading_deg: null })).toBe(false);
    expect(computeScreenHeadingDeg(45, 90)).toBe(315);
    expect(computeScreenHeadingDeg(180, 45)).toBe(135);
  });

  it("formats accuracy labels, error messages, accessible button metadata, and state transitions", () => {
    expect(formatLocationAccuracy(12.4)).toBe("±12 m");
    expect(formatLocationAccuracy(1450)).toBe("±1.5 km");
    expect(formatLocationAccuracy(null)).toBeNull();
    expect(formatLocationAccuracy(0)).toBeNull();

    expect(formatGpsErrorMessage("permission_denied")).toContain("permission denied");
    expect(formatGpsErrorMessage("insecure_context")).toContain("HTTPS");
    expect(formatGpsErrorMessage("unsupported")).toContain("unavailable");
    expect(formatGpsErrorMessage("timeout")).toContain("timed out");
    expect(formatGpsErrorMessage("position_unavailable")).toContain("location services");
    expect(formatGpsErrorMessage("unknown", "Custom fault")).toContain("Custom fault");

    expect(getLocateButtonMeta("idle")).toMatchObject({
      ariaPressed: "false",
      ariaBusy: "false",
    });
    expect(getLocateButtonMeta("locating")).toMatchObject({
      ariaPressed: "true",
      ariaBusy: "true",
    });
    expect(getLocateButtonMeta("following")).toMatchObject({
      ariaPressed: "true",
      ariaBusy: "false",
    });
    expect(getLocateButtonMeta("located")).toMatchObject({
      ariaPressed: "true",
      ariaBusy: "false",
    });

    expect(resolveLocateButtonClickAction("idle", false)).toBe("start");
    expect(resolveLocateButtonClickAction("locating", false)).toBe("cancel");
    expect(resolveLocateButtonClickAction("located", true)).toBe("recenter");
    expect(resolveLocateButtonClickAction("located", false)).toBe("start");
    expect(resolveLocateButtonClickAction("following", true)).toBe("stop");
  });
});
