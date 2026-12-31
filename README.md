# zerog-stream-to-nvr

Streams your comma's cameras to UniFi Protect. It's a [ZeroG](https://wiki.firestar.link/testing/usage/zerog/) package for StarPilot and a Docker backend you run at home. The comma connects out to the backend, and each camera shows up in Protect as its own ONVIF camera.

> [!WARNING]
> - **It won't stream over cellular on comma Prime.** Away from Wi-Fi you need your own SIM.
> - **It increases power draw while parked.** The cameras and encoder stay on with the car off. The comma's 12V cutoff still applies (11.8 V or 30 hours by default, or your own Parked Power limits), but this is extra strain on your 12V battery until it kicks in. Be wary if the battery is old or the car sits for days.
> - **Expect frequent drops.** It's conservative with bandwidth (about 1.5 Mbps per camera on Wi-Fi, 0.5 Mbps on cellular), but the cameras still cut out when the comma's connection is busy, like when it's uploading drives. They reconnect on their own.

![The driver, road and wide cameras in UniFi Protect](modules/zerog-stream-to-nvr/files/pictures/protect.jpg)

## What you need

- A comma four or comma 3X on StarPilot `testing` from December 31, 2026 or later
- UniFi Protect, 7.1.60 or later if you want cabin audio
- A Linux machine with Docker Compose 2.23.1 or later, wired to the same network as your Protect console
- A TCP port you can forward to that machine

## Set up the backend

In an empty folder:

```bash
curl -O https://raw.githubusercontent.com/Zikeji/zerog-stream-to-nvr/main/backend/compose.yaml
curl -o .env https://raw.githubusercontent.com/Zikeji/zerog-stream-to-nvr/main/backend/.env.example
```

Fill in `.env`:

| Setting | Value |
| --- | --- |
| `COMPOSE_PROFILES` | The cameras you want, separated by commas without spaces: `ROAD_CAMERA`, `WIDE_CAMERA`, `DRIVER_CAMERA` |
| `STREAM_PASSWORD` | Letters and numbers only. Make it long, since the port is open to the internet. `openssl rand -hex 24` makes a good one. |
| `TUNNEL_PORT` | The port you'll forward |
| `COMMA_NUMBER` | `1`. For another comma, copy the folder and give it its own number (up to `9`), port and IPs. |
| `STREAM_WIDTH` | `1280` for a comma four, `1152` for a comma 3X |
| `LAN_INTERFACE`, `LAN_SUBNET`, `LAN_GATEWAY` | The network your Protect console is on. `ip route` shows all three. |
| `DRIVER_IP`, `ROAD_IP`, `WIDE_IP` | Unused addresses on that network, outside your DHCP range. Fill in all three even if you skip a camera. |

Start it:

```bash
docker compose up -d
```

Then forward `TUNNEL_PORT` (TCP) on your router to this machine. The comma uses the same address at home and away, so your router needs NAT loopback if that's your public address.

## Set up the comma

1. Park and open ZeroG in Galaxy.
2. Tap **Add source**, pick GitHub, enter `Zikeji/zerog-stream-to-nvr` and tap **Find packages**.
3. Install **Stream to NVR**, then open its **Settings** under **Installed**.
4. Restart the comma while parked. You need to do this after changing any of these settings.

| Setting | Value |
| --- | --- |
| Backend address | Your public address or domain with the forwarded port, like `example.com:7000` |
| Stream password | Your `STREAM_PASSWORD` |
| Stream cabin audio | Adds the microphone to the driver camera, including while parked. Microphone Recording has to be on in the comma's settings too. Turning that off stops the audio within seconds, no restart needed. |
| Stream while driving | Adds encoding work during drives. Turn it off if you see new alerts or dropped frames. |
| Stream over cellular | Needs your own SIM and Cellular Metered turned off on the comma. Lower quality, about 0.7 GB an hour for all three cameras. |

The last three are off by default.

## Add the cameras to Protect

They won't show up on their own, and the comma has to be connected while you do this.

1. In Protect, open the device list and click the **?** next to the search box.

   ![The question mark next to the search box in Protect's device list](docs/protect-devices.png)

2. Click **try advanced adoption**.

   ![The try advanced adoption link in the Can't Find Your Device window](docs/protect-help.png)

3. Enter the camera's IP from `.env`, the username `comma` and your stream password.

   ![The Advanced Adoption window](docs/protect-advanced-adoption.png)

4. Repeat for each camera.

Protect only looks for a microphone when it adopts a camera. If you turn on cabin audio later, export any driver camera recordings you want to keep, then remove that camera and adopt it again.

The cameras show as offline whenever the comma isn't streaming and come back on their own.
