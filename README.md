# neurband

**An open, minimal sEMG wristband, like the Meta Neural Band.** Eight bipolar surface-EMG channels around the
wrist, a 24-bit biopotential front end, Bluetooth LE, and a module the size of a small watch face — designed
from first principles to record data good enough to train gesture models, and cheap enough to just build.

**Current version (Nov 2026): rev C boards + housing rev C2**, a two-piece printed case and six pods with
printed spring fins. **[Assembly guide](docs/build/assembly.md)** · **[Print files](mech/rev_c2/to_print/)** ·
[Housing notes](mech/rev_c2/README.md) · [Parts to buy](docs/build/sourcing.md) · [Firmware](docs/firmware_c.md)

![neurband on the wrist](mech/rev_c2/renders/band_assembly.iso.png)

> Rev C boards are built and running. The rev C2 housing was printed on 2026-11-28 and is being worn, with the
> case on the underside of the wrist. Lug pull strength and long-term wear of the printed spring fins are not
> yet tested.

| | |
|---|---|
| Channels | 8 bipolar (P–N 20 mm along the forearm) + a driven bias pad in every pod |
| Front end | TI ADS1298, 24 bit, gain 6, 4 kSPS acquisition, ~1.2 µVrms (20–850 Hz) |
| Electrodes | 24 dry 6.5 mm ENIG gold pads on a 2-layer polyimide flex, taped to flat pads under the case and to printed spring fins on the pods |
| Radio | nRF52832, BLE 5 2M PHY, printed antenna; 2 kSPS × 8 ch, 16-bit stream |
| IMU | LSM6DSL accel + gyro, 208 Hz |
| Power | Protected 302030 LiPo on two shelves over the board |
| Module | Two printed parts (tub + slide-on lid), 31 × 36 mm, 44.4 mm across the lugs, 11.75 mm from the electrode pads to the top |
| Strap | Tech-Protect Nylon Classic, QuickFit 22 (22 mm two-piece nylon, buckle; clips removed), two printed bars and six sliding pods |
| Wear | Case on the underside of the wrist (palm side), hand end toward the hand. Wrists up to about 162 mm round with this strap; bigger wrists need a longer 22 mm two-piece strap |
| Cost | ≈ $290–350 for a first build: 5 boards (2 assembled), 5 flexes, prints and off-the-shelf parts ([breakdown](docs/rev_c/cost.md)) |

## Build one

1. Print the tub, lid, two bars, six pods and the bonding tray from the [one-filament X2D project](mech/rev_c2/to_print/neurband_c2_x2d_plain.3mf), or use the [two-colour project](mech/rev_c2/to_print/neurband_c2_x2d.3mf) for the lid with the blue logo. The [housing notes](mech/rev_c2/README.md#print) cover the settings.
2. Follow the illustrated [assembly guide](docs/build/assembly.md) for the 22 mm strap, 302030 cell and two-piece case. The flex is held by thin double-sided tape (the build uses Kafuty 8 mm thermal tape); tape each pod's middle pad to the flex first and its two spring wings afterwards, as the guide explains. 
3. **Record**: `python3 host/neurband_ble.py -o rec.npz`, and in a second terminal
   `python3 -m analysis collect basic --out data/s1`.
4. **Check and train**: `python3 -m analysis report data/*.npz`, `python3 -m analysis train data/*.npz`.
   Try the whole pipeline without hardware: `python3 -m analysis synth /tmp/nb`.

**Safety.** Wear it only while it runs on its own battery. Never connect a charger, USB cable, debugger or
grounded instrument while the pads touch skin. This is a research prototype, not a medical device.

## The housing (rev C2)

| | |
|---|---|
| ![case, board, cell and lid in assembly order](mech/rev_c2/renders/module_exploded.iso.png) | ![pod profile with its two spring fins](mech/rev_c2/renders/section_pod.png) |
| ![tub and pods pressed onto the flex on the bonding tray](mech/rev_c2/renders/tray_loaded.iso.png) | ![section across the case through the lid pegs](mech/rev_c2/renders/section_xz_peg.png) |

The boards as laid out (KiCad renders, main board top and bottom; 28.7 × 27 mm):

| | |
|---|---|
| ![](docs/media/board_top_r2.png) | ![](docs/media/board_bottom_r2.png) |

All four copper layers (`python3 tools/copper_layers.py`):

![four copper layers of the main board](docs/media/board_layers_r2.png)

## Earlier renders

Blender renders of the earlier housing (rev C, r2), from before the printed rev C2 case. The boards and flex
are the same; the case, pods and strap look different now.

| | |
|---|---|
| ![](docs/media/turntable_r2.gif) | ![](docs/media/hero_dark_r2.jpg) |
| ![](docs/media/band_product_r2.jpg) | ![](docs/media/exploded_r2.jpg) |
| ![](docs/media/xray_r2.jpg) | ![](docs/media/flex_detail_r2.jpg) |

A 1080 × 1350 turntable video is in [docs/media/turntable_r2.mp4](docs/media/turntable_r2.mp4); the full set
and how it is rendered are in [docs/renders.md](docs/renders.md).

## How it works

```
 skin ─ 8 pods × (P, bias, N) gold pads ─ polyimide flex (GND-shielded) ─ 20-pin FPC
   └─ main board 28.7 × 27 mm, 4 layers, one-sided assembly
        ADS1298 ─ 16 × 10 kΩ inputs, bias amp (1 MΩ‖4.7 nF → all middle pads), filtered AVDD/2 reference
          │ SPI
        nRF52832 ─ printed 2.4 GHz antenna ─ BLE ─► nRF52840 USB dongle ─► host/neurband_ble.py ─► .npz
          ├ LSM6DSL IMU, button (wake/marker), LED
        LiPo ─ XC6206 3.3 V ─ RC filter ─ AVDD          magnetic charge connector ─ TP4054
```

Like Meta's research band (*A generic non-invasive neuromotor interface for
human-computer interaction*, Nature 2025), it has what matters: bipolar gold contacts 20 mm apart along the forearm, µV-level noise,
2 kHz data. It drops what only costs money: per-pod amplifiers, 16 channels, custom electrodes.
The reasoning, decision by decision, is in [docs/rev_c/README.md](docs/rev_c/README.md).

## The science, checked before building

Four independent reviews and simulations went into this design:

- **Signal chain** ([docs/science/signal_chain.md](docs/science/signal_chain.md)): noise budget, dry-contact
  impedance, mains pickup, sampling and BLE throughput, with pass/fail bench gates.
- **Circuit simulation** ([docs/science/simulations.md](docs/science/simulations.md), ngspice): bias-loop
  stability (57° worst-case phase margin), mains residual (≤ 1.5 µV on battery), RF filtering, radio-burst
  coupling — which is why the bias reference is filtered.
- **Forearm volume-conductor model** ([docs/science/emg_forward_model.md](docs/science/emg_forward_model.md)):
  a 3-D finite-difference model of the distal forearm (bones, muscles, fat, skin, anisotropic muscle), lead
  fields of all 8 channels, travelling motor-unit action potentials. 8 channels separate single muscles at
  98–100 %; pad size, spacing and band rotation are quantified.
- **Data & models** ([docs/science/data_and_models.md](docs/science/data_and_models.md)): what 8-channel wrist
  EMG can decode, how to use Meta's open datasets, a first-week recording protocol, and a working pipeline.

| | |
|---|---|
| ![](docs/science/figures/emgfwd_cross_section.png) | ![](docs/science/figures/emgfwd_skin_map.png) |

**Honest expectations** (per user, with calibration): 6–8 hand/wrist postures at ~90–98 %, pinches and thumb
swipes at ~75–90 %, 2-axis wrist control. Not expected: models that work across people without calibration,
typing, fluent handwriting.

## Repository

| Path | What |
|---|---|
| `boards/neurband_c/` | main board: schematic generator (`gen_c_sch.py`), KiCad project, layout scripts |
| `boards/neurband_c_flex/` | electrode flex: schematic + parametric PCB generator |
| `mech/rev_c2/` | FreeCAD scripts and STEP for the two-piece case, spring-wing pods, bonding tray and fit checks  |
| `firmware_c/` | nRF52832 Zephyr firmware |
| `host/` | BLE recorder and packet tests |
| `analysis/` | quality gates, features, baseline models, collection prompts, Meta dataset reader |
| `sim/` | ngspice AFE simulations and the forearm EMG forward model |
| `render/` | Blender pipeline for the images (`python3 render/make_renders.py`) |
| `docs/` | design notes, reviews, science, layout and mechanical docs |
| `.archive/` | older work (a dot-folder, so Backplane's project list skips it): rev A (16 ch, ESP32, 54 × 34 mm) and rev B boards, rev A/B mechanics, the rev C1 housing and its build guide, the rev C layout scripts |
| `tools/` | the small Python KiCad schematic generator used for every schematic |

## Status and next steps

- [x] Rev C schematic, main board (DRC 0), flex (DRC 0), mechanics, fit checks on 145/160/180 mm wrists
- [x] Firmware builds and links for the nRF52832 (Zephyr 4.4.2, 0 warnings, 30 % flash / 94 % RAM); host recorder and analysis pipeline tested on synthetic data
- [x] Pre-order review and rework: analog coupling/noise ([analog_preorder_review.md](docs/review/analog_preorder_review.md)), on-wrist antenna FDTD simulation ([antenna_sim.md](docs/science/antenna_sim.md)), manufacturing and pick-and-place check against the fab's own footprints ([manufacturing_preorder.md](docs/review/manufacturing_preorder.md)), layout owner's review ([sol_preorder_review.md](docs/review/sol_preorder_review.md)), assembly walk-through ([assembly.md](docs/build/assembly.md))
- [x] Housing rev C2 printed and worn (2026-11-28)
- [ ] Build two boards; bench gates: shorted-input noise, mains residual, radio-on noise, bias-loop stability
- [ ] Antenna tuning (π network on the board), BLE throughput on a real link
- [ ] First week of recordings with the protocol in `docs/science/data_and_models.md`

## Credits

Research summary of Meta's work in [docs/research/meta_semg_research.md](docs/research/meta_semg_research.md).
Human model: Blender Studio "Human Base Meshes" (CC0). KiCad stock libraries. Meta's datasets referenced here are
CC BY-NC 4.0.
