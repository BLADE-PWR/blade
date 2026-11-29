# evaluator

Compares the pipeline's output with the game's sim truth, live. It reports position error (CEP50/90),
detection rate and false objects at two levels: `geo` (every georef point) and `world` (objects after
fusion). Only objects inside a drone's camera footprint are scored; `eval.<wid>` also lists the true positions of the
others (`in_view: false`) for the frontend's True positions layer. Every matched sample is also written to
`state/eval/eval_<wid>_<start>.csv`.

The 30 s prediction of a world object matched to a true unit (at most one per object per second) is kept and,
30 s after the object's `last`, compared with where that unit really is, in view or not: level `pred`. The place
it was last seen is compared with the same position as level `still`: the guess without any prediction, so
`pred` against `still` shows what the prediction is worth. A check more than 1 s late is dropped, so replays faster
than x2 give few of them.

Each "~N hidden" badge the map would draw (hidden objects within 30 m of one another, directly or through others,
2 or more) is compared, every evaluation, with the true units within 30 m of its objects that no world object is
matched to now (a unit standing outside, seen, is not in the badge): level `hidden`, badge count minus true count.
`hidden_count` gives the share exact, the share off by at most one and the mean (+: the badge says too many). The
CSV row has the true count in `truth_id`, the badge's in `est`, the difference in `err_m` and its centre in `ex, ey`.

All times are the world clock (`t` of `world.<wid>.objects`): a paused replay scores nothing, and the CSV's `t` is
world time.

## Bus

| | Subject |
|---|---|
| subscribes | `truth.<sid>` (each unit's class is in its truth object), `geo.<sid>`, `world.<wid>.objects` |
| subscribes | `worlds.<wid>`: an `ended` world is dropped and its CSV closed |
| publishes | `eval.<wid>`: current numbers (`groups`, `prediction` per group, `hidden_count`), twice a second while the world's clock runs |

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Worlds being evaluated, CSV folder |
| GET | `/worlds/{wid}/eval` | Numbers over the last `WINDOW_S` seconds |
| GET | `/worlds/{wid}/eval/report` | Numbers over the whole run (levels `geo`, `world`, `pred`, `still`, and `hidden_count`) |
| POST | `/worlds/{wid}/eval/reset` | Start the evaluation of a world again |

Tables from the CSVs:
```bash
uv run python tools/eval_report.py "state/eval/eval_<wid>_*.csv"
```

Config: `EVAL_DIR` (`state/eval`), `WINDOW_S` (30).
