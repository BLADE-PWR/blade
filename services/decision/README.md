# decision

Raises alerts that tell the operator where to look and why; it never ranks targets or suggests an action. It also
publishes force groups: objects close to each other, whatever their class, for the map.

Rules run once a second on the world's clock (`t` in `world.<wid>.objects`), so a paused replay raises no lost
contact. An alert clears when its condition has been false for 5 s, or at once when all its objects are `forgotten`
(the replay went back in time).

## Rules

| Rule | Fires when | Parameters (default) |
|---|---|---|
| `vehicle_group` | Vehicles are close together | `min_count` 3, `radius_m` 200 |
| `lost_contact` | A well-observed object has not been seen | `after_s` 60, `min_obs` 30, `groups` |
| `uncertain_position` | An object's position is uncertain | `sigma_m` 15 |
| `infantry_resolution` | Infantry is probably missed at this zoom | `gsd_m` 0.06, `hold_s` 10 |
| `explosion_near` | An explosion is near known objects | `radius_m` 100 |
| `zone` | Objects are in, or heading into, a marked zone | `zones`, `eta_s` 60, `groups` |
| `group_motion` | A group turns or speeds up | `window_s` 10, `turn_deg` 40, `speedup` 1.5, `min_speed` 2 |

Every rule also has `enabled`. Rules changed for a live world apply to its whole mission (every map, and worlds it
starts later) until decision restarts; a replay's rules are its own.

## Bus

| | Subject |
|---|---|
| subscribes | `world.<wid>.objects`, `world.<wid>.events`, `geo.<sid>` |
| subscribes | `worlds.<wid>`: a live world's mission (for its rules); an ended world is dropped |
| publishes | `alerts.<wid>`: active alerts with their rule, objects, confidence and explanation |
| publishes | `clusters.<wid>`: force groups with members, composition, outline, area and mean velocity |

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Active alerts per world |
| GET | `/worlds/{wid}/rules` | A world's rule parameters |
| PUT | `/worlds/{wid}/rules` | Body `{"<rule>": {<parameters>}}`: change some; the rest stay |
| GET | `/worlds/{wid}/alerts?all=` | Active alerts; `all=true`: the history too |
| GET | `/worlds/{wid}/clusters` | Current force groups |

Config: `PERIOD_S` (1), `CLEAR_AFTER_S` (5), `GONE_KEEP_S` (600), and for force groups `CLUSTER_RADIUS_M` (150),
`CLUSTER_MIN_COUNT` (2), `CLUSTER_MAX_AGE_S` (60: how long an unseen object still counts).
