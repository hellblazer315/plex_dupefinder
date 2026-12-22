# Dockerizing the Plex Dupefinder Python Application

This guide outlines the steps for Dockerizing the Plex Dupefinder Python application using Docker.

## Folder Structure

Ensure that your project has the following folder structure:

```
plex_dupefinder/
│
└── app/
    └── Dockerfile  # (Included from git checkout)
    └── ... (all contents from the git checkout)
```

- `plex_dupefinder/`: Root directory for the Plex Dupefinder project.
- `app/`: Contains all files and directories retrieved from the git checkout, including the Dockerfile.

## Setting Up the Folder Structure

Follow these steps to set up the folder structure and retrieve your Python application files:

1. Open a terminal and navigate to the desired directory for your project.
2. Run the following command to clone your repository and create the `app/` folder:
   ```
   git clone https://github.com/hellblazer315/plex_dupefinder.git app
   ```

   If you would like to use a different branch, instead use:
   ```
   git clone -b {branch name} https://github.com/hellblazer315/plex_dupefinder.git app
   ```

This command clones your repository and creates the `/app` folder containing all files and directories from the git checkout, including the Dockerfile.

## Building the Docker Image

Follow these steps to build the Docker image for your Python application:

1. Open a terminal and navigate to the root directory of your project.
2. Run the following command to build the Docker image:
   ```
   APP_PATH='plex_dupefinder/app'
   docker build -t plex_dupefinder $APP_PATH
   ```

   - Replace `plex_dupefinder/app` in the APP_PATH variable with the absolute path to the `app/` directory on your system.

This command builds the Docker image named `plex_dupefinder` using the Dockerfile located in the `app/` directory.

### Preserving the Locally-Built Image

To preserve the locally-built image when running `docker system prune`, follow these additional steps:

1. When building the Docker image, add a label to it using the `--label` flag:
   ```
   APP_PATH='plex_dupefinder/app'
   docker build -t plex_dupefinder --label "preserve=true" app
   ```

   - Replace `plex_dupefinder/app` in the APP_PATH variable with the absolute path to the `app/` directory on your system.

   This command adds the label `preserve=true` to the `plex_dupefinder` image.
   

2. When running `docker system prune`, use the `--filter` flag to exclude images with the `preserve=true` label:
   ```
   docker system prune -af --filter "label!=preserve=true"
   ```

   This command prunes all unused data (containers, networks, volumes, and images) except those with the `preserve=true` label, ensuring that the locally-built image is preserved from deletion.

## Running the Docker Container

There are two ways to run it, using the same image:

| | Starts with | What it does |
|---|---|---|
| **Stay up** | `docker compose up -d` | Waits, idle. You run the tool with `docker exec`, on a schedule, or both |
| **One shot** | `docker compose run` or `docker run` | Runs the tool once and exits |

### Staying Up

Starting or restarting this container never runs the tool. It runs as a non-root user (1000 by default) with a read-only filesystem. Only the `app/` folder is mounted, never your media: deletions go through Plex. If you ran an older image, its log files belong to root, so first run `sudo chown 1000:1000 *.log` (or your own user) in `app/`.

1. Start it from the `app/` directory. It joins an existing Docker network, `media` by default, which should be the one Sonarr and Radarr are on. To change the network or the user, create a `.env` file next to `docker-compose.yml`:
   ```
   DUPEFINDER_NETWORK=media
   DUPEFINDER_USER=1000:1000
   ```
   Then start it:
   ```
   docker compose up -d --build
   ```

2. In `config.json`, use the container names of Radarr and Sonarr, such as `http://radarr:7878` and `http://sonarr:8989`. Outside Docker, use an address like `http://localhost:7878`.

3. Do a dry run and write both reports to `app/reports/`:
   ```
   docker exec plex_dupefinder dupefinder --auto --csv --json
   ```

4. To choose copies yourself, leave out `--auto`, set `AUTO_DELETE` to `false` and add `-it`:
   ```
   docker exec -it plex_dupefinder dupefinder --csv
   ```

5. To really delete, set `DRY_RUN` to `false` in `config.json` **and** add `--delete`:
   ```
   docker exec -it plex_dupefinder dupefinder --auto --delete --csv --json
   ```

### Running Once

With Compose, which uses the same network, user and restrictions as above:

```
docker compose build
docker compose run --rm --entrypoint dupefinder plex_dupefinder --auto --csv --json
```

Or with plain Docker, from the `app/` directory:

```
docker run --rm -it --user 1000:1000 --network media -v "$PWD:/app" plex_dupefinder --auto --csv --json
```

- Options go at the end, as above. To really delete, the same rule applies: `DRY_RUN` set to `false` **and** `--delete`.
- From cron or a script, leave out `-it` and keep `--auto`, because nobody is there to answer questions.
- Do not add a restart policy to a one-shot container. It would run the tool again each time it exits.

## Running on a Schedule

This needs the container that stays up. Set `SCHEDULE` in `docker.env` to a cron expression, then run `docker compose up -d`. For Mondays at 04:00:

```
SCHEDULE=0 4 * * 1
```

Scheduled runs only write CSV and JSON reports. They never delete, whatever `config.json` says. `docker logs plex_dupefinder` shows the next run. Leave `SCHEDULE` empty to run only on demand.

Only one run can be active at a time, across every container and local run that uses the same `app/` folder. A second one stops with a message.
