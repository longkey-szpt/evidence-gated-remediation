# Reproduced tables

## Candidate sources on 60 independent scenarios

| Source | Exec. | Recovered | Adverse | Unique rec. |
|---|---:|---:|---:|---:|
| rule | 57 | 45 | 13 | 0 |
| qwen | 59 | 33 | 26 | 0 |
| glm | 43 | 39 | 4 | 6 |
| rule_doc | 58 | 33 | 25 | 0 |

## Unseen service-hang (24 scenarios)

| Source | Exec. | Recovered | Adverse |
|---|---:|---:|---:|
| rule | 16 | 0 | 16 |
| qwen | 22 | 0 | 22 |
| glm | 10 | 0 | 10 |

Cost: rule optimal or tied in 80/80 cost combinations.
Calibration family: 32 comparisons, 0 survive BH-FDR at 0.05.
