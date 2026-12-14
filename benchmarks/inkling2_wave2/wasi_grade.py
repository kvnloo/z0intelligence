"""Run generated Python in a fresh, fuel-limited WASI store with read-only stdlib."""

import hashlib
import sys
import tempfile
from pathlib import Path

import wasmtime as w


def runner(root):
    binary = (root / "python.wasm").read_bytes()
    if (
        hashlib.sha256(binary).hexdigest()
        != "dd076791fb6d1286a5dfe105852dfb3367e10562de68ca0a618e615625cdf636"
    ):
        raise ValueError("wrong WASI interpreter")
    config = w.Config()
    config.consume_fuel = True
    engine = w.Engine(config)
    module = w.Module(engine, binary)
    linker = w.Linker(engine)
    linker.define_wasi()

    def run(code, *, stdin="", timeout=3):
        with tempfile.TemporaryDirectory() as folder, w.Store(engine) as store:
            data = Path(folder) / "stdin"
            data.write_text(stdin)
            store.set_limits(memory_size=256 << 20)
            store.set_fuel(int(1e9 * min(15, timeout)))
            wasi = w.WasiConfig()
            wasi.argv = ["/python", "-B", "-S", "-c", code]
            wasi.env = [("PYTHONHOME", "/"), ("PYTHONHASHSEED", "0")]
            wasi.preopen_dir(str(root / "lib"), "/lib", fs_mutable=False)
            wasi.stdin_file = str(data)
            out, err = bytearray(), bytearray()

            def sink(buf, chunk):
                buf.extend(chunk[: max(0, 65536 - len(buf))])
                return len(chunk)

            wasi.stdout_custom = lambda chunk: sink(out, chunk)
            wasi.stderr_custom = lambda chunk: sink(err, chunk)
            store.set_wasi(wasi)
            rc = 0
            try:
                linker.instantiate(store, module).exports(store)["_start"](store)
            except w.ExitTrap as e:
                rc = e.code
            except w.Trap as e:
                return 1, "", str(e)[-200:], "fuel" in str(e)
            return rc, out.decode(errors="replace"), err.decode(errors="replace"), False

    return run


if __name__ == "__main__":
    run = runner(Path(sys.argv[1]))
    print(run("import json,sys;print(json.loads(sys.stdin.read())+1)", stdin="42"))
    print(run('import os;print(os.listdir("/Users"))'))
    print(run("while True: pass", timeout=1))
