"""Backups and restores under real Linux users, groups, modes and capabilities (H1).

    python infrastructure/aws/tests/permissions_check.py      # from the repository root

Each step runs in its own container of the production postgres image, as the user and with the
capabilities it has on the instance (compose.production.yml, ada-backup.sh, restore-drill.sh),
on a folder of the Docker host's own Linux file system (so the modes are enforced, also under
Docker Desktop, whose bind mounts of Windows folders ignore them). Docker creates that folder
as it creates a new volume: root's, 0755.

  the database container    production's capabilities; backup.sh and restore.sh run in it as
                            postgres (docker exec -u postgres, as ada-backup.sh does)
  prepare-backups           root with CHOWN, FOWNER, DAC_READ_SEARCH only (the tool service)
  verify                    postgres, no capability (the verify tool service)
  the uploader              uid 10001 with supplementary group 70 (group_add), no capability;
                            and a user without the group
  the operator's drill      a download that is the operator's alone (uid 1000, 0700, 0600):
                            verify-backup.sh as postgres is refused there; verify-copy.sh as
                            root with DAC_OVERRIDE, CHOWN, SETUID, SETGID only passes

Nothing else is touched: no Docker volume is created; the containers and the folder's contents
are removed at the end. Exit 0 when every check passed.
"""

import os
import secrets
import subprocess
import sys
from pathlib import Path

IMAGE = "postgres:17-alpine@sha256:b0f9560a2de083e2cc7382e75f808c7381a32852a7ec49117deedb300e552b24"
REPO = Path(__file__).resolve().parents[3]
SCRIPTS = (REPO / "infrastructure" / "docker" / "postgres").as_posix()
RUN = secrets.token_hex(4)
STATE = f"/tmp/ada-permissions-{RUN}"  # on the Docker host (the Desktop VM): Linux modes apply
DB = f"ada-permissions-db-{RUN}"
ENV = {**os.environ, "MSYS_NO_PATHCONV": "1"}
passed: list[str] = []


def docker(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, env=ENV)
    if check and result.returncode != 0:
        raise SystemExit(f"FAIL  docker {' '.join(args[:6])}...: {result.stderr.strip()[-300:]}")
    return result


def one_off(*options: str, command: list[str]) -> subprocess.CompletedProcess[str]:
    return docker("run", "--rm", "--network", "none", "-v", f"{SCRIPTS}:/scripts:ro", *options,
                  "--entrypoint", "sh", IMAGE, *command)  # fmt: skip


def ok(condition: bool, name: str, detail: str = "") -> None:
    if not condition:
        raise SystemExit(f"FAIL  {name} {detail}".rstrip())
    passed.append(name)
    print(f"ok    {name}")


def mode(path: str) -> str:
    return one_off("--user", "0", "-v", f"{STATE}:/state", command=["-c", f"stat -c '%u:%g %a' /state/{path}"]).stdout.strip()


def main() -> int:
    backups = f"{STATE}/backups:/backups"
    try:
        docker("run", "-d", "--name", DB, "--network", "none", "-e", "POSTGRES_USER=ada_admin",
               "-e", f"POSTGRES_PASSWORD={secrets.token_hex(16)}", "-v", backups, "-v", f"{SCRIPTS}:/scripts:ro",
               "--cap-drop", "ALL", *[a for c in ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID")
                                       for a in ("--cap-add", c)], IMAGE, check=True)  # fmt: skip
        for _ in range(60):  # over TCP: the image's init server listens on the socket only, then stops
            if docker("exec", DB, "pg_isready", "-h", "127.0.0.1", "-U", "ada_admin").returncode == 0:
                break
            subprocess.run(["sleep", "1"])
        sql = ("CREATE ROLE ada_migrator LOGIN; CREATE ROLE ada_app LOGIN; CREATE ROLE ada_mlflow LOGIN; "
               "CREATE DATABASE ada OWNER ada_migrator; CREATE DATABASE mlflow OWNER ada_mlflow;")  # fmt: skip
        for statement in sql.split("; "):
            docker("exec", DB, "psql", "-q", "-U", "ada_admin", "-d", "postgres", "-c", statement, check=True)
        docker("exec", DB, "psql", "-q", "-U", "ada_admin", "-d", "ada", "-c",
               "CREATE TABLE datasets (id int); INSERT INTO datasets SELECT generate_series(1, 25)", check=True)  # fmt: skip
        docker("exec", DB, "psql", "-q", "-U", "ada_admin", "-d", "mlflow", "-c",
               "CREATE TABLE runs (id int); INSERT INTO runs SELECT generate_series(1, 7)", check=True)  # fmt: skip
        ok(mode("backups") == "0:0 755", "a new backups folder is root's, 0755 (as a new volume)", mode("backups"))

        prepare = ["--user", "0:0", "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "FOWNER",
                   "--cap-add", "DAC_READ_SEARCH", "-v", backups]  # fmt: skip
        first = one_off(*prepare, command=["/scripts/prepare-backups.sh", "/backups"])
        ok(first.returncode == 0 and mode("backups") == "70:70 750", "prepare-backups: postgres's, 0750",
           first.stderr + mode("backups"))  # fmt: skip

        out = docker("exec", "-u", "postgres", DB, "sh", "/scripts/backup.sh", "/backups")
        names = [line.split()[1].rsplit("/", 1)[1].removesuffix(".dump") for line in out.stdout.splitlines()
                 if line.startswith("backup ")]  # fmt: skip
        ok(out.returncode == 0 and len(names) == 2, "backup.sh as postgres", out.stderr[-300:])
        app = next(n for n in names if n.startswith("ada-"))
        modes = {mode(f"backups/{app}.{s}") for s in ("dump", "manifest", "sha256")}
        ok(modes == {"70:70 640"}, "the backup's files are 70:70 0640", str(modes))

        again = one_off(*prepare, command=["/scripts/prepare-backups.sh", "/backups"])
        ok(again.returncode == 0 and mode(f"backups/{app}.dump") == "70:70 640",
           "prepare-backups again, with backups in the folder: nothing changes", again.stderr[-300:])  # fmt: skip

        drill = one_off("--user", "postgres", "--cap-drop", "ALL", "-v", backups,
                        command=["/scripts/verify-backup.sh", f"/backups/{app}"])  # fmt: skip
        ok(drill.returncode == 0 and mode(f"backups/{app}.verified").startswith("70:70"),
           "verify-backup.sh as postgres (the verify service): verified, marker written", drill.stderr[-300:])  # fmt: skip

        uploader = ["--user", "10001:10001", "--group-add", "70", "--cap-drop", "ALL", "-v", f"{backups}:ro"]
        read = one_off(*uploader, command=["-c", f"ls /backups > /dev/null && cat /backups/{app}.dump > /dev/null"])
        ok(read.returncode == 0, "the uploader (10001, group 70) reads the backups", read.stderr)
        write = one_off("--user", "10001:10001", "--group-add", "70", "--cap-drop", "ALL", "-v", backups,
                        command=["-c", "touch /backups/written-by-the-uploader"])  # fmt: skip
        ok(write.returncode != 0, "the uploader cannot write there, even without the read-only mount")
        other = one_off("--user", "10002:10002", "--cap-drop", "ALL", "-v", f"{backups}:ro",
                        command=["-c", f"cat /backups/{app}.dump > /dev/null"])  # fmt: skip
        ok(other.returncode != 0, "a user without group 70 cannot read the backups")

        restored = docker("exec", "-u", "postgres", DB, "sh", "/scripts/restore.sh", f"/backups/{app}.dump",
                          "ada_restored", "app")  # fmt: skip
        rows = docker("exec", DB, "psql", "-tA", "-U", "ada_admin", "-d", "ada_restored", "-c",
                      "SELECT count(*) FROM datasets").stdout.strip()  # fmt: skip
        ok(restored.returncode == 0 and rows == "25", "restore.sh as postgres: 25 rows in a new database",
           restored.stderr[-300:])  # fmt: skip

        # The operator's download: theirs alone (made by root, then handed over).
        handover = (f"mkdir /state/download && cp /state/backups/{app}.dump /state/backups/{app}.manifest "
                    f"/state/backups/{app}.sha256 /state/download/ && chmod 0600 /state/download/* && "
                    "chmod 0700 /state/download && chown -R 1000:1000 /state/download")  # fmt: skip
        one_off("--user", "0", "-v", f"{STATE}:/state", command=["-c", handover])
        ok(mode("download") == "1000:1000 700", "the download is the operator's, 0700", mode("download"))
        direct = one_off("--user", "postgres", "--cap-drop", "ALL", "-v", f"{STATE}/download:/backups",
                         command=["/scripts/verify-backup.sh", f"/backups/{app}"])  # fmt: skip
        ok(direct.returncode != 0, "verify-backup.sh as postgres is refused on it (the drill before the fix)")
        copy = one_off("--user", "0", "--cap-drop", "ALL", *[a for c in ("DAC_OVERRIDE", "CHOWN", "SETUID", "SETGID")
                                                             for a in ("--cap-add", c)],
                       "-v", f"{STATE}/download:/in:ro", command=["/scripts/verify-copy.sh", f"/in/{app}"])  # fmt: skip
        ok(copy.returncode == 0 and "verified" in copy.stdout, "verify-copy.sh with restore-drill.sh's capabilities",
           copy.stderr[-300:])  # fmt: skip
        ok(mode(f"download/{app}.dump") == "1000:1000 600"
           and one_off("--user", "0", "-v", f"{STATE}:/state", command=["-c", f"test ! -e /state/download/{app}.verified"]).returncode == 0,
           "the download is unchanged (no marker, no new owner)")  # fmt: skip
    finally:
        docker("rm", "-f", DB)
        one_off("--user", "0", "-v", f"{STATE}:/state", command=["-c", "rm -rf /state/backups /state/download"])
    print(f"all {len(passed)} permission checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
