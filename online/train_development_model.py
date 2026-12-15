#!/usr/bin/env python3
"""用开发集训练动作完整恢复概率模型；不输出确认性性能结论。"""

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold, cross_val_predict
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "online"))
from online_policy import online_prefilter  # noqa: E402


DATA = ROOT / "online/results/expansion-v1/expansion_outcomes.csv"
OUTPUT = ROOT / "online/results/development-model-v1"
NUMERIC = [
    "feature_target_packet_loss_percent",
    "feature_target_avg_rtt_ms",
    "feature_control_packet_loss_percent",
    "feature_control_avg_rtt_ms",
]
BOOLEAN = [
    "feature_service_process_running",
    "feature_traffic_process_running",
    "feature_bad_route_present",
]
CATEGORICAL = ["feature_scope", "candidate_action"]


def ece(y, probability, bins=5):
    y = np.asarray(y)
    probability = np.asarray(probability)
    value = 0.0
    for index in range(bins):
        low, high = index / bins, (index + 1) / bins
        selected = (
            (probability >= low) & (probability < high)
            if index < bins - 1
            else (probability >= low) & (probability <= high)
        )
        if selected.any():
            value += selected.mean() * abs(y[selected].mean() - probability[selected].mean())
    return float(value)


def metrics(y, probability):
    y = np.asarray(y, dtype=int)
    probability = np.clip(np.asarray(probability, dtype=float), 1e-6, 1 - 1e-6)
    return {
        "n": int(len(y)),
        "positive_rate": float(y.mean()),
        "brier": float(brier_score_loss(y, probability)),
        "ece_5bin": ece(y, probability),
        "log_loss": float(log_loss(y, probability)),
        "roc_auc": float(roc_auc_score(y, probability)) if len(np.unique(y)) == 2 else None,
    }


def frame(rows, include_source=False):
    x = []
    for row in rows:
        item = {}
        for name in NUMERIC:
            item[name] = float(row[name]) if row.get(name) not in (None, "") else np.nan
        for name in BOOLEAN:
            item[name] = (
                1.0 if row.get(name) == "True"
                else 0.0 if row.get(name) == "False"
                else np.nan
            )
        categorical = CATEGORICAL + (["candidate_source"] if include_source else [])
        for name in categorical:
            item[name] = row.get(name) or "missing"
        x.append(item)
    return pd.DataFrame(x, columns=NUMERIC + BOOLEAN + categorical)


def online_allowed(row):
    directory = Path(row["source_directory"])
    evidence = json.loads((directory / "online_evidence.json").read_text(encoding="utf-8"))
    candidate = json.loads((directory / "candidate_action.json").read_text(encoding="utf-8"))
    return online_prefilter(candidate, evidence)["allowed"]


def route_metrics(y, probability, allowed, threshold):
    automatic = allowed & (probability >= threshold)
    labeled = y >= 0
    automatic_labeled = automatic & labeled
    failures = int(((y == 0) & automatic).sum())
    return {
        "threshold": float(threshold),
        "automatic_count": int(automatic.sum()),
        "automatic_coverage_all_scenarios": float(automatic.mean()),
        "automatic_labeled_count": int(automatic_labeled.sum()),
        "adverse_automatic_count": failures,
        "automatic_adverse_rate": failures / automatic.sum() if automatic.any() else None,
        "automatic_recovery_rate": float(y[automatic_labeled].mean()) if automatic_labeled.any() else None,
    }


def select_risk_threshold(y, probability, allowed):
    candidates = []
    for threshold in np.linspace(0.05, 0.95, 19):
        result = route_metrics(y, probability, allowed, threshold)
        risk = result["automatic_adverse_rate"]
        if result["automatic_count"] and risk is not None and risk <= 0.10:
            candidates.append(result)
    if not candidates:
        return {
            "threshold": 0.95,
            "reason": "校准集没有满足风险<=0.10的工作点，固定保守阈值",
        }
    best = max(candidates, key=lambda r: (r["automatic_coverage_all_scenarios"], -r["threshold"]))
    return {"threshold": best["threshold"], "reason": "校准集风险<=0.10下最大化覆盖率"}


def select_coverage_threshold(probability, allowed, target_coverage):
    candidates = []
    for threshold in np.linspace(0.0, 1.0, 101):
        coverage = float((allowed & (probability >= threshold)).mean())
        candidates.append((abs(coverage - target_coverage), threshold, coverage))
    _, threshold, coverage = min(candidates)
    return {
        "target_coverage": target_coverage,
        "threshold": float(threshold),
        "calibration_coverage": coverage,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--include-source", action="store_true")
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit(f"拒绝覆盖：{args.output}")
    with args.data.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    train = [row for row in rows if row["data_role"] == "development_train"]
    calibration = [row for row in rows if row["data_role"] == "development_calibration"]
    if set(row["scenario_group"] for row in train) & set(row["scenario_group"] for row in calibration):
        raise ValueError("训练/校准场景组泄漏")
    train_labeled = [row for row in train if row["action_executed"] == "True"]
    calibration_labeled = [row for row in calibration if row["action_executed"] == "True"]
    y_train = np.array([row["recovery_verified"] == "True" for row in train_labeled], dtype=int)
    y_calibration = np.array([row["recovery_verified"] == "True" for row in calibration_labeled], dtype=int)
    if len(np.unique(y_train)) != 2 or len(np.unique(y_calibration)) != 2:
        raise ValueError("开发和校准集均需要两类结局")
    categorical = CATEGORICAL + (["candidate_source"] if args.include_source else [])
    preprocessor = ColumnTransformer([
        ("numeric", Pipeline([
            ("impute", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
        ]), NUMERIC),
        ("boolean", SimpleImputer(strategy="most_frequent"), BOOLEAN),
        ("categorical", Pipeline([
            ("impute", SimpleImputer(strategy="most_frequent")),
            ("onehot", OneHotEncoder(handle_unknown="ignore")),
        ]), categorical),
    ])
    pipeline = Pipeline([
        ("features", preprocessor),
        ("model", LogisticRegression(
            C=0.1, class_weight="balanced", max_iter=3000, random_state=42,
        )),
    ])
    all_labeled = train_labeled + calibration_labeled
    pipeline.fit(frame(train_labeled, args.include_source), y_train)
    train_scores = pipeline.decision_function(frame(train_labeled, args.include_source))
    calibration_scores = pipeline.decision_function(frame(calibration_labeled, args.include_source))
    platt = LogisticRegression(C=1.0, max_iter=1000, random_state=42)
    platt.fit(calibration_scores.reshape(-1, 1), y_calibration)
    isotonic = IsotonicRegression(out_of_bounds="clip", y_min=0, y_max=1)
    isotonic.fit(calibration_scores, y_calibration)
    raw_calibration = 1 / (1 + np.exp(-calibration_scores))
    platt_calibration = platt.predict_proba(calibration_scores.reshape(-1, 1))[:, 1]
    isotonic_calibration = isotonic.predict(calibration_scores)
    groups = np.array([row["scenario_group"] for row in train_labeled])
    cv = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42)
    oof_scores = cross_val_predict(
        pipeline, frame(train_labeled, args.include_source), y_train, groups=groups,
        cv=cv, method="decision_function",
    )
    oof_probability = 1 / (1 + np.exp(-oof_scores))
    allowed = np.array([online_allowed(row) for row in calibration])
    y_all = np.array([
        1 if row["recovery_verified"] == "True"
        else 0 if row["recovery_verified"] == "False"
        else -1
        for row in calibration
    ])
    scores_all = pipeline.decision_function(frame(calibration, args.include_source))
    probabilities = {
        "uncalibrated": 1 / (1 + np.exp(-scores_all)),
        "platt": platt.predict_proba(scores_all.reshape(-1, 1))[:, 1],
        "isotonic": isotonic.predict(scores_all),
    }
    working_points = {}
    for name, probability in probabilities.items():
        working_points[name] = {
            "risk_constraint": select_risk_threshold(y_all, probability, allowed),
            "coverage_targets": {
                str(target): select_coverage_threshold(probability, allowed, target)
                for target in (0.25, 0.50, 0.75)
            },
        }
    predictions = []
    for index, row in enumerate(calibration):
        predictions.append({
            "scenario_group": row["scenario_group"],
            "data_role": row["data_role"],
            "recovery_verified": row["recovery_verified"],
            "online_allowed": bool(allowed[index]),
            **{name: float(probability[index]) for name, probability in probabilities.items()},
        })
    result = {
        "status": "DEVELOPMENT_ONLY_NOT_INDEPENDENTLY_EVALUATED",
        "data": str(args.data),
        "data_sha256": hashlib.sha256(args.data.read_bytes()).hexdigest(),
        "features": {"numeric": NUMERIC, "boolean": BOOLEAN, "categorical": categorical},
        "forbidden_features": ["qdisc", "ground_truth", "seed", "host_identity", "future_recovery", "action_safe"],
        "counts": {
            "train_scenarios": len(train),
            "train_executed": len(train_labeled),
            "train_recovered": int(y_train.sum()),
            "train_adverse": int((1 - y_train).sum()),
            "calibration_scenarios": len(calibration),
            "calibration_executed": len(calibration_labeled),
            "calibration_recovered": int(y_calibration.sum()),
            "calibration_adverse": int((1 - y_calibration).sum()),
        },
        "train_group_oof_uncalibrated": metrics(y_train, oof_probability),
        "calibration_apparent_not_test": {
            "uncalibrated": metrics(y_calibration, raw_calibration),
            "platt": metrics(y_calibration, platt_calibration),
            "isotonic": metrics(y_calibration, isotonic_calibration),
        },
        "working_points_selected_on_calibration": working_points,
        "next_requirement": "在新的prospective_holdout上一次性评价，不得根据测试结果继续调整本模型",
    }
    args.output.mkdir(parents=True)
    joblib.dump({
        "pipeline": pipeline,
        "platt": platt,
        "isotonic": isotonic,
        "features": result["features"],
        "working_points": working_points,
        "training_data_sha256": result["data_sha256"],
        "include_source": args.include_source,
    }, args.output / "models.joblib")
    (args.output / "FROZEN.json").write_text(
        json.dumps({
            "models_joblib_sha256": hashlib.sha256(
                (args.output / "models.joblib").read_bytes()
            ).hexdigest(),
            "training_data_sha256": result["data_sha256"],
            "include_source": args.include_source,
            "note": "frozen after development training; holdout and confirmatory data must not retrain or retune",
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (args.output / "metrics.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    with (args.output / "calibration_predictions.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(predictions[0]))
        writer.writeheader()
        writer.writerows(predictions)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

