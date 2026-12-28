# Backup and recovery

Restarting or updating keeps your data. Use this guide to back up, restore, or go
back to an older Hermes version.

## Save a copy

On the runtime host:

```bash
sudo labctl checkpoint
```

This saves your YAML, logs, events, and any Hermes data in
`/srv/hermes-lab/checkpoints/`. The copy is on the same disk, so move it somewhere
else to protect against losing the machine. It can contain sign-in details and
pipeline data, so keep it private.

For local use, run it inside `make shell`. Your data is in Docker volumes.
`make down` keeps them. Deleting the volumes deletes your data.

## EC2 backups

AWS backs up the server every day at 02:00 UTC and keeps seven days. To make one
now, run on your local machine:

```bash
python3.14 -m investigator.runtime.recovery backup --profile YOUR_PROFILE
python3.14 -m investigator.runtime.recovery list --profile YOUR_PROFILE
```

## Restore

From a checkpoint, on the runtime host:

```bash
sudo labctl pause
sudo labctl restore-files --source /srv/hermes-lab/checkpoints/CHECKPOINT
sudo labctl start
sudo labctl status
```

Your current data is saved as a new checkpoint first.

From an EC2 backup, first create a disk on your local machine:

```bash
python3.14 -m investigator.runtime.recovery restore-volume --profile YOUR_PROFILE \
  --recovery-point RECOVERY_POINT_ARN
python3.14 -m investigator.runtime.recovery restore-status --profile YOUR_PROFILE \
  --job-id RESTORE_JOB_ID
```

Attach the disk to the server and mount it at `/mnt/recovered`. Then use the same
steps with `--source /mnt/recovered/srv/hermes-lab`.

Hermes may ask you to log in again. Restoring an old backup can also resend some
report emails.

## When the data format changes

This project is young, and new versions may not read old data. If an update says
the format is not supported:

1. Run `sudo labctl checkpoint`, then `sudo labctl pause`.
2. Move the affected database out of its folder.
3. Update your YAML to the [current format](OBSERVATION_CONFIG.md) and install again.

| Data | Location |
| --- | --- |
| Logs, events, and checks | `/var/lib/hermes-lab-observations/` |
| Hermes findings and emails | `/srv/hermes-lab/findings/` |
| Hermes login and chats | `/srv/hermes-lab/hermes/` |

Removing the Hermes findings also resets its investigation limits.

## Change the Hermes version

On the runtime host, use an official image you have reviewed:

```bash
sudo labctl upgrade --image nousresearch/hermes-agent@sha256:REVIEWED_DIGEST
```

If it doesn't start, the old version comes back automatically. To go back
yourself, run `sudo labctl rollback`.
