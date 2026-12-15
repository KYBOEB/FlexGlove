"""Изолированное сравнение шкал на АЦП из записи Лизы, без оценки физических углов."""
import json
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))
from flexglove.processing import ChannelProcessor
from flexglove.dsp.calibration import Calibration, THREE_POINT


def main():
    fixture = json.loads((ROOT / "host/tests/fixtures/lisa_recording.json").read_text(encoding="utf-8"))
    out = ROOT / "docs/analysis/img/three-point"
    out.mkdir(parents=True, exist_ok=True)
    o, m, f = fixture["calibration_adc"]
    old, new = ChannelProcessor(), ChannelProcessor()
    old.cal, new.cal = Calibration(o, f), Calibration(o, f, m, THREE_POINT)
    times, raws, filtered, linear, piecewise = [], [], [], [], []
    for row in fixture["measurements"]:
        t, raw = row["time_s"], row["adc_raw"]
        old.update(raw, t); new.update(raw, t)
        assert old.raw == new.raw == raw and old.filtered == new.filtered
        times.append(t); raws.append(raw); filtered.append(new.filtered)
        linear.append(old.bend * 100); piecewise.append(new.bend * 100)
    delta = [p-l for p,l in zip(piecewise,linear)]
    metrics = {"source": fixture["source"], "source_sha256": fixture["sha256"],
        "samples": len(times), "time_s": [min(times), max(times)], "raw_adc": [min(raws), max(raws)],
        "recording_calibration_adc_only": [o,m,f], "pipeline_unchanged": True,
        "max_difference_percentage_points": max(map(abs, delta)),
        "mean_absolute_difference_percentage_points": sum(map(abs, delta))/len(delta),
        "physical_angle_accuracy": "not measured"}
    fig, axes = plt.subplots(3, 1, figsize=(11, 8), sharex=True, layout="constrained")
    axes[0].plot(times, raws, color="#9ba5b4", lw=.8, label="Raw ADC (source)")
    axes[0].plot(times, filtered, color="#3467c0", lw=1.2, label="Existing pipeline")
    for v in (o,m,f): axes[0].axhline(v, color="#999999", ls=":", lw=.6)
    axes[0].set_ylabel("ADC"); axes[0].legend(loc="upper right")
    axes[1].plot(times, linear, label="Two points, existing formula", lw=1.2)
    axes[1].plot(times, piecewise, label="Three points, relative 0/50/100%", lw=1.2)
    axes[1].set_ylabel("Relative bend (%)"); axes[1].set_ylim(-3,103); axes[1].legend()
    axes[2].plot(times, delta, color="#924bb3", lw=1.2)
    axes[2].set_ylabel("Difference (pp)"); axes[2].set_xlabel("Recording time (s)")
    for ax in axes: ax.grid(alpha=.2)
    fig.suptitle("Lisa recording: normalization change only; physical angles not measured")
    fig.savefig(out / "recording-comparison.png", dpi=140)
    plt.close(fig)
    (out / "recording-results.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metrics, ensure_ascii=False, indent=2))


if __name__ == "__main__": main()
