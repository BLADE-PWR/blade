// Bus messages come from src/contracts.gen.ts (generated from the Python contracts); the gateway's and sessions'
// REST answers below are written by hand.
export type * from "./contracts.gen";

import type { WorldEvent, WorldInfo, WorldObject } from "./contracts.gen";

export type Vec2 = [number, number];
export type Vec3 = [number, number, number];

export type Stamps = Record<string, number | [number, number]>;

// the gateway's first message for a world: what the world model holds now
export type Snapshot = { objects: WorldObject[]; events: WorldEvent[]; t?: number; map?: string | null };

// one mission recording played into its own world, every drone of it under a stream id of its own
export type SessionReplay = { recording: string; wid: string; sids: Record<string, string> }; // drone name -> sid

export type LiveMission = { mission: string; worlds: WorldInfo[] }; // from ingest: one world per map

export type Session = { id: string; name: string; state: string; replays: SessionReplay[] };

export type RecordedDrone = { name: string; start_s: number }; // start_s: where it starts on the mission's timeline

export type Replay = {
  wid: string;
  recording: string;
  started?: number | null; // epoch s when the recording started: the real time of position 0
  drones: (RecordedDrone & { sid: string; segments: [number, number][] })[]; // segments: [from, to] on the timeline
  generation: number; // goes up with every jump (a seek, from any tab, or a loop)
  position_s: number;
  duration_s: number;
  speed: number;
  paused: boolean;
  loop: boolean;
};

export type Recording = {
  id: string;
  mission?: string | null; // its uplink --mission; none for stills, or while still recording
  map?: string | null;
  scene: string | null;
  started: number;
  duration_s?: number; // both missing while the recording is still being written
  recording?: boolean; // still being written: listed, but cannot be replayed yet
  has_truth?: boolean;
  drones: RecordedDrone[]; // every drone of the mission, in the order they joined
};
