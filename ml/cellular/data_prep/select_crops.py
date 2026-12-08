"""
Phase 1, Step 1.2 — select annotation crops and create draft wall masks.

Picks ``annotation.n_crops`` crops (256 x 256) from TRAIN images, one crop per
tissue, spread over ECD bands and image-quality levels, and writes for each:

    crops/<crop_id>.png         grayscale crop to annotate
    drafts/<crop_id>_walls.png  RGBA layer: classical draft walls in RED on a
                                transparent background (open as a layer in GIMP/Krita)

A subset (``annotation.n_expert_overlap``) is copied to ``expert/`` for the NEBSL
expert to correct independently (inter-annotator agreement, Step 1.6).

Also writes ``index.csv`` (one row per crop) and ``preview.png`` (all crops with
draft walls) into  <annotations_dir>/seg/<round>/ .

Window choice inside an image: candidate 256 x 256 windows lie fully inside the
analysable (well-lit) area. Most crops take a window with high cell coverage;
``challenging_share`` of them take a mid-coverage window so the U-Net also sees
harder regions (faint walls, debris, uneven lighting).

Round 2 (Phase 9.0.2, ``--set``): one of the sets in ``annotation.round2.sets``
(round2_train = T, round2_sel = S, round2_eval = E), each written to
<annotations_dir>/seg/<set>/ with the same layout. Differences from round 1:
  * images from the set's split; tissues of ``exclude_rounds`` are never picked again;
  * every low-ECD tissue is taken (``all_low_ecd``), with up to ``max_crops_low_ecd``
    non-overlapping crops each;
  * drafts from the classical method (as round 1) or, for ``draft: stardist``, from
    the validated StarDist model (config ``pipeline.run``): cells grown to the wall
    centre line (extraction ``grow_px``), their outlines drawn as walls;
  * a fixed random annotation order in which every ECD band x quality x difficulty
    stratum is spread evenly, so every block of ``block_size`` crops has about the
    same mix (crop ids follow the order; index.csv columns ``order``, ``block``);
  * no fixed expert crops — the random audit (check_annotations) draws them later.
Also writes ``selection.json`` (settings and counts) and one preview per block.

Usage (run from ml/cellular/; on Colab after the setup cell):
    python -m data_prep.select_crops            # create round
    python -m data_prep.select_crops --force    # overwrite an existing round
    python -m data_prep.select_crops --set round2_sel     # round 2 (StarDist sets need a GPU runtime)
"""

from __future__ import annotations

import argparse
import json
import shutil
import time
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
import pandas as pd
from skimage.segmentation import expand_labels, find_boundaries
from tqdm import tqdm

from config import load_config
from data_prep.check_annotations import IGNORE
from extraction.cells import ExtractionParams, instances_from_mask
from segmentation.classical import ClassicalParams, segment

WALL_RGBA = (255, 0, 0, 255)      # red, opaque: wall pixels in the draft layer
LOW_ECD = "<2000"                 # manifest ecd_band of the rare, clinically critical tissues


# -----------------------------------------------------------------------------
# Which images
# -----------------------------------------------------------------------------
def add_quality_terciles(pool: pd.DataFrame, quality: pd.DataFrame | None) -> pd.DataFrame:
    """Image-quality tercile (low / mid / high) inside `pool`; an existing column is kept."""
    pool = pool.copy()
    if quality is not None:
        pool = pool.merge(quality[["image_id", "quality_score"]], on="image_id", how="left")
        pool["quality_tercile"] = pd.qcut(pool["quality_score"].rank(method="first"), 3,
                                          labels=["low", "mid", "high"]).astype(str)
    elif "quality_tercile" not in pool:
        pool["quality_tercile"] = "unknown"
    return pool


def choose_images(train: pd.DataFrame, quality: pd.DataFrame | None, ann: dict,
                  rng: np.random.Generator) -> pd.DataFrame:
    """Stratified pick of one image per tissue: ECD bands x quality terciles."""
    pool = add_quality_terciles(train.drop_duplicates("group_id"), quality)   # one capture per tissue

    n_total = ann["n_crops"]
    shares = pool["ecd_band"].value_counts(normalize=True)
    alloc = {b: max(ann["min_per_ecd_band"], int(round(n_total * s))) for b, s in shares.items()}
    alloc = {b: min(n, int((pool["ecd_band"] == b).sum())) for b, n in alloc.items()}
    largest = max(alloc, key=alloc.get)
    alloc[largest] += n_total - sum(alloc.values())          # make the total exact

    picks = []
    for band, n in alloc.items():
        band_pool = pool[pool["ecd_band"] == band]
        # spread evenly over quality terciles inside the band
        terciles = sorted(band_pool["quality_tercile"].unique())
        per_t = {t: n // len(terciles) for t in terciles}
        for t in terciles[: n % len(terciles)]:
            per_t[t] += 1
        for t, k in per_t.items():
            sub = band_pool[band_pool["quality_tercile"] == t]
            k = min(k, len(sub))
            picks.append(sub.sample(k, random_state=int(rng.integers(1 << 31))))
    chosen = pd.concat(picks)
    # top up if some strata were too small
    missing = n_total - len(chosen)
    if missing > 0:
        rest = pool[~pool["image_id"].isin(chosen["image_id"])]
        chosen = pd.concat([chosen, rest.sample(missing, random_state=int(rng.integers(1 << 31)))])
    return chosen.reset_index(drop=True)


def assign_within_bands(chosen: pd.DataFrame, share: float, rng: np.random.Generator) -> pd.Series:
    """
    Mark ~share of the crops 'challenging' INSIDE every ECD band, so difficulty is
    not confounded with cell density (round-1 v1 put all of them in one band).
    """
    difficulty = pd.Series("typical", index=chosen.index)
    for _, idx in chosen.groupby("ecd_band").groups.items():
        idx = list(idx)
        k = int(round(share * len(idx)))
        difficulty.loc[rng.choice(idx, size=k, replace=False)] = "challenging"
    return difficulty


def pick_expert_subset(chosen: pd.DataFrame, n: int, rng: np.random.Generator) -> set[str]:
    """
    Expert-overlap crops spread over ECD band x difficulty strata (round robin),
    so inter-annotator agreement covers easy and hard, dense and sparse cells.
    """
    strata = {key: list(rng.permutation(g["image_id"].to_numpy()))
              for key, g in chosen.groupby(["ecd_band", "difficulty"])}
    picked: list[str] = []
    while len(picked) < n and any(strata.values()):
        for key in sorted(strata):
            if strata[key] and len(picked) < n:
                picked.append(strata[key].pop())
    return set(picked)


# -----------------------------------------------------------------------------
# Where in the image
# -----------------------------------------------------------------------------
def candidate_windows(res: ClassicalResult, size: int, stride: int = 32) -> pd.DataFrame:
    """All windows fully inside the valid area, with their kept-cell coverage."""
    valid_ii = cv2.integral(res.valid.astype(np.uint8))
    cells_ii = cv2.integral((res.labels > 0).astype(np.uint8))
    h, w = res.valid.shape
    rows = []
    for y in range(0, h - size + 1, stride):
        for x in range(0, w - size + 1, stride):
            box = lambda ii: ii[y + size, x + size] - ii[y, x + size] - ii[y + size, x] + ii[y, x]
            if box(valid_ii) < size * size:                   # must be fully analysable
                continue
            rows.append({"y0": y, "x0": x, "coverage": box(cells_ii) / (size * size)})
    return pd.DataFrame(rows)


def pick_window(cands: pd.DataFrame, challenging: bool, rng: np.random.Generator) -> pd.Series:
    """Best-covered window (random among top 5), or a mid-coverage one if challenging."""
    ranked = cands.sort_values("coverage", ascending=False).reset_index(drop=True)
    if challenging:
        lo, hi = int(len(ranked) * 0.4), max(int(len(ranked) * 0.6), int(len(ranked) * 0.4) + 1)
        pool = ranked.iloc[lo:hi]
    else:
        pool = ranked.head(5)
    return pool.iloc[int(rng.integers(len(pool)))]


def walls_layer(walls: np.ndarray, y0: int, x0: int, size: int, dilate: bool = True) -> np.ndarray:
    """RGBA draft layer: red 2-px walls, transparent elsewhere (cv2 order BGRA).
    dilate=True widens the classical 1-px watershed lines to 2 px; StarDist outlines are already 2 px."""
    walls = walls[y0:y0 + size, x0:x0 + size].astype(np.uint8)
    if dilate:
        walls = cv2.dilate(walls, np.ones((2, 2), np.uint8))
    rgba = np.zeros((size, size, 4), np.uint8)
    rgba[walls.astype(bool)] = WALL_RGBA
    return cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)


def centre_line_walls(mask: np.ndarray, grow_px: int) -> np.ndarray:
    """StarDist draft walls: cells grown up to the wall centre line (the extraction rule), outlines = walls.
    Touching cells share a 2-px wall; gaps wider than 2 x grow_px stay open (draw the missing walls there)."""
    cells = expand_labels(instances_from_mask(mask), distance=grow_px)
    cells[mask == IGNORE] = 0
    return find_boundaries(cells, connectivity=1, mode="inner")


def save_preview(index: pd.DataFrame, out_dir: Path, size: int, name: str = "preview.png") -> None:
    """Contact sheet of all crops with draft walls, for a quick visual check."""
    tiles = []
    for _, r in index.iterrows():
        crop = cv2.imread(str(out_dir / "crops" / f"{r['crop_id']}.png"), cv2.IMREAD_GRAYSCALE)
        layer = cv2.imread(str(out_dir / "drafts" / f"{r['crop_id']}_walls.png"), cv2.IMREAD_UNCHANGED)
        tile = cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR)
        tile[layer[..., 3] > 0] = (0, 0, 255)
        cv2.putText(tile, r["crop_id"], (4, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1)
        tiles.append(tile)
    cols = 8
    while len(tiles) % cols:
        tiles.append(np.zeros((size, size, 3), np.uint8))
    rows = [np.hstack(tiles[i:i + cols]) for i in range(0, len(tiles), cols)]
    cv2.imwrite(str(out_dir / name), np.vstack(rows))


# -----------------------------------------------------------------------------
# Round 2 (Phase 9.0.2)
# -----------------------------------------------------------------------------
def annotated_groups(annotations_dir: Path, rounds: list[str]) -> set[str]:
    """Tissues annotated in earlier rounds (never picked again)."""
    groups: set[str] = set()
    for r in rounds:
        index = annotations_dir / "seg" / r / "index.csv"
        if not index.exists():
            raise FileNotFoundError(f"{index} missing - needed to exclude the tissues of {r}")
        groups |= set(pd.read_csv(index, dtype={"group_id": str})["group_id"])
    return groups


def round2_pool(man: pd.DataFrame, split: str, exclude: set[str]) -> pd.DataFrame:
    """One image per tissue of `split`, without the tissues annotated before."""
    pool = man[(man["split"] == split) & ~man["group_id"].isin(exclude)]
    return pool.drop_duplicates("group_id").reset_index(drop=True)


def plan_crops(chosen: pd.DataFrame, max_low: int) -> pd.DataFrame:
    """One row per planned crop: low-ECD tissues get `max_low` crops, the others one."""
    reps = np.where(chosen["ecd_band"] == LOW_ECD, max_low, 1)
    crops = chosen.loc[chosen.index.repeat(reps)].copy()
    crops["crop_of_tissue"] = crops.groupby("group_id").cumcount() + 1
    return crops.reset_index(drop=True)


def free_windows(cands: pd.DataFrame, taken: list[tuple[int, int]], size: int) -> pd.DataFrame:
    """Candidate windows that share no pixel with the windows already taken in this image."""
    if cands.empty or not taken:
        return cands
    ok = [all(abs(y - ty) >= size or abs(x - tx) >= size for ty, tx in taken)
          for y, x in zip(cands["y0"], cands["x0"])]
    return cands[ok]


def block_order(crops: pd.DataFrame, rng: np.random.Generator) -> np.ndarray:
    """
    Fixed random annotation order with every stratum (ECD band x quality tercile x difficulty) spread
    evenly: the j-th of a stratum's n crops (random order inside the stratum) gets the key (j + u) / n,
    u ~ U(0, 1); sorting by the key interleaves the strata, so any block of the order has about the
    stratum mix of the whole set and stopping after any complete block leaves an unbiased sample.
    """
    key = np.empty(len(crops))
    for _, idx in sorted(crops.groupby(["ecd_band", "quality_tercile", "difficulty"]).indices.items()):
        idx = rng.permutation(idx)
        key[idx] = (np.arange(len(idx)) + rng.random(len(idx))) / len(idx)
    return np.argsort(key, kind="stable")


def prepare_dir(out_dir: Path, force: bool) -> Path:
    """Create the round folder; refuse to replace an existing one without --force."""
    if (out_dir / "index.csv").exists() and not force:
        raise SystemExit(f"{out_dir} already exists (annotation may be in progress). "
                         "Use --force only if you really want to replace it.")
    if out_dir.exists() and force:
        shutil.rmtree(out_dir)
    for sub in ("crops", "drafts", "expert/crops", "expert/drafts", "corrected", "expert/corrected"):
        (out_dir / sub).mkdir(parents=True, exist_ok=True)
    return out_dir


def load_quality(paths: dict) -> pd.DataFrame | None:
    quality_csv = paths["outputs_dir"] / "audit" / "06_image_quality.csv"
    quality = pd.read_csv(quality_csv) if quality_csv.exists() else None
    print(f"Quality scores: {'used' if quality is not None else 'not found - stratifying by ECD only'}")
    return quality


def select_round2(cfg: dict, name: str, force: bool) -> None:
    """Select, draft and order the crops of one round-2 set (config annotation.round2.sets.<name>)."""
    ann, paths = cfg["annotation"], cfg["paths"]
    r2 = ann["round2"]
    if name not in r2["sets"]:
        raise SystemExit(f"unknown set {name!r}; annotation.round2.sets: {list(r2['sets'])}")
    sc, size = r2["sets"][name], ann["crop_size"]
    if sc["draft"] not in ("classical", "stardist"):
        raise SystemExit(f"{name}: draft must be 'classical' or 'stardist', not {sc['draft']!r}")
    out_dir = prepare_dir(paths["annotations_dir"] / "seg" / name, force)
    rng = np.random.default_rng([r2["seed"], list(r2["sets"]).index(name)])   # independent stream per set

    man = pd.read_csv(paths["splits_dir"] / "manifest.csv", dtype={"group_id": str})
    excluded = annotated_groups(paths["annotations_dir"], r2["exclude_rounds"])
    pool = add_quality_terciles(round2_pool(man, sc["split"], excluded), load_quality(paths))

    # images: every low-ECD tissue (all_low_ecd), the rest stratified as in round 1 (quality terciles of the pool)
    max_low = int(sc.get("max_crops_low_ecd", 1))
    is_low = (pool["ecd_band"] == LOW_ECD) & bool(sc.get("all_low_ecd"))
    n_low = int(is_low.sum())
    rest = choose_images(pool[~is_low], None, {"n_crops": sc["n_crops"] - max_low * n_low,
                                               "min_per_ecd_band": 0}, rng)
    chosen = pd.concat([pool[is_low], rest], ignore_index=True)
    crops = plan_crops(chosen, max_low)
    crops["difficulty"] = assign_within_bands(crops, r2["challenging_share"], rng)

    draft_params = replace(ClassicalParams.from_config(cfg), h_threshold=cfg["classical"]["draft_h_threshold"])
    if sc["draft"] == "stardist":
        from segmentation.infer_full import make_predictor          # TensorFlow / StarDist: GPU runtime
        draft_run = cfg["pipeline"]["run"]
        predict = make_predictor(cfg, draft_run, "lit")
        grow_px = ExtractionParams.from_config(cfg).grow_px
    else:
        draft_run = f"classical h={draft_params.h_threshold}"

    def cut(plan: pd.DataFrame) -> list[dict]:
        """The planned crops of ONE image: windows as in round 1, non-overlapping inside the image."""
        r0 = plan.iloc[0]
        img = cv2.imread(str(paths["images_dir"] / r0["image_file"]), cv2.IMREAD_GRAYSCALE)
        res = segment(img, draft_params)
        cands = candidate_windows(res, size)
        if sc["draft"] == "stardist":
            walls, dilate = centre_line_walls(predict(img), grow_px), False
        else:
            walls, dilate = res.boundary, True
        out, taken = [], []
        for _, r in plan.iterrows():
            free = free_windows(cands, taken, size)
            if free.empty:
                print(f"  {r['image_id']}: no free fully analysable {size}px window for crop {r['crop_of_tissue']}")
                continue
            win = pick_window(free, r["difficulty"] == "challenging", rng)
            y0, x0 = int(win["y0"]), int(win["x0"])
            taken.append((y0, x0))
            out.append({"image_id": r["image_id"], "image_file": r["image_file"], "group_id": r["group_id"],
                        "split": sc["split"], "y0": y0, "x0": x0, "size": size, "ecd": r["ecd"],
                        "ecd_band": r["ecd_band"], "quality_tercile": r["quality_tercile"],
                        "difficulty": r["difficulty"], "crop_of_tissue": int(r["crop_of_tissue"]),
                        "window_coverage": round(float(win["coverage"]), 3), "expert_overlap": False,
                        "draft": draft_run, "fill": bool(r.get("fill", False)),
                        "crop": img[y0:y0 + size, x0:x0 + size], "layer": walls_layer(walls, y0, x0, size, dilate)})
        return out

    made = []
    for _, plan in tqdm(crops.groupby("image_id", sort=False), desc=f"Cropping {name}"):
        made += cut(plan)
    # images without a usable window: replace by further tissues of the same split (recorded as fill)
    spare = pool[~pool["group_id"].isin(chosen["group_id"])].sample(frac=1, random_state=int(rng.integers(1 << 31)))
    for _, r in spare.iterrows():
        if len(made) >= sc["n_crops"]:
            break
        made += cut(pd.DataFrame([{**r.to_dict(), "difficulty": "typical", "crop_of_tissue": 1, "fill": True}]))

    index = pd.DataFrame([{k: v for k, v in m.items() if k not in ("crop", "layer")} for m in made])
    order = block_order(index, rng)
    block_size = int(sc.get("block_size", len(index)))
    rows = []
    for pos, i in enumerate(order):
        crop_id = f"{name}_{pos:03d}"
        cv2.imwrite(str(out_dir / "crops" / f"{crop_id}.png"), made[i]["crop"])
        cv2.imwrite(str(out_dir / "drafts" / f"{crop_id}_walls.png"), made[i]["layer"])
        rows.append({"crop_id": crop_id, "order": pos, "block": pos // block_size, **index.iloc[i].to_dict()})
    index = pd.DataFrame(rows)
    index.to_csv(out_dir / "index.csv", index=False)
    for b, g in index.groupby("block"):
        save_preview(g, out_dir, size, "preview.png" if index["block"].nunique() == 1 else f"preview_block{b:02d}.png")

    low = index[index["ecd_band"] == LOW_ECD]
    summary = {"set": name, "settings": sc, "seed": [r2["seed"], list(r2["sets"]).index(name)],
               "draft": draft_run, "excluded_tissues": len(excluded), "pool_tissues": len(pool),
               "n_crops": len(index), "n_tissues": int(index["group_id"].nunique()),
               "low_ecd": {"tissues": int(low["group_id"].nunique()), "crops": len(low)},
               "fill_crops": int(index["fill"].sum()), "blocks": int(index["block"].nunique()),
               "created": time.strftime("%Y-%m-%d %H:%M:%S")}
    (out_dir / "selection.json").write_text(json.dumps(summary, indent=2))

    print(f"\nWrote {len(index)} crops ({summary['n_tissues']} tissues, split {sc['split']}, drafts: {draft_run}) "
          f"to {out_dir}")
    if len(index) < sc["n_crops"]:
        print(f"WARNING: {sc['n_crops'] - len(index)} crops fewer than planned (no usable window)")
    print(f"Low-ECD: {summary['low_ecd']['tissues']} tissues, {summary['low_ecd']['crops']} crops; "
          f"fill crops: {summary['fill_crops']}")
    print(pd.crosstab(index["block"], index["ecd_band"], margins=True).to_string())
    print(index.groupby(["quality_tercile", "difficulty"]).size().unstack(fill_value=0).to_string())


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="Select annotation crops and draft masks.")
    ap.add_argument("--force", action="store_true", help="overwrite an existing round")
    ap.add_argument("--set", help="round-2 set from config annotation.round2.sets (default: round 1)")
    args = ap.parse_args()

    cfg = load_config()
    if args.set:
        select_round2(cfg, args.set, args.force)
        return

    ann, paths = cfg["annotation"], cfg["paths"]
    size = ann["crop_size"]
    out_dir = prepare_dir(paths["annotations_dir"] / "seg" / ann["round"], args.force)

    rng = np.random.default_rng(ann["seed"])
    man = pd.read_csv(paths["splits_dir"] / "manifest.csv")
    train = man[man["split"] == "train"]
    quality = load_quality(paths)

    chosen = choose_images(train, quality, ann, rng)
    chosen["difficulty"] = assign_within_bands(chosen, ann["challenging_share"], rng)
    chosen = chosen.sample(frac=1, random_state=ann["seed"]).reset_index(drop=True)
    expert_ids = pick_expert_subset(chosen, ann["n_expert_overlap"], rng)

    draft_params = replace(ClassicalParams.from_config(cfg), h_threshold=cfg["classical"]["draft_h_threshold"])

    rows = []
    for i, r in tqdm(chosen.iterrows(), total=len(chosen), desc="Cropping"):
        img = cv2.imread(str(paths["images_dir"] / r["image_file"]), cv2.IMREAD_GRAYSCALE)
        res = segment(img, draft_params)
        cands = candidate_windows(res, size)
        if cands.empty:
            print(f"  skipped {r['image_id']}: no fully analysable {size}px window")
            continue
        win = pick_window(cands, r["difficulty"] == "challenging", rng)
        y0, x0 = int(win["y0"]), int(win["x0"])

        crop_id = f"{ann['round']}_{i:03d}"
        cv2.imwrite(str(out_dir / "crops" / f"{crop_id}.png"), img[y0:y0 + size, x0:x0 + size])
        cv2.imwrite(str(out_dir / "drafts" / f"{crop_id}_walls.png"), walls_layer(res.boundary, y0, x0, size))
        expert = r["image_id"] in expert_ids
        if expert:
            for sub, name in (("crops", f"{crop_id}.png"), ("drafts", f"{crop_id}_walls.png")):
                shutil.copy(out_dir / sub / name, out_dir / "expert" / sub / name)

        rows.append({"crop_id": crop_id, "image_id": r["image_id"], "image_file": r["image_file"],
                     "group_id": r["group_id"], "y0": y0, "x0": x0, "size": size,
                     "ecd": r["ecd"], "ecd_band": r["ecd_band"],
                     "quality_tercile": r["quality_tercile"], "difficulty": r["difficulty"],
                     "window_coverage": round(float(win["coverage"]), 3),
                     "expert_overlap": expert, "draft_h_threshold": draft_params.h_threshold})

    index = pd.DataFrame(rows)
    index.to_csv(out_dir / "index.csv", index=False)
    save_preview(index, out_dir, size)

    print(f"\nWrote {len(index)} crops to {out_dir}")
    print(index.groupby(["ecd_band", "difficulty"]).size().unstack(fill_value=0).to_string())
    print(f"Quality terciles: {index['quality_tercile'].value_counts().to_dict()}")
    print(f"Expert overlap crops: {int(index['expert_overlap'].sum())}  ->  {out_dir / 'expert'}")
    print(index[index["expert_overlap"]].groupby(["ecd_band", "difficulty"]).size().to_string())


if __name__ == "__main__":
    main()
