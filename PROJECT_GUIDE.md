# Bird Feeder Project Guide

## Overview

This project monitors a bird feeder with a Raspberry Pi camera and climate
sensors. It checks for motion before classifying a frame as `bird` or
`no_bird`, records visits and sensor readings in SQLite, and provides a local
web dashboard.

The station can also run in simulation mode without camera or sensor hardware.
Simulation is useful for trying the state machine and dashboard; it does not
train or run a real bird-recognition model.

## Project files

- `station.py` runs the station, captures images, and stores readings.
- `web.py` serves the dashboard on port 8000.
- `report.py` prints a summary from the station database.
- `prepare_birds.py` selects training images from a Kaggle archive or folder.
- `bird_kaggle/` contains 300 sample bird images for the positive class.
- `no_bird/` contains 300 sample empty-feeder images for the negative class.

The bird images were selected from the Kaggle 100 Bird Species dataset
referenced by `prepare_birds.py`. Check the original dataset listing for its
current license and attribution requirements before redistributing the images.

## Requirements

- Python 3
- NumPy (required by `station.py`)
- Raspberry Pi camera and the `picamera2` system package for real camera use
- `smbus2` and the `bme680` Python package for the configured BME680 sensor
- Pillow is optional; without it, captured frames are saved as NumPy arrays

For real Edge Impulse inference, also provide an Edge Impulse `.eim` model and
install `edge_impulse_linux` and the system OpenCV package as described in
`station.py`.

The dashboard and report use only the Python standard library.

## Run a simulation

From the project directory:

```sh
python3 -m pip install numpy
python3 station.py --sim --duration 60
python3 report.py
python3 web.py
```

Open `http://localhost:8000` to view the dashboard. The station and dashboard
can run in separate terminals; the dashboard refreshes its data periodically.

## Run on a Raspberry Pi

Install the requirements for the hardware you have, then start the station:

```sh
python3 station.py
```

To run a real Edge Impulse model:

```sh
python3 station.py --model path/to/model.eim
```

In another terminal, start the dashboard:

```sh
python3 web.py
```

Open `http://<pi-address>:8000` from a device on the same network. Confirm
that the model's labels are `bird` and `no_bird`.

## Prepare training images

`prepare_birds.py` accepts a Kaggle dataset zip file or an extracted directory:

```sh
python3 prepare_birds.py path/to/dataset.zip
python3 prepare_birds.py path/to/dataset.zip --count 400 --out bird_kaggle
```

The script writes selected images to `bird_kaggle/`. Upload the images to Edge
Impulse with the `bird` label. Use empty-feeder images for the `no_bird` label.

## Capturing images

Capture images using the Raspberry Pi camera:

```sh
python3 station.py --capture-no-bird 150
python3 station.py --capture-bird 100
```

The first command saves empty-feeder captures under `data/no_bird/`; the
second saves bird captures under `data/bird_cam/`. Use `--sim` to exercise the
capture flow without a camera.

## Runtime data and reports

The station creates `data/station.db` for visits, climate readings, and motion
checks. Visit images and additional captures are also stored under `data/`.
These generated runtime files are ignored by Git so that local databases and
photos are not accidentally published.

Print a summary from the default database, or specify another database path:

```sh
python3 report.py
python3 report.py path/to/station.db
```
