# How to Train and Use (EMG+IMU Typing)

`neurband` includes a live web app (`host/neurband_live.py`) for streaming 8-channel 2 kSPS EMG + 208 Hz IMU over BLE, collecting labeled handwriting/gesture sessions, training streaming CTC neural models on GPU, and typing hands-free by scribbling on a desk with your index finger.

## 1. Requirements & Launch

Python 3.10+ with `aiohttp`, `bleak`, `numpy`, `scipy`, and `torch` (CUDA recommended for training):

```bash
pip install aiohttp bleak numpy scipy torch
./host/launch_live.sh
# or: python3 host/neurband_live.py --host 127.0.0.1 --port 8765
```

Open **`http://127.0.0.1:8765`** in a browser:
- **Live Stream (`Alt+1`)**: click **⚡ Wake** to connect the band over BLE, inspect all 8 EMG channels, electrode contact quality, FFT spectrum, and IMU accel/gyro.
- **Typing (CTC) (`Alt+2`)**: capture training data, train models, and type live.

## 2. Capturing Training Data

Switch to **Typing (CTC) → 1. Capture & Train**:

1. **Isolated Letters & Gestures (35 tokens):**
   - Covers `a–z`, `SPACE`, `BKSP`, `.`, `,`, `!`, and 4 thumb-on-index scroll gestures (`←`, `→`, `↑`, `↓`).
   - Set a donning tag (e.g. `donning_1`), click **● Start Typing Capture**, then **hold `Space`** while scribbling each prompted letter on your desk with your index finger and release when done.
   - Prompts are shuffled in balanced rounds (lagging tokens automatically catch up first). Press **`Z`** or **`Backspace`** to undo the last rep (press multiple times to undo several), or **`→` / `Tab`** to skip.
   - Aim for ~20–30 reps per character across 2–3 separate donnings (take the band off and put it back on between sessions so the model learns position-invariant features).
2. **Continuous Words & Custom Drills:**
   - Switch the mode dropdown to **Continuous Words** to record smooth multi-letter words/phrases while holding `Space`.
   - Use the **Custom word / phrase** box (separate multiple targets with `;`) to drill specific words or tricky letter transitions.
3. Click **■ Stop & Save Session** when finished. Sessions are saved to `data/typing_sessions/` (sample training sessions and trained checkpoints in `data/typing_models/` are included in this repo) and can be renamed with the `✎` button.

## 3. Training a Model

In the right-hand **Train Streaming CTC Model (GPU)** panel:

1. Check the sessions you want to include, set epochs (default **`75`**), and pick a target:
   - **PC (`147K` params)** — `64ch` dilated 1D-CNN + 2-layer `96`-hidden causal GRU (`~0.6 MB` fp32).
   - **Band nRF52 (`39.8K` params)** — `40ch` dilated 1D-CNN + 1-layer `64`-hidden causal GRU (`38.8 KB` in int8, evaluated automatically with per-channel int8 simulation for future on-band deployment).
   - **PC + Band** — trains both (automatically runs in parallel on `cuda:0` and `cuda:1` if two GPUs are available).
2. Click **⚡ Train CTC on Selected Sessions**. Training uses a 2-stage CTC curriculum (isolated-character warmup followed by smart English-word splicing + real continuous word sessions), SpecAugment time-masking, and adjacent-pod bleed augmentation.
3. Trained checkpoints are saved to `data/typing_models/` and auto-loaded into the **Model** dropdown.

### Architecture notes
- **56-dim 50 Hz features** (`host/ml/features.py`): 8 pods × 5 EMG features + 16 signed IMU features (`signed_imu=True` preserves stroke direction).
- **Per-frame `LayerNorm` + 120 ms lookahead (`lookahead = 6` frames)** (`host/ml/typing_model.py`): guarantees exact parity between offline training and 50 Hz frame-by-frame streaming while letting the model see the end of a stroke (e.g. `a` vs `d`) before committing.

## 4. Live Hands-Free Typing

Switch to **Typing (CTC) → 2. Live Typing Notepad**:

1. Pick a trained model from the **Model** dropdown and click **▶ Start Live Typing**.
2. Scribble letters on your desk with your index finger — text appears in real time along with the 50 Hz stroke bar and Top-5 probabilities.
3. **Streaming Decoder & LM** controls:
   - **Peak-Commit** (default on): accumulates probability mass across each active stroke burst and commits the winning token once `<blank>` returns, preventing mid-letter prefix misfires (`a` firing halfway through `d`). Uncheck for slightly lower latency instant emission.
   - **Blank reset frames** (`1–2`): lower = snappier emission.
   - **English bigram LM weight** (`0.20` default, `0` = raw CTC): lightweight built-in unigram/bigram prior.
   - **Push-to-Type**: optional mode that only decodes while holding `Space`.

## 5. Synchronized Demo Recorder (Optional)

For recording synchronized demo takes (raw 2 kSPS EMG + 208 Hz IMU + 50 Hz live model outputs + optional `scrcpy` phone video):

```bash
python3 host/demo_studio.py --host 127.0.0.1 --port 8770 --live-url http://127.0.0.1:8765
```

Open `http://127.0.0.1:8770` while `neurband_live.py` is running. Takes are saved to `data/demos/demo_YYYYMMDD_HHMMSS/` with `band_stream.npz`, `typing_events.jsonl`, and `sync_manifest.json` sharing `CLOCK_MONOTONIC` timestamps.
