# Backup and recovery

Restarting or updating keeps your data. The server holds your connectors, your
definitions, and the last seven days of events. Keep a copy of your YAML files too, for example in Git.

## EC2 backups

AWS backs up the server's disk every day at 02:00 UTC and keeps seven days. You get an
email if a backup fails. To make one now, run on your computer:

```bash
python3.14 -m deploy.recovery backup --profile YOUR_PROFILE
python3.14 -m deploy.recovery list --profile YOUR_PROFILE
```

## Restore

You only need this to get old events back. For a new server without them, just
[install again](SETUP.md#install-or-update-the-monitor) and publish your definitions.

1. Create a disk from a backup, and wait until it is ready:

   ```bash
   python3.14 -m deploy.recovery restore-volume --profile YOUR_PROFILE \
     --recovery-point RECOVERY_POINT_ARN
   python3.14 -m deploy.recovery restore-status --profile YOUR_PROFILE \
     --job-id RESTORE_JOB_ID
   ```

2. Attach the disk to the server in the EC2 console.

3. Connect with `make server-ssh`. Mount the disk at `/mnt/recovered`, then swap the
   data:

   ```bash
   docker stop data-pipeline-monitor
   volumes=/var/lib/docker/volumes/data-pipeline-monitor
   sudo mv $volumes/_data $volumes/before-restore
   sudo cp -a /mnt/recovered$volumes/_data $volumes/_data
   docker start data-pipeline-monitor
   ```

   To get back connectors that you added yourself, do the same with
   `data-pipeline-monitor-access`.

You may get an old alert again.

## When the data format changes

This project is young, and new versions may not read old data. If the monitor says a
format is not supported, [start fresh](OPERATIONS.md#start-fresh). On the server,
connect with `make server-ssh` and run:

```bash
docker rm -f data-pipeline-monitor
docker volume rm data-pipeline-monitor
```

Then install again and publish your definitions.
