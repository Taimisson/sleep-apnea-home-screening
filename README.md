# sleep-apnea-home-screening

Home screening for obstructive sleep apnea with a consumer pulse oximeter: the night is processed on the edge (the patient's phone), only a small summary goes to the server, a simple rule **suggests** refer / repeat / discharge, a machine-learning model running on the edge reports the minutes with apnea or hypopnea as supporting information, the result is stored as **HL7 FHIR** resources, and a nurse reviews and decides.

> ⚠️ **Research prototype, not a medical device.** The system gives a screening suggestion, not a diagnosis. The decision belongs to the health professional.

Course project (IoT + AI in health, UNISINOS, 2026). Data: UCDDB sleep apnea database from PhysioNet, replayed as if it came from a home oximeter.

## Architecture

```mermaid
flowchart LR
    subgraph home["Patient's home (edge)"]
        P["iot/publisher.py<br/>oximeter replay (8 Hz, 1 msg/s)"]
        E["iot/edge_consumer.py<br/>buffer + quality gate + window model + night summary"]
    end
    subgraph server["Health service (local machine in the demo)"]
        B[("Mosquitto<br/>MQTT broker")]
        D["ai/decision_service.py<br/>rule ODI3 >= 15/h"]
        G["fhir/fhir_gateway.py<br/>decision -> FHIR Bundle"]
        H[("HAPI FHIR<br/>localhost:8080/fhir")]
        UI["dashboard/app.py<br/>nurse review (Streamlit)"]
    end
    P -- "raw (QoS 0)" --> B --> E
    E -- "summary ~1 KB (QoS 1)" --> B
    B --> D -- "decision (QoS 1)" --> B
    B --> G -- "transaction Bundle" --> H
    UI <-- "REST (read + nurse decision)" --> H
```

| Layer (IoHT) | Component |
|---|---|
| Acquisition | `iot/publisher.py` (replay of the UCDDB SpO₂ and pulse, original timestamps) |
| Processing (edge) | `iot/edge_consumer.py`, `iot/quality_gate.py`, `common/features.py` |
| Processing (server) | `ai/decision_service.py` |
| Storage | `fhir/fhir_gateway.py` -> HAPI FHIR (R4) |
| Presentation | `dashboard/app.py` |

MQTT topics: `home/<patient_id>/oximeter/raw`, `.../control` (`end_of_night`), `.../summary`, `.../decision`.

## Prerequisites

- Python 3.11
- Docker Desktop (or Docker Engine with Compose)
- The UCDDB data (about 760 MB), see below

## Installation

```bash
git clone https://github.com/Taimisson/sleep-apnea-home-screening.git
cd sleep-apnea-home-screening
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Download the data into `data/raw/ucddb-1.0.0/files/` following [`data/README.md`](data/README.md). The data is never committed.

## Running the demo

Start the servers (HAPI takes about 1 minute to be ready; check http://localhost:8080/fhir/metadata):

```bash
docker compose up -d
```

Then, from the repository root, one terminal for each command, in this order:

```bash
python ai/decision_service.py --serve
python fhir/fhir_gateway.py
python iot/edge_consumer.py
streamlit run dashboard/app.py                     # opens http://localhost:8501
python iot/publisher.py --subject 002 --speed 120  # last: plays night 002 at 120x
```

What to expect for night 002: the edge publishes `odi3_per_h` 19.9 and `valid_hours` 6.22, the decision service logs `ucddb002: refer (...)`, the gateway logs `ucddb002: bundle ok (7 recursos) -> DiagnosticReport/<id> preliminary`, and the night appears in the dashboard queue. Clicking a button sets the report to `final` and records the nurse decision.

Demo scenarios (with the services above running, play one night per scenario as the last command):

| Scenario | Night | Command | Expected |
|---|---|---|---|
| Refer | 002 (AHI 23) | `python iot/publisher.py --subject 002 --speed 120` | ODI3 19.9/h -> `refer` |
| Discharge | 018 (AHI 2) | `python iot/publisher.py --subject 018 --speed 120` | ODI3 0.0/h -> `discharge` |
| Repeat | 010 (AHI 34) with heavy injected artifacts | `python iot/inject_artifacts.py --publish --subject 010 --profile heavy --speed 120` | 3.65 h of valid signal (< 4 h) -> `repeat`, even though the clean night would be `refer` |

Each night is stored only once in FHIR (conditional create): playing a night that is already on the server does not change it, and the gateway logs `noite ja registrada`. Use a different night for each scenario, or start from an empty FHIR server (command below).

Quick tests (no broker or server needed; the ones marked with `*` read the UCDDB data; each prints `tudo certo`). The tests live inside each file (`__main__` or `--self-test`), so there is no separate `tests/` folder.

```bash
python ai/load_ucddb.py                    # *
python common/features.py                  # *
python ai/decision_service.py
python ai/window_model.py                  # *
python iot/publisher.py --self-test        # *
python iot/quality_gate.py                 # *
python iot/edge_consumer.py --self-test    # *
python iot/inject_artifacts.py --self-test # *
python fhir/fhir_gateway.py --self-test
python dashboard/app.py --self-test
```

Test only the FHIR part (HAPI running, no MQTT): `python fhir/fhir_gateway.py --send-example` sends the night 002 decision and reads it back.

To start the demo with an empty FHIR server: `docker compose rm -sf hapi && docker compose up -d hapi` (the HAPI database lives inside the container).

## Reproducing the evaluation

```bash
python ai/baseline_rule.py         # rule on the 25 nights
python ai/train_window_model.py    # window model, leave-one-subject-out (1-2 min)
python ai/evaluate.py              # Bland-Altman, PPV/NPV, figures
python iot/inject_artifacts.py     # artifact injection test on the 25 nights (a few minutes)
python iot/byte_count.py           # raw stream vs night summary size
```

Results go to `docs/results/` and figures to `docs/figures/`. Summary (25 UCDDB nights, AHI >= 15/h as reference):

- **Rule ODI3 >= 15/h:** 22/25 nights correct; sensitivity 13/14 = 0.93 (95% CI 0.69-0.99); specificity 9/11 = 0.82 (0.52-0.95).
- **Window model (logistic regression, leave-one-subject-out):** AUC 0.86 ± 0.06 per 60 s window; at night level 19/25, below the rule (Riley et al. 2020: about 379 nights would be needed, we have 25), so the decision stays with the rule.
- **Bland-Altman ODI3 vs AHI:** bias -2.7/h, limits -17.3 to +11.8/h. Good for screening, not a replacement for polysomnography.
- **PPV / NPV:** primary care (prevalence 15%) 0.47 / 0.98; referred cohort (56%) 0.87 / 0.90. In 1,000 people at a primary care unit: 294 referrals, 155 false positives, 11 missed.
- **Artifact test (25 nights):** the quality gate caught 93% (moderate) and 97% (heavy) of the injected artifact seconds; with moderate artifacts all 25 decisions stayed the same as on the clean night; with heavy artifacts the system without the gate referred all 25 nights, and with the gate all 25 became `repeat`.
- **Data volume:** a full night is 9.90 MB of raw MQTT payload against 770 bytes of night summary, about 12,900 times less (655 bytes before the window-model output was added to the summary).

## How it works

**IoT.** The publisher replays a UCDDB night at the oximeter rate (8 samples/s, one MQTT message per second with a sequence number and the original timestamp). The edge keeps a buffer per patient by `seq` (duplicates ignored, out-of-order put in place, missing seconds become `NaN`). At `end_of_night` it averages to 1 Hz, runs the quality gate (out of range, jumps > 4 points, missing, invalid pulse, 60 s windows with < 80% valid seconds are discarded, never interpolated) and publishes only the night summary. A full night is about 9.9 MB of raw messages against about 1 KB of summary.

**AI.** A desaturation is a drop >= 3 points below the maximum of the previous 60 s lasting >= 10 s. ODI3 = desaturations per hour of **valid** signal. The pre-specified rule: `valid_hours < 4` -> repeat; `ODI3 >= 15/h` -> refer; otherwise discharge. The edge and the AI evaluation use the same code (`common/features.py`).

The window model (logistic regression on 60 s windows, `ai/train_window_model.py`, AUC 0.86 leave-one-subject-out) also runs live on the edge through `ai/window_model.py`: after the quality gate it scores every valid window and adds only `ml_event_minutes_per_h` and `ml_minutes_per_hour` to the summary. The gateway stores them as components of the ODI3 Observation and the dashboard shows them next to the rule as supporting information. The suggested action still comes from the rule, because 25 nights are too few for a night-level model (Riley et al. 2020: about 379).

**FHIR.** Each decision becomes one `transaction` Bundle with 7 resources: `Patient` (synthetic, only the UCDDB id), `Device` (consumer oximeter, patient-operated), three `Observation`s (ODI3 LOINC 90567-9, night SpO₂ LOINC 59408-5, signal quality with a local code), `RiskAssessment` (the suggestion, outcome SNOMED 78275009) and a `preliminary` `DiagnosticReport`. All POSTs are conditional (`ifNoneExist`), so a repeated MQTT delivery does not duplicate data. The nurse review sets the report to `final`, creates a `ServiceRequest` for polysomnography (SNOMED 60554003) when referring, and a `Provenance` that records the human review and whether the nurse agreed with the suggestion. Codes and how they were checked: [`fhir/codes.md`](fhir/codes.md).

**Privacy.** The raw signal never leaves the edge; the server only gets aggregates (data minimisation, LGPD). The broker and HAPI listen only on `127.0.0.1`; the public HAPI server is never used. Patients are identified only by the UCDDB subject id. In production: TLS, one user per device, authentication on the FHIR server and Brazilian profiles (RNDS). The system only suggests; the dashboard always shows that the decision belongs to the professional (CFM 2.454/2026, LGPD art. 20).

## Folder structure

```
ai/          data loader, rule, window model (training + live scoring), evaluation, decision service (MQTT)
common/      features.py: 1 Hz, invalid mask, desaturations, night summary (shared by edge and AI)
iot/         publisher (replay), quality gate, edge consumer, artifact test, byte count, mosquitto.conf
fhir/        FHIR gateway (MQTT -> HAPI) and codes.md
dashboard/   Streamlit nurse review screen (reads from HAPI)
data/        how to download UCDDB (data itself is not versioned)
docs/        results (CSV) and figures
notebooks/   data exploration
```

## Team

| Member | Part |
|---|---|
| Taimisson | AI: data loader, features, rule, window model, evaluation, decision service |
| Guilherme | IoT: Mosquitto, publisher, quality gate, edge consumer, artifact test |
| Ana | FHIR: HAPI server, FHIR gateway, codes, nurse dashboard, README |

## License and citation

Code: MIT (see `LICENSE`).

Data: St Vincent's University Hospital / University College Dublin Sleep Apnea Database (UCDDB), version 1.0.0, PhysioNet, ODC-BY 1.0. https://doi.org/10.13026/C26C7D. Please also cite PhysioNet as described in [`data/README.md`](data/README.md).
