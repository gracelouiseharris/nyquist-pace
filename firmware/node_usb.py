"""Talk to a streaming IMU node (firmware v2) over USB: status, location tag,
and recovering the last ~26 min from its flash if the phone missed something.

    pip install pyserial
    python node_usb.py info                 # status, battery, location
    python node_usb.py location L-thigh     # set the location tag
    python node_usb.py dump node.csv        # save everything in flash (raw + real units)
    python node_usb.py erase                # wipe logged data (keeps the location)

With two boards plugged in, add --port, e.g.
    python node_usb.py --port /dev/cu.usbmodem101 info
"""
import csv
import glob
import sys
import time

import serial

GYRO_DPS_PER_LSB = 0.070
ACCEL_G_PER_LSB = 0.000488


def open_port(port=None):
    ports = sorted(glob.glob("/dev/cu.usbmodem*"))
    if port is None:
        if not ports:
            sys.exit("No /dev/cu.usbmodem* port. Is the XIAO plugged in over USB?")
        if len(ports) > 1:
            sys.exit(
                "Several boards plugged in - pick one with --port:\n  "
                + "\n  ".join(ports)
            )
        port = ports[0]
    print(f"Using {port}")
    s = serial.Serial(port, 115200, timeout=2)
    time.sleep(1.0)            # let the board notice the connection
    s.reset_input_buffer()
    return s


def read_until(s, marker, timeout=60, echo=True):
    end = time.time() + timeout
    while time.time() < end:
        line = s.readline().decode(errors="replace").strip()
        if line and echo:
            print(line)
        if line == marker:
            return True
    return False


def cmd_info(s):
    s.write(b"i")
    time.sleep(0.5)
    while s.in_waiting:
        print(s.readline().decode(errors="replace").rstrip())


def cmd_erase(s):
    answer = input("Erase all logged data on this node? Type yes: ")
    if answer.strip().lower() != "yes":
        print("Cancelled.")
        return
    s.write(b"E")
    end = time.time() + 120
    while time.time() < end:
        line = s.readline().decode(errors="replace").strip()
        if line:
            print(line)
        if line in ("ERASED", "ERASE FAILED"):
            return
    print("No confirmation received - run 'info' to check.")


def cmd_dump(s, path):
    s.write(b"d")
    if not read_until(s, "BEGIN", timeout=10, echo=False):
        sys.exit("Node did not start the dump.")
    header = s.readline().decode().strip().split(",")
    rows = 0
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header + ["t_s_nominal", "gx_dps", "gy_dps", "gz_dps", "ax_g", "ay_g", "az_g"])
        while True:
            line = s.readline().decode(errors="replace").strip()
            if not line:
                continue
            if line == "END":
                break
            parts = line.split(",")
            if len(parts) != 8:
                continue
            sample = int(parts[1])
            gx, gy, gz, ax, ay, az = (int(p) for p in parts[2:])
            w.writerow(parts + [
                f"{sample / 104.0:.3f}",
                f"{gx * GYRO_DPS_PER_LSB:.2f}", f"{gy * GYRO_DPS_PER_LSB:.2f}",
                f"{gz * GYRO_DPS_PER_LSB:.2f}",
                f"{ax * ACCEL_G_PER_LSB:.4f}", f"{ay * ACCEL_G_PER_LSB:.4f}",
                f"{az * ACCEL_G_PER_LSB:.4f}",
            ])
            rows += 1
            if rows % 20000 == 0:
                print(f"  {rows} samples...")
    print(f"Saved {rows} samples ({rows / 104 / 60:.1f} min of data) to {path}. The node reboots now.")


def cmd_location(s, name):
    s.write(("L" + name + "\n").encode())
    time.sleep(0.8)
    while s.in_waiting:
        print(s.readline().decode(errors="replace").rstrip())


def main():
    args = sys.argv[1:]
    port = None
    if "--port" in args:
        i = args.index("--port")
        if i + 1 >= len(args):
            sys.exit("--port needs a value, e.g. --port /dev/cu.usbmodem101")
        port = args[i + 1]
        del args[i:i + 2]
    if not args or args[0] not in ("info", "erase", "dump", "location"):
        sys.exit(__doc__)
    s = open_port(port)
    try:
        if args[0] == "info":
            cmd_info(s)
        elif args[0] == "location":
            if len(args) < 2:
                sys.exit("usage: node_usb.py location L-thigh")
            cmd_location(s, args[1])
        elif args[0] == "erase":
            cmd_erase(s)
        else:
            path = args[1] if len(args) > 1 else "run.csv"
            cmd_dump(s, path)
    finally:
        s.close()


if __name__ == "__main__":
    main()
