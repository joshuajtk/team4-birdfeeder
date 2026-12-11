#!/usr/bin/env python3
"""
Pick a "bird" training set from ANY Kaggle bird image dataset (zip or folder),
e.g. "BIRDS 525 SPECIES"
(https://www.kaggle.com/datasets/gpiosenka/100-bird-species, licence CC0).

You do NOT need to unzip the 2 GB download - the script reads the zip directly.

    python prepare_birds.py archive.zip              # 300 images -> bird_kaggle/
    python prepare_birds.py archive.zip --count 400
    python prepare_birds.py path/to/unzipped/folder  # also works

Garden / feeder birds seen in Europe are preferred (up to 15 images each);
the rest is filled with random species, so the model learns "bird" in general.
Then upload the folder bird_kaggle/ to Edge Impulse with the label: bird
"""

import argparse
import os
import random
import re
import zipfile

# species folder names as used in the Kaggle dataset (upper case); missing ones are skipped
PREFERRED = [
    "HOUSE SPARROW", "EUROPEAN GOLDFINCH", "EURASIAN BULLFINCH", "EURASIAN MAGPIE",
    "EUROPEAN TURTLE DOVE", "COMMON STARLING", "EURASIAN GOLDEN ORIOLE", "BLUE TIT",
    "GREAT TIT", "COAL TIT", "ROBIN", "EUROPEAN ROBIN", "CHAFFINCH", "COMMON CHAFFINCH",
    "GREENFINCH", "EUROPEAN GREENFINCH", "BLACKBIRD", "EURASIAN BLACKBIRD", "NUTHATCH",
    "EURASIAN NUTHATCH", "GREAT SPOTTED WOODPECKER", "HAWFINCH", "SISKIN", "EURASIAN SISKIN",
    "DUNNOCK", "WREN", "EURASIAN WREN", "JAY", "EURASIAN JAY", "BRAMBLING",
]
PER_PREFERRED = 15
PER_RANDOM = 3


def list_images(source):
    """Returns {species: [image path inside zip/folder]} for the train split."""
    by_species = {}
    if zipfile.is_zipfile(source):
        names = zipfile.ZipFile(source).namelist()
    else:
        names = [os.path.relpath(os.path.join(root, f), source).replace(os.sep, "/")
                 for root, _, files in os.walk(source) for f in files]
    images = [n for n in names if n.lower().endswith((".jpg", ".jpeg", ".png"))]
    # if the dataset has a train split, only use that (keeps test images out)
    train = [n for n in images if any("train" in p.lower() for p in n.split("/")[:-1])]
    for name in (train or images):
        parts = name.split("/")
        # "118.House_Sparrow" -> "HOUSE SPARROW"
        species = re.sub(r"^\d+\.", "", parts[-2]).replace("_", " ").upper() if len(parts) >= 2 else "BIRD"
        by_species.setdefault(species, []).append(name)
    return by_species


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("source", help="Kaggle zip file, or the unzipped folder")
    p.add_argument("--count", type=int, default=300, help="number of bird images (default 300)")
    p.add_argument("--out", default="bird_kaggle", help="output folder (default bird_kaggle)")
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()

    random.seed(args.seed)
    if not os.path.exists(args.source):
        raise SystemExit(f"File or folder not found: {args.source}")
    by_species = list_images(args.source)
    if not by_species:
        raise SystemExit("No .jpg/.png images found in this zip or folder.")
    print(f"Found {sum(map(len, by_species.values()))} images in {len(by_species)} folders.")

    chosen = []
    found_pref = [s for s in PREFERRED if s in by_species]
    print(f"European garden birds found: {', '.join(found_pref) or 'none'}")
    for s in found_pref:
        chosen += random.sample(by_species[s], min(PER_PREFERRED, len(by_species[s])))

    others = [s for s in by_species if s not in found_pref]
    random.shuffle(others)
    for s in others:
        if len(chosen) >= args.count:
            break
        chosen += random.sample(by_species[s], min(PER_RANDOM, len(by_species[s])))
    if len(chosen) < args.count:  # few folders (or none): top up with any remaining images
        rest = [n for imgs in by_species.values() for n in imgs if n not in set(chosen)]
        chosen += random.sample(rest, min(args.count - len(chosen), len(rest)))
    chosen = chosen[:args.count]

    os.makedirs(args.out, exist_ok=True)
    zf = zipfile.ZipFile(args.source) if zipfile.is_zipfile(args.source) else None
    for i, name in enumerate(chosen, 1):
        species = re.sub(r"[^a-z0-9]+", "_", name.split("/")[-2].lower()).strip("_")
        ext = os.path.splitext(name)[1].lower()
        target = os.path.join(args.out, f"bird_{species}_{i:04d}{ext}")
        data = zf.read(name) if zf else open(os.path.join(args.source, name), "rb").read()
        with open(target, "wb") as f:
            f.write(data)
    n_species = len({n.split("/")[-2] for n in chosen})
    print(f"Saved {len(chosen)} images from {n_species} species to {args.out}/")
    print("Next: Edge Impulse > Data acquisition > Upload data > select this folder, label: bird")


if __name__ == "__main__":
    main()
