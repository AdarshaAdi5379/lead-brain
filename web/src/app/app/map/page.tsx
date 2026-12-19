"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import { MapPin, X } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import type { MapFeature, MapFeatureCollection, MapPinProperties } from "@/lib/types";
import { PriorityBadge, ScorePill } from "@/components/ui/badges";

const LIGHT_STYLE: maplibregl.StyleSpecification = {
  version: 8,
  sources: {
    osm: {
      type: "raster",
      tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
      tileSize: 256,
      attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>',
    },
  },
  layers: [
    {
      id: "osm-base",
      type: "raster",
      source: "osm",
    },
  ],
};

export default function MapPage() {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const [collection, setCollection] = useState<MapFeatureCollection>({
    type: "FeatureCollection",
    features: [],
  });
  const collectionRef = useRef<MapFeatureCollection>(collection);
  collectionRef.current = collection;
  const [minScore, setMinScore] = useState(0);
  const [priorityFilter, setPriorityFilter] = useState("");
  const [cityFilter, setCityFilter] = useState("");
  const [selectedPin, setSelectedPin] = useState<MapPinProperties | null>(null);
  const [mapUnavailable, setMapUnavailable] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadPins = useCallback(async () => {
    try {
      const data = await apiClient.getMapPins({
        min_score: minScore,
        priority: priorityFilter ? [priorityFilter] : undefined,
        city: cityFilter || undefined,
      });
      setCollection(data);
      setLoadError(null);
    } catch (err) {
      setLoadError(err instanceof ApiClientError ? err.message : "Could not load map pins.");
    }
  }, [cityFilter, minScore, priorityFilter]);

  useEffect(() => {
    void loadPins();
  }, [loadPins]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || mapRef.current) return;

    try {
      const map = new maplibregl.Map({
        container: el,
        style: LIGHT_STYLE,
        center: [-97.7431, 30.2672],
        zoom: 9,
      });

      map.on("load", () => {
        if (!map.getSource("leads")) {
          const latest = collectionRef.current;
          map.addSource("leads", {
            type: "geojson",
            data: latest,
            cluster: true,
            clusterMaxZoom: 12,
            clusterRadius: 45,
          });
          if (latest.features.length > 0) {
            map.flyTo({ center: latest.features[0].geometry.coordinates, zoom: 11, essential: true });
          }
          map.addLayer({
            id: "clusters",
            type: "circle",
            source: "leads",
            filter: ["has", "point_count"],
            paint: {
              "circle-color": "#0f172a",
              "circle-radius": 18,
              "circle-stroke-width": 2,
              "circle-stroke-color": "#ffffff",
            },
          });
          map.addLayer({
            id: "cluster-count",
            type: "symbol",
            source: "leads",
            filter: ["has", "point_count"],
            layout: {
              "text-field": "{point_count_abbreviated}",
              "text-size": 12,
            },
            paint: { "text-color": "#ffffff" },
          });
          map.addLayer({
            id: "unclustered-point",
            type: "circle",
            source: "leads",
            filter: ["!", ["has", "point_count"]],
            paint: {
              "circle-color": [
                "match",
                ["get", "priority"],
                "Hot",
                "#e11d48",
                "Warm",
                "#d97706",
                "Cold",
                "#0284c7",
                "#475569",
              ],
              "circle-radius": 8,
              "circle-stroke-width": 2,
              "circle-stroke-color": "#ffffff",
            },
          });

          map.on("click", "unclustered-point", (event) => {
            const feature = event.features?.[0];
            if (feature?.properties) {
              setSelectedPin(feature.properties as unknown as MapPinProperties);
            }
          });
        }
      });

      mapRef.current = map;
      return () => {
        map.remove();
        mapRef.current = null;
      };
    } catch {
      setMapUnavailable(true);
      return undefined;
    }
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const src = map.getSource("leads") as maplibregl.GeoJSONSource | undefined;
    if (src) {
      src.setData(collection as GeoJSON.FeatureCollection);
    }
    if (collection.features.length > 0) {
      const first: MapFeature = collection.features[0];
      map.flyTo({ center: first.geometry.coordinates, zoom: 11, essential: true });
    }
  }, [collection]);

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-2xl font-extrabold tracking-tight text-slate-900">
          Territory Vector Map ({collection.features.length} pins)
        </h1>
        <p className="mt-1 text-sm text-slate-600">
          Clustered MapLibre territory view of geo-coded leads by score and priority.
        </p>
      </div>

      <div className="grid gap-3 rounded-xl border border-slate-200 bg-white p-4 sm:grid-cols-3">
        <input
          type="number"
          min={0}
          max={100}
          value={minScore}
          onChange={(e) => setMinScore(Number(e.target.value) || 0)}
          placeholder="Minimum score"
          className="font-mono-num rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600"
        />
        <select
          aria-label="Map priority filter"
          value={priorityFilter}
          onChange={(e) => setPriorityFilter(e.target.value)}
          className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-600"
        >
          <option value="">All Priorities</option>
          <option value="Hot">Hot</option>
          <option value="Warm">Warm</option>
          <option value="Cold">Cold</option>
          <option value="Low">Low</option>
        </select>
        <input
          type="text"
          value={cityFilter}
          onChange={(e) => setCityFilter(e.target.value)}
          placeholder="Filter by city..."
          className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600"
        />
      </div>

      {loadError && (
        <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {loadError}
        </p>
      )}

      <div className="grid gap-5 lg:grid-cols-12">
        <div className="relative overflow-hidden rounded-2xl border border-slate-200 bg-slate-100 lg:col-span-8">
          <div ref={containerRef} className="h-[480px] w-full" />
          {mapUnavailable && (
            <div className="absolute inset-0 flex items-center justify-center bg-slate-50/90 p-6 text-center text-xs text-slate-600">
              WebGL context unavailable in this browser; select any geo-coded lead from the
              territory directory on the right.
            </div>
          )}
        </div>

        <aside className="flex h-[480px] flex-col rounded-2xl border border-slate-200 bg-white lg:col-span-4">
          <div className="border-b border-slate-200 px-4 py-3 text-xs font-bold uppercase tracking-wider text-slate-500">
            Geo-Coded Leads
          </div>
          <div className="flex-1 divide-y divide-slate-100 overflow-y-auto">
            {collection.features.map((f) => (
              <button
                key={f.properties.lead_id}
                type="button"
                onClick={() => setSelectedPin(f.properties)}
                className="flex w-full items-center justify-between gap-3 px-4 py-3 text-left hover:bg-slate-50"
              >
                <div className="min-w-0">
                  <p className="truncate text-sm font-semibold text-slate-900">
                    {f.properties.business_name || `Lead #${f.properties.lead_id}`}
                  </p>
                  <p className="truncate text-xs text-slate-500">
                    {[f.properties.city, f.properties.category].filter(Boolean).join(" · ")}
                  </p>
                </div>
                <ScorePill score={f.properties.lead_score} />
              </button>
            ))}
            {collection.features.length === 0 && (
              <div className="flex h-full flex-col items-center justify-center p-6 text-center text-xs text-slate-500">
                <MapPin className="mb-2 h-5 w-5 text-slate-400" />
                No leads with latitude/longitude match your filters yet.
              </div>
            )}
          </div>
        </aside>
      </div>

      {selectedPin && (
        <div className="fixed bottom-6 right-6 z-40 w-full max-w-sm rounded-2xl border border-slate-200 bg-white p-5 shadow-2xl">
          <div className="flex items-start justify-between gap-3">
            <div>
              <p className="text-xs font-semibold text-slate-500">
                {[selectedPin.category, selectedPin.city, selectedPin.state]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
              <h2 className="text-base font-bold text-slate-900">
                {selectedPin.business_name || `Lead #${selectedPin.lead_id}`}
              </h2>
            </div>
            <button
              type="button"
              onClick={() => setSelectedPin(null)}
              className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
          <div className="mt-3 flex items-center gap-2">
            <PriorityBadge priority={selectedPin.priority} />
            <ScorePill score={selectedPin.lead_score} />
          </div>
          {selectedPin.top_opportunity && (
            <p className="mt-3 text-xs text-slate-600">
              <strong>Top Opportunity:</strong> {selectedPin.top_opportunity}
            </p>
          )}
          <Link
            href={`/app/leads/${selectedPin.lead_id}`}
            className="mt-4 block w-full rounded-xl bg-slate-900 px-4 py-2 text-center text-xs font-semibold text-white hover:bg-slate-800"
          >
            Inspect Full Audit
          </Link>
        </div>
      )}
    </div>
  );
}
