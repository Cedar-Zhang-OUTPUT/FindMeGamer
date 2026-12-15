"""Compiled CLI -> real HTTP -> PostgreSQL -> Redis -> restarted Celery worker."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Thread
import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
import uvicorn

from test_migrations import migrate
from test_smtp_delivery import smtp_server
from test_email_templates import variables


@pytest.mark.postgres
def test_cli_email_worker_restart(tmp_path, smtp_server):
    from fmg_agent.app import create_app
    from fmg_agent.auth import issue_token
    from fmg_agent.config import Settings

    dsn = os.environ.get("FMG_AGENT_TEST_DATABASE_URL")
    binary = os.environ.get("FMG_AGENT_TEST_CLI")
    if not dsn or not binary:
        pytest.skip("Set isolated database and compiled FMG_AGENT_TEST_CLI")
    binary = str(Path(binary).resolve())
    engine = create_engine(dsn)
    assert engine.url.database == "find_me_gamer_agent_test"
    schema = "email_e2e_" + uuid4().hex
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    process = None
    server = None
    thread = None
    worker_output = None
    companion_processes = []
    companion_outputs = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    try:
        migrated = migrate(dsn, schema)
        assert migrated.returncode == 0, migrated.stderr
        settings = Settings(
            twitch_client_id="",
            broker_url=os.environ["FMG_AGENT_TEST_REDIS_URL"],
            email_unsubscribe_base_url="https://unsubscribe.example.com",
            database_url=engine.url.set(
                query={"options": f"-c search_path={schema}"}
            ).render_as_string(hide_password=False),
            smtp_host="127.0.0.1",
            smtp_port=smtp_server.server_address[1],
            smtp_encryption="none",
            smtp_allow_insecure_loopback=True,
            smtp_from="publisher@example.com",
            # This test checks CLI/worker recovery and delivery uncertainty.
            # Real cooldown timing has dedicated PostgreSQL pacing tests.
            email_send_interval_seconds=0,
        )
        app = create_app(settings)
        from fmg_agent.mail_runtime import check_readiness, set_runtime

        check_readiness(settings, app.state.sessions)
        set_runtime(app.state.sessions, dispatch_enabled=True, send_enabled=True)
        with app.state.sessions() as session:
            token = issue_token(
                session, label="e2e", scopes=["email:enrich", "email:send"]
            )
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        cli_env = dict(os.environ, FMG_CONFIG=str(tmp_path / "cli.json"))

        def cli(*args, stdin=""):
            result = subprocess.run(
                [binary, *args],
                input=stdin,
                text=True,
                capture_output=True,
                env=cli_env,
                timeout=15,
            )
            assert token.token not in result.stdout + result.stderr
            return result

        assert (
            cli(
                "auth",
                "login",
                "--server",
                f"http://127.0.0.1:{port}",
                "--token-stdin",
                stdin=token.token,
            ).returncode
            == 0
        )
        listed = cli("email", "templates")
        assert listed.returncode == 0, listed.stderr
        assert json.loads(listed.stdout)["data"][0]["id"] == "game-outreach"
        described = cli("email", "template", "game-outreach")
        assert described.returncode == 0, described.stderr
        assert "game_summary" in json.loads(described.stdout)["data"]["variables"]
        created = cli(
            "email",
            "enrich",
            "--url",
            "https://example.com/creator",
            "--idempotency-key",
            "e2e-one",
        )
        assert created.returncode == 0, created.stderr
        job_id = json.loads(created.stdout)["data"]["id"]

        def start_worker(phase, role="enrichment"):
            env = dict(
                {
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("FMG_AGENT_")
                },
                FMG_AGENT_DATABASE_URL=settings.database_url,
                FMG_AGENT_BROKER_URL=os.environ["FMG_AGENT_TEST_REDIS_URL"],
                FMG_FIXTURE_PHASE=phase,
                FMG_FIXTURE_PREFIX=schema + ":",
                FMG_AGENT_SMTP_HOST="127.0.0.1",
                FMG_AGENT_SMTP_PORT=str(smtp_server.server_address[1]),
                FMG_AGENT_SMTP_ENCRYPTION="none",
                FMG_AGENT_SMTP_ALLOW_INSECURE_LOOPBACK="true",
                FMG_AGENT_SMTP_FROM="publisher@example.com",
                FMG_AGENT_EMAIL_UNSUBSCRIBE_BASE_URL="https://unsubscribe.example.com",
                FMG_AGENT_EMAIL_SEND_INTERVAL_SECONDS="0",
            )
            output = (tmp_path / f"worker-{role}-{phase}.log").open("w")
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).with_name("email_worker_fixture.py")),
                    role,
                ],
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            return proc, output

        def wait_state(expected):
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                assert (
                    process.poll() is None
                ), "Worker exited; inspect isolated test log"
                response = cli("email", "job", job_id)
                data = json.loads(response.stdout)["data"]
                if data["state"] == expected:
                    return data
                time.sleep(0.25)
            pytest.fail(f"Job did not reach {expected}")

        for role in ("dispatch", "mail"):
            proc, output = start_worker("fail", role)
            companion_processes.append(proc)
            companion_outputs.append(output)
        process, worker_output = start_worker("fail")
        failed = wait_state("failed")
        assert failed["error"]["code"] == "upstream_rate_limited"
        assert "public_pages" in failed["checkpoints"]
        process.terminate()
        process.wait(timeout=15)
        worker_output.close()
        # Retry while no worker is available, then prove startup discovers it.
        assert cli("email", "retry", job_id).returncode == 0
        process, worker_output = start_worker("resume")
        completed = wait_state("completed")
        assert completed["emails"][0]["email"] == "press@example.com"
        assert completed["checkpoints"]["enrichment"]["usage"]["totalTokenCount"] == 123
        message_file = tmp_path / "preview.json"
        message_file.write_text(
            json.dumps(
                {
                    "template_id": "game-outreach",
                    "mailbox_id": "ontologyplay",
                    "template_version": "5",
                    "to": "creator@example.com",
                    "variables": variables(),
                }
            )
        )
        preview_result = cli("email", "preview", "--input", str(message_file))
        assert preview_result.returncode == 0, preview_result.stderr
        preview_id = json.loads(preview_result.stdout)["data"]["id"]
        assert smtp_server.messages == []
        no_confirm = cli(
            "email", "send", "--preview-id", preview_id, "--idempotency-key", "send-one"
        )
        assert no_confirm.returncode == 2
        assert smtp_server.messages == []
        for _ in range(2):
            sent = cli(
                "email",
                "send",
                "--preview-id",
                preview_id,
                "--idempotency-key",
                "send-one",
                "--confirm",
            )
            assert sent.returncode == 0, sent.stderr
            assert json.loads(sent.stdout)["data"]["state"] == "sent"
        assert len(smtp_server.messages) == 1
        smtp_server.mode = "unknown"
        preview_id = json.loads(
            cli("email", "preview", "--input", str(message_file)).stdout
        )["data"]["id"]
        uncertain = cli(
            "email",
            "send",
            "--preview-id",
            preview_id,
            "--idempotency-key",
            "send-two",
            "--confirm",
        )
        assert uncertain.returncode == 7, uncertain.stderr
        send_id = json.loads(uncertain.stdout)["data"]["id"]
        assert cli("email", "receipt", send_id).returncode == 7
        assert len(smtp_server.messages) == 2
        # Batch remains unapproved until explicit CLI start, then worker handles it
        # without any client-side send loop, including repeated starts.
        smtp_server.mode = "sent"
        batch_file = tmp_path / "batch.json"
        batch_file.write_text(
            json.dumps(
                {
                    "name": "Worker batch",
                    "mailbox_id": "ontologyplay",
                    "template_id": "game-outreach",
                    "template_version": "5",
                    "recipients": [
                        {
                            "creator_id": name,
                            "to": name + "@example.com",
                            "variables": variables(),
                        }
                        for name in ("alice", "bob")
                    ],
                }
            )
        )
        response = cli(
            "outreach",
            "task",
            "create",
            "--input",
            str(batch_file),
            "--idempotency-key",
            "batch",
        )
        assert response.returncode == 0, response.stderr
        batch = json.loads(response.stdout)["data"]
        assert len(smtp_server.messages) == 2
        for _ in range(2):
            started = cli(
                "outreach",
                "task",
                "start",
                batch["id"],
                "--revision",
                batch["revision"],
                "--confirm",
            )
            assert started.returncode == 0, started.stderr
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            current = json.loads(cli("outreach", "task", "get", batch["id"], "--full").stdout)[
                "data"
            ]
            if current["state"] == "completed":
                break
            time.sleep(0.25)
        assert current["state"] == "completed", current
        assert current["stats"]["sent"] == 2
        assert len(smtp_server.messages) == 4
        # The real restarted worker must discover a durable bounce retry, wait
        # for the 15-minute deadline, and send the frozen snapshot only once.
        from fmg_agent.email.inbox import ingest
        from test_bounce_safety import dsn as delivery_report

        original_preview = current["recipients"][0]["preview_id"]
        with app.state.engine.connect() as conn:
            original_send = conn.scalar(
                text("SELECT id FROM email_sends WHERE preview_id=:id"),
                {"id": original_preview},
            )
        detected = time.monotonic()
        assert (
            ingest(
                app.state.sessions,
                "junk",
                "1",
                1,
                delivery_report(
                    original_send,
                    "worker-retry",
                    "4.2.0",
                    "450 temporary mailbox failure",
                    recipient="alice@example.com",
                ),
                mailbox_id="ontologyplay",
            )
            == "bounce"
        )
        from datetime import datetime, timedelta, timezone
        from fmg_agent.email.retries import pending_retries

        with app.state.engine.connect() as conn:
            due = conn.scalar(
                text(
                    "SELECT due_at FROM email_bounce_retries WHERE original_send_id=:id"
                ),
                {"id": original_send},
            )
        assert due >= datetime.now(timezone.utc) + timedelta(minutes=14)
        assert pending_retries(app.state.sessions, mailbox_id="ontologyplay") == []
        assert len(smtp_server.messages) == 4
        # Restart the mailbox consumer (enrichment is now a separate role).
        companion_processes[1].terminate()
        companion_processes[1].wait(timeout=15)
        companion_outputs[1].close()
        # Isolated test clock: make the verified 15-minute schedule due without sleeping.
        with app.state.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE email_bounce_retries SET due_at=now() - interval '1 second' WHERE original_send_id=:id"
                ),
                {"id": original_send},
            )
        companion_processes[1], companion_outputs[1] = start_worker("resume", "mail")
        deadline = time.monotonic() + 50
        while time.monotonic() < deadline:
            current = json.loads(cli("outreach", "task", "get", batch["id"], "--full").stdout)[
                "data"
            ]
            if current["stats"]["retry_sent"] == 1:
                break
            time.sleep(0.25)
        assert current["stats"]["retry_sent"] == 1, current
        assert current["state"] == "completed"
        assert len(smtp_server.messages) == 5
        receipt = cli("email", "receipt", original_send)
        assert json.loads(receipt.stdout)["data"]["bounce_retry"]["state"] == "sent"
    finally:
        for proc in companion_processes:
            proc.terminate()
            proc.wait(timeout=15)
        for output in companion_outputs:
            output.close()
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if worker_output is not None:
            worker_output.close()
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=10)
        listener.close()
        import redis

        broker = redis.Redis.from_url(os.environ["FMG_AGENT_TEST_REDIS_URL"])
        keys = list(broker.scan_iter(match=schema + ":*"))
        if keys:
            broker.delete(*keys)
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()
