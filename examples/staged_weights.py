"""Minimal staged workload. Replace the device callback with your model upload."""

import argparse
import os

import task_staging as job


def prepare(filename):
    with job.stage_file(filename) as weights:
        job.snapshot_ready()
        # Finish any CPU packing here, before publishing the final buffers.
        job.ready_and_wait({"buffers": {"weights": weights}})


def run(device):
    entry = job.manifest()["buffers"]["weights"]
    with job.attach(entry) as weights:
        # Pass this buffer directly to your runtime and wait for upload completion.
        # The demo only inspects the first bytes and does not initialize hardware.
        print(f"device={device} bytes={len(weights)} prefix={weights[:8].hex()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("prepare").add_argument("file")
    sub.add_parser("run").add_argument("--device", default=os.environ.get("TASK_DEVICE"))
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.file)
    else:
        run(args.device)
