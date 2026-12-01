# 3D Formula 1 Aerodynamic Evolution with OpenFOAM (FIA 2017 Parametric Car)

This example uses **AlphaEvolve** and **OpenFOAM** 3D steady incompressible Spalart-Allmaras RANS CFD (`blockMesh` + `snappyHexMesh` + `incompressibleFluid` / `simpleFoam`) to evolve the 8-parameter 3D ground-effect, outwash, and multi-element wing aerodynamic package of a **clean-room FIA 2017 Parametric Formula 1 Car**.

## Clean-Room Parametric Geometry, References & Solver Attribution

* **Standards-Grounded Parametric CAD (`src/geometry/f1_parametric_stl.py`)**: The default Apache-2.0 parametric 6-solid watertight Formula 1 vehicle (`5,052` CFD surface triangles across `chassis`, `underbody`, `frontWing`, `rearWing`, `frontWheel`, and `rearWheel`, plus detailed double-wishbone suspension, helmet/visor, bargeboards, and 5-spoke 13-inch rims for Z-buffered 3D renders) is generated programmatically from published regulations and classical aerodynamic literature:
  * **2017 FIA Formula One Technical Regulations** (FIA, 2017): `2,000 mm` overall car width (Art. 3.2), `1,800 mm` swept delta front wing (Art. 3.3), `950 mm` lowered wide rear wing (Art. 3.6), `1,600 mm` stepped flat floor (Art. 3.7) & `175 mm × 1,050 mm` rear diffuser box (Art. 3.5.3), `Ø660 mm` × `305 mm` front / `405 mm` rear wide tires (Art. 12.4), and `3,500 mm` representative 2017 wheelbase.
  * **I. H. Abbott & A. E. von Doenhoff**, *Theory of Wing Sections* (Dover, 1959): Analytical NACA 4-digit cambered airfoil thickness and camber equations used for inverted front-wing mainplane/cascade flaps and dual-element rear-wing profiles.
  * **J. Katz**, *Race Car Aerodynamics: Designing for Speed* (2nd ed., Bentley Publishers, 2006): High-rake Venturi floor expansion, diffuser vortex strake sealing, front-wing endplate outwash wake deflection, and Coke-bottle sidepod undercut flow conditioning.
* **Open-Source Solver & Library Credits**:
  * **OpenFOAM** (installed at container build time via `evaluator.Dockerfile`, GPL-3.0, https://openfoam.org) provides the 3D octree mesher and steady RANS solver (`blockMesh`, `snappyHexMesh`, `foamRun -solver incompressibleFluid` / `simpleFoam`).
  * **NumPy** (BSD-3-Clause), **Matplotlib** (PSF/BSD-compatible), and **Pillow** (MIT-CMU) power geometry generation, Z-buffer 3D rendering, and GIF animation.
* **Bring Your Own Model (BYOM)**: To evaluate a custom 6-solid ASCII STL vehicle geometry instead of the default Apache-2.0 parametric generator, set the `F1_CAD_STL_PATH` environment variable (or pass `stl_path` to `evaluate_f1_aero_cfd()`). Custom STLs should define solids named `chassis`, `underbody`, `frontWing`, `rearWing`, `frontWheel`, and `rearWheel` in the half-car ($y \ge 0$) wind-tunnel frame.

---

## Architecture & Evolutionary Workflow

```mermaid
graph TD
    A["AlphaEvolve LLM Sampler (Gemini)"] --> B["Candidate Program (main.py: design_f1_aero_package)"]
    B --> C["FIA 2017 Technical Regulation Legality Check (Art. 3.5.3 Diffuser Box, Plank, Strakes, Cooling)"]
    C --> D["src/geometry/f1_parametric_stl.py: Clean-Room FIA 2017 6-Solid Watertight STL Builder (or BYOM STL)"]
    D --> E["OpenFOAM blockMesh + snappyHexMesh (~133,500-138,000 Hex/Split-Hex Cells, 3 Wake/Floor Boxes)"]
    E --> F["OpenFOAM 3D Spalart-Allmaras RANS (50 m/s Moving Ground + -151.52 rad/s Rotating F1 Tires)"]
    F --> G["Boundary-Patch Pressure + Viscous Wall-Shear Integration (-SCz, SCx, L/D, Front Aero Balance)"]
    G --> A
```

---

## Physics, Domain & FIA 2017 Guardrails

| Property | Value |
| :--- | :--- |
| **OpenFOAM Solver** | OpenFOAM `foamRun -solver incompressibleFluid` / `simpleFoam` (Steady 3D Spalart-Allmaras RANS) |
| **Freestream Conditions** | $U_\infty = 50.0\text{ m/s}$ ($180\text{ km/h}$), $\rho = 1.225\text{ kg/m}^3$, $\nu = 1.5\times 10^{-5}\text{ m}^2/\text{s}$ ($\text{Re}_L \approx 1.67\times 10^7$) |
| **Moving Ground & Rotating Wheels** | Moving asphalt belt $U_{\text{ground}} = (50, 0, 0)\text{ m/s}$; `rotatingWallVelocity` $\omega_y = -151.5152\text{ rad/s}$ ($R_{\text{tire}} = 0.330\text{ m}$) on `frontWheel` & `rearWheel` |
| **Wind-Tunnel Half-Car Domain** | $x \in [-4.5, 11.5]\text{ m}$, $y \in [0.0, 4.0]\text{ m}$ (`symmetry` plane at $y=0$), $z \in [0.0, 3.6]\text{ m}$ ($\approx 133{,}500\text{–}138{,}000$ hex cells) |
| **6 Named STL / Boundary Patches** | `f1_car_underbody`, `f1_car_frontWing`, `f1_car_rearWing`, `f1_car_chassis`, `f1_car_frontWheel`, `f1_car_rearWheel` |
| **FIA Legality Guardrail 1 (Plank & Rake)** | `front_ride_height_mm >= 20.0 mm` and positive rake `rear_ride_height_mm >= front_ride_height_mm + 5.0 mm` |
| **FIA Legality Guardrail 2 (Art. 3.5.3 Box)** | Rear diffuser exit roof height $20.0 + 525.0 \tan(\theta_{\text{diff}}) \le 175.0\text{ mm}$ ($\theta_{\text{diff}} \le 16.44^\circ$) |
| **FIA Legality Guardrail 3 (Vortex Strakes)** | Minimum diffuser strake ground clearance $\ge 15.0\text{ mm}$ above moving ground |
| **FIA Legality Guardrail 4 (V6 Cooling)** | Sidepod radiator inlet duct area $0.145(1 - 0.82\,u_{\text{undercut}}) \ge 0.088\text{ m}^2$ ($u_{\text{undercut}} \le 0.479$) |
| **Handling Pitch-Balance Target** | Front aerodynamic balance $\text{FB} = 44.5\% \pm 2.8\%$ (penalizes snap-oversteer & high-speed understeer) |
| **Primary Metric (`f1_aero_lap_score`)** | $2.0\,(-SC_z) - 1.35\,(SC_x) + 0.50\,(L/D) - P_{\text{balance}}(\text{FB})$ |

---

## Baseline vs. Evolved Champion (Verified in Live 3D OpenFOAM RANS, 12 Runs at ~136k Cells)

| Aerodynamic Metric | Iter 0 Seed (`gen00_seed_baseline`) | Iter 35 Mid-Campaign (`gen03_outwash_undercut`) | Iter 112 Champion (`gen09_refined_balance`) | Evolution Gain (Champion vs. Seed) |
| :--- | :---: | :---: | :---: | :---: |
| **`f1_aero_lap_score`** | **`-0.1625`** | `+0.6826` | **`+1.2752`** | **`+1.4377` (`-0.16` $\to$ `+1.28`)** |
| **Full-Car Net Downforce Area ($-SC_z$)** | `+0.8094 m²` | `+1.0989 m²` | **`+1.2823 m²`** | **`+58.4%` (`+0.4729 m²`)** |
| **Full-Car Drag Area ($SC_x$)** | `1.1319 m²` | `1.1860 m²` | **`1.2969 m²`** | `+14.6%` drag for `+58.4%` downforce |
| **Aerodynamic Efficiency ($L/D = -SC_z / SC_x$)** | `+0.7151` | `+0.9265` | **`+0.9888`** | **`+38.3%` (`+0.2737`)** |
| **Front Aerodynamic Balance ($\text{FB}$)** | `53.57%` ❌ (Oversteer) | `50.97%` | **`45.16%` ✅** | **Within `0.66%` of `44.5%` target** |
| **Underbody & Diffuser Downforce ($-SC_{z,\text{floor}}$)** | `+0.9087 m²` | `+0.9680 m²` | **`+1.0959 m²`** | **`+20.6%` Venturi floor suction** |
| **2017 Delta Front Wing ($-SC_{z,\text{FW}}$)** | `+0.5974 m²` | `+0.6673 m²` | **`+0.6489 m²`** | **`+8.6%` front axle downforce** |
| **Dual-Element Rear Wing ($-SC_{z,\text{RW}}$)** | `+0.4193 m²` | `+0.5199 m²` | **`+0.5718 m²`** | **`+36.4%` diffuser-coupled extraction** |
| **Monocoque & Sidepod Drag ($SC_{x,\text{chassis}}$)** | `0.2892 m²` | `0.2331 m²` | **`0.2306 m²`** | **`-20.3%` body pressure drag** |
| **Front Wheel Wake Drag ($SC_{x,\text{FW\_tire}}$)** | `0.2015 m²` | `0.1582 m²` | **`0.1370 m²`** | **`-32.0%` front-wheel wake drag** |
| **Front/Rear Ride Height ($h_f / h_r$)** | `40.0 / 62.0 mm` | `26.0 / 88.0 mm` | **`20.5 / 95.0 mm`** | **`+74.5 mm` (`1.22°`) high-rake attitude** |
| **Diffuser Angle / FIA Box Height** | `10.00°` (`112.6 mm`) | `15.50°` (`165.6 mm`) | **`16.435°` (`174.9 / 175.0 mm`)** | **99.9% of FIA Art. 3.5.3 box limit** |

### Key 3D Aerodynamic Discoveries on the FIA 2017 Parametric Car
1. **High-Rake Venturi Expansion & FIA Art. 3.5.3 Diffuser Maximization (`h_f = 20.5 mm`, `h_r = 95.0 mm`, `diff = 16.435°`, `strake = 74.0 mm`)**: Lowering the front plank near the `20.0 mm` dynamic clearance floor while raising the rear diffuser exit to `95.0 mm` (`1.22°` rake) and expanding the rear diffuser to `174.9 / 175.0 mm` (**99.9% of the FIA Art. 3.5.3 box ceiling**) with `74.0 mm` vortex strakes (`25.7 mm` ground clearance) boosts Venturi underbody suction **`+20.6%`** (`+0.9087` $\to$ **`+1.0959 m²`** at `L/D_floor = 8.9`).
2. **Front-Wing Endplate Outwash + Coke-Bottle Sidepod Undercut (`fw_outwash_toe = 11.8°`, `sidepod_undercut = 0.478`)**: Deflecting turbulent front-tire wake outboard with `11.8°` endplate outwash while carving a `0.478` Coke-bottle sidepod undercut (`0.0882 m²` radiator inlet vs. `0.0880 m²` V6 cooling minimum) cuts front-wheel drag **`-32.0%`** (`0.2015` $\to$ `0.1370 m²`) and monocoque/sidepod drag **`-20.3%`** (`0.2892` $\to$ `0.2306 m²`), driving full-car aerodynamic efficiency up **`+38.3%`** (`0.715` $\to$ `0.989`).
3. **Zero-Penalty Longitudinal Pitch Balance (`FB = 45.16%`)**: The conservative seed baseline suffers severe front-axle dominance (`FB = 53.57%`, snap-oversteer penalty). Pairing the `38.0°` dual-element rear wing (`+0.4193` $\to$ **`+0.5718 m²`**, `+36.4%`) with a trimmed `22.0°` front-wing flap locks Front Aerodynamic Balance at **`45.16%`** — just `0.66%` from the `44.50%` handling target (`0.0000` balance penalty).

---

## Directory Structure

```text
user_examples/f1_racecar_openfoam/
├── evaluator.Dockerfile            # Ubuntu 24.04 + OpenFOAM-14 + Python 3.12 container
├── evaluator.py                    # AlphaEvolve evaluation, telemetry & Z-buffered 3D CAD rendering hooks
├── experiment.yaml                 # Declarative experiment configuration
├── main.py                         # Seed 8-parameter F1 setup program (# EVOLVE-BLOCK)
├── README.md                       # Documentation & standards attribution
├── setup.sh                        # Environment & OpenFOAM verification script
├── models/
│   ├── f1_2017_spec.json           # FIA 2017 parametric model metadata & legality bounds
│   └── f1_benchmark_history.json   # Verified 12-run ~136k-cell live 3D OpenFOAM RANS benchmark history
└── src/
    ├── cfd/
    │   └── openfoam_f1_runner.py   # OpenFOAM / simpleFoam case writer, runner, BYOM STL hook & force parser
    └── geometry/
        └── f1_parametric_stl.py    # Clean-room FIA 2017 parametric F1 CAD & 6-solid watertight STL builder
```

## Quickstart & Running on Google Cloud

Deploy on Google Cloud Batch via Cluster Toolkit (`gcluster`) from `blueprints/alphaevolve/` (pass `--vars base_evaluator_image=ubuntu:24.04` so Cloud Build layers the AlphaEvolve base environment onto Ubuntu 24.04 for OpenFOAM-14):

```bash
# Verify environment and run baseline evaluation locally
bash setup.sh
python3 evaluator.py

# Or deploy at scale on Google Cloud Batch via Cluster Toolkit (gcluster)
gcluster deploy alpha-evolve-experiment.yaml \
  -d alpha-evolve-deployment.yaml \
  -o ../deployment \
  --vars project_id=<YOUR_PROJECT_ID> \
  --vars region=us-central1 \
  --vars existing_bucket_name=<YOUR_PROJECT_ID>-alphaevolve-bucket \
  --vars user_experiment_name=f1-racecar \
  --vars example_dir=user_examples/f1_racecar_openfoam \
  --vars base_evaluator_image=ubuntu:24.04 \
  --vars evaluation_machine_type=c3-standard-8 \
  --vars max_programs_evaluated=120 \
  --vars max_programs_generated=240 \
  --vars concurrency=16 \
  -w -l IGNORE --auto-approve
```

## Outputs

After the controller finishes, `postprocess()` uploads the champion aerodynamic telemetry, 4-panel 3D comparison figure, and animated evolution GIF to Cloud Storage:
- `gs://<BUCKET>/f1-racecar/results/best_f1_aero_summary.json`
- `gs://<BUCKET>/f1-racecar/results/f1_aero_comparison.png`
- `gs://<BUCKET>/f1-racecar/results/f1_aero_evolution.gif`
