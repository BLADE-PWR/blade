// View 2: every drone in view, with the map or the video on the main panel.
import { useState } from "react";

import type { MainPanel } from "./App";
import { nameOf } from "./classes";
import type { HiddenCountEval, Vec2 } from "./contracts";
import { AlertList } from "./Lists";
import { type Background, MapView } from "./MapView";
import { Settings } from "./Settings";
import {
  allAlerts,
  type Drone,
  droneIn,
  droneName,
  type Filter,
  latencyS,
  type ShownAlert,
  type Situation,
  seeking,
  shownFrame,
  shownWorld,
  stageTimes,
  transmitting,
  worldNow,
  worldOf,
} from "./situation";
import { Video } from "./Video";

const ALL: Filter = { hidden: new Set(), stale: true };

type Props = {
  sit: Situation;
  sids: string[];
  sid: string | null;
  main: MainPanel;
  onDrone: (sid: string) => void;
  onOperator: () => void;
};

export function Command({ sit, sids, sid, main, onDrone, onOperator }: Props) {
  const [selected, setSelected] = useState<string | null>(null);
  const [alertId, setAlertId] = useState<string | null>(null);
  const [centre, setCentre] = useState<{ xy: Vec2; at: number } | null>(null);
  const [layer, setLayer] = useState<Background>("auto");
  const [settings, setSettings] = useState(false);
  const now = Date.now() / 1000;
  const alerts = allAlerts(sit);
  const alert = alerts.find((a) => a.key === alertId) ?? null;
  const drones = sids.map((s) => sit.drones.get(s)).filter((d): d is Drone => d !== undefined);
  const live = drones.filter((d) => transmitting(d, now)).length;
  const drone = sid ? sit.drones.get(sid) : undefined;
  const pickDrone = (s: string) => {
    if (sit.drones.get(s)?.wid !== drone?.wid) setSelected(null); // another world: its object ids are its own
    onDrone(s);
    const c = sit.drones.get(s)?.geo?.centre;
    if (c) setCentre({ xy: [c[0], c[1]], at: Date.now() });
  };
  const pickAlert = (a: ShownAlert) => {
    setAlertId(a.key === alertId ? null : a.key);
    const other = a.wid !== drone?.wid ? droneIn(sit, a.wid) : undefined; // on another map: show that map
    if (other) {
      setSelected(null);
      onDrone(other);
    }
    if (a.xy) setCentre({ xy: a.xy, at: Date.now() });
  };
  const map = (
    <MapView
      sit={sit}
      focus={sid}
      selected={selected}
      onSelect={setSelected}
      centre={centre}
      alert={alert}
      filter={ALL}
      overview
      layer={layer}
    />
  );

  if (main === "video") {
    return (
      <div className="operator">
        <aside className="side-col">
          <section className="panel map-panel" aria-label="Overview map">
            {map}
          </section>
          <StatePanel sit={sit} sid={sid} />
          <AccuracyPanel sit={sit} sid={sid} />
          <Settings sit={sit} drone={drone} layer={layer} onLayer={setLayer} />
        </aside>
        <div className="main-col">
          <div className="thumbs" role="group" aria-label="Drone choice">
            {sids.map((s) => (
              <button key={s} className="thumb-card" aria-pressed={s === sid} onClick={() => pickDrone(s)}>
                <span className="panel-head">
                  <DroneName sit={sit} sid={s} now={now} />
                </span>
                <DroneVideo sit={sit} sid={s} thumb />
              </button>
            ))}
          </div>
          {sid && (
            <section className="panel main-video" aria-label="Video of the chosen drone">
              <div className="panel-head">
                <strong>Drone {droneName(sit, sid)}</strong>
                {drone?.geo && (
                  <span className="muted">
                    altitude <span className="mono value">{drone.geo.camera[2].toFixed(0)} m</span>
                  </span>
                )}
              </div>
              <DroneVideo sit={sit} sid={sid} />
            </section>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="operator">
      <section className="panel command-map" aria-label="Map of all drones">
        {map}
        <div className="map-summary">
          <span>
            objects: <span className="mono value">{shownWorld(sit, sid).objects.size}</span>
          </span>
          <span>
            drones sending:{" "}
            <span className="mono value">
              {live} of {sids.length}
            </span>
          </span>
          <span>
            alerts: <span className="mono value">{alerts.length}</span>
          </span>
        </div>
      </section>
      <aside className="side-col">
        <section className="panel" aria-label="Drones">
          <div className="panel-head">
            <strong>Drones</strong>
          </div>
          <ul className="rows">
            {sids.map((s) => (
              <li key={s}>
                <button className="row drone-row" aria-pressed={s === sid} onClick={() => pickDrone(s)}>
                  <DroneThumb sit={sit} sid={s} />
                  <span className="row-text">
                    <DroneName sit={sit} sid={s} now={now} />
                  </span>
                </button>
                {s === sid && (
                  <button className="primary open-operator" onClick={onOperator}>
                    Open in operator view
                  </button>
                )}
              </li>
            ))}
          </ul>
        </section>
        <section className="panel tabs" aria-label="Alerts">
          <div className="panel-head">
            <strong>Alerts</strong> <span className="mono muted">{alerts.length}</span>
          </div>
          <AlertList alerts={alerts} picked={alert?.key ?? null} onPick={pickAlert} now={worldNow(sit)} />
        </section>
        <ServiceLine sit={sit} drone={drone} onSettings={() => setSettings(!settings)} />
        <AccuracyPanel sit={sit} sid={sid} />
        {settings && <Settings sit={sit} drone={drone} layer={layer} onLayer={setLayer} />}
      </aside>
    </div>
  );
}

function DroneVideo({ sit, sid, thumb = false }: { sit: Situation; sid: string; thumb?: boolean }) {
  const d = sit.drones.get(sid);
  const shown = d ? shownFrame(d) : { preview: null, dets: null };
  return (
    <Video
      sid={sid}
      name={droneName(sit, sid)}
      shown={shown}
      geo={thumb ? null : d?.geo}
      objects={worldOf(sit, d).objects}
      labels={!thumb}
      seeking={seeking(d, Date.now() / 1000)}
    />
  );
}

function DroneThumb({ sit, sid }: { sit: Situation; sid: string }) {
  const preview = sit.drones.get(sid)?.previews.at(-1);
  if (!preview) return <span className="thumb empty" />;
  return <img className="thumb" src={preview.url} alt={`Preview from drone ${droneName(sit, sid)}`} />;
}

function DroneName({ sit, sid, now }: { sit: Situation; sid: string; now: number }) {
  const d = sit.drones.get(sid);
  const fps = sit.diag.get("ingest")?.streams[sid]?.fps_in;
  const on = d !== undefined && transmitting(d, now);
  const silent = d?.lastFrameAt ? ` for ${(now - d.lastFrameAt).toFixed(0)} s` : "";
  return (
    <>
      <span className="inline-dot">
        <strong>Drone {droneName(sit, sid)}</strong>
        <span className={on ? "dot ok" : "dot warn"} />
      </span>
      {on ? (
        <span className="mono muted">{fps === undefined ? "" : `${fps.toFixed(0)} fps`}</span>
      ) : (
        <span className="slow">no frames{silent}</span>
      )}
      {on && <span className="muted">objects in frame: {d.geo?.pts.length ?? 0}</span>}
    </>
  );
}

type LineProps = { sit: Situation; drone?: Drone; onSettings: () => void };

function ServiceLine({ sit, drone, onSettings }: LineProps) {
  const detector = drone ? stageTimes(drone).find(([stage]) => stage === "detector")?.[1] : undefined;
  const latency = drone ? latencyS(drone) : null;
  return (
    <section className="panel service-line mono" aria-label="State">
      <strong>State</strong>
      <span className="inline-dot">
        <span className={sit.diag.size ? "dot ok" : "dot warn"} />
        services reporting: {sit.diag.size}
      </span>
      {detector !== undefined && <span>detector {(detector * 1000).toFixed(0)} ms</span>}
      {latency !== null && <span className="muted">total {(latency * 1000).toFixed(0)} ms</span>}
      <button className="push" onClick={onSettings}>
        Settings
      </button>
    </section>
  );
}

function StatePanel({ sit, sid }: { sit: Situation; sid: string | null }) {
  const drone = sid ? sit.drones.get(sid) : undefined;
  const latency = drone ? latencyS(drone) : null;
  return (
    <section className="panel" aria-label="State">
      <div className="panel-head">
        <strong>State</strong>
        {latency !== null && (
          <span className="muted push">
            latency <span className="mono value">{(latency * 1000).toFixed(0)} ms</span>
          </span>
        )}
      </div>
      <div className="state-grid mono">
        {[...sit.diag.values()].map((d) => {
          const st = sid ? d.streams[sid] : undefined;
          const ms = st?.latency_ms == null ? "" : `, ${st.latency_ms.toFixed(0)} ms`;
          return (
            <span key={d.service} className="inline-dot">
              <span className={st ? "dot ok" : "dot warn"} />
              {d.service}
              <span className="muted push">{st ? `${st.fps_out.toFixed(0)} fps${ms}` : "none"}</span>
            </span>
          );
        })}
      </div>
    </section>
  );
}

const metres = (v?: number | null) => (v == null ? "-" : `${v.toFixed(1)} m`);
const perGroup = <T,>(groups: [string, T][], text: (g: T) => string, none: string) =>
  groups.length ? groups.map(([grp, g]) => `${nameOf(grp)} ${text(g)}`).join(" · ") : none;

const percent = (v?: number | null) => `${Math.round((v ?? 0) * 100)}%`;
const hiddenCount = (h?: HiddenCountEval | null) =>
  !h?.n
    ? "no hidden badge yet"
    : `${percent(h.exact)} exact, ${percent(h.within_1)} within 1, on average ${(h.mean_diff ?? 0) > 0 ? "+" : ""}${(
        h.mean_diff ?? 0
      ).toFixed(1)}`;

/** The pipeline against the game's sim truth, from the evaluator. For testing: only a simulation has truth. */
function AccuracyPanel({ sit, sid }: { sit: Situation; sid: string | null }) {
  const e = shownWorld(sit, sid).eval;
  if (!e || e.truth.length === 0) return null;
  const groups = Object.entries(e.groups);
  return (
    <section className="panel" aria-label="Accuracy against truth">
      <div className="panel-head">
        <strong>Accuracy against truth</strong>
        <span className="muted push">last {e.window_s} s</span>
      </div>
      <dl className="summary">
        <dt>Position error (median)</dt>
        <dd>
          {perGroup(
            groups.filter(([, g]) => g.n > 0),
            (g) => metres(g.cep50_m),
            "nothing matched",
          )}
        </dd>
        <dt>Detected, in view now</dt>
        <dd>
          {perGroup(
            groups.filter(([, g]) => g.in_view > 0),
            (g) => `${g.detected} of ${g.in_view}`,
            "nothing in view",
          )}
        </dd>
        <dt>30 s prediction error (median)</dt>
        <dd>
          {perGroup(
            Object.entries(e.prediction ?? {}),
            (p) => `${metres(p.cep50_m)}, ${metres(p.still_cep50_m)} if taken as standing still`,
            "no moving object checked yet",
          )}
        </dd>
        <dt>Hidden badges, count against truth</dt>
        <dd>{hiddenCount(e.hidden_count)}</dd>
      </dl>
    </section>
  );
}
