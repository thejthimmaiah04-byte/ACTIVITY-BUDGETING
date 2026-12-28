# Alerts and automatic repair

## What happens when a camera stops giving new pictures

| Time since the problem began | What the Pi does | Email |
| --- | --- | --- |
| Straight away | Keeps trying every 5 s for a new picture for the current slot. Never saves a copy. | |
| 20 s without a frame, or 60 s of repeated pictures | Drops the camera connection and opens a new one (then every minute) | |
| One picture lost, or 5 min | Restarts that camera's service | "no new pictures", at once |
| 10 min | Restarts the camera over the network, if set up | |
| 30 min | Restarts the camera once more | "URGENT, please check by hand" |
| Every 6 h after that | | "still no new pictures" |
| New picture saved | | "working again", with the number of missing pictures |

The Pi also emails when the SD card is nearly full, its clock is not synchronised, uploads are over an hour behind, the camera's clock is wrong, or pictures are blank.

If the Pi itself loses power or internet it cannot send anything. The **watcher** covers that: a small script on Google's servers that emails when a camera has not reported for 15 minutes. It checks every 5 minutes, so the email arrives 15 to 20 minutes after the failure. It also sends a summary at about 08:00 every day. If that summary does not arrive, check the watcher.

Emails are sent at any hour. There is no quiet period.

## Set up the watcher (about 10 minutes, once)

1. Open the **V-02** Google Sheet, then Extensions, Apps Script. Do not add this to the V-01 image-log script.
2. Replace the contents of `Code.gs` with [`watcher/Code.gs`](../watcher/Code.gs) and save.
3. Project Settings, Script properties. Add:
   - `ALERT_EMAILS`: the addresses, separated by commas
   - `WATCH_SECRET`: a long random value
4. In the editor choose the function `setup` and press Run. Allow the permissions. Everyone on the list gets a "watcher is set up" email.
5. Deploy, New deployment, Web app. Execute as **Me**, access **Anyone**. Copy the URL ending in `/exec`.
6. In `cam1.json` and `cam2.json` in `%USERPROFILE%\ethogrid-config` set `alerts_url` to that URL and `alerts_secret` to the same value as `WATCH_SECRET`.
7. Run `.\deploy\deploy.ps1`, then on the Pi send a test email:

```
python3 ~/ethogrid/agent/capture_agent.py --config ~/ethogrid/cameras/cam1.json --test-alert
```

To change who gets the emails, edit `ALERT_EMAILS`. Nothing on the Pi changes. The URL, the secret and the addresses must never be committed: this repository is public.

If you edit the script later, use Deploy, **Manage deployments**, Edit, New version. That keeps the same URL.

## Set up automatic camera restart (optional)

On the Pi run `bash ~/ethogrid/deploy/setup_camera_reboot.sh`, then test each camera:

```
python3 ~/ethogrid/agent/capture_agent.py --config ~/ethogrid/cameras/cam1.json --reboot-camera
```

`ok` means it works. If it says `camera refused`, some firmware needs the TP-Link account password: type it yourself as `tapo_cloud_password` in the private config file (`%USERPROFILE%\ethogrid-config`) and deploy again. This uses an unofficial library and may stop working after a camera update; the other steps do not depend on it. As a second safety net, turn on the weekly Auto Reboot in the Tapo app if your model has it.

## Prove it works

Do each test, and tick it only when the email arrived and pictures resumed.

- [ ] Unplug camera 2 for 10 minutes. Expect "no new pictures" within about 5 minutes of the next slot, then "working again" with the count.
- [ ] Unplug the internet for 25 minutes. Expect the watcher's email, and no missing pictures afterwards.
- [ ] Switch the Pi off for 25 minutes, once at night. Expect the watcher's email, then "working again" with the count.
- [ ] Run for seven days. Target: 288 of 288 for both cameras every day.
