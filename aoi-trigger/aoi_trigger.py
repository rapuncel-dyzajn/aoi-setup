
#!/usr/bin/env python3

import logging
import signal
import threading
import requests
import subprocess
import psutil
import os

from gpiozero import Button
from datetime import datetime
from pathlib import Path

GPIO_BUTTON = 17
BOUNCE_TIME = None
API_URL = "http://localhost:8000"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

logger = logging.getLogger("aoi-trigger")

capture_lock = threading.Lock()
shutdown_event = threading.Event()

def find_sd_mount():
    mount_roots = [
        Path("/media"),
        Path("/run/media"),
        Path("/mnt"),
    ]

    for partition in psutil.disk_partitions(all=False):
        mountpoint = Path(partition.mountpoint)

        if not any(
            mountpoint == root or root in mountpoint.parents
            for root in mount_roots
        ):
            continue

        if not os.path.ismount(mountpoint):
            continue

        if not os.access(mountpoint, os.W_OK):
            logger.warning("USB Storage is not writable: %s", mountpoint)
            continue

        logger.info(
            "USB Storage detected: device=%s mountpoint=%s filesystem=%s",
            partition.device,
            mountpoint,
            partition.fstype
        )

        return mountpoint

    logger.info("USB Storage not found")
    return None

def sync_file(path):
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

        logger.info("Data flushed to storage: %s", path)
        return True

    except OSError:
        logger.exception("Failed to sync file: %s", path)
        return False

def get_brightness(default):
    try:
        response = requests.get(
            API_URL + "/api/brightness",
            timeout=5
        )
        response.raise_for_status()

        data = response.json()
        brightness = data["brightness"]

        logger.info("Current brightness: %d", brightness)
        return brightness

    except requests.RequestException as e:
        logger.error("Failed to get brightness: %s", e)

    except (ValueError, KeyError, TypeError) as e:
        logger.error("Invalid brightness response: %s", e)

    return default

def set_brightness(value):
    try:
        response = requests.post(
            API_URL + "/api/brightness",
            json={"brightness": value},
            timeout=10
        )

        response.raise_for_status()

        logger.info("Brightness set to %d", value)
        return True
    except requests.RequestException as e:
        logger.error("Failed to set brightness %d: %s", value, e)
        return False

def capture_image():
    sd_mount = find_sd_mount()

    shots_dir = Path("shots")
    if sd_mount is not None:
        shots_dir = sd_mount / "shots"

    shots_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    image_path = shots_dir / f"img_{timestamp}.png"

    command = [
        "rpicam-still",
        "-n",
        "--mode", "4608:2592",
        "--denoise", "off",
        "--sharpness", "0",
        "--encoding", "png",
        "-o", str(image_path)
    ]

    try:
        subprocess.run(
            command,
            check=True,
            timeout=60
        )

        if not sync_file(image_path):
            return False

        logger.info("Image saved: %s", image_path)
        return True

    except subprocess.CalledProcessError as e:
        logger.error("Camera command failed: %s", e)
    except subprocess.TimeoutExpired:
        logger.error("Camera capture timed out")

    return False

def capture_shot():
    logger.info("capture_shot started")

    current_brightness = get_brightness(16)

    try:
        set_brightness(100)
        capture_image()
    finally:
        set_brightness(current_brightness)
        logger.info("capture_shot finished")

def capture_worker():
    try:
        capture_shot()
    except Exception:
        logger.exception("Error during capture_shot")
    finally:
        capture_lock.release()
        logger.info("Trigger is ready")


def button_pressed():
    logger.info("Button pressed event detected")

    if shutdown_event.is_set():
        return

    if not capture_lock.acquire(blocking=False):
        logger.info("Button press ignored: capture is running")
        return

    logger.info("Button pressed: starting capture")

    try:
        worker = threading.Thread(
            target=capture_worker,
            name="capture-worker",
            daemon=False,
        )
        worker.start()
    except Exception:
        capture_lock.release()
        logger.exception("Failed to start capture worker")

def main():
    logger.info("Starting daemon")

    button = Button(
        GPIO_BUTTON,
        pull_up=True,
        bounce_time=BOUNCE_TIME,
    )

    button.when_pressed = button_pressed
    button.when_released = lambda: logger.info("Button released")

    def shutdown_handler(signum, frame):
        logger.info("Shutdown signal received")
        shutdown_event.set()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)

    logger.info(
        "Waiting for button on GPIO%d",
        GPIO_BUTTON,
    )

    try:
        while not shutdown_event.wait(0.1):
            pass

    finally:
        logger.info("Stopping button monitoring")

        button.when_pressed = None
        button.close()

        logger.info("Waiting for active capture to finish")

        with capture_lock:
            pass

        logger.info("Daemon stopped")

if __name__ == "__main__":
    main()
