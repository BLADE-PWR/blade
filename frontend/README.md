# frontend

The operator app: React + TypeScript, built with Vite, with Leaflet for the map and milsymbol for the APP-6 symbols.
It talks only to the [gateway](../services/gateway/README.md): REST for control, one WebSocket for live data. It has
its own `package.json` and is not part of the uv workspace. Needs Node.js 22+.

## Run

Start the server (`uv run python tools/dev.py` in the repo root), then:

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:5173. The dev server listens on every interface, so other devices on the LAN can open
`http://<server-ip>:5173` (if the firewall lets port 5173 through). Vite forwards `/api`, `/sessions`, `/detectors`,
`/streams` and `/ws` to the gateway; for a gateway on another machine: `GATEWAY_URL=http://<server-ip>:8000 npm run dev`.

## Using it

The top bar switches between **Live** (a dropdown of the running missions) and **Replay** (a dropdown of the
recordings), between the **Operator** and **Command** views, and between the map and the video on the main panel.

- **Operator:** one drone. Its video with boxes, the map, the chosen object's details, and tabs for alerts, objects,
  the timeline and a summary.
- **Command:** every drone of the world, the state of each service, and Settings (map background, alert rules, the
  models auto chooses from, the chosen drone's model). With sim truth, an accuracy panel shows how far the pipeline is
  from it.
- **Live:** picking a mission shows every drone in it, on every map, including ones that join later. Stop mission
  ends it now instead of after 10 minutes without frames.
- **Replay:** picking a recording starts a session of your own that plays every drone of it. Share the address to
  watch and control it together. When nobody watches it, it pauses, and 30 s later it is deleted. Keys: space
  plays / pauses, `.` steps one frame, left / right jump 10 s.

On the map, two or more unseen objects of a kind within 30 m get one badge, "~6 hidden, 70%" (a camera looked and did
not find them) or "~6 out of view, 70%" (nobody looked). The percentage falls from 100 % when they were last seen to
0 % when the world forgets them, after 10 minutes.

## Scripts

| Script | What it does |
|---|---|
| `npm run dev` | Dev server with the gateway proxy |
| `npm run build` | Typecheck, then a production build in `dist/` |
| `npm run preview` | Serve `dist/` locally |
| `npm run typecheck` | TypeScript check only |
| `npm run contracts` | Write `src/contracts.gen.ts` from `contracts/*.schema.json` |
| `npm run check` | Biome lint and format check |
| `npm run lint` | Biome lint only |
| `npm run format` | Format every file with Biome |

## Code

| File | What it is |
|---|---|
| `src/main.tsx`, `src/App.tsx` | Entry point; the top bar, the mission / recording picker and the connection |
| `src/gateway.ts` | WebSocket client and REST helpers |
| `src/situation.ts` | What one connection knows: drones, and per world its objects, events, alerts and clock |
| `src/Operator.tsx` | Operator view, and the object details |
| `src/Command.tsx` | Command view |
| `src/Settings.tsx` | The settings panel of the Command view |
| `src/MapView.tsx` | The map: orthophoto tiles in Arma metres, symbols, drones, footprints, motion, true positions |
| `src/Video.tsx` | One drone's video with its boxes |
| `src/Replay.tsx` | The replay bar |
| `src/Lists.tsx` | The alert, object and event lists |
| `src/Summary.tsx` | The summary tab |
| `src/force.ts` | Class weights and force group strength |
| `src/classes.ts` | Display names and colours of classes, events and alerts |
| `src/format.ts` | Times as text |
| `src/contracts.gen.ts` | Types of every bus message, generated: do not edit |
| `src/contracts.ts` | Re-exports them, plus the REST answers, written by hand |
| `src/index.css` | All styles, one dark theme |
