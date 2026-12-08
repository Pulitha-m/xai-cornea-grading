"""
Phase 0, Step 0.6 — integrity tests for the frozen data manifest and split.

These guard the assumptions every later phase relies on:
  * every tissue belongs to exactly one split (no train/test leakage)
  * only ``included`` rows carry a split; excluded / review rows never do
  * the test set is exactly the frozen one recorded in split_summary.json
  * split proportions match config.yaml
  * the calibration set is green-grade only
  * every referenced image exists (skipped when the images are not present)
and the round-2 crop selection built on the split (Phase 9.0.2): pools stay inside their split,
low-ECD tissues get several non-overlapping crops, every annotation block has the mix of the whole
set, StarDist drafts enclose every cell.

Run from ml/cellular/:
    python -m pytest            # all tests
    python -m pytest -v         # one line per test
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest
from skimage.measure import label

from config import load_config
# Aliased: a name starting with "test_" would be collected by pytest as a test.
from data_prep.build_manifest import MANIFEST_COLUMNS
from data_prep.build_manifest import test_set_hash as compute_test_hash
from data_prep.check_annotations import INTERIOR, WALL
from data_prep.select_crops import (LOW_ECD, block_order, centre_line_walls, free_windows, pick_window,
                                    plan_crops, round2_pool, walls_layer)

VALID_SPLITS = {"train", "calibration", "val", "test"}
SHARE_TOLERANCE = 0.03     # allowed absolute deviation from the configured split share


# -----------------------------------------------------------------------------
# Fixtures
# -----------------------------------------------------------------------------
@pytest.fixture(scope="module")
def cfg():
    return load_config()


@pytest.fixture(scope="module")
def manifest(cfg):
    path = cfg["paths"]["splits_dir"] / "manifest.csv"
    if not path.exists():
        pytest.fail(f"{path} not found - run `python -m data_prep.build_manifest` first.")
    # keep_default_na=False: an empty split stays "" instead of becoming NaN
    return pd.read_csv(path, keep_default_na=False, na_values=[""],
                       dtype={"split": str, "group_id": str, "status": str})


@pytest.fixture(scope="module")
def summary(cfg):
    return json.loads((cfg["paths"]["splits_dir"] / "split_summary.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def assigned(manifest):
    """Rows that belong to a split."""
    return manifest[manifest["split"].notna()]


# -----------------------------------------------------------------------------
# Structure
# -----------------------------------------------------------------------------
def test_manifest_has_expected_columns(manifest):
    missing = set(MANIFEST_COLUMNS) - set(manifest.columns)
    assert not missing, f"manifest.csv is missing columns: {sorted(missing)}"


def test_image_ids_are_unique(manifest):
    dupes = manifest.loc[manifest["image_id"].duplicated(), "image_id"].tolist()
    assert not dupes, f"duplicate image_id values: {dupes[:5]}"


def test_split_labels_are_valid(assigned):
    unknown = set(assigned["split"]) - VALID_SPLITS
    assert not unknown, f"unknown split labels: {unknown}"


# -----------------------------------------------------------------------------
# Split assignment rules
# -----------------------------------------------------------------------------
def test_every_included_row_has_a_split(manifest):
    inc = manifest[manifest["status"] == "included"]
    without = inc[inc["split"].isna()]
    assert without.empty, f"{len(without)} included rows have no split, e.g. {without['image_id'].head(3).tolist()}"


def test_only_included_rows_have_a_split(manifest):
    leaked = manifest[(manifest["status"] != "included") & manifest["split"].notna()]
    assert leaked.empty, f"non-included rows were given a split: {leaked['image_id'].head(3).tolist()}"


def test_no_tissue_in_more_than_one_split(assigned):
    per_group = assigned.groupby("group_id")["split"].nunique()
    leaking = per_group[per_group > 1]
    assert leaking.empty, f"{len(leaking)} tissues appear in several splits, e.g. {leaking.index[:3].tolist()}"


def test_calibration_is_green_grade_only(assigned):
    cal = assigned[assigned["split"] == "calibration"]
    assert not cal.empty, "calibration split is empty"
    non_green = cal[cal["grade"].astype(str).str.lower() != "green"]
    assert non_green.empty, f"non-green calibration images: {non_green['image_id'].tolist()}"


# -----------------------------------------------------------------------------
# Frozen test set and proportions
# -----------------------------------------------------------------------------
def test_test_set_matches_frozen_hash(manifest, summary):
    assert compute_test_hash(manifest.fillna({"split": ""})) == summary["test_hash_sha256"], (
        "the test set in manifest.csv differs from the frozen one in split_summary.json")


def test_summary_counts_match_manifest(assigned, summary):
    for name, info in summary["splits"].items():
        assert (assigned["split"] == name).sum() == info["images"], f"count mismatch for split '{name}'"


def test_split_shares_match_config(assigned, cfg):
    s = cfg["split"]
    expected = {
        "train": s["train"] - s["calibration_from_train"],
        "calibration": s["calibration_from_train"],
        "val": s["val"],
        "test": s["test"],
    }
    shares = assigned["split"].value_counts(normalize=True)
    for name, target in expected.items():
        actual = float(shares.get(name, 0.0))
        assert abs(actual - target) <= SHARE_TOLERANCE, (
            f"{name}: share {actual:.3f} vs target {target:.3f} (tolerance ±{SHARE_TOLERANCE})")


# -----------------------------------------------------------------------------
# Data on disk
# -----------------------------------------------------------------------------
def test_assigned_images_exist(assigned, cfg):
    images_dir = cfg["paths"]["images_dir"]
    if not images_dir.exists():
        pytest.skip(f"images not available at {images_dir}")
    missing = [f for f in assigned["image_file"] if not (images_dir / f).exists()]
    assert not missing, f"{len(missing)} images referenced by the split are missing, e.g. {missing[:3]}"


# -----------------------------------------------------------------------------
# Round-2 crop selection (Phase 9.0.2, data_prep/select_crops.py --set)
# -----------------------------------------------------------------------------
def test_round2_pools_stay_inside_their_split(manifest, cfg):
    exclude = set(manifest["group_id"].dropna().iloc[:5])           # stands in for the round-1 tissues
    for name, sc in cfg["annotation"]["round2"]["sets"].items():
        pool = round2_pool(manifest, sc["split"], exclude)
        assert set(pool["split"]) == {sc["split"]}, f"{name}: images from other splits"
        assert not set(pool["group_id"]) & exclude, f"{name}: an excluded tissue was picked"
        assert pool["group_id"].is_unique, f"{name}: more than one image per tissue"


def test_low_ecd_tissues_get_several_crops():
    chosen = pd.DataFrame({"group_id": ["a", "b", "c"], "ecd_band": [LOW_ECD, "2000-2800", ">2800"]})
    crops = plan_crops(chosen, 3)
    assert crops.groupby("group_id").size().to_dict() == {"a": 3, "b": 1, "c": 1}
    assert crops.loc[crops["group_id"] == "a", "crop_of_tissue"].tolist() == [1, 2, 3]


def test_crops_of_one_image_never_overlap():
    cands = pd.DataFrame([{"y0": y, "x0": x, "coverage": 1.0} for y in range(0, 700, 32) for x in range(0, 1000, 32)])
    rng, taken = np.random.default_rng(0), []
    for _ in range(3):
        win = pick_window(free_windows(cands, taken, 256), False, rng)
        taken.append((int(win["y0"]), int(win["x0"])))
    for i, (y, x) in enumerate(taken):
        for ty, tx in taken[i + 1:]:
            assert abs(y - ty) >= 256 or abs(x - tx) >= 256, f"windows {(y, x)} and {(ty, tx)} overlap"


def test_every_block_has_the_mix_of_the_whole_set():
    sizes = {("<2000", "low", "typical"): 15, ("2000-2800", "mid", "typical"): 200,
             ("2000-2800", "high", "challenging"): 100, (">2800", "low", "typical"): 150,
             (">2800", "mid", "challenging"): 30, (">2800", "high", "typical"): 5}
    crops = pd.DataFrame([dict(zip(("ecd_band", "quality_tercile", "difficulty"), k))
                          for k, n in sizes.items() for _ in range(n)])
    order = block_order(crops, np.random.default_rng(1))
    assert sorted(order) == list(range(len(crops))), "the order must be a permutation"
    ordered = crops.iloc[order].reset_index(drop=True)
    ordered["block"] = ordered.index // 50
    counts = ordered.groupby(["block", "ecd_band", "quality_tercile", "difficulty"]).size()
    for k, n in sizes.items():
        expected = n / 10                                            # 500 crops = 10 blocks of 50
        for b in range(10):
            got = int(counts.get((b, *k), 0))
            assert abs(got - expected) <= 0.25 * expected + 2, f"block {b}, stratum {k}: {got} vs {expected}"


def test_stardist_draft_walls_close_every_touching_cell():
    mask = np.full((88, 88), WALL, np.uint8)                         # 4 x 4 cells of 20 px, 2-px walls
    for i in range(4):
        for j in range(4):
            mask[i * 22 + 1:i * 22 + 21, j * 22 + 1:j * 22 + 21] = INTERIOR
    walls = centre_line_walls(mask, grow_px=3)
    assert label(~walls, connectivity=1).max() == 16, "every cell must be enclosed by draft walls"


def test_draft_layer_is_red_on_transparent():
    walls = np.zeros((16, 16), bool)
    walls[3:13, 5] = True
    layer = walls_layer(walls, 0, 0, 16, dilate=False)              # BGRA
    assert (layer[walls] == (0, 0, 255, 255)).all() and (layer[~walls, 3] == 0).all()
    assert (walls_layer(walls, 0, 0, 16)[..., 3] > 0).sum() > walls.sum(), "classical drafts are widened to 2 px"
