# DAQForge

DAQForge is a modular, object-oriented Python framework for data acquisition.

## Open in VS Code

DAQForge uses a Debian Linux dev container. You can open it from Windows, macOS, or Linux with VS Code, the **Dev Containers** extension, and Docker configured to run Linux containers.

- **Windows:** Use Docker Desktop in Linux containers mode. If your checkout is inside WSL 2, enable Docker Desktop integration for that distribution and open the folder in VS Code from WSL.
- **macOS:** Use Docker Desktop for your Mac's architecture. (OrbStack works great too)
- **Linux:** Install and start Docker Engine for your distribution and make sure your user can run Docker commands.

See the [VS Code Dev Containers setup guide](https://code.visualstudio.com/docs/devcontainers/containers#system-requirements) for host requirements.

1. Start Docker and open the repository folder in VS Code.
2. Run **Dev Containers: Reopen in Container** from the Command Palette.
3. The first launch creates a virtual environment at `/opt/daqforge-venv` with `python -m venv` and installs DAQForge in editable mode with its development dependencies. VS Code installs Python, Pylance, and Python Debugger in the container and selects the volume-backed interpreter.

The repository is bind-mounted from your host. The virtual environment lives in a dedicated `daqforge-venv-…` Docker volume for this checkout and survives a container rebuild.

## Develop inside the container

Run these commands from the VS Code terminal. Re-run the install command after changing dependencies.

```sh
python -m pip install -e '.[dev]'
python -m pytest
python -m ruff check .
python -m mypy
python -m build
```

The build writes a wheel and source distribution to `dist/`. To debug the smoke test, use **Debug Test** in VS Code’s Testing view.

## Record from the simulator

Save this as `capture.toml`.

```toml
schema_version = 1

[device]
driver = "simulated"

[acquisition]
scan_rate_hz = 100
channels = [
  { id = "ai0", name = "counter", range = "bip10v" },
]

[run]
duration_s = 0.25
output_dir = "data"
label = "simulator"
```

```sh
daqforge check capture.toml
daqforge record capture.toml
daqforge info PATH_PRINTED_BY_RECORD
daqforge export-csv PATH_PRINTED_BY_RECORD --out capture.csv
```

The simulator generates counter values starting at zero. This configuration captures
25 scans and saves them in a timestamped directory under `data` next to the config.
The simulator supports channels `ai0` through `ai7` and ranges `bip10v`, `bip5v`,
`uni10v`, and `uni5v`.
Use `--duration` or `--label` on `record` to override the TOML values.
Omit `duration_s` to run until Ctrl+C. The simulator generates scans as fast as it can.

## Probe the USB-1808X

Run the probe on Windows, on macOS, or in the dev container on Linux, with the
USB-1808X connected. Windows uses `mcculw`; macOS and Linux use `uldaq`.

### Windows setup

Install the MCC Universal Library for Windows, close DAQami and InstaCal,
then install the Python binding. [MCC Python API](https://github.com/mccdaq/mcculw)

```powershell
python -m pip install mcculw
```

### macOS setup

Use Xcode Command Line Tools and Homebrew for your Mac's architecture. Build
`libuldaq` with Homebrew's libusb, then install `uldaq` into your native Python
environment. [MCC library build instructions](https://github.com/mccdaq/uldaq#build-instructions) · [Homebrew libusb](https://formulae.brew.sh/formula/libusb)

```sh
brew install libusb
(
  set -e
  cd "$(mktemp -d)"
  curl -fLO https://github.com/mccdaq/uldaq/releases/download/v1.2.2/libuldaq-1.2.2.tar.bz2
  tar -xjf libuldaq-1.2.2.tar.bz2
  cd libuldaq-1.2.2
  libusb_prefix="$(brew --prefix libusb)"
  ./configure --disable-examples CPPFLAGS="-I$libusb_prefix/include" LDFLAGS="-L$libusb_prefix/lib"
  make
  sudo make install
)
python -m pip install uldaq
```

### Linux and the dev container (macOS with OrbStack)

The dev container image builds `libuldaq` and installs `uldaq` through the
`mcc` extra, so there is nothing to install by hand. The container needs the
USB device passed through. OrbStack is the only macOS engine verified for this.

1. Plug in the USB-1808X, then on the Mac run `orb usb list` and
   `orb usb attach ID`. The device leaves macOS until you run `orb usb detach ID`.
2. Open the repository in the dev container (rebuild it after pulling this change).
3. In the container, check `lsusb` shows the device, then run the probe as below.

If the probe reports a permission error, the device node is not writable by the
`vscode` user. Run `docker exec -u root CONTAINER_ID chmod -R a+rw /dev/bus/usb`
from a Mac terminal. A re-attach resets this. Whether the passthrough sustains
200 kS/s is unverified, so compare traces from the container and from native macOS.
On a plain Linux host, build `libuldaq` as in the macOS steps without Homebrew
(install `libusb-1.0-0-dev` first) and run `pip install -e ".[mcc]"`.

### Run the probe

Run these commands from the repository root on any platform.

```text
python lab/usb1808x_probe.py list
python lab/usb1808x_probe.py scan --serial SERIAL --rate-hz 1000 --duration-s 15 --out usb1808x-1ks.jsonl
```

Use the serial printed by `list`. The scan uses eight differential inputs on the
±10 V range. The trace includes the selected backend, firmware versions, requested
and reported rates, and UL errors. `--buffer-samples` sets the total sample slots
across all eight channels. The probe converts that size to samples per channel for
`uldaq`. [Windows device reference](https://files.digilent.com/manuals/Mcculw_WebHelp/Users_Guide/Analog_Input_Boards/USB-1808.htm) · [uldaq Python API](https://files.digilent.com/manuals/UL-Linux/python/api.html)

Both backends log the native sample count and buffer index in `cur_count` and
`cur_index`. The `uldaq` trace (macOS and Linux) also includes the native `current_scan_count` per
channel. On Windows, the following 26-minute run can capture the first signed
counter rollover at the maximum rate. On either platform, `--stall-s` pauses
polling after the first samples arrive. [Windows status reference](https://github.com/mccdaq/mcculw/blob/master/mcculw/ul.py#L3731) · [uldaq transfer status](https://files.digilent.com/manuals/UL-Linux/python/api.html#uldaq.TransferStatus)

```text
python lab/usb1808x_probe.py scan --serial SERIAL --rate-hz 200000 --duration-s 1560 --out usb1808x-200ks.jsonl
```

## Remove the development environment

Close the VS Code container window. In a host terminal, list the dev containers and find the row whose checkout path matches your repository folder.

```text
docker ps -a --filter label=devcontainer.local_folder --format "{{.ID}}  {{.Image}}  {{.Labels}}"
```

Replace `CONTAINER_ID` with the ID from that row. Use `docker inspect` to find the named volume whose mount destination is `/opt/daqforge-venv`. Record that volume name and the image tag from the listing before removing the container.

```text
docker inspect CONTAINER_ID
```

Run the following commands in order, substituting the recorded values for the placeholders.

```text
docker stop CONTAINER_ID
docker rm CONTAINER_ID
docker volume rm VOLUME_NAME
docker image rm IMAGE_TAG
```

If the container was already removed, use `docker volume ls --filter name=daqforge-venv-` and `docker image ls --filter label=io.daqforge.devcontainer=true` to find leftover DAQForge resources. Remove the exact names or image tags for this checkout. Leave shared resources such as the `vscode` volume and the Python base image in place. Docker will keep images that other containers still use.

These commands leave the source files and `.git` on your host. Any generated files under the checkout, such as `dist/`, also stay there.
