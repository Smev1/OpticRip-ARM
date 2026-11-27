# ARM with OpticRip

A fork of [Automatic Ripping Machine (ARM)](https://github.com/automatic-ripping-machine/automatic-ripping-machine)
that rips Blu-rays and DVDs with [OpticRip](https://github.com/Smev1/OpticRip) instead of MakeMKV.

OpticRip is vendored in [`opticrip/`](opticrip) and runs inside the ARM process, so this fork needs no
`makemkvcon` binary, no beta key and no key-refresh script.

**This is a fork, so this README only covers what the fork changes.** What ARM does, the web UI, disc
identification, notifications, drive setup and every other setting are upstream's, and are documented in the
[upstream README](https://github.com/automatic-ripping-machine/automatic-ripping-machine#readme),
[upstream wiki](https://github.com/automatic-ripping-machine/automatic-ripping-machine/wiki) and the local
[`arm_wiki/`](arm_wiki) copy.

## What changed

| Area | Upstream ARM | This fork |
|---|---|---|
| Rip engine | MakeMKV (`makemkvcon`) | OpticRip engine, imported from `opticrip/` |
| Licensing | MakeMKV beta key and key refresh | none |
| Rip progress | MakeMKV robot output parsed by ARM | ARM writes the same `PRGV`/`PRGC`/`BINF` lines from OpticRip's progress, so the UI is untouched |
| `arm.yaml` | `MAKEMKV_PERMA_KEY`, `MKV_ARGS`, `MAX_CONCURRENT_MAKEMKVINFO` | removed; `OPTICRIP_DVDCSS`, `OPTICRIP_LIBAACS`, `OPTICRIP_LIBBDPLUS`, `OPTICRIP_AACS_KEYDB` added under *OpticRip Parameters* |
| UHD Blu-ray | supported by MakeMKV | refused: OpticRip has no AACS 2.x support |
| Decryption | bundled in MakeMKV | delegated to system `libdvdcss`, `libaacs` (+ `KEYDB.cfg`) and `libbdplus` (+ VM files) |

Existing installs and databases keep working: the `mdisc` (drive slot) and `MKV_ARGS` columns and the legacy
`"MakeMKV"` track source are still read for old jobs and rows.

Vendored OpticRip is upstream's beta 0.9.0 code plus Linux drive enumeration.
What OpticRip itself can do, and its beta status, are documented in [`opticrip/README.md`](opticrip/README.md);
the fork's own changes are listed in [`CHANGELOG.md`](CHANGELOG.md).

## Requirements

- Linux with an optical drive. OpticRip reads the disc from its mount point and mounts it read-only when
  nothing else has.
- **Python 3.11 or newer** (OpticRip's minimum; ARM alone supports 3.9–3.12, so 3.11+ is the real floor).
- `ffmpeg` and `ffprobe` on `PATH`, or `OPTICRIP_FFMPEG` pointing at the binary.
- Decryption libraries: `libdvdcss2` for CSS DVDs, `libaacs0` plus a `KEYDB.cfg` entry for AACS Blu-rays,
  `libbdplus0` plus VM files for BD+. Leave the `OPTICRIP_*` paths empty to use the system libraries.
- Docker is optional, not required.

## Install on Debian (native)

The installer in this repo is the Debian one, extended to accept a full `owner/repository` fork name. It
expects Debian 12 "bookworm" or newer (Python 3.11+) with the `contrib` repository enabled. It warns and
continues on other distributions, but `libdvdcss2` is not in Ubuntu's default repositories, so treat anything
else as untested.

```bash
git clone https://github.com/Smev1/OpticRip-ARM
cd OpticRip-ARM
sudo ./scripts/installers/DebianInstaller.sh -f Smev1/OpticRip-ARM -t main
```

Use `-t main`, or the branch that carries the fork's OpticRip work while it is still unmerged. The
installer's default (`-t latest`) resolves upstream's latest release, which does not exist in this fork.
`-p <port>` changes the web UI port from 8080.

The script installs the dependencies (ffmpeg, `libdvdcss2`, `libaacs0`, `libbdplus0`, HandBrakeCLI, a Python
venv), clones the branch into `/opt/arm`, writes the config to `/etc/arm/config`, and enables the `armui`
systemd service. The UI is then on `http://<host>:8080/`.

- Settings, including the *OpticRip Parameters* block, live in `/etc/arm/config/arm.yaml`; the comments there
  and the upstream wiki explain the rest.
- Re-running the same command upgrades; the script backs up the existing config first.
- For anything other than installing this fork (drives, udev, notifications, transcoding, troubleshooting),
  follow the upstream documentation rather than this file.

## Install with Docker Compose

`docker-compose.yml` builds the image from the checkout it sits in, so nothing comes from Docker Hub and there
is no published image to pull or keep in sync.

```bash
git clone https://github.com/Smev1/OpticRip-ARM
cd OpticRip-ARM
mkdir -p data/arm data/config data/media data/music
sudo chown -R 1000:1000 data      # must match ARM_UID:ARM_GID
sudo docker compose up -d --build
```

The UI is on `http://<host>:8080/` (default login `admin` / `password`). The first start writes
`data/config/arm.yaml` from `setup/arm.yaml`, including the *OpticRip Parameters* block; `/home/arm` (database,
logs) and the media and music folders are the mounted `data/` directories.

- `docker-compose.yml` passes one drive, `/dev/sr0`. Add a `/dev/srN:/dev/srN` line under `devices:` per extra
  optical drive (and the matching `/dev/sgN` if you have it). `privileged: true` is required for the container's
  udev.
- Override `ARM_UID`, `ARM_GID`, `TZ` or `ARM_PORT` in a `.env` file next to the compose file.
- Update with `./update-and-rebuild.sh` — see [How to update](#how-to-update).

On top of upstream's `automaticrippingmachine/arm-dependencies:1.8.0` image (which already has `libdvdcss`,
ffmpeg, HandBrakeCLI and Python 3.10), the fork's `Dockerfile` adds `libaacs0` and `libbdplus0` for Blu-ray
decryption. The vendored OpticRip and the adapter tests both pass on Python 3.10, so the image's interpreter is
sufficient.

**Not verified end to end:** the image builds and starts from this repo, but a complete rip through the container
has not been confirmed here; treat the compose path as untested until `docker compose up` succeeds on a machine
with a drive. Native install is the tested route.

## How to update

The image is built from this checkout, so `docker compose up --build` on its own just rebuilds whatever commit you
have. Pull and rebuild in one step:

```bash
cd OpticRip-ARM
./update-and-rebuild.sh
```

`update-and-rebuild.sh` runs `git pull --ff-only` and then `docker compose up -d --build`, using `sudo` for Docker
when your user cannot reach the daemon. Your `data/` bind mounts — database, logs, `arm.yaml`, media — are not
touched. If a release changes the database schema, the UI reports it on start and offers the database update
rather than migrating silently.

By hand, the same thing:

```bash
git pull
sudo docker compose up -d --build
```

The very first time, run `git pull` on its own once to fetch the script. Follow the restart with
`docker compose logs -f arm`; the UI comes back on `http://<host>:8080/`.

## Verify an install

```bash
cd /opt/arm && sudo -u arm venv/bin/python -m unittest test.unittest.test_ripper_opticrip
```

That suite runs the OpticRip adapter against a fake engine, so it needs no disc. A real rip still needs a
drive and a disc: try an unencrypted DVD, a CSS DVD, a Blu-ray (with `KEYDB.cfg` for AACS), `backup` and
`backup_dvd`, manual mode and a transcode with HandBrake or FFmpeg.

## Known limitations

- UHD (AACS 2.x) discs are refused by design; ARM reports the failure and the disc is not ripped.
- OpticRip is beta: the DVD path is the most exercised, encrypted Blu-ray decryption has been staged on one
  retail disc, and Blu-ray backups need `libaacs` and a `KEYDB.cfg`.
- With `RIPMETHOD: "backup_dvd"`, a Blu-ray takes a whole-disc backup rather than title rips.
- The compose/build path has not been run in this fork (no image build or real rip yet); only the tests pass.
- The image still carries upstream's unused `makemkvcon` binary.
- `arm_wiki/MakeMKV-*.md` was removed with MakeMKV; old `CHANGELOG.md` entries still mention it.

## License

[MIT](LICENSE), same as ARM. OpticRip is vendored as-is; it currently declares no license of its own.
