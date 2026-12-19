# Lead-Brain quick start

## Start your day

1. Make sure Docker is running.
2. Open a terminal in the project folder. If you're already there, skip this command.

   ```bash
   cd /path/to/lead-brain
   ```

3. Start the app and wait for the services to become healthy.

   ```bash
   ./leadbrain start
   ```

4. Open the [dashboard](http://127.0.0.1:3000/app). If the app is already running, you can go straight to this link.
5. If prompted, sign in with the owner password. To display it in your terminal, run

   ```bash
   ./leadbrain password
   ```

Docker runs the web app, API, database, queue, worker and crawler for you. You can close the terminal after startup.

## When you're finished

```bash
./leadbrain stop
```

Your leads, datasets, workflows and settings persist across restarts. Leave the app running if you want scheduled workflows to run on time.

## Command reference

Run these commands from the project folder.

| Command | What it does |
| --- | --- |
| `./leadbrain start` | Starts the application. |
| `./leadbrain stop` | Stops the application and keeps its data. |
| `./leadbrain status` | Shows service health. |
| `./leadbrain password` | Displays your owner password. Keep it private. |
| `./leadbrain logs` | Shows recent service logs. |
| `./leadbrain backup` | Briefly stops the app, backs up PostgreSQL, the queue and artifacts, then restarts it. |
| `./leadbrain update` | Rebuilds from the code in this folder, backs up data, applies pending migrations and restarts the app. |

Use `./leadbrain start` for everyday use and `./leadbrain update` after code changes. Backups are stored in `.selfhost/backups/`. Keep a separate secure copy of `.selfhost/config` for your credentials and installation settings.

If the dashboard doesn't open, run `./leadbrain status` and then `./leadbrain logs` to see which service needs attention.
