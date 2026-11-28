import type { FeatureCollection, Polygon } from "geojson";
import { haversineDistanceM } from "./offline/recorderEngine";

export type GpsLocateState = "idle" | "locating" | "following" | "located";

export type GpsLocationErrorCode =
  | "permission_denied"
  | "position_unavailable"
  | "timeout"
  | "insecure_context"
  | "unsupported"
  | "unknown";

export interface UserLocationFix {
  lon: number;
  lat: number;
  accuracy_m: number | null;
  elev_m: number | null;
  speed_mps: number | null;
  heading_deg: number | null;
  timestamp: string;
}

export interface LocateButtonMeta {
  ariaLabel: string;
  title: string;
  ariaPressed: "true" | "false";
  ariaBusy: "true" | "false";
}

export const GPS_LOCATE_DEFAULT_ZOOM = 14.5;
export const GPS_FOLLOW_MIN_MOVE_M = 2;
export const GPS_ACCURACY_MIN_DISPLAY_M = 5;
export const GPS_ACCURACY_MAX_DISPLAY_M = 2500;
export const GPS_HEADING_MIN_SPEED_MPS = 0.8;

const EARTH_RADIUS_M = 6_371_000;

/**
 * Validate a geographic coordinate pair.
 */
export function isValidGpsCoordinate(lat: number, lon: number): boolean {
  return (
    Number.isFinite(lat) &&
    Number.isFinite(lon) &&
    lat >= -90 &&
    lat <= 90 &&
    lon >= -180 &&
    lon <= 180
  );
}

/**
 * Compute target zoom when centering on the user's GPS position:
 * zoom in to trail detail (14.5) when zoomed out, without zooming out
 * if the user is already inspected closer.
 */
export function computeLocateTargetZoom(currentZoom: number): number {
  if (!Number.isFinite(currentZoom)) return GPS_LOCATE_DEFAULT_ZOOM;
  return Math.max(currentZoom, GPS_LOCATE_DEFAULT_ZOOM);
}

/**
 * Decide whether an incoming GPS fix should trigger an automatic camera pan
 * while in `following` mode (suppresses sub-2m GPS jitter).
 */
export function shouldAutoPanOnFix(
  lastCenteredFix: Pick<UserLocationFix, "lat" | "lon"> | null,
  nextFix: Pick<UserLocationFix, "lat" | "lon">
): boolean {
  if (!lastCenteredFix) return true;
  const distM = haversineDistanceM(
    lastCenteredFix.lat,
    lastCenteredFix.lon,
    nextFix.lat,
    nextFix.lon
  );
  return distM >= GPS_FOLLOW_MIN_MOVE_M;
}

/**
 * Only display a directional heading wedge when GPS reports a valid bearing
 * while moving fast enough for course-over-ground to be meaningful.
 */
export function shouldShowHeadingCone(fix: UserLocationFix): boolean {
  if (
    typeof fix.heading_deg !== "number" ||
    !Number.isFinite(fix.heading_deg) ||
    fix.heading_deg < 0 ||
    fix.heading_deg > 360
  ) {
    return false;
  }
  return (
    typeof fix.speed_mps === "number" &&
    Number.isFinite(fix.speed_mps) &&
    fix.speed_mps >= GPS_HEADING_MIN_SPEED_MPS
  );
}

/**
 * Compute screen-space clockwise rotation (degrees) for the GPS heading wedge
 * relative to the current MapLibre camera bearing.
 */
export function computeScreenHeadingDeg(
  headingDeg: number,
  mapBearingDeg: number
): number {
  const raw = (headingDeg - (Number.isFinite(mapBearingDeg) ? mapBearingDeg : 0)) % 360;
  return raw < 0 ? raw + 360 : raw;
}

/**
 * Build a geographically-scaled GeoJSON Polygon representing the GPS
 * horizontal accuracy radius in meters.
 */
export function buildAccuracyCircleGeoJson(
  fix: UserLocationFix | null,
  segments = 48
): FeatureCollection<Polygon> {
  if (
    !fix ||
    !isValidGpsCoordinate(fix.lat, fix.lon) ||
    typeof fix.accuracy_m !== "number" ||
    !Number.isFinite(fix.accuracy_m) ||
    fix.accuracy_m < GPS_ACCURACY_MIN_DISPLAY_M
  ) {
    return { type: "FeatureCollection", features: [] };
  }

  const radiusM = Math.min(fix.accuracy_m, GPS_ACCURACY_MAX_DISPLAY_M);
  const steps = Math.max(16, Math.min(96, Math.floor(segments)));
  const latRad = (fix.lat * Math.PI) / 180;
  const dLatDeg = (radiusM / EARTH_RADIUS_M) * (180 / Math.PI);
  const cosLat = Math.max(0.01, Math.cos(latRad));
  const dLonDeg = dLatDeg / cosLat;

  const ring: Array<[number, number]> = [];
  for (let i = 0; i <= steps; i += 1) {
    const theta = (i / steps) * Math.PI * 2;
    const lon = fix.lon + dLonDeg * Math.cos(theta);
    const lat = Math.max(-89.999, Math.min(89.999, fix.lat + dLatDeg * Math.sin(theta)));
    ring.push([lon, lat]);
  }

  return {
    type: "FeatureCollection",
    features: [
      {
        type: "Feature",
        properties: {
          accuracy_m: Math.round(fix.accuracy_m),
        },
        geometry: {
          type: "Polygon",
          coordinates: [ring],
        },
      },
    ],
  };
}

/**
 * Format horizontal GPS accuracy for hover popups & status toasts.
 */
export function formatLocationAccuracy(accuracyM: number | null): string | null {
  if (typeof accuracyM !== "number" || !Number.isFinite(accuracyM) || accuracyM <= 0) {
    return null;
  }
  if (accuracyM >= 1000) {
    return `±${(Math.round(accuracyM / 100) / 10).toFixed(1)} km`;
  }
  return `±${Math.round(accuracyM)} m`;
}

/**
 * Produce an actionable, user-friendly GPS error message.
 */
export function formatGpsErrorMessage(
  code: GpsLocationErrorCode,
  rawMessage?: string
): string {
  switch (code) {
    case "permission_denied":
      return "Location permission denied — allow location access for TrailForge in browser or device settings.";
    case "insecure_context":
      return "Browser GPS requires HTTPS (or localhost). Open TrailForge over HTTPS to locate your position.";
    case "unsupported":
      return "GPS geolocation is unavailable in this browser.";
    case "timeout":
      return "GPS fix timed out — try again with a clearer sky view.";
    case "position_unavailable":
      return "Unable to determine GPS position — check that device location services are enabled.";
    case "unknown":
    default: {
      const detail = (rawMessage ?? "").trim();
      return detail
        ? `Unable to determine GPS position: ${detail}`
        : "Unable to determine GPS position.";
    }
  }
}

/**
 * Accessible labels, tooltips, and ARIA toggle states for the map Locate button.
 */
export function getLocateButtonMeta(state: GpsLocateState): LocateButtonMeta {
  switch (state) {
    case "locating":
      return {
        ariaLabel: "Locating your GPS position — click to cancel",
        title: "Locating your GPS position… (click to cancel)",
        ariaPressed: "true",
        ariaBusy: "true",
      };
    case "following":
      return {
        ariaLabel: "Following your GPS location — click to turn off",
        title: "Following your GPS location · Click to stop",
        ariaPressed: "true",
        ariaBusy: "false",
      };
    case "located":
      return {
        ariaLabel: "GPS active — click to re-center on your location",
        title: "GPS active · Click to re-center and follow",
        ariaPressed: "true",
        ariaBusy: "false",
      };
    case "idle":
    default:
      return {
        ariaLabel: "Move map to my GPS location",
        title: "Move map to my GPS location",
        ariaPressed: "false",
        ariaBusy: "false",
      };
  }
}

export type LocateClickAction =
  | "start"
  | "cancel"
  | "recenter"
  | "stop";

/**
 * Pure transition action when the user clicks the Locate button in each state.
 */
export function resolveLocateButtonClickAction(
  state: GpsLocateState,
  hasLastFix: boolean
): LocateClickAction {
  if (state === "idle") return "start";
  if (state === "locating") return "cancel";
  if (state === "located") return hasLastFix ? "recenter" : "start";
  return "stop";
}
