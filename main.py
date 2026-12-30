#!/usr/bin/env python3
"""Entrypoint sandbox make.fun: salin PREDICTED.json ke /output/PREDICTED.json.

Perbaikan kecil: validasi JSON sebelum menyalin dan tulis atomik
(tmp + fsync + rename) agar /output tidak pernah berisi berkas setengah jadi.
"""
import json
import os
import shutil


def find_source():
    """Cari PREDICTED.json di lokasi sandbox, cwd, lalu folder skrip ini."""
    candidates = (
        "/bot/PREDICTED.json",
        "PREDICTED.json",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json"),
    )
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def main():
    src = find_source()
    if src is None:
        raise SystemExit("PREDICTED.json tidak ditemukan")
    # Validasi dulu: bind yang rusak harus gagal keras, bukan tersalin diam-diam.
    with open(src, encoding="utf-8") as f:
        payload = json.load(f)
    if not isinstance(payload, dict) or not payload:
        raise SystemExit("PREDICTED.json harus objek JSON tidak kosong")
    os.makedirs("/output", exist_ok=True)
    tmp_path = "/output/PREDICTED.json.tmp"
    shutil.copyfile(src, tmp_path)
    with open(tmp_path, "rb+") as f:
        os.fsync(f.fileno())
    os.replace(tmp_path, "/output/PREDICTED.json")


if __name__ == "__main__":
    main()
