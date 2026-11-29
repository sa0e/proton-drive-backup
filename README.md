# Proton Drive Backup

Scheduled, one-way backups from TrueNAS (or any Docker host) to Proton Drive, with a small web UI.
It wraps Proton's **official** [`proton-drive` CLI](https://proton.me/download/drive/cli/index.html),
because TrueNAS Cloud Sync (rclone) has no working Proton Drive support.

- **Push only.** New files are uploaded, changed files get a new revision (Proton keeps the history),
  unchanged files are skipped. Nothing is ever deleted from Proton Drive.
- **Jobs.** Each job picks one or more folders, a Proton destination under `/my-files`, and a schedule
  (hourly, daily, weekly, any cron expression, or manual only).
- **Web UI.** Pick folders from a tree, browse your Proton folders, "Run now", stop a run,
  read run logs, and sign in to Proton.
- **Live progress.** While a job runs, its row shows a progress bar (bytes and files done, speed,
  time left, the files in flight) and a collapsible view of the CLI's own terminal output.
- **Source sizes.** Each job shows how big its folders are (total size, file count, space on disk)
  and when that was measured. Sizes are measured in the background when a job is saved, after every
  run, once a day, or when you click "measure now".
- One run at a time; scheduled runs queue up behind each other.

## Install on TrueNAS SCALE (24.10 or newer)

1. **Make a dataset for the app's state**, e.g. `POOL/apps/proton-drive-backup`. It holds your Proton
   session, the jobs and the run logs.
2. **Apps > Discover Apps > ⋮ > Install via YAML.** Paste [`truenas/compose.yaml`](truenas/compose.yaml)
   and change the lines marked `CHANGE`:
   - the `/config` host path → the dataset from step 1;
   - one `- /mnt/...:/data/<name>:ro` line per dataset you want to be able to back up;
   - `TZ` (schedules run in this time zone) and `UI_PASSWORD`.
3. Open `http://<truenas-ip>:8091`, click **Sign in**, open the Proton link it shows (any device),
   and sign in there. The session is saved in the config dataset.
4. **New job** → tick folders → pick a destination → pick a schedule → **Save** → **Run now**.

To add more folders later, edit the app's YAML and add another `:/data/...:ro` line.

### Permissions

The app starts as root only to make `/config` writable, then runs as `PUID:PGID` (default `568:568`,
TrueNAS's `apps` user). That user needs **read** access to the datasets you mount; give the `apps`
user read permission in the dataset's ACL. Folders it can't read show "no permission" in the picker.
If you'd rather not touch ACLs, set `PUID: "0"` and `PGID: "0"` to run as root (the mounts stay
read-only either way).

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `TZ` | `UTC` | Time zone for schedules and timestamps |
| `UI_PASSWORD` | *(empty)* | If set, the UI asks for it (HTTP basic auth, any user name) |
| `PUID` / `PGID` | `568` | User the app runs as; `0` = root |
| `PORT` | `8080` | Port inside the container |
| `KEEP_RUNS` | `100` | How many run logs to keep |

The UI has no TLS. Keep it on your LAN, or put it behind a reverse proxy if you need remote access.

## Updating

Images are built by GitHub Actions and published to `ghcr.io/sa0e/proton-drive-backup`.

TrueNAS won't offer an **Update** button for this app: it's a custom app, and the "1.0.0" TrueNAS
shows is the version of its custom-app wrapper, which never changes. To get a new image, redeploy
the app: **Apps > Installed > the app > Edit**, then **Save** without changing anything. The
`pull_policy: always` line in the YAML makes every redeploy download the newest image.

If you installed with an older copy of the YAML that has no `pull_policy` line, add it while you're
in **Edit**. Or pull the image first from a TrueNAS shell, then redeploy:

```bash
sudo docker pull ghcr.io/sa0e/proton-drive-backup:latest
```

The Proton CLI version is pinned by `PROTON_DRIVE_VERSION` in the [`Dockerfile`](Dockerfile).
To upgrade it, bump that value and push. The build downloads it from Proton and checks it against the
SHA-512 in Proton's release manifest.

## Local development

```bash
docker build -t proton-drive-backup:dev .
```

```bash
docker run --rm -p 8080:8080 -e PUID=$(id -u) -e PGID=$(id -g) -v "$PWD/.dev/config:/config" -v "$HOME/Documents:/data/Documents:ro" proton-drive-backup:dev
```

```bash
python3 -m unittest discover -s tests -v
```

To try the UI without a Proton account, point the app at the stand-in CLI, which replays a
recorded upload from `tests/fixtures`:

```bash
docker run --rm -p 8080:8080 -e PUID=$(id -u) -e PGID=$(id -g) -e PROTON_DRIVE_BIN=/tests/fake_cli.py -v "$PWD/tests:/tests:ro" -v "$PWD/.dev/config:/config" -v "$HOME/Documents:/data/Documents:ro" proton-drive-backup:dev
```

`sync.sh` is the original stand-alone script: a one-shot push of one path using the CLI installed on
the host (`./sync.sh -h`).

## Notes and limits

- The Proton session is stored in a file in `/config` (`PROTON_DRIVE_CREDENTIALS_STORE=unsafe_file`),
  because a headless container has no keyring. Treat the config dataset as sensitive.
- Each selected folder is uploaded into the destination under its own name, so two folders with the
  same name can't be in the same job.
- The CLI has no exclude patterns, so neither does this.
- Deleting a job or a local file never touches what is already in Proton Drive.
