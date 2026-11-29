# Codes used in the FHIR resources

Every code below is used by `fhir/fhir_gateway.py` or `dashboard/app.py`.

**How they were checked (29/11/2026):** `CodeSystem/$lookup` on the HL7 terminology server `tx.fhir.org` (LOINC 2.83; SNOMED CT International Edition 2026-07-01). The display returned by the server is copied in the table. Each code also has the link to the official browser (loinc.org / SNOMED International browser) for a final manual check.

## Standard codes

| Concept | System | Code | Official display | Unit (UCUM) | Where it is used | Link |
|---|---|---|---|---|---|---|
| SpO₂ by pulse oximetry | LOINC | `59408-5` | Oxygen saturation in Arterial blood by Pulse oximetry | `%` | `Observation` (night SpO₂ summary) | https://loinc.org/59408-5 |
| Oxygen desaturation index (ODI) | LOINC | `90567-9` | Oxygen desaturation index | `/h` | `Observation` (ODI3) | https://loinc.org/90567-9 |
| Pulse rate | LOINC | `8867-4` | Heart rate | `/min` | not sent yet (the summary has no pulse aggregate) | https://loinc.org/8867-4 |
| Obstructive sleep apnea | SNOMED CT | `78275009` | Obstructive sleep apnea syndrome | - | `RiskAssessment.prediction.outcome` | https://browser.ihtsdotools.org/?perspective=full&conceptId1=78275009 |
| Sleep apnea | SNOMED CT | `73430006` | Sleep apnea | - | not used (kept as the broader concept) | https://browser.ihtsdotools.org/?perspective=full&conceptId1=73430006 |
| Polysomnography | SNOMED CT | `60554003` | Polysomnography | - | `ServiceRequest.code` (referral) | https://browser.ihtsdotools.org/?perspective=full&conceptId1=60554003 |
| Pulse oximeter (device) | SNOMED CT | `448703006` | Pulse oximeter | - | `Device.type` | https://browser.ihtsdotools.org/?perspective=full&conceptId1=448703006 |

Other HL7 code systems used (from the FHIR R4 spec):

| System | Code | Where |
|---|---|---|
| `http://terminology.hl7.org/CodeSystem/observation-category` | `vital-signs`, `procedure` | `Observation.category` |
| `http://terminology.hl7.org/CodeSystem/v2-0074` | `PF` (Pulmonary Function) | `DiagnosticReport.category` |
| `http://terminology.hl7.org/CodeSystem/data-absent-reason` | `not-performed` | value missing when there is no valid signal |
| `http://terminology.hl7.org/CodeSystem/provenance-participant-type` | `verifier` | `Provenance.agent.type` (nurse review) |
| `http://terminology.hl7.org/CodeSystem/v3-ParticipationType` | `VRF` | `Provenance.activity` |

## Local codes (no standard code exists)

System: `http://example.org/fhir/CodeSystem/sleep-screening`. This is a **gap in the standards** (report section 5): there is no LOINC code for the quality of a night of home oximetry, so a real deployment would need a published `CodeSystem` and a profile.

| Code | Meaning | Unit |
|---|---|---|
| `home-oximetry-screening` | `DiagnosticReport.code` of the night (used by the dashboard queue) | - |
| `valid-hours` | hours of valid signal after the edge quality gate | `h` |
| `valid-fraction` | valid / recorded time | `1` |
| `recorded-hours` | hours recorded | `h` |
| `missing-seconds` | seconds that never arrived from the device | `s` |
| `odi4` | ODI with 4% drops | `/h` |
| `n-desat-3pct` | number of desaturations >= 3% | `{events}` |
| `desat-events-per-hour` | desaturations per hour of recording (`valueSampledData`, period 1 h) | `{events}` |
| `mean-spo2`, `nadir-spo2` | mean and lowest SpO₂ over valid signal | `%` |
| `t90` | minutes with SpO₂ < 90% | `min` |
| `osa-screening` | `RiskAssessment.code` | - |
| `rule-odi3-15-v1` | `RiskAssessment.method` (version of the decision rule) | - |
| `decision-refer`, `decision-repeat`, `decision-discharge` | nurse decision (`DiagnosticReport.conclusionCode`) | - |

Local extensions (`http://example.org/fhir/StructureDefinition/...`): `suggested-action` (system suggestion), `nurse-decision`, `nurse-agrees-with-suggestion`.

Local identifier systems: `http://example.org/fhir/sid/ucddb-subject` (patient), `.../oximeter` (device), `.../screening-night` (one night; makes the POSTs idempotent), `.../practitioner` (demo nurse).

## Notes for the report

- `$validate` on the HAPI server returns **no errors**, only warnings: the local CodeSystem is unknown, and the resources have no narrative. Valid but not yet fully "useful" (gap 3).
- ODI (`90567-9`) is **not** the AHI from polysomnography. The FHIR standard does not stop this confusion; the method and criteria go in `Observation.method` and a `note` (gap 2).
