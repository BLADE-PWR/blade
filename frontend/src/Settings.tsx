import { useCallback, useEffect, useState } from "react";

import { getJSON, send } from "./gateway";
import type { Background } from "./MapView";
import { type Drone, type Situation, shownMap } from "./situation";

const RULE_NAMES: Record<string, string> = {
  vehicle_group: "Vehicle group",
  lost_contact: "Lost contact",
  uncertain_position: "Uncertain position",
  infantry_resolution: "Infantry resolution",
  explosion_near: "Explosion nearby",
  zone: "Zone",
  group_motion: "Group motion",
};

type Rules = Record<string, { enabled?: boolean }>;

function RulePicker({ wid }: { wid: string }) {
  const [rules, setRules] = useState<Rules | null>(null);
  const [error, setError] = useState<string | null>(null);
  const path = `/api/decision/${encodeURIComponent(wid)}/rules`;

  useEffect(() => {
    let current = true; // ignore a late answer for the previous world
    setRules(null);
    setError(null);
    getJSON<Rules>(path)
      .then((r) => current && setRules(r))
      .catch((e: Error) => current && setError(`Cannot read the alert rules: ${e.message}`));
    return () => {
      current = false;
    };
  }, [path]);

  const toggle = (name: string, enabled: boolean) =>
    send<Rules>("PUT", path, { [name]: { enabled } })
      .then((r) => {
        setRules(r);
        setError(null);
      })
      .catch((e: Error) => setError(`Rule not changed: ${e.message}`));

  if (rules === null) return error ? <span className="error">{error}</span> : null;
  return (
    <div className="rules">
      {Object.entries(rules).map(([name, p]) => (
        <label key={name}>
          <input type="checkbox" checked={p.enabled !== false} onChange={(e) => toggle(name, e.target.checked)} />{" "}
          {RULE_NAMES[name] ?? name}
        </label>
      ))}
      {error && <span className="error">{error}</span>}
    </div>
  );
}

type StreamModel = { model: string; active?: string | null; px?: number | null };

function autoState(s: StreamModel): string {
  if (s.active === undefined) return "";
  const px = s.px == null ? "" : `, ${s.px} px`;
  return s.active ? `${s.active}${px}` : `off, no model covers this scale${px}`;
}

function ModelPicker({ sid }: { sid: string }) {
  const [models, setModels] = useState<string[]>([]);
  const [model, setModel] = useState<StreamModel | null>(null);
  const [error, setError] = useState<string | null>(null);
  const path = `/api/detector/${encodeURIComponent(sid)}/model`;

  useEffect(() => {
    let current = true; // ignore a late answer for the previous drone
    setModel(null);
    setError(null);
    Promise.all([getJSON<{ id: string }[]>("/api/models"), getJSON<StreamModel>(path)])
      .then(([all, mine]) => {
        if (!current) return;
        setModels(all.map((m) => m.id));
        setModel(mine);
      })
      .catch((e: Error) => current && setError(`Cannot read the models: ${e.message}`));
    return () => {
      current = false;
    };
  }, [path]);

  const auto = model?.model === "auto";
  useEffect(() => {
    if (!auto) return;
    const poll = () =>
      getJSON<StreamModel>(path)
        .then((m) =>
          setModel((old) => (old?.model === "auto" && (old.active !== m.active || old.px !== m.px) ? m : old)),
        )
        .catch(() => undefined);
    const timer = setInterval(poll, 2000);
    return () => clearInterval(timer);
  }, [auto, path]);

  const choose = (id: string) =>
    send<StreamModel>("PUT", path, { model: id })
      .then((r) => {
        setModel(r);
        setError(null);
      })
      .catch((e: Error) => setError(`Model not switched: ${e.message}`));

  if (model === null) return error ? <span className="error">{error}</span> : null;
  return (
    <div className="model-picker">
      <select value={model.model} onChange={(e) => choose(e.target.value)} aria-label="Detector model">
        <option value="auto">auto (by scale)</option>
        {models.map((m) => (
          <option key={m}>{m}</option>
        ))}
      </select>
      {auto && <span className="muted mono">{autoState(model)}</span>}
      {error && <span className="error">{error}</span>}
    </div>
  );
}

type RouteRow = {
  model: string;
  loaded: boolean;
  min_px?: number;
  max_px?: number | null;
  yaml?: { min_px: number | null; max_px: number | null };
};
type Route = { models: RouteRow[]; margin: number; hold_s: number; custom: boolean };
type Draft = { model: string; loaded: boolean; yaml?: RouteRow["yaml"]; min: string; max: string };

// an empty field means the model.yaml value
const overridden = (value: number | null | undefined, fromYaml: number | null | undefined) =>
  value && value !== fromYaml ? String(value) : "";

function toDraft(r: RouteRow): Draft {
  return {
    model: r.model,
    loaded: r.loaded,
    yaml: r.yaml,
    min: overridden(r.min_px, r.yaml?.min_px),
    max: overridden(r.max_px, r.yaml?.max_px),
  };
}

const orNull = (text: string) => (text.trim() === "" ? null : Number(text));

function AutoModels() {
  const [rows, setRows] = useState<Draft[] | null>(null);
  const [margin, setMargin] = useState("");
  const [holdS, setHoldS] = useState("");
  const [useDefault, setUseDefault] = useState(true);
  const [available, setAvailable] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);

  const show = useCallback((r: Route) => {
    setRows(r.models.map(toDraft));
    setMargin(String(r.margin));
    setHoldS(String(r.hold_s));
    setUseDefault(!r.custom);
    setError(null);
  }, []);
  useEffect(() => {
    Promise.all([getJSON<Route>("/api/routing"), getJSON<{ id: string }[]>("/api/models")])
      .then(([r, all]) => {
        show(r);
        setAvailable(all.map((m) => m.id).filter((id) => !id.startsWith("oracle")));
      })
      .catch((e: Error) => setError(`Cannot read the auto models: ${e.message}`));
  }, [show]);

  if (rows === null) return error ? <span className="error">{error}</span> : null;
  const edit = (i: number, patch: Partial<Draft>) => setRows(rows.map((r, k) => (k === i ? { ...r, ...patch } : r)));
  const move = (i: number, by: number) => {
    const next = [...rows];
    [next[i], next[i + by]] = [next[i + by], next[i]];
    setRows(next);
  };
  const apply = () =>
    send<Route>("PUT", "/api/routing", {
      models: rows.map((r) => ({ model: r.model, min_px: orNull(r.min), max_px: orNull(r.max) })),
      margin: Number(margin),
      hold_s: Number(holdS),
    })
      .then(show)
      .catch((e: Error) => setError(`Not saved: ${e.message}`));
  // on: drops the saved routing now; off: only unlocks the fields
  const toggleDefault = (on: boolean) =>
    on
      ? send<Route>("DELETE", "/api/routing")
          .then(show)
          .catch((e: Error) => setError(`Not reset: ${e.message}`))
      : setUseDefault(false);
  const addable = available.filter((id) => !rows.some((r) => r.model === id));

  return (
    <div className="auto-models">
      <label>
        <input type="checkbox" checked={useDefault} onChange={(e) => toggleDefault(e.target.checked)} /> Use default
        configuration
      </label>
      <fieldset className="auto-fields" disabled={useDefault}>
        {rows.map((r, i) => (
          <div className="auto-model" key={r.model}>
            <span className="mono">
              {r.model}
              {!r.loaded && <span className="error"> (not loaded)</span>}
            </span>
            <div className="auto-row">
              {(["min", "max"] as const).map((k) => (
                <label key={k}>
                  {k} px{" "}
                  <input
                    type="number"
                    min={0}
                    value={r[k]}
                    placeholder={String(r.yaml?.[`${k}_px`] ?? "–")}
                    onChange={(e) => edit(i, { [k]: e.target.value })}
                    aria-label={`${r.model} ${k === "min" ? "smallest" : "largest"} object, px`}
                  />
                </label>
              ))}
            </div>
            <div className="auto-row">
              <button onClick={() => move(i, -1)} disabled={i === 0} aria-label={`${r.model} higher priority`}>
                Up
              </button>
              <button
                onClick={() => move(i, 1)}
                disabled={i === rows.length - 1}
                aria-label={`${r.model} lower priority`}
              >
                Down
              </button>
              <button onClick={() => setRows(rows.filter((_, k) => k !== i))} aria-label={`Remove ${r.model}`}>
                Remove
              </button>
            </div>
          </div>
        ))}
        <div className="auto-row">
          <select
            value=""
            onChange={(e) =>
              e.target.value && setRows([...rows, { model: e.target.value, loaded: true, min: "", max: "" }])
            }
            aria-label="Add a model"
            disabled={addable.length === 0}
          >
            <option value="">Add a model</option>
            {addable.map((id) => (
              <option key={id}>{id}</option>
            ))}
          </select>
          <label>
            margin{" "}
            <input
              type="number"
              min={0}
              max={0.99}
              step={0.05}
              value={margin}
              onChange={(e) => setMargin(e.target.value)}
            />
          </label>
          <label>
            hold s <input type="number" min={0} step={0.5} value={holdS} onChange={(e) => setHoldS(e.target.value)} />
          </label>
        </div>
        <div className="auto-row">
          <button onClick={apply}>Apply</button>
        </div>
      </fieldset>
      {error && <span className="error">{error}</span>}
    </div>
  );
}

type SettingsProps = { sit: Situation; drone?: Drone; layer: Background; onLayer: (l: Background) => void };

export function Settings({ sit, drone, layer, onLayer }: SettingsProps) {
  const wid = drone?.wid ?? sit.session?.replays[0]?.wid;
  return (
    <section className="panel settings" aria-label="Settings">
      <div className="panel-head">
        <strong>Settings</strong>
      </div>
      <div className="setting">
        <span className="muted">Map</span>
        <span className="mono">{shownMap(sit, drone?.sid ?? null) ?? "waiting for a drone"}</span>
      </div>
      <p className="muted setting-note">Each world is on the map its first drone reports.</p>
      <div className="setting">
        <span className="muted">Background</span>
        <div className="switch" role="group" aria-label="Map background">
          <button aria-pressed={layer === "auto"} onClick={() => onLayer("auto")}>
            Orthophoto
          </button>
          <button aria-pressed={layer === "hillshade"} onClick={() => onLayer("hillshade")}>
            Hillshade
          </button>
        </div>
      </div>
      <div className="setting">
        <span className="muted">Alerts</span>
        {wid ? <RulePicker wid={wid} /> : <span className="muted">waiting for a drone</span>}
      </div>
      <p className="muted setting-note">
        Rules that raise alerts. Live, they are the mission's: every map of it, also when it starts again, until the
        server restarts.
      </p>
      <div className="setting setting-top">
        <span className="muted">Auto models</span>
        <details className="auto-details">
          <summary>Model ranges</summary>
          <p className="muted">
            What a drone on "auto" chooses from, first match wins. Min px and max px are the smallest and largest size,
            in pixels on the model's input, of a 1.8 m object where the camera aims: zoom and range decide it. An empty
            field is the model's own range (grey). When no model covers the scale, nothing is detected, so no flickering
            boxes.
          </p>
          <AutoModels />
        </details>
      </div>
      <div className="panel-head settings-head">
        <strong>Drone settings</strong>
        {drone && <span className="mono muted">{drone.sid}</span>}
      </div>
      <div className="setting">
        <span className="muted">Model</span>
        {drone ? <ModelPicker sid={drone.sid} /> : <span className="muted">choose a drone</span>}
      </div>
    </section>
  );
}
