# detector

Finds objects in each frame with a YOLO model (ONNX Runtime) and follows them with one BoT-SORT tracker per stream.
Several replicas can run; each stream belongs to one of them (JetStream KV `detectors` and `assign`). `MODEL=oracle`
makes the boxes from sim truth instead, to test the rest of the pipeline on its own.

## Model packages

A package is `models/<name>_v<version>/` with `model.yaml`, `tracker.yaml` and `model.onnx`; its id is
`<name>@<version>`. Optional keys in `model.yaml`:

- `scale: {object_m: 1.8, min_px: 15, max_px: null}`: the scales the model works at (see Auto below). Here: a 1.8 m
  soldier at the aim point must be at least 15 px on the model input.
- `max_size_m: {soldier: 3, tank: 25}`: drops boxes larger on the ground than their class can be. Needs the laser
  range in the telemetry.
- `auto_imgsz: {max: 1920, object_m: 7, min_px: 60}`: enlarges the model input, up to `max`, until a 7 m object at
  the aim point is 60 px. Far scenes get the object sizes the model was trained on; close ones stay cheap.

## Auto

A stream on `auto` (the default) sends each frame to the first model of the *routing* whose `scale` covers it. The
scale follows the zoom and the laser range, not the video resolution. Where no model covers it, the stream gets
`detections` with `model: "none"` and no boxes, rather than phantom boxes of objects too small to see.

The routing is an ordered list of models with optional `min_px` / `max_px` overrides, plus `margin` (0.15) and
`hold_s` (1): a model keeps a stream until the frame has been outside its range, widened by `margin`, for `hold_s`,
so nothing flickers at the edge. It is set in the frontend (Settings, Auto models) or with `PUT /routing`, shared by
every replica, and kept over restarts until `DELETE /routing`; until then it is `AUTO_MODELS`. Choosing a model for a
stream by hand takes the stream out of auto.

## Bus

| | Subject |
|---|---|
| subscribes | `frames.<sid>` |
| subscribes | `truth.<sid>`, `registry.<sid>`: oracle only (classes from truth, box sizes from spawn records) |
| subscribes | `worlds.<wid>`: a drone's new sid keeps the model and threshold of its old one; ended worlds are forgotten |
| publishes | `detections.<sid>`: boxes with `cls`, `grp`, `conf`, `tid`, and the frame's telemetry |

## REST

| Method | Path | Meaning |
|---|---|---|
| GET | `/health` | Default model, loaded models, model per stream |
| GET | `/models`, `/models/{id}` | Model packages; one package's classes, input size and thresholds |
| POST | `/models` | Upload a package as a zip; the other replicas load it within 5 s |
| GET | `/streams/{sid}/model` | The stream's model; on auto also `active` (the model running now, null for none) and `px` |
| PUT | `/streams/{sid}/model` | Body `{"model"}`: a package id, `auto` or `oracle`. Works mid-flight; track ids continue |
| GET | `/streams/{sid}/conf` | The stream's confidence threshold (default: the model's `conf.track`) |
| PUT | `/streams/{sid}/conf` | Body `{"conf"}` (0–1). Choosing a model resets it |
| GET | `/routing` | The auto routing, with each model's range from `model.yaml` and whether it is overridden |
| PUT | `/routing` | Body `{"models": [{"model", "min_px"?, "max_px"?}], "margin"?, "hold_s"?}` |
| DELETE | `/routing` | Back to `AUTO_MODELS` |
| GET | `/cluster` | Live replicas and which one runs each stream |
| POST | `/detect?model=&conf=` | Run a model on one uploaded image, without tracking |

Config: `MODEL` (`auto`), `AUTO_MODELS` (`arma_detector_v2_auto@2`, comma-separated), `MODELS_DIR` (`models`),
`MAX_BATCH` (8), `MAX_FPS` (0: every frame), `STREAMS` (`frames.>`), `INSTANCE` (the replica's name).
