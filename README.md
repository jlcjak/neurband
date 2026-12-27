# neurband

Made with <a href="https://github.com/BackplaneWorks/Backplane"><img src="https://raw.githubusercontent.com/BackplaneWorks/Backplane/b25d653ed177773ffa354bd727b68f56671b9385/assets/icon/backplane-128.png" width="22" height="22" align="absmiddle" alt=""> <strong>Backplane</strong></a>

**An open, minimal sEMG wristband.** Eight bipolar surface-EMG channels around the
wrist, a 24-bit biopotential front end, Bluetooth LE, and a module the size of a small watch face — designed
from first principles to record data good enough to train gesture models, and cheap enough to just build.

**Current version (Nov 2026): rev C boards + housing rev C2**, a two-piece printed case and six pods with
printed spring fins. **[Assembly guide](docs/build/assembly.md)** · **[Print files](mech/rev_c2/to_print/)** ·
[Housing notes](mech/rev_c2/README.md) · [Parts to buy](docs/build/sourcing.md) · [Firmware](docs/firmware_c.md) ·
**[How to train and use](docs/typing_ml.md)**

<a href="https://www.nextpcb.com/">Sponsored by <img src="docs/media/nextpcb.png" width="112" align="absmiddle" alt="NextPCB"></a>

| | |
|---|---|
| ![neurband rev C2 worn on the wrist](docs/media/real_wrist.jpg) | ![inside of the rev C2 band showing 24 dry gold electrodes on polyimide flex](docs/media/real_inside.jpg) |

![neurband rev C2 studio render](docs/media/rev_c2_hero.jpg)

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
| Strap | Any 22 mm two-piece nylon buckle strap (built with Tech-Protect Nylon Classic, QuickFit 22, clips removed), two printed bars and six sliding pods |
| Wear | Case on the underside of the wrist (palm side), hand end toward the hand. Wrists up to about 162 mm round with this strap; bigger wrists need a longer 22 mm two-piece strap |

## In action

Real-time scrolling gestures and typing decoded from 8-channel wrist sEMG (see [how to train and use](docs/typing_ml.md)):

<p align="center">
  <a href="docs/media/demo_v3.mp4">
    <img src="docs/media/demo_v3.gif" width="480" alt="neurband live scrolling gestures and typing demo" />
  </a>
</p>

<p align="center">
  <em>Click the preview for the <a href="docs/media/demo_v3.mp4">full video with audio (MP4)</a>.</em>
</p>

## Build one

1. Print the tub, lid, two bars, six pods and the bonding tray from the [one-filament X2D project](mech/rev_c2/to_print/neurband_c2_x2d_plain.3mf), or use the [two-colour project](mech/rev_c2/to_print/neurband_c2_x2d.3mf) for the lid with the blue logo. The [housing notes](mech/rev_c2/README.md#print) cover the settings.
2. Follow the illustrated [assembly guide](docs/build/assembly.md) for the 22 mm strap, 302030 cell and two-piece case. The flex is held by thin double-sided tape (the build uses Kafuty 8 mm thermal tape); tape each pod's middle pad to the flex first and its two spring wings afterwards, as the guide explains. 
3. **Record**: `python3 host/neurband_ble.py -o rec.npz`, and in a second terminal
   `python3 -m analysis collect basic --out data/s1`.
4. **Check and train**: `python3 -m analysis report data/*.npz`, `python3 -m analysis train data/*.npz`.
   Try the whole pipeline without hardware: `python3 -m analysis synth /tmp/nb`.

All parts laid out before assembly (left), and the rev C main board seated inside the printed rev C2 tub with the 302030 LiPo and slide-on lid (right):

| | |
|---|---|
| ![all rev C2 parts laid out: PCB, LiPo, 24-pad electrode flex on tub and pods, lid, bars, and strap](docs/media/real_parts.jpg) | ![rev C main board seated inside the open rev C2 case with 302030 LiPo and slide-on lid](docs/media/real_open_case.jpg) |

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

The reasoning, decision by decision, is in [docs/rev_c/README.md](docs/rev_c/README.md).

## The science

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

## Repository

View the rev C boards in your browser with ECAD Forge. Open the [main board layout](https://ecadforge.app/?url=https%3A%2F%2Fgithub.com%2Fjlcjak%2Fneurband%2Fblob%2Fmain%2Fboards%2Fneurband_c%2Fneurband_c.kicad_pro&view=pcb)
and [schematic](https://ecadforge.app/?url=https%3A%2F%2Fgithub.com%2Fjlcjak%2Fneurband%2Fblob%2Fmain%2Fboards%2Fneurband_c%2Fneurband_c.kicad_pro&view=schematic) or inspect the 24 pads on the [electrode flex](https://ecadforge.app/?url=https%3A%2F%2Fgithub.com%2Fjlcjak%2Fneurband%2Fblob%2Fmain%2Fboards%2Fneurband_c_flex%2Fneurband_c_flex.kicad_pro&view=pcb).

| Path | What |
|---|---|
| `boards/neurband_c/` | main board: schematic generator (`gen_c_sch.py`), KiCad project, layout scripts |
| `boards/neurband_c_flex/` | electrode flex: schematic + parametric PCB generator |
| `mech/rev_c2/` | FreeCAD scripts and STEP for the two-piece case, spring-wing pods, bonding tray and fit checks  |
| `firmware_c/` | nRF52832 Zephyr firmware |
| `host/` | live EMG+IMU web app (`neurband_live.py`), CTC typing ML stack (`host/ml/`), BLE recorder, and demo studio |
| `analysis/` | quality gates, features, baseline models, collection prompts, Meta dataset reader |
| `sim/` | ngspice AFE simulations and the forearm EMG forward model |
| `render/` | Blender pipeline for the images (`python3 render/make_renders.py`) |
| `docs/` | design notes, reviews, science, layout and mechanical docs |
| `.archive/` | older rev C work (a dot-folder, so Backplane's project list skips it): the rev C1 housing and its build guide, the rev C layout scripts |
| `tools/` | the small Python KiCad schematic generator used for every schematic |

## Credits

A project by [jlcjak](https://github.com/jlcjak), created in [Backplane](https://github.com/BackplaneWorks/Backplane).

Inspired by [Meta's sEMG research](https://www.nature.com/articles/s41586-025-09255-w).

Human model: Blender Studio "Human Base Meshes" (CC0). KiCad stock libraries. Meta's datasets referenced here are
CC BY-NC 4.0.
