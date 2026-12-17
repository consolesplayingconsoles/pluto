# CPC Pluto

> "Join me on a journey to connect every retro console I own into a single network and discover what happens when they finally meet."

---

In 1996, Sega built a Saturn with built-in networking. They called it Pluto. Only two units survived. It never shipped.

This project started while waiting for a Saturn to arrive from Japan. Reading about Pluto sent me down a rabbit hole. This is where I ended up.

This time it shipped.

---

## A note on how this is built

I build this with heavy help from an AI assistant. It talks me through setup problems and writes a good deal of the code. A single person taking on this many different consoles would not be realistic otherwise; the assistance is what makes the scale possible at all.

---

## What it does

The management console for an asymmetric private network of retro consoles. It brings internet access to hardware that predates the web, and enables cross-console experiences that were never designed to exist.

**Network**

- **Live network map**: a real-time diagram of the whole network, with every node shown present, up, down, or not yet configured at a glance.
- **Everything is a node**: consoles, handhelds, arcade boards, a Batocera PC, a Mac, an Eee PC, cloud storage, an LLM, robot vacuums, even a bird feeder. LAN devices (with or without IP) and cloud services live on one map.
- **Command-and-control over chat**: one group chat where every node is a participant. Mention a node to act on it.
- **Bridges hardware that never spoke IP**: it translates the native protocols of pre-internet consoles so they can join the network at all.
- **Sends games to cards and drives**: GDEMU, SAROO, Mega EverDrive, Master EverDrive, GBA, Wii, PS2 and PS3.
- **Remote boot**: starts console games and native ports on Batocera, PS3, NAOMI and the Lab's emulator.
- **Saved games in the cloud**: backed up to cloud storage and restored by command, for any node: SD cards, consoles, Batocera and the VMU so far.
- **Service management**: starts, stops and restarts the services on each node.
- **Self-deploying**: from the dashboard, Pluto installs itself in any of its distributed variants, along with each node's client (Python or native), showing live progress.
- **Serves legacy browsers**: a pared-down "retro" web page, served from the API, that even primitive console browsers can render, and a page for the Kindle's e-ink screen.

**Control**

- **Inputs**: Nokia phone, Kinect, Wii Remote, HID controllers (DreamPicoPort included), keyboard, Claude over video capture, Google Lens and a Dreame robot vacuum.
- **Outputs**: GP2040-CE (controller, mouse or keyboard), Mega Drive (serial cable over Raspberry Pi Pico), OpenJVS for arcade boards, emulators, Kindle and Roomba.
- **Custom mappings** for each input and output pair.
- **OpenJVS controls per game**, with an on-screen keyboard that maps any input you choose.

**Media**

- **One entry per game**, joining its digital copies, the copy on your shelf and its translations and mods.
- **Catalogues** games and tools across 47 systems, plus the consoles and peripherals you own.
- **Recognises games** by the ID in their header, with regions read from the ROM.
- **Covers and details** (genre, developer, publisher, year) fetched automatically; your own cover by upload or link.
- **Search** across every system at once, with filters for favourites, physical copies, saves, missing covers and node, and grouping by genre, developer, publisher or year.
- **Per copy**: play, send, send everything a node is missing, rename or delete from its card.
- **Synced**: a library and saved games gathered from every node.

**Homebrew**

- **Catalogues, builds, configures and deploys** mods, ports, new games, tools and decomps.
- **Releases and download counts**; a build goes to the library or straight to a node.

**Translation**

- **Finds the text**: scans a Dreamcast disc and opens each text file as a tab.
- **A table per file** with the Japanese, your translation, the speaker and each line's size in bytes.
- **Budgets** per scene, line and item that show what fits before you build, measured by the real packer.
- **Scenes** fold by speaker and can be reordered; a repeated line is translated once and copied to the others.
- **Writes alongside an AI**: a ready prompt for your own Claude account, or the documented API for fetching and submitting lines.
- **Builds and boots**: the translated game is built on Batocera and started from the page.
- **Release patches**: a Universal Dreamcast Patcher file and a CDI with its xdelta.
- **Textures and fonts**: repaints text in textures, with Catalan and English accents.
- **One project per game and language**; translation variants in Media open their project.

### How it runs

Pluto is a single app you run one of two ways:

- **Lab**: the full development environment, where Pluto is built and where you develop it and everything it deploys.
- **C2** *(optional)*: a stripped-down, single-purpose, stable build of the same app, for when you have an always-on server to host it.

---

## Start here

| Folder                                                             | What's inside                                                                                  |
|--------------------------------------------------------------------|------------------------------------------------------------------------------------------------|
| [pluto/](./pluto/)                                                 | CPC Pluto: the server, dashboard and control plane (runs as Lab or C2)                         |
| [pluto-translate/](./pluto-translate/) | Game text extraction/translation engine (parsers, patchers, font/PVR codecs); knowledge docs in `pluto-translate/docs/`   |
| [pluto-python-tui/](./pluto-python-tui/)                           | The on-console client/TUI that Pluto deploys to Linux nodes                                    |
| [pluto-pico-hub/](./pluto-pico-hub/)                                   | The Pico hub: native-protocol bridges for non-IP consoles, and the Pico firmware it flashes |
| [pluto-drive/](./pluto-drive/)                                     | The drive API, run on each node that owns an output, so input reaches the hardware locally     |

The [./nodes](./nodes) dir defines every node in the network. Any dir with a valid `.env` is picked up at startup. Devices on the LAN are checked live; cloud services are declared. Consoles too old to speak TCP/IP join through a Raspberry Pi that talks their native protocols on their behalf.

Two components live in their own repositories in this org: the **[GP2040-CE fork](https://github.com/consolesplayingconsoles/GP2040-CE)** (the Pico firmware, with our `UartInput` addon) and the standalone **[dreamehome-client](https://github.com/consolesplayingconsoles/dreamehome-client)** (the DreameHome cloud client).

### Getting Started

Start the **Lab**, Pluto's development instance, from the repo root:

```bash
cp pluto/.env.sample pluto/.env     # first time only, then edit the config
(cd pluto && yarn install)          # first time, or if dependencies change
./start-pluto-lab.sh                # API :7700 + Vite :5173 + Swagger :7800
```

Once it's up, you can deploy from the map. Set `HOST_IP` in the target node's `.env` (`pluto/.env` for the **Pluto C2** node, `nodes/local/pi/.env` for the **Pi** node), then hit the **Deploy** button on that node in the local Pluto Lab's network diagram.

---

## Requirements

Most of this is plain Python and a Node toolchain. A handful of features need an external account or a system package, and a couple of dev-only features pull extra libraries. The console nodes themselves stay deliberately light (pure stdlib plus `pyfiglet`), so the heavier dependencies live on the dev or capture host, never on the constrained hardware.

| Part                                        | Software                                                                                                                     | Hardware                              | Firmware                                                                                                                                                      |
|---------------------------------------------|------------------------------------------------------------------------------------------------------------------------------|---------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **Pluto** (Lab or C2)                       | Node 20+ and Yarn (dashboard), Python 3 (API)                                                                                | a host (always-on for C2)             |                                                                                                                                                               |
| **On-console client** (TUI)                 | Python 3.6+ and `pyfiglet`, pure stdlib otherwise                                                                            | the Linux console node                |                                                                                                                                                               |
| **Pi hub + Pico drive**                     | Python 3 (stdlib) on the Pi                                                                                                  | a Raspberry Pi and Pico(s), wired     | the [GP2040-CE fork](https://github.com/consolesplayingconsoles/GP2040-CE) on the Pico (our `UartInput` addon), built with CMake, the Pico SDK and `picotool` |
| **Claude capture** (the "eyes", _Lab only_) | `ffmpeg`, `opencv-python`, `numpy`, `tesseract`                                                                              | Pluto Lab host + an HDMI capture card |                                                                                                                                                               |
| **Drive a local emulator** (_Lab only_)     | Python 3 and `pynput` (`requirements-dev.txt`)                                                                               | Pluto Lab host (Accessibility)        |                                                                                                                                                               |
| **DreameHome (vacuum) input**               | the bundled [`dreamehome` client](https://github.com/consolesplayingconsoles/dreamehome-client) (needs a DreameHome account) |                                       |                                                                                                                                                               |
| **Cloud storage**                           | provider-agnostic (needs a storage-provider account)                                                                         |                                       |                                                                                                                                                               |
| **VMU node**                                |                                                                                                                              | USB VMU reader                        | [DreamPicoPort](https://github.com/OrangeFox86/DreamPicoPort) on a Raspberry Pi Pico                                                                         |
| **Nokia Phone input**                       | the `CpcPad` J2ME MIDlet on the phone (`nodes/local/nokia`, built with its Docker toolchain)                                 | a Nokia 6103; Bluetooth on the Pi     |                                                                                                                                                               |
| **Kinect input**                            | [libfreenect](https://github.com/OpenKinect/libfreenect) and ONNX Runtime with MoveNet, on the Pi                            | an Xbox Kinect v1 on the Pi           |                                                                                                                                                               |
| **Wii Remote input**                        |                                                                                                                              | a Wii Remote; Bluetooth on the Pi     |                                                                                                                                                               |
| **Google input**                            | a Google Cloud API key with the Cloud Vision and Cloud Translation APIs enabled                                              |                                       |                                                                                                                                                               |
| **Arcade output**                           | [OpenJVS](https://github.com/OpenJVS/OpenJVS) on the Pi                                                                      | an arcade board wired to the Pi       |                                                                                                                                                               |
| **Roomba output**                           |                                                                                                                              | a Roomba with a Pico W bridge         | [Roomba Rally](https://github.com/consolesplayingconsoles/roomba-rally)                                                                                                                     |
| **Sending to SD cards**                     |                                                                                                                              | a card reader on the Pi               |                                                                                                                                                               |

> **Lab vs C2:** capture and the local-emulator drive are **Lab-only**:
> Capture needs the dev/capture host, with the LLM client co-located for speed.
> Local-emulator doesn't normally run on a headless server and the virtual keyboard has not been tested on Linux.
> Everything else runs on Pluto C2 too, including the DreameHome connector and driving the real console through the Pi/Pico.

The Python dev and capture libraries are externally managed (PEP 668), so install them into a venv:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

`ffmpeg` and `tesseract` are system packages, not pip: `brew install ffmpeg tesseract` (or your platform's equivalent).

---

## Acknowledgements

This is built on a lot of other people's work. A few that earned a specific mention:

- **[GP2040-CE](https://github.com/OpenStickCommunity/GP2040-CE)**: the multi-platform gamepad firmware that lets a Raspberry Pi Pico *be* a real controller. It's what finally drove a Dreamcast over a single wire here, presenting as a DualShock the Maple adapter trusts. A genuinely lovely piece of open firmware.
- **[Wii-Linux](https://github.com/Wii-Linux)**: a full Linux kept alive on the Wii's PowerPC (the active [`wii-linux-ngx`](https://github.com/Wii-Linux/wii-linux-ngx) revival), the long unglamorous work that turns a dead console into a real network node.
- **[Nintendont](https://github.com/FIX94/Nintendont)** and the wider **Wii homebrew & hardware scene** ([WiiBrew](https://wiibrew.org), the Homebrew Channel, and everyone who cracked this hardware open long before me).
- **[libretro/retroarch-assets](https://github.com/libretro/retroarch-assets)**: the console icons on the network map (CC BY 4.0; see `pluto/src/assets/avatars/NOTICES`).
- **[DreamPicoPort](https://github.com/OrangeFox86/DreamPicoPort)**: the Raspberry Pi Pico firmware that exposes a Dreamcast controller port (and VMU) over USB, presenting the VMU as a standard FAT16 mass storage device. The VMU node is built on top of it.
- **[FUSE-VMU](https://github.com/RossMeikleham/FUSE-VMU)**: FUSE filesystem implementation for the Dreamcast VMU, the reference for the VMU block format and filesystem layout.
- **Dreamcast ROM tooling**: Extraction and patching workflows built on [AFSPacker](https://github.com/MaikelChan/AFSPacker), [QuickBMS](https://aluigi.altervista.org/quickbms.html), [gditools](https://github.com/einsteinx2/gditools), [UniversalDreamcastPatcher](https://github.com/DerekPascarella/UniversalDreamcastPatcher), and [sega2asm](https://github.com/hansbonini/sega2asm).
- **[libfreenect](https://github.com/OpenKinect/libfreenect)**: open-source driver for Xbox Kinect v1 (depth, RGB, audio, skeletal tracking).
- **[MoveNet](https://github.com/tensorflow/tfjs-models/blob/master/pose-detection/src/movenet/README.md)** (Google): the SinglePose Lightning body-pose model behind the Kinect gesture controller: 17 keypoints, real-time on the Pi 5's CPU. Run from the ONNX export by **[Xenova](https://huggingface.co/Xenova/movenet-singlepose-lightning)**.
- **[ONNX Runtime](https://github.com/microsoft/onnxruntime)** (Microsoft): runs MoveNet on the Pi's aarch64 CPU, the piece that made on-device pose work where MediaPipe ships no ARM wheels.
- **[OpenJVS](https://github.com/OpenJVS/OpenJVS)**: the JVS I/O emulator that lets the Pi act as an arcade board's controls. Pluto's arcade output and its per-game controls sit on top of it.
- **[openMenu](https://github.com/mrneo240/openmenu)**: the open-source GDEMU menu. Pluto keeps its game list in step with what it sends to the card.
- **[webMAN MOD](https://github.com/aldostools/webMAN-MOD)**: the PS3 services Pluto uses to send, mount and back up over the network.
- **[Batocera](https://batocera.org)**: the Linux distribution on the emulation PC, a full node that Pluto sends to, boots games on and builds translations with.
- **[libretro-thumbnails](https://github.com/libretro-thumbnails/libretro-thumbnails)** and **[libretro-database](https://github.com/libretro/libretro-database)**: the covers and the game details in the Media tab.

Built on these, not instead of them.

---

## Contributing

PRs welcome across all components.

Built something on top of this? Share it on Instagram [@consolesplayingconsoles](https://instagram.com/consolesplayingconsoles). Found a bug? Open an issue. Found a way this network could expose or harm a connected device? See [Device Access & Security](CLAUDE.md#8-device-access--security).

Do what you want with this, and pass it on the same way. Credit the project and share what you find.

## See it in action

See what Pluto has helped me build across the network, with gameplay on real hardware:

📸 **Instagram:** [@consolesplayingconsoles](https://www.instagram.com/consolesplayingconsoles/)

🔗 **Everything else:** [consolesplayingconsoles.com](https://consolesplayingconsoles.com/)

☕ **buymeacoffee:** [@consolesplayingconsoles](https://buymeacoffee.com/consolesplayingconsoles)

## License

© 2026 consolesplayingconsoles. Free software under the **GNU General Public License v3.0 or later** ([GPL-3.0-or-later](LICENSE)): use it, study it, share it, modify it. Derivative works stay under the same licence, so what gets built on this stays open too. The project is copyleft partly because it leans on GPL-3.0 tooling such as [GDIBuilder](https://github.com/Sappharad/GDIbuilder).

#peopleplayingconsolesplayingconsoles
