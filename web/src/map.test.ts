import { afterEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_LAYER_VISIBILITY } from "./layerPrefsHelpers";
import { TrailForgeMap } from "./map";

const { camera, popup, listeners, canvas } = vi.hoisted(() => {
  const listeners = new Map<string, (event: unknown) => void>();
  const canvas = { style: { cursor: "" } };
  const popup = {
    open: false,
    html: "",
    isOpen: () => popup.open,
    setLngLat: vi.fn(),
    setHTML: vi.fn((html: string) => {
      popup.html = html;
      return popup;
    }),
    addTo: vi.fn(() => {
      popup.open = true;
      return popup;
    }),
    remove: () => {
      popup.open = false;
    },
  };
  popup.setLngLat.mockReturnValue(popup);

  const camera = {
    addControl: vi.fn(),
    on: (name: string, listener: (event: unknown) => void) => listeners.set(name, listener),
    getCenter: vi.fn(() => ({ lat: -36, lng: 148 })),
    getZoom: vi.fn(() => 14),
    zoomIn: vi.fn(),
    zoomOut: vi.fn(),
    getSource: () => undefined,
    isMoving: vi.fn(() => false),
    flyTo: vi.fn<(options: unknown, eventData?: unknown) => void>(),
    easeTo: vi.fn<(options: unknown, eventData?: unknown) => void>(),
    getCanvas: () => canvas,
    getLayer: (id: string) => id,
    queryRenderedFeatures: vi.fn<(bbox: unknown, options: { layers: string[] }) => unknown[]>(),
  };
  return { camera, popup, listeners, canvas };
});

vi.mock("maplibre-gl", () => ({
  Map: function () { return camera; },
  Popup: function () { return popup; },
  ScaleControl: class {},
  addProtocol: vi.fn(),
  setWorkerUrl: vi.fn(),
}));

function setupMap() {
  listeners.clear();
  camera.getCenter.mockReset();
  camera.getZoom.mockReset();
  canvas.style.cursor = "";
  popup.open = false;
  popup.html = "";

  const frames = new Map<number, FrameRequestCallback>();
  let nextFrame = 0;
  vi.stubGlobal("window", {
    location: { origin: "http://localhost" },
    requestAnimationFrame(callback: FrameRequestCallback) {
      frames.set(++nextFrame, callback);
      return nextFrame;
    },
    cancelAnimationFrame: (id: number) => frames.delete(id),
  });

  const onMapMoveEnd = vi.fn();
  const map = new TrailForgeMap({} as HTMLElement, { onMapMoveEnd }, {
    initialBasemap: "offline-topo",
    initialLayers: { ...DEFAULT_LAYER_VISIBILITY, snowLineElevationM: 1600 },
  });

  function fire(name: string, event?: unknown) {
    listeners.get(name)?.(event);
  }

  function movePointer(x = 20) {
    fire("mousemove", { point: { x, y: 20 }, lngLat: { lng: 148 + x / 100, lat: -36 } });
  }

  function renderFrame() {
    for (const [id, callback] of frames) {
      frames.delete(id);
      callback(0);
    }
  }

  return { map, onMapMoveEnd, fire, movePointer, renderFrame };
}

function renderHit(layerId: string | null, name = "") {
  camera.queryRenderedFeatures.mockImplementation((_bbox, { layers }) => {
    if (!layerId || !layers.includes(layerId)) return [];
    return [{ layer: { id: layerId }, properties: { name }, geometry: { type: "Point", coordinates: [148, -36] } }];
  });
}

afterEach(() => vi.unstubAllGlobals());

describe("map camera privacy", () => {
  it("keeps the GPS view out of passive URL updates across layout changes", () => {
    const { map, onMapMoveEnd, fire } = setupMap();
    map.flyToUserLocation(-36, 148);
    const gps = camera.flyTo.mock.lastCall?.[1] ?? {};
    fire("moveend", gps);
    map.setUserLocation(null);
    // MapLibre fires an untagged moveend on every idle resize, even after GPS stops.
    for (let i = 0; i < 2; i++) {
      fire("resize", {});
      fire("moveend", {});
    }
    expect(onMapMoveEnd).not.toHaveBeenCalled();
    expect(map.getViewForUrl()).toBeNull();
    expect(map.getView()).toEqual({ lat: -36, lon: 148, zoom: 14 });

    // A resize during navigation has no moveend of its own.
    camera.isMoving.mockReturnValueOnce(true);
    fire("resize", {});
    camera.getCenter.mockReturnValue({ lat: -36, lng: 148.1 });
    fire("moveend", {});
    expect(onMapMoveEnd).toHaveBeenCalledExactlyOnceWith(-36, 148.1, 14);
    expect(map.getViewForUrl()).toEqual(map.getView());
  });

  it.each(["zoomIn", "zoomOut", "resetNorth"] as const)(
    "keeps the GPS centre private after stopping location and using %s",
    (action) => {
      const { map, onMapMoveEnd, fire } = setupMap();
      map.flyToUserLocation(-36, 148);
      fire("moveend", camera.flyTo.mock.lastCall?.[1] ?? {});
      map.setUserLocation(null);
      map[action]();
      if (action !== "resetNorth") camera.getZoom.mockReturnValue(action === "zoomIn" ? 15 : 13);
      fire("moveend", {});
      expect(onMapMoveEnd).not.toHaveBeenCalled();
      expect(map.getViewForUrl()).toBeNull();

      // Reprojection can change centre coordinates below the URL's four decimals.
      camera.getCenter.mockReturnValue({ lat: -36.00001, lng: 148.00001 });
      fire("moveend", {});
      expect(onMapMoveEnd).not.toHaveBeenCalled();
      expect(map.getViewForUrl()).toBeNull();

      camera.getCenter.mockReturnValue({ lat: -36.001, lng: 148.00001 });
      fire("moveend", {});
      expect(onMapMoveEnd).toHaveBeenCalledExactlyOnceWith(-36.001, 148.00001, camera.getZoom());
      expect(map.getViewForUrl()).toEqual(map.getView());
    }
  );

  it.each([false, true])("keeps an in-flight GPS view private when it interrupts navigation (pan only: %s)", (animatePanOnly) => {
    const { map, onMapMoveEnd, fire } = setupMap();
    const movement = animatePanOnly ? camera.easeTo : camera.flyTo;
    // MapLibre synchronously ends the previous flight before starting this one.
    movement.mockImplementationOnce(() => fire("moveend", {}));
    map.flyToUserLocation(-36, 148, { animatePanOnly });
    map.setUserLocation(null);
    expect(map.getViewForUrl()).toBeNull();

    onMapMoveEnd.mockClear();
    camera.isMoving.mockReturnValueOnce(true);
    fire("resize", {});
    fire("moveend", movement.mock.lastCall?.[1] ?? {});
    expect(onMapMoveEnd).not.toHaveBeenCalled();
    expect(map.getViewForUrl()).toBeNull();
  });

  it.each([false, true])("filters GPS camera end events (pan only: %s)", (animatePanOnly) => {
    const { map, onMapMoveEnd, fire } = setupMap();
    const movement = animatePanOnly ? camera.easeTo : camera.flyTo;
    map.flyToUserLocation(-36, 148, { animatePanOnly });

    // MapLibre forwards movement metadata on both natural and interrupted ends.
    fire("moveend", movement.mock.lastCall?.[1] ?? {});
    expect(onMapMoveEnd).not.toHaveBeenCalled();

    fire("moveend", {});
    expect(onMapMoveEnd).not.toHaveBeenCalled();
    camera.getCenter.mockReturnValue({ lat: -36, lng: 148.001 });
    fire("moveend", {});
    expect(onMapMoveEnd).toHaveBeenCalledExactlyOnceWith(-36, 148.001, 14);
  });
});

describe("map hover popup", () => {
  it("closes a place popup when the pointer moves to an empty part of the map", () => {
    const { movePointer, renderFrame } = setupMap();
    renderHit("tf-places-town", "Pine & Glen");
    movePointer();
    renderFrame();
    expect(popup).toMatchObject({ open: true });
    expect(popup.html).toContain("Pine &amp; Glen");

    renderHit(null);
    movePointer();
    renderFrame();
    expect(popup.open).toBe(false);
    expect(canvas.style.cursor).toBe("");
  });

  it("clears cursor and cancels queued hover work when the pointer leaves", () => {
    const { fire, movePointer, renderFrame } = setupMap();
    renderHit("tf-places-town", "Pine Glen");
    movePointer();
    renderFrame();
    expect(popup.open).toBe(true);
    expect(canvas.style.cursor).toBe("pointer");

    movePointer(21);
    fire("mouseout");
    renderFrame();
    expect(popup.open).toBe(false);
    expect(canvas.style.cursor).toBe("");
  });

  it("restores the track popup after moving from a track to a place and back", () => {
    const { movePointer, renderFrame } = setupMap();
    for (const [layerId, name] of [
      ["tf-tracks-line", "Ridge Track"],
      ["tf-places-town", "Pine Glen"],
      ["tf-tracks-line", "Ridge Track"],
    ] as const) {
      renderHit(layerId, name);
      movePointer();
      renderFrame();
      expect(popup.html).toContain(name);
    }
  });
});
