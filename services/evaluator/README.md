# evaluator

Compares the pipeline's output with the game's sim truth, live. Only a simulation has truth, so this is for testing.
Everything runs on the world's clock: a paused replay scores nothing.

It scores four things, each over the last `WINDOW_S` and for the whole run:

- **Position** (CEP50 / CEP90, detection rate, false objects), at two levels: `geo` (every georef point) and `world`
  (objects after fusion). Only units inside a drone's camera footprint count; the others are still listed with
  `in_view: false`, for the frontend's True positions layer.
- **Prediction** (`pred`): a world object's 30 s prediction against where its unit really was 30 s later.
- **Standing still** (`still`): the place it was last seen against the same position. `pred` next to `still` shows
  what the prediction is worth. A check more than 1 s late is dropped, so replays faster than ×2 give few.
- **Hidden badges** (`hidden`): each "~N hidden" badge the map would draw against the true units near it that no
  object is matched to. `hidden_count` gives the share exact, the share off by at most one, and the mean difference.

Every sample also goes to `state/eval/eval_<wid>_<start>.csv`. Tables from them:

```bash
uv run python tools/eval_report.py "state/eval/eval_<wid>_*.csv"
```

## Bus

| | Subject |
|---|---|
| subscribes | `truth.<sid>`, `geo.<sid>`, `world.<wid>.objects` |
| subscribes | `worlds.<wid>`: an ended world is dropped and its CSV closed |
| publishes | `eval.<wid>`: the numbers, twice a second while the world's clock runs |

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Worlds being evaluated, CSV folder |
| GET | `/worlds/{wid}/eval` | Numbers over the last `WINDOW_S` |
| GET | `/worlds/{wid}/eval/report` | Numbers over the whole run |
| POST | `/worlds/{wid}/eval/reset` | Start a world's evaluation over |

Config: `EVAL_DIR` (`state/eval`), `WINDOW_S` (30).
