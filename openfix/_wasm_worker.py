"""Private subprocess. Only the pinned interpreter can instantiate a Wasm module."""

import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import wasmtime

ARGV = ("python", "-B", "-S", "-P", "/work/_openfix_driver.py")
MEMORY_BYTES = 128 << 20
OUTPUT_BYTES = 64 << 10
FUEL = 12_000_000_000
WASMTIME = "51.0.0"


def _execute(
    engine: "wasmtime.Engine",
    linker: "wasmtime.Linker",
    module: "wasmtime.Module",
    work: str,
) -> bytes:
    import wasmtime as wasm

    output = bytearray()
    invalid = False

    def stop(data: bytes) -> None:
        nonlocal invalid
        invalid = True
        engine.increment_epoch()

    def capture(data: bytes) -> None:
        if len(output) + len(data) > OUTPUT_BYTES:
            stop(data)
        elif not invalid:
            output.extend(data)

    with wasm.Store(engine) as store:
        store.set_limits(memory_size=MEMORY_BYTES)
        store.set_fuel(FUEL)
        store.set_epoch_deadline(1)
        wasi = wasm.WasiConfig()
        wasi.preopen_dir("lib", "/lib", fs_mutable=False)
        wasi.preopen_dir(work, "/work", fs_mutable=False)
        wasi.env = [("PYTHONHOME", "/")]
        wasi.argv = list(ARGV)
        wasi.stdout_custom = capture
        wasi.stderr_custom = stop
        store.set_wasi(wasi)
        start = linker.instantiate(store, module).exports(store)["_start"]
        if not isinstance(start, wasm.Func):
            raise ValueError("invalid interpreter")
        start(store)
    if invalid or not output.endswith(b"\n") or output.count(b"\n") != 1:
        raise ValueError("invalid response")
    return bytes(output)


def main() -> None:
    from importlib.metadata import version

    import wasmtime as wasm

    if version("wasmtime") != WASMTIME:
        raise ValueError("incorrect Wasmtime version")
    config = wasm.Config()
    config.wasm_exceptions = True
    config.consume_fuel = True
    config.epoch_interruption = True
    with wasm.Engine(config) as engine, wasm.Linker(engine) as linker:
        linker.define_wasi()
        with wasm.Module.from_file(engine, "python.wasm") as module:
            print("ready", flush=True)
            for line in sys.stdin:
                try:
                    data = _execute(engine, linker, module, str(Path(line.strip()).resolve()))
                except (wasm.Trap, wasm.WasmtimeError, ValueError):
                    data = b"error\n"
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
