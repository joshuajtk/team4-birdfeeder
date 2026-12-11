#!/usr/bin/env python3
"""
Bird feeding station - Lab 1
============================

What it does
  * Reads the climate sensors (BME680 or SHT31: temperature, humidity) every 30 s.
    If one sensor fails, the error is stored and the station keeps running.
  * Watches the camera. Only when MOTION is detected (motion gate) does it ask
    the classifier "bird or no_bird?".
  * The classifier is either the REAL Edge Impulse model (--model modelfile.eim)
    or a SIMULATED one with the same interface (default, for testing).
  * Everything (visits, climate, motion checks) goes into data/station.db.
    Check it with:  python3 report.py

How to run
  python3 station.py                         # on the Pi: real camera + sensors
  python3 station.py --sim                   # no hardware: fake camera + sensors
  python3 station.py --sim --duration 60     # simulation, stop after 60 s
  python3 station.py --model modelfile.eim  # REAL Edge Impulse model (bird / no_bird)
  python3 station.py --capture-no-bird 150   # job D: save 150 empty-feeder photos
  python3 station.py --capture-bird 100      # bird photos from our own camera

State table (job E documents it, job C writes tests from it)
  | State         | Event / condition                  | Next state    | Action                         |
  |---------------|------------------------------------|---------------|--------------------------------|
  | IDLE          | no motion                          | IDLE          | nothing (classifier not called)|
  | IDLE          | motion                             | CHECKING      | grab frame                     |
  | CHECKING      | classifier: bird, conf >= 0.6      | BIRD_PRESENT  | start visit, save photo        |
  | CHECKING      | classifier: no_bird (or conf < 0.6)| IDLE          | log "motion but no bird"       |
  | BIRD_PRESENT  | bird seen again (re-check every 2s)| BIRD_PRESENT  | update last_seen               |
  | BIRD_PRESENT  | no bird for 10 s                   | IDLE          | end visit, write visit to DB   |
"""

import argparse
import logging
import os
import random
import sqlite3
import time
from datetime import datetime
from enum import Enum

import numpy as np

# ---------------------------------------------------------------- settings
DB_PATH = "data/station.db"
IMAGE_DIR = "data/images"
NO_BIRD_DIR = "data/no_bird"
BIRD_CAM_DIR = "data/bird_cam"

I2C_BUS = 1
# name: (sensor type, I2C address)
#   SHT31 : ADDR pin low = 0x44, high = 0x45
#   BME680: SDO pin to GND = 0x76, SDO to 3.3V = 0x77
SENSORS = {
    "bme680_a": ("bme680", 0x76),
    # "bme680_b": ("bme680", 0x77),   # second BME680 (SDO -> 3.3V)
    # "sht31_a": ("sht31", 0x44),     # if you get SHT31 sensors
    # "sht31_b": ("sht31", 0x45),
}

CLIMATE_INTERVAL_S = 30     # read sensors every 30 s
FRAME_INTERVAL_S = 0.5      # look at the camera twice per second
MOTION_PIXEL_DIFF = 25      # a pixel must change by this much (0-255) to count
MOTION_AREA = 0.02          # 2 % of pixels must change -> "motion"
BIRD_THRESHOLD = 0.6        # classifier confidence needed to say "bird"
RECHECK_S = 2               # while a bird is there, re-check every 2 s
VISIT_TIMEOUT_S = 10        # visit ends after 10 s without a bird

log = logging.getLogger("station")


def now_str():
    return datetime.now().isoformat(timespec="seconds")


# ================================================================ database
def open_db(path=DB_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS visits (
            id INTEGER PRIMARY KEY,
            start_time TEXT, end_time TEXT, duration_s REAL,
            label TEXT, confidence REAL, image_path TEXT);
        CREATE TABLE IF NOT EXISTS climate (
            id INTEGER PRIMARY KEY,
            time TEXT, sensor TEXT,
            temperature_c REAL, humidity_pct REAL, pressure_hpa REAL,
            ok INTEGER, error TEXT);
        CREATE TABLE IF NOT EXISTS motion_events (
            id INTEGER PRIMARY KEY,
            time TEXT, result TEXT, confidence REAL);
    """)
    try:  # older databases were created without the pressure column
        db.execute("ALTER TABLE climate ADD COLUMN pressure_hpa REAL")
    except sqlite3.OperationalError:
        pass
    db.commit()
    return db


# ================================================================ sensors
class SHT31:
    """Reads one SHT31 over I2C (single-shot, high repeatability)."""

    def __init__(self, address, bus=I2C_BUS):
        from smbus2 import SMBus, i2c_msg
        self._i2c_msg = i2c_msg
        self.address = address
        self.bus = SMBus(bus)

    @staticmethod
    def _crc_ok(two_bytes, crc):
        value = 0xFF
        for byte in two_bytes:
            value ^= byte
            for _ in range(8):
                value = ((value << 1) ^ 0x31) if value & 0x80 else (value << 1)
                value &= 0xFF
        return value == crc

    def read(self):
        """Returns (temperature_c, humidity_pct). Raises an exception on failure."""
        self.bus.write_i2c_block_data(self.address, 0x24, [0x00])  # start measurement
        time.sleep(0.02)
        msg = self._i2c_msg.read(self.address, 6)
        self.bus.i2c_rdwr(msg)
        d = list(msg)
        if not (self._crc_ok(d[0:2], d[2]) and self._crc_ok(d[3:5], d[5])):
            raise IOError("CRC check failed")
        temp = -45 + 175 * ((d[0] << 8) | d[1]) / 65535
        hum = 100 * ((d[3] << 8) | d[4]) / 65535
        return round(temp, 2), round(hum, 2), None   # SHT31 has no pressure


class BME680:
    """Reads one BME680 (temperature, humidity, pressure) with the Pimoroni 'bme680' library."""

    def __init__(self, address, bus=I2C_BUS):
        import bme680
        from smbus2 import SMBus
        self.sensor = bme680.BME680(address, SMBus(bus))
        self.sensor.set_humidity_oversample(bme680.OS_2X)
        self.sensor.set_pressure_oversample(bme680.OS_4X)
        self.sensor.set_temperature_oversample(bme680.OS_8X)
        self.sensor.set_filter(bme680.FILTER_SIZE_3)
        self.sensor.set_gas_status(bme680.DISABLE_GAS_MEAS)  # gas heater not needed

    def read(self):
        """Returns (temperature_c, humidity_pct, pressure_hpa). Raises an exception on failure."""
        for _ in range(10):
            if self.sensor.get_sensor_data():
                d = self.sensor.data
                return round(d.temperature, 2), round(d.humidity, 2), round(d.pressure, 1)
            time.sleep(0.1)
        raise IOError("BME680 gave no data")


class FakeSensor:
    """For --sim: plausible values, and sometimes a failure (to test error handling)."""

    def __init__(self, address):
        self.address = address

    def read(self):
        if random.random() < 0.1:
            raise IOError("simulated sensor failure")
        return (round(random.uniform(-2, 6), 2), round(random.uniform(60, 90), 2),
                round(random.uniform(950, 970), 1))


SENSOR_TYPES = {"sht31": SHT31, "bme680": BME680}


def read_climate(db, sensors):
    """Read every sensor. A failing sensor is logged; the others still run."""
    for name, sensor in sensors.items():
        t = now_str()
        try:
            temp, hum, pres = sensor.read()
            db.execute("INSERT INTO climate (time, sensor, temperature_c, humidity_pct,"
                       " pressure_hpa, ok, error) VALUES (?, ?, ?, ?, ?, 1, NULL)",
                       (t, name, temp, hum, pres))
            extra = f"  {pres:.1f} hPa" if pres is not None else ""
            log.info("CLIMATE %s: %.1f °C  %.1f %%%s", name, temp, hum, extra)
        except Exception as e:  # noqa: BLE001 - any sensor problem must not stop the station
            db.execute("INSERT INTO climate (time, sensor, temperature_c, humidity_pct,"
                       " pressure_hpa, ok, error) VALUES (?, ?, NULL, NULL, NULL, 0, ?)",
                       (t, name, str(e)))
            log.warning("CLIMATE %s FAILED: %s (station keeps running)", name, e)
    db.commit()


# ================================================================ camera
class PiCamera:
    def __init__(self, size=(640, 480)):
        from picamera2 import Picamera2
        self.cam = Picamera2()
        self.cam.configure(self.cam.create_preview_configuration(
            main={"size": size, "format": "RGB888"}))
        self.cam.start()
        time.sleep(2)  # let exposure settle

    def capture(self):
        # picamera2 "RGB888" arrays are really BGR -> flip to RGB
        return self.cam.capture_array()[:, :, ::-1].copy()


class FakeCamera:
    """For --sim: grey feeder, and every ~25 s a dark 'bird' that sits for ~8 s."""

    def __init__(self, size=(640, 480)):
        self.w, self.h = size
        self.background = np.full((self.h, self.w, 3), 140, dtype=np.uint8)
        self.start = time.time()

    def capture(self):
        frame = self.background.copy()
        noise = np.random.randint(-5, 6, frame.shape)
        frame = np.clip(frame.astype(int) + noise, 0, 255).astype(np.uint8)
        t = (time.time() - self.start) % 25
        if 5 < t < 13:  # bird is "there", moving a bit
            x = 200 + int(t * 10)
            frame[200:300, x:x + 120] = 40
        return frame


def save_image(frame, folder, prefix):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{prefix}_{datetime.now():%Y%m%d_%H%M%S_%f}.jpg")
    try:
        from PIL import Image
        Image.fromarray(frame).save(path, quality=90)
    except ImportError:
        np.save(path.replace(".jpg", ".npy"), frame)
        path = path.replace(".jpg", ".npy")
    return path


# ================================================================ motion gate
def to_gray(frame):
    return frame.mean(axis=2).astype(np.int16)


def detect_motion(prev_gray, gray):
    """Returns (motion: bool, changed_fraction: float)."""
    if prev_gray is None:
        return False, 0.0
    changed = np.abs(gray - prev_gray) > MOTION_PIXEL_DIFF
    fraction = float(changed.mean())
    return fraction >= MOTION_AREA, fraction


# ================================================================ classifier
def image_to_features(frame, size=96):
    """Edge Impulse image models expect a flat list of 0xRRGGBB ints."""
    h, w, _ = frame.shape
    small = frame[::max(1, h // size), ::max(1, w // size)][:size, :size].astype(np.uint32)
    packed = (small[:, :, 0] << 16) | (small[:, :, 1] << 8) | small[:, :, 2]
    return packed.flatten().tolist()


class SimulatedClassifier:
    """
    Same interface as edge_impulse_linux.image.ImageImpulseRunner:
        runner.init()            -> model info
        runner.classify(features)-> {"result": {"classification": {"bird": p, "no_bird": p}}}
    To use the real model later:
        from edge_impulse_linux.image import ImageImpulseRunner
        runner = ImageImpulseRunner("model.eim"); runner.init()
    """

    def init(self):
        return {"project": {"name": "bird-station (simulated)"},
                "model_parameters": {"labels": ["bird", "no_bird"]}}

    def classify(self, features):
        bird = random.uniform(0.55, 0.97) if random.random() < 0.75 else random.uniform(0.05, 0.45)
        return {"result": {"classification": {"bird": round(bird, 3),
                                              "no_bird": round(1 - bird, 3)}}}


class EdgeImpulseClassifier:
    """
    The REAL model, trained in Edge Impulse (project bird-station) and downloaded to the Pi as
    a .eim file. Labels in Edge Impulse must be exactly: bird, no_bird
    Needs on the Pi:  pip install edge_impulse_linux --break-system-packages
                      sudo apt install -y python3-opencv
    """

    def __init__(self, model_path):
        from edge_impulse_linux.image import ImageImpulseRunner
        self.runner = ImageImpulseRunner(os.path.abspath(model_path))

    def init(self):
        info = self.runner.init()
        labels = info["model_parameters"]["labels"]
        if set(labels) != {"bird", "no_bird"}:
            log.warning("Model labels are %s - expected exactly ['bird', 'no_bird']", labels)
        return info

    def get_features_from_image(self, frame):
        # Edge Impulse resizes/crops the RGB frame exactly like in the Studio
        features, _cropped = self.runner.get_features_from_image(frame)
        return features

    def classify(self, features):
        return self.runner.classify(features)

    def stop(self):
        self.runner.stop()


def classify_frame(runner, frame):
    """Returns (label, confidence) - the class with the highest score."""
    if hasattr(runner, "get_features_from_image"):
        features = runner.get_features_from_image(frame)   # real Edge Impulse model
    else:
        features = image_to_features(frame)                 # simulated model
    scores = runner.classify(features)["result"]["classification"]
    label = max(scores, key=scores.get)
    return label, scores[label]


# ================================================================ state machine
class State(Enum):
    IDLE = "IDLE"
    CHECKING = "CHECKING"
    BIRD_PRESENT = "BIRD_PRESENT"


class StationStateMachine:
    """No hardware inside -> easy to test. classify is a function returning (label, conf)."""

    def __init__(self):
        self.state = State.IDLE
        self.visit = None

    def is_bird(self, label, conf):
        return label == "bird" and conf >= BIRD_THRESHOLD

    def step(self, now, motion, classify):
        """Returns an event tuple (name, data) or None."""
        if self.state == State.IDLE:
            if not motion:
                return None                      # motion gate: classifier NOT called
            self.state = State.CHECKING

        if self.state == State.CHECKING:
            label, conf = classify()
            if self.is_bird(label, conf):
                self.state = State.BIRD_PRESENT
                self.visit = {"start": now, "last_seen": now, "last_check": now,
                              "confidence": conf}
                return ("visit_start", {"label": label, "confidence": conf})
            self.state = State.IDLE
            return ("no_bird", {"label": label, "confidence": conf})

        if self.state == State.BIRD_PRESENT:
            if now - self.visit["last_check"] >= RECHECK_S:
                self.visit["last_check"] = now
                label, conf = classify()
                if self.is_bird(label, conf):
                    self.visit["last_seen"] = now
                    self.visit["confidence"] = max(self.visit["confidence"], conf)
            if now - self.visit["last_seen"] >= VISIT_TIMEOUT_S:
                finished = self.visit
                self.visit = None
                self.state = State.IDLE
                return ("visit_end", finished)
        return None


def save_visit(db, visit, image_path):
    start = datetime.fromtimestamp(visit["start"])
    end = datetime.fromtimestamp(visit["last_seen"])
    duration = round(visit["last_seen"] - visit["start"], 1)
    db.execute("INSERT INTO visits (start_time, end_time, duration_s, label, confidence, image_path)"
               " VALUES (?, ?, ?, 'bird', ?, ?)",
               (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"),
                duration, round(visit["confidence"], 3), image_path))
    db.commit()
    log.info("VISIT saved: %s -> %s (%.1f s, conf %.2f)",
             start.strftime("%H:%M:%S"), end.strftime("%H:%M:%S"), duration, visit["confidence"])


# ================================================================ main modes
def run_station(sim, duration=None, model_path=None):
    db = open_db()
    camera = FakeCamera() if sim else PiCamera()
    sensors = {}
    for name, (kind, addr) in SENSORS.items():
        try:
            sensors[name] = FakeSensor(addr) if sim else SENSOR_TYPES[kind](addr)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not open %s at 0x%02x: %s", name, addr, e)

    runner = EdgeImpulseClassifier(model_path) if model_path else SimulatedClassifier()
    info = runner.init()
    log.info("Model: %s  labels: %s", info["project"]["name"],
             info["model_parameters"]["labels"])

    sm = StationStateMachine()
    prev_gray = None
    last_climate = 0.0
    visit_image = None
    t_start = time.time()
    log.info("Station running. Ctrl+C to stop.")

    try:
        while duration is None or time.time() - t_start < duration:
            now = time.time()

            if now - last_climate >= CLIMATE_INTERVAL_S:
                read_climate(db, sensors)
                last_climate = now

            try:
                frame = camera.capture()
            except Exception as e:  # noqa: BLE001
                log.warning("Camera error: %s", e)
                time.sleep(1)
                continue

            gray = to_gray(frame)
            motion, fraction = detect_motion(prev_gray, gray)
            prev_gray = gray

            event = sm.step(now, motion, lambda: classify_frame(runner, frame))

            if event:
                name, data = event
                if name in ("visit_start", "no_bird"):
                    # store the DECISION (bird / no_bird), not the raw top label:
                    # "bird 0.58" is below BIRD_THRESHOLD, so it counts as no_bird
                    result = "bird" if name == "visit_start" else "no_bird"
                    db.execute("INSERT INTO motion_events (time, result, confidence) VALUES (?, ?, ?)",
                               (now_str(), result, data["confidence"]))
                    db.commit()
                if name == "visit_start":
                    visit_image = save_image(frame, IMAGE_DIR, "bird")
                    log.info("MOTION (%.1f%%) -> BIRD (%.2f)  photo: %s",
                             fraction * 100, data["confidence"], visit_image)
                elif name == "no_bird":
                    log.info("MOTION (%.1f%%) -> no bird (%s %.2f)",
                             fraction * 100, data["label"], data["confidence"])
                elif name == "visit_end":
                    save_visit(db, data, visit_image)
                    visit_image = None

            time.sleep(FRAME_INTERVAL_S)
    except KeyboardInterrupt:
        log.info("Stopping...")
    finally:
        if sm.visit:  # don't lose a visit that is still going on
            save_visit(db, sm.visit, visit_image)
        if hasattr(runner, "stop"):
            runner.stop()
        db.close()


def capture_photos(label, count, sim):
    """
    Training photos from OUR camera, for Edge Impulse.
      no_bird: point the camera at the EMPTY feeder (job D). Change light / angle between runs.
      bird:    hold bird pictures (phone screen, printout, toy bird) in front of the camera,
               so the model also learns birds as OUR camera sees them.
    """
    folder = NO_BIRD_DIR if label == "no_bird" else BIRD_CAM_DIR
    camera = FakeCamera() if sim else PiCamera()
    for i in range(1, count + 1):
        path = save_image(camera.capture(), folder, label)
        print(f"[{i}/{count}] {path}")
        time.sleep(1)
    print(f"\nSaved {count} photos in {folder}/. Upload them to Edge Impulse with label '{label}'.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Bird feeding station")
    p.add_argument("--sim", action="store_true", help="no hardware: fake camera and sensors")
    p.add_argument("--duration", type=float, help="stop after N seconds")
    p.add_argument("--model", metavar="FILE.eim", help="real Edge Impulse model (default: simulated)")
    p.add_argument("--capture-no-bird", type=int, metavar="N", help="save N no_bird photos")
    p.add_argument("--capture-bird", type=int, metavar="N", help="save N bird photos (own camera)")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    if args.capture_no_bird:
        capture_photos("no_bird", args.capture_no_bird, args.sim)
    elif args.capture_bird:
        capture_photos("bird", args.capture_bird, args.sim)
    else:
        run_station(args.sim, args.duration, args.model)
