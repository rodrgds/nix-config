import argparse
import ctypes
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Check Wine TLS support in the launcher runtime.")
    parser.add_argument("rootfs", type=Path)
    args = parser.parse_args()

    candidates = [args.rootfs / directory / "libgnutls.so.30"
                  for directory in ("usr/lib64", "usr/lib")]
    library = next((path for path in candidates if path.exists()), None)
    if library is None:
        raise SystemExit("GnuTLS is missing from the launcher runtime")
    gnutls = ctypes.CDLL(str(library))
    gnutls.gnutls_global_init.restype = ctypes.c_int
    gnutls.gnutls_global_deinit.restype = None
    result = gnutls.gnutls_global_init()
    if result != 0:
        raise SystemExit(f"GnuTLS initialization failed with error {result}")
    gnutls.gnutls_global_deinit()


if __name__ == "__main__":
    main()
