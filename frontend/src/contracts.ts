// Bus messages are generated (contracts.gen.ts), the REST answers below are written by hand.
export type * from "./contracts.gen";

import type { WorldEvent, WorldInfo, WorldObject } from "./contracts.gen";

export type Vec2 = [number, number];
export type Vec3 = [number, number, number];

export type Stamps = Record<string, number | [number, number]>;

export type Snapshot = { objects: WorldObject[]; events: WorldEvent[]; t?: number; map?: string | null };

export type SessionReplay = { recording: string; wid: string; sids: Record<string, string> }; // drone name -> sid

export type LiveMission = { mission: string; worlds: WorldInfo[] };

export type Session = { id: string; name: string; state: string; replays: SessionReplay[] };

export type RecordedDrone = { name: string; start_s: number };

export type Replay = {
  wid: string;
  recording: string;
  started?: number | null; // epoch s
  drones: (RecordedDrone & { sid: string; segments: [number, number][] })[]; // [from, to] on the timeline
  generation: number; // bumped on every seek or loop
  position_s: number;
  duration_s: number;
  speed: number;
  paused: boolean;
  loop: boolean;
};

export type Recording = {
  id: string;
  mission?: string | null;
  map?: string | null;
  scene: string | null;
  started: number;
  duration_s?: number;
  recording?: boolean; // still being written: listed, but cannot be replayed yet
  has_truth?: boolean;
  drones: RecordedDrone[];
};
