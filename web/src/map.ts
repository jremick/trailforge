import type { FeatureCollection } from "geojson";
import * as maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import maplibreWorkerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?url";
import { Protocol } from "pmtiles";
import {
  DEFAULT_CENTER_LAT,
  DEFAULT_CENTER_LON,
  DEFAULT_MAP_ZOOM,
  DEFAULT_SNOWLINE_BANDS_M,
  OUTDOOR_POI_ICONS,
  escapeHtml,
  getGradeColor,
  resolvePoiIconName,
} from "./presets";
import {
  EMPTY_FEATURE_COLLECTION,
  HIGHWAY_LABEL_LAYER_ID,
  HIGHWAY_LINE_LAYER_IDS,
  PLACES_REGIONS_LAYER_IDS,
  PLACE_INTERACTIVE_LAYER_IDS,
  SELECTED_CLOSURE_OUTLINE_LAYER_ID,
  SELECTED_TRACK_LAYER_IDS,
  SELECTED_TRACK_STEEP_LAYER_ID,
  VECTOR_BASEMAP_ALL_LAYER_IDS,
  VECTOR_BASEMAP_SOURCE_ID,
  buildSearchPinGeoJson,
  buildSelectedClosureFilter,
  buildSelectedTrackFilter,
  buildSnowlineFilter,
  buildTrailForgeStyle,
  extractPlaceClickPayload,
  formatPlaceClassLabel,
  getTrackSelectionOpacities,
  poisToGeoJson,
  userPinsToGeoJson,
} from "./style";
import { syncVectorBasemap } from "./style/basemapVector";
import { URL_COORDINATE_DECIMALS } from "./urlState";
import { getApiBaseUrl } from "./adminHelpers";
import {
  extractClosureSummaryFromProps,
  formatClosureTypeLabel,
} from "./closuresHelpers";
import { formatHotspotReason } from "./gradingHelpers";
import {
  type UserLocationFix,
  buildAccuracyCircleGeoJson,
  computeLocateTargetZoom,
  computeScreenHeadingDeg,
  formatLocationAccuracy,
  isValidGpsCoordinate,
  shouldShowHeadingCone,
} from "./locationHelpers";
import { buildRecordedTrackGeoJson } from "./offline/recorderEngine";
import { formatReportTypeLabel, isGateWarningType } from "./reportsHelpers";
import type {
  BasemapId,
  BBoxTuple,
  ClosureDetailResponse,
  LayerVisibilityState,
  MapClosureClickPayload,
  MapPlaceClickPayload,
  PoiItem,
  RecordedBreadcrumbPoint,
  RegionPreset,
  TileManifestResponse,
  UserPinItem,
} from "./types";

let pmtilesProtocolRegistered = false;
const GPS_CAMERA_EVENT_DATA = { trailForgeGpsMove: true };

function urlCenterKey(lat: number, lon: number): string {
  return [lat, lon].map(value => value.toFixed(URL_COORDINATE_DECIMALS)).join(",");
}

/**
 * Register the PMTiles v4 protocol handler and MapLibre GL JS v6 worker URL once.
 */
export function ensurePmtilesProtocol(): void {
  if (pmtilesProtocolRegistered) return;
  if (maplibreWorkerUrl && typeof maplibregl.setWorkerUrl === "function") {
    maplibregl.setWorkerUrl(maplibreWorkerUrl);
  }
  const protocol = new Protocol();
  maplibregl.addProtocol("pmtiles", protocol.tile);
  pmtilesProtocolRegistered = true;
}

function renderContourBadgeImage(elevText: string): {
  width: number;
  height: number;
  data: Uint8Array;
} | null {
  const scale = 2;
  const logicalW = Math.max(30, 10 + elevText.length * 5.6);
  const w = Math.ceil(logicalW * scale);
  const h = 13 * scale;
  const canvas = document.createElement("canvas");
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;

  const r = 3.5 * scale;
  ctx.beginPath();
  ctx.roundRect(1, 1, w - 2, h - 2, r);
  ctx.fillStyle = "rgba(11, 17, 23, 0.62)";
  ctx.fill();
  ctx.strokeStyle = "rgba(148, 163, 184, 0.35)";
  ctx.lineWidth = 0.9 * scale;
  ctx.stroke();

  ctx.fillStyle = "#CBD5E1";
  ctx.font = `600 ${8.4 * scale}px ui-monospace, SFMono-Regular, Menlo, monospace`;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(elevText, w / 2, h / 2 + 0.5);

  const img = ctx.getImageData(0, 0, w, h);
  return { width: w, height: h, data: new Uint8Array(img.data.buffer) };
}

function renderFallbackPoiBadge(): {
  width: number;
  height: number;
  data: Uint8Array;
} | null {
  const size = 32;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;

  ctx.beginPath();
  ctx.arc(size / 2, size / 2, 10, 0, Math.PI * 2);
  ctx.fillStyle = "#10B981";
  ctx.fill();
  ctx.strokeStyle = "#FFFFFF";
  ctx.lineWidth = 2.5;
  ctx.stroke();

  const img = ctx.getImageData(0, 0, size, size);
  return { width: size, height: size, data: new Uint8Array(img.data.buffer) };
}

function renderRoutePinBadgeImage(pinKey: string): {
  width: number;
  height: number;
  data: Uint8Array;
} | null {
  const scale = 2;
  const logicalSize = 24;
  const size = logicalSize * scale;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;

  const dashIdx = pinKey.indexOf("-");
  const kind = dashIdx >= 0 ? pinKey.slice(0, dashIdx) : "leg";
  const label = (dashIdx >= 0 ? pinKey.slice(dashIdx + 1) : pinKey).slice(0, 3) || "1";

  const fillColor =
    kind === "start"
      ? "#10B981"
      : kind === "finish"
        ? "#F59E0B"
        : kind === "wpt" || kind === "waypoint"
          ? "#38BDF8"
          : "#14B8A6";

  const cx = size / 2;
  const cy = size / 2;
  const r = 10 * scale;

  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.fillStyle = fillColor;
  ctx.fill();
  ctx.strokeStyle = "#042F2E";
  ctx.lineWidth = 2.2 * scale;
  ctx.stroke();

  ctx.fillStyle = "#042F2E";
  const fontSize = label.length >= 3 ? 7.8 * scale : label.length === 2 ? 8.8 * scale : 10 * scale;
  ctx.font = `800 ${fontSize}px ui-monospace, SFMono-Regular, Menlo, monospace`;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(label, cx, cy + 0.5 * scale);

  const img = ctx.getImageData(0, 0, size, size);
  return { width: size, height: size, data: new Uint8Array(img.data.buffer) };
}

export {
  defaultZoomForPlaceClass,
  extractPlaceClickPayload,
  formatPlaceClassLabel,
  parseFeatureBBox,
} from "./style";

export interface TrailForgeMapCallbacks {
  onCursorMove?: (lat: number, lon: number) => void;
  onMapMoveEnd?: (lat: number, lon: number, zoom: number) => void;
  onUserPanStart?: () => void;
  onUserLocationDotClick?: () => void;
  onBasemapTileError?: () => void;
  onTrackClick?: (trackId: string, segmentId?: string) => void;
  onClosureClick?: (payload: MapClosureClickPayload) => void;
  onPlaceClick?: (payload: MapPlaceClickPayload) => void;
  onPinDropClick?: (lat: number, lon: number) => void;
  onReportPickClick?: (lat: number, lon: number) => void;
}

export interface TrailForgeMapOptions {
  initialCenter?: readonly [number, number];
  initialZoom?: number;
  initialBasemap: BasemapId;
  initialLayers: LayerVisibilityState;
}

export class TrailForgeMap {
  private readonly container: HTMLElement;
  private readonly map: maplibregl.Map;
  private readonly hoverPopup: maplibregl.Popup;
  private isLoaded = false;
  private gpsCenterKey: string | null = null;
  private currentBasemap: BasemapId;
  private currentLayers: LayerVisibilityState;
  private currentManifest: TileManifestResponse | null = null;
  private currentTileOrigin = window.location.origin;
  private selectedTrackId: string | null = null;
  private selectedClosureId: string | number | null = null;
  private reportedTileError = false;
  private coordPickMode: "pin" | "report" | null = null;
  private pendingPin: { lat: number; lon: number; label: string } | null = null;
  private fallbackTracks: FeatureCollection | null = null;
  private fallbackPois: PoiItem[] | null = null;
  private closuresGeoJson: FeatureCollection | null = null;
  private hotspotsGeoJson: FeatureCollection | null = null;
  private reportsGeoJson: FeatureCollection | null = null;
  private unmappedGeoJson: FeatureCollection | null = null;
  private recordedPoints: RecordedBreadcrumbPoint[] = [];
  private backtrackActive = false;
  private plannedRouteLineFc: FeatureCollection = EMPTY_FEATURE_COLLECTION;
  private plannedRoutePinsFc: FeatureCollection = EMPTY_FEATURE_COLLECTION;
  private routePlanMode = false;
  private userPins: UserPinItem[] = [];
  private userLocationFix: UserLocationFix | null = null;
  private userLocationMarker: maplibregl.Marker | null = null;
  private userLocationHeadingEl: HTMLElement | null = null;
  private userLocationDotBtn: HTMLButtonElement | null = null;
  private isHoveringUserLocationDot = false;
  private readonly onUserLocationDotClickCallback?: () => void;
  private readonly loadedIconIds = new Set<string>();
  private readonly loadingIcons = new Set<string>();
  private hoverRafId: number | null = null;
  private pendingHoverEvent: maplibregl.MapMouseEvent | null = null;
  private lastHoverKey: string | null = null;
  private lastHoverHtml: string | null = null;

  constructor(
    container: HTMLElement,
    callbacks: TrailForgeMapCallbacks,
    options: TrailForgeMapOptions
  ) {
    ensurePmtilesProtocol();
    this.container = container;
    this.onUserLocationDotClickCallback = callbacks.onUserLocationDotClick;

    this.currentBasemap = options.initialBasemap;
    this.currentLayers = { ...options.initialLayers };

    const center: [number, number] = options.initialCenter
      ? [options.initialCenter[0], options.initialCenter[1]]
      : [DEFAULT_CENTER_LON, DEFAULT_CENTER_LAT];
    const zoom = options.initialZoom ?? DEFAULT_MAP_ZOOM;

    this.map = new maplibregl.Map({
      container,
      style: this.buildCurrentStyle(true),
      center,
      zoom,
      attributionControl: false,
      pitchWithRotate: false,
    });

    this.hoverPopup = new maplibregl.Popup({
      closeButton: false,
      closeOnClick: false,
      offset: 12,
      className: "tf-map-popup",
    });

    this.map.addControl(
      new maplibregl.ScaleControl({ maxWidth: 120, unit: "metric" }),
      "bottom-left"
    );

    this.map.on("mousemove", (e) => {
      this.pendingHoverEvent = e;
      if (this.hoverRafId === null) {
        this.hoverRafId = window.requestAnimationFrame(() => {
          this.hoverRafId = null;
          const ev = this.pendingHoverEvent;
          this.pendingHoverEvent = null;
          if (!ev) return;
          callbacks.onCursorMove?.(ev.lngLat.lat, ev.lngLat.lng);
          this.handlePointerHover(ev);
        });
      }
    });

    this.map.on("mouseout", () => {
      this.clearHoverPopup();
    });

    this.map.on("click", (e) => {
      if (this.coordPickMode === "pin") {
        callbacks.onPinDropClick?.(e.lngLat.lat, e.lngLat.lng);
        return;
      }
      if (this.coordPickMode === "report") {
        callbacks.onReportPickClick?.(e.lngLat.lat, e.lngLat.lng);
        return;
      }

      const hitLayers = [
        "tf-reports-points",
        "tf-hotspots-points",
        "tf-hotspots-line",
        "tf-closures-points",
        "tf-closures-line",
        "tf-planned-route-line",
        SELECTED_TRACK_STEEP_LAYER_ID,
        "tf-tracks-selected-core",
        "tf-steep-highlights",
        "tf-tracks-line",
        "tf-closures-polygon-outline",
        "tf-closures-polygon-fill",
      ].filter((id) => Boolean(this.map.getLayer(id)));
      const bbox: [maplibregl.PointLike, maplibregl.PointLike] = [
        [e.point.x - 6, e.point.y - 6],
        [e.point.x + 6, e.point.y + 6],
      ];
      const features =
        hitLayers.length > 0
          ? this.map.queryRenderedFeatures(bbox, {
              layers: hitLayers,
            })
          : [];
      const first = features[0];
      if (!first) {
        // Secondary hit test: clickable place, region, state & park labels
        // ONLY when no track, closure, hotspot, report, or route was clicked
        const placeHitLayers = PLACE_INTERACTIVE_LAYER_IDS.filter((id) =>
          Boolean(this.map.getLayer(id))
        );
        if (placeHitLayers.length === 0) return;
        const placeBbox: [maplibregl.PointLike, maplibregl.PointLike] = [
          [e.point.x - 8, e.point.y - 8],
          [e.point.x + 8, e.point.y + 8],
        ];
        const placeFeatures = this.map.queryRenderedFeatures(placeBbox, {
          layers: placeHitLayers,
        });
        const placeHit = placeFeatures[0];
        if (!placeHit) return;
        const payload = extractPlaceClickPayload(
          placeHit.layer.id,
          (placeHit.properties ?? {}) as Record<string, unknown>,
          placeHit.geometry,
          e.lngLat.lat,
          e.lngLat.lng
        );
        if (payload) {
          callbacks.onPlaceClick?.(payload);
        }
        return;
      }
      const firstLayerId = first.layer.id;
      const props = (first.properties ?? {}) as Record<string, unknown>;
      const trackId =
        typeof props.track_id === "string" && props.track_id.trim()
          ? props.track_id
          : null;
      const segmentId =
        typeof props.segment_id === "string" ? props.segment_id : undefined;

      const isClosureHit =
        firstLayerId === "tf-closures-points" ||
        firstLayerId === "tf-closures-polygon-outline" ||
        firstLayerId === "tf-closures-polygon-fill" ||
        (firstLayerId === "tf-closures-line" && !trackId);

      if (isClosureHit) {
        const closureLayerIds = new Set([
          "tf-closures-points",
          "tf-closures-line",
          "tf-closures-polygon-outline",
          "tf-closures-polygon-fill",
        ]);
        const seenIds = new Set<string>();
        const overlapping: ClosureDetailResponse[] = [];
        for (const feat of features) {
          if (!closureLayerIds.has(feat.layer.id)) continue;
          const summary = extractClosureSummaryFromProps(
            (feat.properties ?? {}) as Record<string, unknown>,
            feat.geometry
          );
          if (!summary) continue;
          const dedupeKey = String(summary.closure_id);
          if (seenIds.has(dedupeKey)) continue;
          seenIds.add(dedupeKey);
          overlapping.push(summary);
        }
        const primary = overlapping[0];
        if (primary) {
          this.setSelectedTrackId(null);
          this.setSelectedClosureId(primary.closure_id);
          callbacks.onClosureClick?.({
            primary,
            overlapping,
            clickLat: e.lngLat.lat,
            clickLon: e.lngLat.lng,
          });
        }
        return;
      }

      if (trackId) {
        this.setSelectedClosureId(null);
        this.setSelectedTrackId(trackId);
        callbacks.onTrackClick?.(trackId, segmentId);
      }
    });

    // MapLibre emits an untagged moveend after an idle resize. Resizing during
    // a camera animation emits only resize, so leave the real movement alone.
    let resizeOnly = false;
    this.map.on("resize", () => {
      resizeOnly = !this.map.isMoving();
    });
    this.map.on("moveend", (event) => {
      const keepGpsView = resizeOnly && this.gpsCenterKey !== null;
      resizeOnly = false;
      const c = this.map.getCenter();
      const center = urlCenterKey(c.lat, c.lng);
      // GPS camera animations can finish or be interrupted after GPS is turned off.
      if (keepGpsView || ("trailForgeGpsMove" in event && event.trailForgeGpsMove === true)) {
        this.gpsCenterKey = center;
        return;
      }
      // Zoom, bearing and pitch controls can emit untagged events at the same centre.
      if (this.gpsCenterKey === center) return;
      this.gpsCenterKey = null;
      callbacks.onMapMoveEnd?.(c.lat, c.lng, this.map.getZoom());
    });

    this.map.on("dragstart", () => {
      callbacks.onUserPanStart?.();
    });

    this.map.on("rotate", () => {
      this.syncUserLocationHeadingRotation();
    });

    // Dynamically generate missing contour elevation badges or fallback POI icons 100% offline
    this.map.on("styleimagemissing", (e) => {
      const id = e.id;
      if (id.startsWith("elev-")) {
        const elev = id.slice(5);
        const badge = renderContourBadgeImage(`${elev}m`);
        if (badge && !this.map.hasImage(id)) {
          this.map.addImage(id, badge, { pixelRatio: 2 });
        }
        return;
      }

      if (id.startsWith("route-pin-")) {
        const badge = renderRoutePinBadgeImage(id.slice(10));
        if (badge && !this.map.hasImage(id)) {
          this.map.addImage(id, badge, { pixelRatio: 2 });
        }
        return;
      }

      if (id.startsWith("poi-")) {
        const iconName = resolvePoiIconName(id.slice(4));
        void this.ensureOutdoorIcon(id, iconName);
      }
    });

    // Gracefully absorb external raster or vector basemap tile load failures when offline
    this.map.on("error", (event) => {
      const sourceId = (event as { sourceId?: string }).sourceId;
      const isExternalBasemap =
        sourceId === "osm-standard" ||
        sourceId === "opentopomap" ||
        sourceId === "esri-imagery" ||
        sourceId === VECTOR_BASEMAP_SOURCE_ID;

      if (isExternalBasemap && !this.reportedTileError) {
        this.reportedTileError = true;
        callbacks.onBasemapTileError?.();
      }
    });

    this.map.on("load", () => {
      this.isLoaded = true;
      this.onStyleReady();
    });

    this.map.on("style.load", () => {
      if (this.isLoaded) {
        this.onStyleReady();
      } else {
        this.applyBasemapVisibility();
      }
    });
  }

  /**
   * Mount PMTiles vector & terrain sources from `/api/tiles/manifest.json`
   * (or Cloudflare R2 absolute `https://` URLs) without resetting camera center/zoom.
   */
  applyTileManifest(
    manifest: TileManifestResponse,
    options?: { isOfflinePack?: boolean }
  ): void {
    this.currentManifest = manifest;
    this.loadedIconIds.clear();
    this.currentTileOrigin = options?.isOfflinePack
      ? window.location.origin
      : getApiBaseUrl() || window.location.origin;
    this.map.setStyle(this.buildCurrentStyle(true), { diff: false });
  }

  private buildCurrentStyle(deferVectorBasemap: boolean): maplibregl.StyleSpecification {
    return buildTrailForgeStyle({
      initialBasemap: this.currentBasemap,
      layers: this.currentLayers,
      tileManifest: this.currentManifest,
      origin: this.currentTileOrigin,
      assetsOrigin: window.location.origin,
      selectedTrackId: this.selectedTrackId,
      selectedClosureId: this.selectedClosureId,
      deferVectorBasemap,
    });
  }

  /**
   * Populate GeoJSON fallback overlays when PMTiles are unavailable.
   */
  setFallbackData(
    tracksGeoJson: FeatureCollection | null,
    pois: PoiItem[] | null
  ): void {
    this.fallbackTracks = tracksGeoJson;
    this.fallbackPois = pois;
    if (this.isLoaded) {
      this.applyFallbackData();
    }
  }

  /**
   * Populate Slice 04 closures & gates GeoJSON hazard overlay.
   */
  setClosuresGeoJson(fc: FeatureCollection | null): void {
    this.closuresGeoJson = fc;
    if (this.isLoaded) {
      this.applyClosuresData();
    }
  }

  /**
   * Populate Slice 07 rough/slow obstacle hotspots GeoJSON overlay.
   */
  setHotspotsGeoJson(fc: FeatureCollection | null): void {
    this.hotspotsGeoJson = fc;
    if (this.isLoaded) {
      this.applyHotspotsData();
    }
  }

  /**
   * Populate Slice 09 live in-cab recorded breadcrumb trail & optional backtrack route.
   */
  setRecordedBreadcrumbs(
    points: readonly RecordedBreadcrumbPoint[],
    backtrackActive: boolean
  ): void {
    this.recordedPoints = [...points];
    this.backtrackActive = backtrackActive;
    if (this.isLoaded) {
      this.applyRecordedTrackData();
    }
  }

  /**
   * Populate Slice 08 community hazard & gate reports GeoJSON layer.
   */
  setReportsGeoJson(fc: FeatureCollection | null): void {
    this.reportsGeoJson = fc;
    if (this.isLoaded) {
      this.applyReportsData();
    }
  }

  /**
   * Populate Slice 06 anonymized unmapped track candidates GeoJSON layer.
   */
  setUnmappedGeoJson(fc: FeatureCollection | null): void {
    this.unmappedGeoJson = fc;
    if (this.isLoaded) {
      this.applyUnmappedData();
    }
  }

  /**
   * Populate Phase A active multi-track planned route line & numbered pins on MapLibre.
   */
  setPlannedRoute(
    lineFc: FeatureCollection | null,
    pinsFc: FeatureCollection | null
  ): void {
    this.plannedRouteLineFc = lineFc ?? EMPTY_FEATURE_COLLECTION;
    this.plannedRoutePinsFc = pinsFc ?? EMPTY_FEATURE_COLLECTION;
    if (this.isLoaded) {
      this.applyPlannedRouteData();
    }
  }

  setRoutePlanMode(active: boolean): void {
    this.routePlanMode = active;
    this.container.classList.toggle("route-plan-active", active);
  }

  /**
   * Populate Slice 05 signed-in user's personal pins on the map.
   */
  setUserPins(pins: readonly UserPinItem[]): void {
    this.userPins = [...pins];
    if (this.isLoaded) {
      this.applyUserPinsData();
    }
  }

  setCoordPickMode(mode: "pin" | "report" | null): void {
    this.coordPickMode = mode;
    this.container.classList.toggle("pin-drop-active", mode !== null);
    if (mode !== null) {
      this.clearHoverPopup();
    }
  }

  setPinDropMode(active: boolean): void {
    this.setCoordPickMode(active ? "pin" : null);
  }

  setBasemap(basemap: BasemapId): void {
    this.currentBasemap = basemap;
    if (basemap !== "offline-topo") {
      this.reportedTileError = false;
    }
    this.applyBasemapVisibility();
  }

  setLayerVisibility(layers: LayerVisibilityState): void {
    this.currentLayers = { ...layers };
    if (this.isLoaded) {
      this.applyLayerVisibility();
      this.applySnowLineFilter();
    }
  }

  setSelectedTrackId(trackId: string | null): void {
    this.selectedTrackId = trackId;
    if (this.isLoaded) {
      this.applySelectedTrackHighlight();
    }
  }

  setSelectedClosureId(closureId: string | number | null): void {
    this.selectedClosureId = closureId;
    if (this.isLoaded) {
      this.applySelectedClosureHighlight();
    }
  }

  private applySelectedClosureHighlight(): void {
    if (this.map.getLayer(SELECTED_CLOSURE_OUTLINE_LAYER_ID)) {
      this.map.setFilter(
        SELECTED_CLOSURE_OUTLINE_LAYER_ID,
        buildSelectedClosureFilter(this.selectedClosureId)
      );
    }
  }

  private applySelectedTrackHighlight(): void {
    const filter = buildSelectedTrackFilter(this.selectedTrackId);
    for (const id of [...SELECTED_TRACK_LAYER_IDS, SELECTED_TRACK_STEEP_LAYER_ID]) {
      if (this.map.getLayer(id)) {
        this.map.setFilter(id, filter);
      }
    }

    const opacities = getTrackSelectionOpacities(Boolean(this.selectedTrackId));
    const paintUpdates: Array<[string, number]> = [
      ["tf-tracks-casing", opacities.casing],
      ["tf-tracks-line", opacities.line],
      ["tf-tracks-access-warn", opacities.accessWarn],
      ["tf-steep-highlights", opacities.steep],
    ];
    for (const [id, opacity] of paintUpdates) {
      if (this.map.getLayer(id)) {
        this.map.setPaintProperty(id, "line-opacity", opacity);
      }
    }
  }

  flyToPreset(preset: RegionPreset, sidebarWidthPx = 340): void {
    if (
      preset.group === "region" &&
      (preset.id === "vic" || preset.id === "nsw")
    ) {
      this.fitBBox(preset.bbox, sidebarWidthPx, 48);
      return;
    }

    this.map.flyTo({
      center: [preset.center[0], preset.center[1]],
      zoom: preset.zoom,
      duration: 650,
      essential: true,
    });
  }

  fitBBox(
    bbox: BBoxTuple,
    paddingLeftPx = 360,
    paddingRightPx = 420
  ): void {
    const [west, south, east, north] = bbox;
    const maxPad = Math.floor(window.innerWidth * 0.38);
    this.map.fitBounds(
      [
        [west, south],
        [east, north],
      ],
      {
        padding: {
          top: 72,
          bottom: 72,
          left: Math.min(paddingLeftPx, maxPad),
          right: Math.min(paddingRightPx, maxPad),
        },
        maxZoom: 14.5,
        duration: 650,
        essential: true,
      }
    );
  }

  flyToCoordinate(lat: number, lon: number, label: string, zoom = 13.5): void {
    if (this.isLoaded) {
      this.applySearchPin(lat, lon, label);
    } else {
      this.pendingPin = { lat, lon, label };
    }
    this.map.flyTo({
      center: [lon, lat],
      zoom: Math.max(this.map.getZoom(), zoom),
      duration: 650,
      essential: true,
    });
  }

  /**
   * Smoothly fly to a geographic coordinate and zoom level without placing a search pin
   * (used when clicking map place/town/region/park labels).
   */
  flyToLocation(lat: number, lon: number, zoom: number): void {
    this.map.flyTo({
      center: [lon, lat],
      zoom,
      duration: 650,
      essential: true,
    });
  }

  /**
   * Render or clear the live GPS blue dot, directional heading wedge, and
   * geographically-scaled horizontal accuracy circle on the map.
   */
  setUserLocation(fix: UserLocationFix | null): void {
    if (!fix || !isValidGpsCoordinate(fix.lat, fix.lon)) {
      this.userLocationFix = null;
      this.isHoveringUserLocationDot = false;
      if (this.lastHoverKey === "tf-user-location") {
        this.clearHoverPopup();
      }
      if (this.userLocationMarker) {
        this.userLocationMarker.remove();
        this.userLocationMarker = null;
        this.userLocationHeadingEl = null;
        this.userLocationDotBtn = null;
      }
      this.applyUserLocationAccuracy();
      return;
    }

    this.userLocationFix = { ...fix };

    if (!this.userLocationMarker) {
      const el = document.createElement("div");
      el.className = "tf-user-location-marker";

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tf-gps-dot-btn";
      btn.setAttribute("data-role", "user-location-dot");
      btn.setAttribute("aria-label", "My current GPS location — click to center");
      btn.title = "My GPS location · Click to center";
      btn.innerHTML =
        '<span class="tf-gps-dot-heading" aria-hidden="true"></span>' +
        '<span class="tf-gps-dot-pulse" aria-hidden="true"></span>' +
        '<span class="tf-gps-dot-core" aria-hidden="true"></span>';

      btn.addEventListener("click", (ev) => {
        if (this.coordPickMode !== null) return;
        ev.stopPropagation();
        this.onUserLocationDotClickCallback?.();
      });

      btn.addEventListener("mouseenter", () => {
        if (this.coordPickMode !== null || !this.userLocationFix) return;
        this.isHoveringUserLocationDot = true;
        if (this.hoverRafId !== null) {
          window.cancelAnimationFrame(this.hoverRafId);
          this.hoverRafId = null;
          this.pendingHoverEvent = null;
        }
        const current = this.userLocationFix;
        const acc = formatLocationAccuracy(current.accuracy_m);
        const elev =
          typeof current.elev_m === "number" && Number.isFinite(current.elev_m)
            ? `${Math.round(current.elev_m)} m`
            : null;
        const meta = [acc, elev].filter(Boolean).join(" · ");
        this.showHoverPopup(
          [current.lon, current.lat],
          "tf-user-location",
          `<div class="tf-popup-title">My GPS Location</div>
           <div class="tf-popup-meta">
             <span class="tf-popup-dot" style="background:#2563EB"></span>
             <span>${escapeHtml(meta || "Live GPS fix")}</span>
             <span class="tf-popup-hint">Click to center</span>
           </div>`
        );
      });

      btn.addEventListener("mouseleave", () => {
        this.isHoveringUserLocationDot = false;
        if (this.lastHoverKey === "tf-user-location") {
          this.clearHoverPopup();
        }
      });

      el.appendChild(btn);
      this.userLocationDotBtn = btn;
      this.userLocationHeadingEl = btn.querySelector<HTMLElement>(
        ".tf-gps-dot-heading"
      );

      this.userLocationMarker = new maplibregl.Marker({
        element: el,
        anchor: "center",
      })
        .setLngLat([fix.lon, fix.lat])
        .addTo(this.map);
    } else {
      this.userLocationMarker.setLngLat([fix.lon, fix.lat]);
    }

    if (this.userLocationDotBtn) {
      const acc = formatLocationAccuracy(fix.accuracy_m);
      this.userLocationDotBtn.title = acc
        ? `My GPS location (${acc}) · Click to center`
        : "My GPS location · Click to center";
    }

    this.syncUserLocationHeadingRotation();
    this.applyUserLocationAccuracy();
  }

  /**
   * Center the map on the user's live GPS fix.
   * Uses smooth pan-only easing for follow updates, or zooms in to trail detail on initial locate / re-center.
   */
  flyToUserLocation(
    lat: number,
    lon: number,
    options?: { animatePanOnly?: boolean }
  ): void {
    if (!isValidGpsCoordinate(lat, lon)) return;
    if (options?.animatePanOnly) {
      this.map.easeTo({
        center: [lon, lat],
        duration: 420,
        essential: true,
      }, GPS_CAMERA_EVENT_DATA);
    } else {
      this.map.flyTo({
        center: [lon, lat],
        zoom: computeLocateTargetZoom(this.map.getZoom()),
        duration: 650,
        essential: true,
      }, GPS_CAMERA_EVENT_DATA);
    }
    // Starting a flight can synchronously emit the previous flight's moveend.
    // Mark the new view private after that event and before the first frame.
    this.gpsCenterKey = urlCenterKey(lat, lon);
  }

  clearSearchPin(): void {
    this.pendingPin = null;
    if (!this.isLoaded) return;
    const src = this.map.getSource("tf-search-pin") as
      | maplibregl.GeoJSONSource
      | undefined;
    src?.setData(EMPTY_FEATURE_COLLECTION);
  }

  private showHoverPopup(lngLat: maplibregl.LngLatLike, key: string, html: string): void {
    this.hoverPopup.setLngLat(lngLat);
    if (this.lastHoverKey !== key || this.lastHoverHtml !== html) {
      this.lastHoverKey = key;
      this.lastHoverHtml = html;
      this.hoverPopup.setHTML(html);
    }
    if (!this.hoverPopup.isOpen()) {
      this.hoverPopup.addTo(this.map);
    }
  }

  private clearHoverPopup(): void {
    if (this.hoverRafId !== null) {
      window.cancelAnimationFrame(this.hoverRafId);
      this.hoverRafId = null;
    }
    this.pendingHoverEvent = null;
    this.lastHoverKey = null;
    this.lastHoverHtml = null;
    this.map.getCanvas().style.cursor = "";
    if (this.hoverPopup.isOpen()) this.hoverPopup.remove();
  }

  clearLocationPopups(): void {
    this.clearSearchPin();
    this.clearHoverPopup();
  }

  zoomIn(): void {
    this.map.zoomIn({ duration: 220 });
  }

  zoomOut(): void {
    this.map.zoomOut({ duration: 220 });
  }

  resetNorth(): void {
    this.map.easeTo({ bearing: 0, pitch: 0, duration: 280 });
  }

  setView(lat: number, lon: number, zoom: number): void {
    this.map.jumpTo({
      center: [lon, lat],
      zoom,
    });
  }

  /** History updates must not copy a GPS-derived view. Explicit Share uses getView(). */
  getViewForUrl(): ReturnType<TrailForgeMap["getView"]> | null {
    return this.gpsCenterKey === null ? this.getView() : null;
  }

  getView(): { lat: number; lon: number; zoom: number } {
    const c = this.map.getCenter();
    return {
      lat: c.lat,
      lon: c.lng,
      zoom: this.map.getZoom(),
    };
  }

  resize(): void {
    this.map.resize();
  }

  destroy(): void {
    this.clearLocationPopups();
    if (this.userLocationMarker) {
      this.userLocationMarker.remove();
      this.userLocationMarker = null;
      this.userLocationHeadingEl = null;
      this.userLocationDotBtn = null;
    }
    this.map.remove();
  }

  private onStyleReady(): void {
    this.applyBasemapVisibility();
    this.applyLayerVisibility();
    this.applySnowLineFilter();
    this.preloadContourBadges();
    void this.preloadOutdoorIcons();

    this.applySelectedTrackHighlight();
    this.applySelectedClosureHighlight();

    if (this.pendingPin) {
      this.applySearchPin(
        this.pendingPin.lat,
        this.pendingPin.lon,
        this.pendingPin.label
      );
      this.pendingPin = null;
    }

    if (!this.currentManifest?.vector_available) {
      this.applyFallbackData();
    }
    this.applyClosuresData();
    this.applyHotspotsData();
    this.applyReportsData();
    this.applyUnmappedData();
    this.applyRecordedTrackData();
    this.applyPlannedRouteData();
    this.applyUserLocationAccuracy();
    this.applyUserPinsData();
  }

  private preloadContourBadges(): void {
    for (let elev = 400; elev <= 2200; elev += 100) {
      const id = `elev-${elev}`;
      if (this.map.hasImage(id)) continue;
      const badge = renderContourBadgeImage(`${elev}m`);
      if (badge) {
        this.map.addImage(id, badge, { pixelRatio: 2 });
      }
    }
  }

  private async preloadOutdoorIcons(): Promise<void> {
    await Promise.all(
      OUTDOOR_POI_ICONS.map((icon) =>
        this.ensureOutdoorIcon(`poi-${icon.id}`, icon.id)
      )
    );
  }

  private async ensureOutdoorIcon(
    imageId: string,
    iconName: string
  ): Promise<void> {
    if (
      this.map.hasImage(imageId) ||
      this.loadedIconIds.has(imageId) ||
      this.loadingIcons.has(imageId)
    ) {
      return;
    }
    this.loadingIcons.add(imageId);

    try {
      const response = await fetch(`/icons/${encodeURIComponent(iconName)}.svg`);
      if (!response.ok) throw new Error("Icon fetch failed");
      const svgText = await response.text();
      const blob = new Blob([svgText], { type: "image/svg+xml" });
      const url = URL.createObjectURL(blob);
      try {
        const img = new Image(48, 48);
        await new Promise<void>((resolve, reject) => {
          img.onload = () => resolve();
          img.onerror = () => reject(new Error(`Icon decode failed: ${iconName}`));
          img.src = url;
        });
        if (!this.map.hasImage(imageId)) {
          this.map.addImage(imageId, img, { pixelRatio: 2 });
        }
        this.loadedIconIds.add(imageId);
      } finally {
        URL.revokeObjectURL(url);
      }
    } catch {
      const fallback = renderFallbackPoiBadge();
      if (fallback && !this.map.hasImage(imageId)) {
        this.map.addImage(imageId, fallback, { pixelRatio: 2 });
      }
    } finally {
      this.loadingIcons.delete(imageId);
    }
  }

  private handlePointerHover(e: maplibregl.MapMouseEvent): void {
    if (this.coordPickMode !== null || this.isHoveringUserLocationDot) return;

    const queryLayers = [
      "tf-planned-route-pins-dot",
      "tf-reports-points",
      "tf-hotspots-points",
      "tf-hotspots-line",
      "tf-user-pins-dot",
      "tf-closures-points",
      "tf-closures-line",
      "tf-pois-icons",
      "tf-pois-layer",
      "tf-planned-route-line",
      SELECTED_TRACK_STEEP_LAYER_ID,
      "tf-tracks-selected-core",
      "tf-steep-highlights",
      "tf-tracks-line",
      "tf-unmapped-line",
      "tf-unmapped-fill",
      "tf-closures-polygon-outline",
      "tf-closures-polygon-fill",
    ].filter((id) => Boolean(this.map.getLayer(id)));

    const bbox: [maplibregl.PointLike, maplibregl.PointLike] = [
      [e.point.x - 5, e.point.y - 5],
      [e.point.x + 5, e.point.y + 5],
    ];
    const features =
      queryLayers.length > 0
        ? this.map.queryRenderedFeatures(bbox, {
            layers: queryLayers,
          })
        : [];
    const hit = features[0];

    if (!hit) {
      // Secondary hover check: clickable town, city, region, state & park labels
      const placeLayers = PLACE_INTERACTIVE_LAYER_IDS.filter((id) =>
        Boolean(this.map.getLayer(id))
      );
      if (placeLayers.length > 0) {
        const placeBbox: [maplibregl.PointLike, maplibregl.PointLike] = [
          [e.point.x - 6, e.point.y - 6],
          [e.point.x + 6, e.point.y + 6],
        ];
        const placeFeatures = this.map.queryRenderedFeatures(placeBbox, {
          layers: placeLayers,
        });
        const placeHit = placeFeatures[0];
        if (placeHit) {
          const placeProps = (placeHit.properties ?? {}) as Record<
            string,
            unknown
          >;
          const payload = extractPlaceClickPayload(
            placeHit.layer.id,
            placeProps,
            placeHit.geometry,
            e.lngLat.lat,
            e.lngLat.lng
          );
          if (payload) {
            this.map.getCanvas().style.cursor = "pointer";
            const parkType =
              typeof placeProps.park_type === "string"
                ? placeProps.park_type
                : null;
            const kindLabel = formatPlaceClassLabel(
              payload.place_class,
              parkType
            );
            const metaParts = [kindLabel, payload.state].filter(Boolean);
            const showRegionNote =
              payload.place_class !== "park" && Boolean(payload.region_hint);
            this.showHoverPopup(
              e.lngLat,
              `${placeHit.layer.id}:${payload.id}`,
              `<div class="tf-popup-title">${escapeHtml(payload.name)}</div>
               <div class="tf-popup-meta">
                 <span>${escapeHtml(metaParts.join(" · "))}</span>
                 <span class="tf-popup-hint">Click to zoom</span>
               </div>
               ${showRegionNote && payload.region_hint ? `<div class="tf-popup-note">${escapeHtml(payload.region_hint)}</div>` : ""}`
            );
            return;
          }
        }
      }

      this.clearHoverPopup();
      return;
    }

    const layerId = hit.layer.id;
    const props = (hit.properties ?? {}) as Record<string, unknown>;
    const featureIdentity = String(
      hit.id ??
        props.segment_id ??
        props.track_id ??
        props.id ??
        props.poi_id ??
        props.name ??
        props.title ??
        ""
    );
    const hoverKey = `${layerId}:${featureIdentity}:${this.routePlanMode ? "rp" : "nm"}`;
    const updateHoverPopup = (html: string): void => this.showHoverPopup(e.lngLat, hoverKey, html);

    if (layerId === "tf-planned-route-pins-dot") {
      this.map.getCanvas().style.cursor = "pointer";
      const title = String(props.title ?? "Planned Route Waypoint");
      const kind = String(props.kind ?? "leg").toUpperCase();
      updateHoverPopup(
        `<div class="tf-popup-title">${escapeHtml(title)}</div>
         <div class="tf-popup-meta">
           <span class="tf-popup-dot" style="background:#14b8a6"></span>
           <span>Planned Route · ${escapeHtml(kind)}</span>
         </div>`
      );
      return;
    }

    if (layerId === "tf-planned-route-line") {
      this.map.getCanvas().style.cursor = "pointer";
      const name = String(props.name ?? "Planned Route Leg");
      const grade = String(props.grade ?? "Easy");
      const legNum =
        typeof props.leg_index === "number" ? `Leg ${props.leg_index + 1}` : "Planned Route";
      const hint = this.routePlanMode ? "Already in route" : "Click to inspect track";
      updateHoverPopup(
        `<div class="tf-popup-title">${escapeHtml(name)}</div>
         <div class="tf-popup-meta">
           <span class="tf-popup-dot" style="background:#14b8a6"></span>
           <span>${escapeHtml(legNum)} · ${escapeHtml(grade)}</span>
           <span class="tf-popup-hint">${escapeHtml(hint)}</span>
         </div>`
      );
      return;
    }

    if (layerId === "tf-reports-points") {
      this.map.getCanvas().style.cursor = "pointer";
      const reportType = String(props.report_type ?? "hazard");
      const label = formatReportTypeLabel(reportType);
      const isGate =
        props.is_gate_warning === true || isGateWarningType(reportType);
      const notes = typeof props.notes === "string" ? props.notes.slice(0, 90) : "";
      const confirms = typeof props.confirm_count === "number" ? props.confirm_count : 0;
      const stale = props.is_stale === true ? " · Stale" : "";
      updateHoverPopup(
        `<div class="tf-popup-title">${isGate ? "⛔ " : "⚠ "}${escapeHtml(label)}</div>
         <div class="tf-popup-meta">
           <span class="tf-popup-warn">${isGate ? "Gate / Access Warning" : "Community Report"}</span>
           <span>· ✓${confirms}${escapeHtml(stale)}</span>
         </div>
         ${notes ? `<div class="tf-popup-note">${escapeHtml(notes)}</div>` : ""}`
      );
      return;
    }

    if (layerId === "tf-hotspots-line" || layerId === "tf-hotspots-points") {
      this.map.getCanvas().style.cursor = "pointer";
      const trackName = String(
        props.track_name ?? props.name ?? "Obstacle Hotspot"
      );
      const avgSpeed =
        typeof props.avg_speed_kmh === "number"
          ? `${props.avg_speed_kmh.toFixed(1)} km/h avg`
          : "";
      const rough =
        typeof props.median_roughness_rms === "number"
          ? `${props.median_roughness_rms.toFixed(2)}g rough`
          : "";
      const wet =
        typeof props.wet_risk_level === "string" && props.wet_risk_level !== "dry"
          ? `Wet: ${props.wet_risk_level.replace(/_/g, " ")}`
          : "";
      let reasonsText = "";
      if (Array.isArray(props.obstacle_reasons)) {
        reasonsText = props.obstacle_reasons
          .map((r) => formatHotspotReason(String(r)))
          .join(", ");
      } else if (typeof props.obstacle_reasons === "string") {
        try {
          const parsed = JSON.parse(props.obstacle_reasons) as unknown;
          if (Array.isArray(parsed)) {
            reasonsText = parsed
              .map((r) => formatHotspotReason(String(r)))
              .join(", ");
          } else {
            reasonsText = formatHotspotReason(props.obstacle_reasons);
          }
        } catch {
          reasonsText = formatHotspotReason(props.obstacle_reasons);
        }
      }
      updateHoverPopup(
        `<div class="tf-popup-title">⚡ Obstacle Hotspot · ${escapeHtml(trackName)}</div>
         <div class="tf-popup-meta">
           <span class="tf-popup-warn">${escapeHtml([avgSpeed, rough, wet].filter(Boolean).join(" · ") || "Slow / rough segment")}</span>
         </div>
         ${reasonsText ? `<div class="tf-popup-note">${escapeHtml(reasonsText)}</div>` : ""}`
      );
      return;
    }

    if (layerId === "tf-unmapped-line" || layerId === "tf-unmapped-fill") {
      this.map.getCanvas().style.cursor = "pointer";
      updateHoverPopup(
        `<div class="tf-popup-title">Possible Unmapped Track Area</div>
         <div class="tf-popup-meta">Approximate area · Community telemetry</div>`
      );
      return;
    }

    if (layerId === "tf-user-pins-dot") {
      this.map.getCanvas().style.cursor = "pointer";
      const name = String(props.name ?? "Personal Pin");
      const cat = String(props.category ?? "waypoint");
      const notes =
        typeof props.notes === "string" && props.notes
          ? `<div class="tf-popup-note">${escapeHtml(props.notes)}</div>`
          : "";
      updateHoverPopup(
        `<div class="tf-popup-title">${escapeHtml(name)}</div>
         <div class="tf-popup-meta">Personal Pin · ${escapeHtml(cat)}</div>
         ${notes}`
      );
      return;
    }

    if (
      layerId === "tf-closures-line" ||
      layerId === "tf-closures-points" ||
      layerId === "tf-closures-polygon-outline" ||
      layerId === "tf-closures-polygon-fill"
    ) {
      this.map.getCanvas().style.cursor = "pointer";
      const title = String(props.title ?? "Closure / Access Alert");
      const subtitle =
        typeof props.subtitle === "string" &&
        props.subtitle.trim() &&
        props.subtitle.trim().toLowerCase() !== title.trim().toLowerCase()
          ? props.subtitle.trim()
          : "";
      const typeLabel = formatClosureTypeLabel(
        String(props.closure_type ?? "warning")
      );
      const agency = typeof props.agency === "string" ? props.agency : "";
      const stale = props.is_stale === true ? " · STALE CACHE" : "";
      const hasTrack =
        typeof props.track_id === "string" && props.track_id.length > 0;
      const hintText =
        layerId === "tf-closures-line" && hasTrack
          ? "Click to inspect track"
          : "Click for details";
      updateHoverPopup(
        `<div class="tf-popup-title">⚠ ${escapeHtml(title)}</div>
         ${subtitle ? `<div class="tf-popup-note">${escapeHtml(subtitle)}</div>` : ""}
         <div class="tf-popup-meta">
           <span class="tf-popup-warn">${escapeHtml(typeLabel)}</span>
           ${agency ? `<span>· ${escapeHtml(agency)}</span>` : ""}
           ${stale ? `<span class="tf-popup-warn">${escapeHtml(stale)}</span>` : ""}
           <span class="tf-popup-hint">${escapeHtml(hintText)}</span>
         </div>`
      );
      return;
    }

    if (layerId === "tf-pois-icons" || layerId === "tf-pois-layer") {
      this.map.getCanvas().style.cursor = "pointer";
      const name = String(props.name ?? "POI");
      const cat = String(props.category ?? props.poi_type ?? "").replace(
        /_/g,
        " "
      );
      const elev =
        typeof props.elevation_m === "number"
          ? `${Math.round(props.elevation_m)} m`
          : typeof props.elev_m === "number"
            ? `${Math.round(props.elev_m)} m`
            : "";
      const note =
        typeof props.access_note === "string" && props.access_note
          ? `<div class="tf-popup-note">${escapeHtml(props.access_note)}</div>`
          : "";
      updateHoverPopup(
        `<div class="tf-popup-title">${escapeHtml(name)}</div>
         <div class="tf-popup-meta">${escapeHtml([cat, elev].filter(Boolean).join(" · "))}</div>
         ${note}`
      );
      return;
    }

    // Track / Steep hover
    this.map.getCanvas().style.cursor = "pointer";
    const trackName = String(
      props.track_name ?? props.name ?? "4WD Track Segment"
    );
    const grade = String(props.grade ?? props.effective_grade ?? "Easy");
    const liveGrade =
      typeof props.live_grade === "string" && props.live_grade
        ? props.live_grade
        : null;
    const wetRisk =
      typeof props.wet_risk_level === "string" &&
      props.wet_risk_level &&
      props.wet_risk_level !== "dry"
        ? props.wet_risk_level.replace(/_/g, " ")
        : null;
    const slope =
      typeof props.max_slope_deg === "number"
        ? `${props.max_slope_deg.toFixed(1)}° max`
        : "";
    const color = getGradeColor(grade);
    const clickHint = this.routePlanMode
      ? "+ Click to add to route"
      : "Click to inspect";
    updateHoverPopup(
      `<div class="tf-popup-title">${escapeHtml(trackName)}</div>
       <div class="tf-popup-meta">
         <span class="tf-popup-dot" style="background:${color}"></span>
         <span>${escapeHtml(grade)}</span>
         ${liveGrade ? `<span>· Live: ${escapeHtml(liveGrade)}</span>` : ""}
         ${slope ? `<span>· ${escapeHtml(slope)}</span>` : ""}
         ${wetRisk ? `<span class="tf-popup-warn">· ${escapeHtml(wetRisk)}</span>` : ""}
         <span class="tf-popup-hint">${escapeHtml(clickHint)}</span>
       </div>`
    );
  }

  private applyBasemapVisibility(): void {
    // Structural readiness comes before any TileJSON or tile finishes loading.
    if (!this.map.getLayer("basemap-osm-underlay")) return;
    const showOsm = this.currentBasemap === "osm";
    const showOpenTopo = this.currentBasemap === "opentopo";
    const showSat = this.currentBasemap === "satellite";
    const showVector = this.currentBasemap === "vector";

    syncVectorBasemap(
      this.map,
      VECTOR_BASEMAP_SOURCE_ID,
      VECTOR_BASEMAP_ALL_LAYER_IDS,
      // Wait for the instance's source setting before choosing an online fallback.
      showVector && this.currentManifest ? () => this.buildCurrentStyle(false) : null
    );
    this.setLayerVis("basemap-osm-underlay", showOsm);
    this.setLayerVis("basemap-opentopo", showOpenTopo);
    this.setLayerVis("basemap-satellite", showSat);

    this.setLayerVis(
      "tf-vbase-road-name",
      showVector && this.currentLayers.highways
    );
    this.setLayerVis(
      "tf-vbase-place-suburb",
      showVector && this.currentLayers.placesRegions
    );
    for (const id of HIGHWAY_LINE_LAYER_IDS) {
      this.setLayerVis(id, this.currentLayers.highways && !showVector);
    }
    this.setLayerVis(
      HIGHWAY_LABEL_LAYER_ID,
      this.currentLayers.highways && !showVector
    );
  }

  private applyLayerVisibility(): void {
    const showVector = this.currentBasemap === "vector";
    for (const id of SELECTED_TRACK_LAYER_IDS) {
      this.setLayerVis(id, this.currentLayers.tracks);
    }
    this.setLayerVis(
      SELECTED_TRACK_STEEP_LAYER_ID,
      this.currentLayers.tracks && this.currentLayers.steepHighlights
    );
    this.setLayerVis("tf-tracks-casing", this.currentLayers.tracks);
    this.setLayerVis("tf-tracks-line", this.currentLayers.tracks);
    this.setLayerVis("tf-tracks-access-warn", this.currentLayers.tracks);
    this.setLayerVis("tf-steep-highlights", this.currentLayers.steepHighlights);
    this.setLayerVis("tf-hotspots-casing", this.currentLayers.hotspots);
    this.setLayerVis("tf-hotspots-line", this.currentLayers.hotspots);
    this.setLayerVis("tf-hotspots-points", this.currentLayers.hotspots);
    this.setLayerVis("tf-closures-polygon-fill", this.currentLayers.closures);
    this.setLayerVis("tf-closures-polygon-outline", this.currentLayers.closures);
    this.setLayerVis(SELECTED_CLOSURE_OUTLINE_LAYER_ID, this.currentLayers.closures);
    this.setLayerVis("tf-closures-line-casing", this.currentLayers.closures);
    this.setLayerVis("tf-closures-line", this.currentLayers.closures);
    this.setLayerVis("tf-closures-points", this.currentLayers.closures);
    this.setLayerVis("tf-reports-gate-halo", this.currentLayers.reports);
    this.setLayerVis("tf-reports-points", this.currentLayers.reports);
    this.setLayerVis("tf-unmapped-fill", this.currentLayers.unmapped);
    this.setLayerVis("tf-unmapped-casing", this.currentLayers.unmapped);
    this.setLayerVis("tf-unmapped-line", this.currentLayers.unmapped);
    this.setLayerVis("tf-hillshade", this.currentLayers.contoursHillshade);
    this.setLayerVis(
      "tf-contours-hillshade",
      this.currentLayers.contoursHillshade
    );
    this.setLayerVis("tf-contours-index", this.currentLayers.contoursHillshade);
    this.setLayerVis("tf-contours-labels", this.currentLayers.contoursHillshade);
    this.setLayerVis("tf-snow-line-fill", this.currentLayers.snowLine);
    this.setLayerVis("tf-snow-line-outline", this.currentLayers.snowLine);
    this.setLayerVis("tf-parks-fill", this.currentLayers.parksWaterways);
    this.setLayerVis("tf-parks-outline", this.currentLayers.parksWaterways);
    this.setLayerVis(
      "tf-waterways-perennial",
      this.currentLayers.parksWaterways
    );
    this.setLayerVis(
      "tf-waterways-intermittent",
      this.currentLayers.parksWaterways
    );
    this.setLayerVis("tf-pois-layer", this.currentLayers.pois);
    this.setLayerVis("tf-pois-icons", this.currentLayers.pois);
    for (const id of HIGHWAY_LINE_LAYER_IDS) {
      this.setLayerVis(id, this.currentLayers.highways && !showVector);
    }
    this.setLayerVis(
      HIGHWAY_LABEL_LAYER_ID,
      this.currentLayers.highways && !showVector
    );
    this.setLayerVis(
      "tf-vbase-road-name",
      showVector && this.currentLayers.highways
    );
    for (const id of PLACES_REGIONS_LAYER_IDS) {
      this.setLayerVis(id, this.currentLayers.placesRegions);
    }
    this.setLayerVis(
      "tf-vbase-place-suburb",
      showVector && this.currentLayers.placesRegions
    );
  }

  private applySnowLineFilter(): void {
    if (!this.currentManifest?.vector_available) return;
    const bands =
      this.currentManifest.snowline_bands_m ?? DEFAULT_SNOWLINE_BANDS_M;
    const filter = buildSnowlineFilter(
      this.currentLayers.snowLineElevationM,
      bands
    );
    if (this.map.getLayer("tf-snow-line-fill")) {
      this.map.setFilter("tf-snow-line-fill", filter);
    }
    if (this.map.getLayer("tf-snow-line-outline")) {
      this.map.setFilter("tf-snow-line-outline", filter);
    }
  }

  private applyFallbackData(): void {
    const tracks = this.fallbackTracks ?? EMPTY_FEATURE_COLLECTION;
    const tracksSrc = this.map.getSource<maplibregl.GeoJSONSource>("tf-tracks");
    tracksSrc?.setData(tracks);

    const steepFeatures = tracks.features.filter((f) => f.properties?.is_steep_highlight === true);
    const steepSrc = this.map.getSource<maplibregl.GeoJSONSource>("tf-steep");
    steepSrc?.setData({ type: "FeatureCollection", features: steepFeatures });

    const poisSrc = this.map.getSource<maplibregl.GeoJSONSource>("tf-pois");
    poisSrc?.setData(this.fallbackPois ? poisToGeoJson(this.fallbackPois) : EMPTY_FEATURE_COLLECTION);
  }

  private applyClosuresData(): void {
    const src = this.map.getSource("tf-closures") as
      | maplibregl.GeoJSONSource
      | undefined;
    src?.setData(this.closuresGeoJson ?? EMPTY_FEATURE_COLLECTION);
  }

  private applyHotspotsData(): void {
    const src = this.map.getSource("tf-hotspots") as
      | maplibregl.GeoJSONSource
      | undefined;
    src?.setData(this.hotspotsGeoJson ?? EMPTY_FEATURE_COLLECTION);
  }

  private applyRecordedTrackData(): void {
    const { liveLineFc, backtrackLineFc, headPointFc } =
      buildRecordedTrackGeoJson(this.recordedPoints, this.backtrackActive);
    const liveSrc = this.map.getSource("tf-recorded-track") as
      | maplibregl.GeoJSONSource
      | undefined;
    const backSrc = this.map.getSource("tf-backtrack-route") as
      | maplibregl.GeoJSONSource
      | undefined;
    const headSrc = this.map.getSource("tf-recorder-head") as
      | maplibregl.GeoJSONSource
      | undefined;
    liveSrc?.setData(liveLineFc);
    backSrc?.setData(backtrackLineFc);
    headSrc?.setData(headPointFc);
  }

  private applyReportsData(): void {
    const src = this.map.getSource("tf-reports") as
      | maplibregl.GeoJSONSource
      | undefined;
    src?.setData(this.reportsGeoJson ?? EMPTY_FEATURE_COLLECTION);
  }

  private applyUnmappedData(): void {
    const src = this.map.getSource("tf-unmapped") as
      | maplibregl.GeoJSONSource
      | undefined;
    src?.setData(this.unmappedGeoJson ?? EMPTY_FEATURE_COLLECTION);
  }

  private applyPlannedRouteData(): void {
    const lineSrc = this.map.getSource("tf-planned-route") as
      | maplibregl.GeoJSONSource
      | undefined;
    const pinsSrc = this.map.getSource("tf-planned-route-pins") as
      | maplibregl.GeoJSONSource
      | undefined;
    lineSrc?.setData(this.plannedRouteLineFc);
    pinsSrc?.setData(this.plannedRoutePinsFc);
  }

  private applyUserPinsData(): void {
    const src = this.map.getSource("tf-user-pins") as
      | maplibregl.GeoJSONSource
      | undefined;
    src?.setData(userPinsToGeoJson(this.userPins));
  }

  private applyUserLocationAccuracy(): void {
    try {
      const src = this.map.getSource("tf-user-location-accuracy") as
        | maplibregl.GeoJSONSource
        | undefined;
      src?.setData(buildAccuracyCircleGeoJson(this.userLocationFix));
    } catch (err) {
      console.debug(
        "Deferring user location accuracy update until map style is ready:",
        err
      );
    }
  }

  private syncUserLocationHeadingRotation(): void {
    if (!this.userLocationHeadingEl || !this.userLocationFix) return;
    if (
      shouldShowHeadingCone(this.userLocationFix) &&
      typeof this.userLocationFix.heading_deg === "number"
    ) {
      const deg = computeScreenHeadingDeg(
        this.userLocationFix.heading_deg,
        this.map.getBearing()
      );
      this.userLocationHeadingEl.style.transform = `translate(-50%, -50%) rotate(${deg.toFixed(1)}deg)`;
      this.userLocationHeadingEl.classList.add("visible");
    } else {
      this.userLocationHeadingEl.classList.remove("visible");
    }
  }

  private setLayerVis(layerId: string, visible: boolean): void {
    if (!this.map.getLayer(layerId)) return;
    this.map.setLayoutProperty(
      layerId,
      "visibility",
      visible ? "visible" : "none"
    );
  }

  private applySearchPin(lat: number, lon: number, label: string): void {
    const src = this.map.getSource("tf-search-pin") as
      | maplibregl.GeoJSONSource
      | undefined;
    src?.setData(buildSearchPinGeoJson(lat, lon, label));
  }
}
