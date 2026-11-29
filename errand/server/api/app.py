import asyncio
import hmac
import json
import logging
import shutil
import tarfile
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from errand.core.checksum import verify_checksum
from errand.core.config import load_server_config
from errand.core.crypto import (
    compute_shared_key,
    decrypt_payload,
    derive_key,
    encrypt_payload,
    generate_ec_keypair,
)
from errand.core.manifest import BuildManifest
from errand.core.security import safe_extract
from errand.server.buildinfo import generate as make_buildinfo
from errand.server.compiler.fallback import run_fallback_compilation
from errand.server.compiler.runner import get_repro_flags, run_compilation
from errand.server.jobs.store import job_store

# 1. Initialize App and Logger first so we can use them
logger = logging.getLogger("errand")

# 2. Load configuration
CFG = load_server_config()
SERVER_CFG = CFG.get("server", {})
AUTH_TOKEN = SERVER_CFG.get("auth_token")

if not AUTH_TOKEN:
    logger.error("Configuration error: 'auth_token' missing in server_config.yaml")
    raise RuntimeError("Missing required configuration keys.")

# Derive master key deterministically from AUTH_TOKEN so it survives restarts.
# Session tickets issued before a restart remain valid (fixes #18).
MASTER_TICKET_KEY = derive_key(AUTH_TOKEN, salt=b"master_ticket_v1").hex()

USED_TICKETS: dict[str, float] = {}
MAX_PAYLOAD_BYTES = 50 * 1024 * 1024  # 50 MB


@dataclass
class HandshakeRequest:
    public_key: str


@dataclass
class HandshakeResponse:
    public_key: str
    session_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _prune_used_tickets() -> None:
    """Drop ticket records whose TTL (60s handshake window) has long passed."""
    now = time.time()
    expired = [jti for jti, exp in USED_TICKETS.items() if exp < now]
    for jti in expired:
        del USED_TICKETS[jti]


async def handshake(request: Request) -> Response:
    presented = request.headers.get("Authorization", "")
    expected = f"Bearer {AUTH_TOKEN}"
    if not hmac.compare_digest(presented, expected):
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)

    try:
        data = await request.json()
        req = HandshakeRequest(**data)
    except (json.JSONDecodeError, TypeError) as e:
        logger.warning(f"Invalid handshake request: {e}")
        return JSONResponse(
            {"detail": "Invalid request body or missing fields"}, status_code=400
        )

    priv, pub = generate_ec_keypair()
    aes_key = compute_shared_key(priv, req.public_key, AUTH_TOKEN)

    ticket_payload = json.dumps(
        {"key": aes_key, "exp": time.time() + 60, "jti": str(uuid.uuid4())}
    ).encode("utf-8")
    session_id = encrypt_payload(ticket_payload, MASTER_TICKET_KEY).hex()

    resp = HandshakeResponse(public_key=pub, session_id=session_id)
    return JSONResponse(asdict(resp))


async def compile(request: Request) -> Response:
    session_id = request.headers.get("X-Session-ID")
    if not session_id:
        return JSONResponse({"detail": "Missing session ID"}, status_code=400)

    try:
        # Decrypt ticket
        ticket_payload = decrypt_payload(bytes.fromhex(session_id), MASTER_TICKET_KEY)
        ticket_data = json.loads(ticket_payload.decode("utf-8"))

        # Check expiration (60 second TTL mitigates replay attacks)
        if time.time() > ticket_data["exp"]:
            return JSONResponse({"detail": "Ticket expired"}, status_code=401)
        _prune_used_tickets()
        jti = ticket_data.get("jti")
        if not jti or jti in USED_TICKETS:
            return JSONResponse({"detail": "Ticket already used"}, status_code=401)
        USED_TICKETS[jti] = ticket_data["exp"]

        encryption_key = ticket_data["key"]
    except Exception as e:
        logger.warning(f"Invalid session check: {e}")
        return JSONResponse({"detail": "Invalid session ticket"}, status_code=401)
    content_length = int(request.headers.get("content-length", 0))
    if content_length > MAX_PAYLOAD_BYTES:
        return JSONResponse({"detail": "Payload too large"}, status_code=413)

    body = await request.body()

    # 1. Decrypt payload
    try:
        decrypted_data = decrypt_payload(body, encryption_key)
    except Exception as e:
        logger.error("Decryption failed: %s", e)
        return JSONResponse({"detail": "Failed to decrypt payload"}, status_code=400)

    # 2. Extract archive
    work_dir = Path(tempfile.mkdtemp(prefix="errand_server_"))
    try:
        archive_path = work_dir / "request.tar.gz"
        await asyncio.to_thread(archive_path.write_bytes, decrypted_data)

        src_dir = work_dir / "src"
        src_dir.mkdir()

        with tarfile.open(archive_path, "r:gz") as tar:
            safe_extract(tar, src_dir)

        # src_files = []
        # for root, _, current_files in os.walk(src_dir):
        #     for filename in current_files:
        #         p = Path(root) / filename
        #         src_files.append(p.as_posix())

        # 3. Load manifest
        manifest_path = src_dir / "build.json"

        if manifest_path.exists():
            manifest_text = await asyncio.to_thread(
                manifest_path.read_text, encoding="utf-8"
            )
            manifest_dict = json.loads(manifest_text)
            manifest = BuildManifest.from_dict(manifest_dict)

            # Verify entry-point integrity before compilation
            if manifest.checksum_sha256:
                entry_abs = src_dir / manifest.entry_point
                if not entry_abs.exists():
                    return JSONResponse(
                        {"detail": "Entry-point file not found"},
                        status_code=400,
                    )
                if not verify_checksum(entry_abs, manifest.checksum_sha256):
                    return JSONResponse(
                        {"detail": "Entry-point checksum mismatch"},
                        status_code=400,
                    )

            comp_result = await asyncio.to_thread(
                run_compilation,
                manifest,
                work_dir,
                config=CFG,
            )
        else:
            sources = list(src_dir.glob("*.cpp")) or list(src_dir.glob("*.c"))
            if not sources:
                shutil.rmtree(work_dir, ignore_errors=True)
                return JSONResponse(
                    {"detail": "No source files found"}, status_code=400
                )
            comp_result = await asyncio.to_thread(
                run_fallback_compilation,
                sources[0],
                work_dir / "a.out",
            )

        # 4. Update job store
        job_id = job_store.create_job()
        manifest_res = {
            "returncode": comp_result.returncode,
            "duration": comp_result.duration,
            "job_id": job_id,
        }
        job_store.update_job(
            job_id,
            "done" if comp_result.returncode == 0 else "failed",
            manifest_res,
            comp_result.stdout + comp_result.stderr,
        )

        # 5. Pack Response
        response_archive_path = work_dir / "response.tar.gz"
        with tarfile.open(response_archive_path, "w:gz") as tar:
            log_path = work_dir / "compile.log"
            log_content = (
                f"{comp_result.stdout}\n" "--- stderr ---\n" f"{comp_result.stderr}"
            )
            await asyncio.to_thread(log_path.write_text, log_content, encoding="utf-8")
            tar.add(log_path, arcname="compile.log")

            res_json_path = work_dir / "manifest_result.json"
            await asyncio.to_thread(
                res_json_path.write_text, json.dumps(manifest_res), encoding="utf-8"
            )
            tar.add(res_json_path, arcname="manifest_result.json")

            if comp_result.output_path and comp_result.output_path.exists():
                tar.add(comp_result.output_path, arcname=comp_result.output_path.name)

                # Generate buildinfo.json if it's a manifest-based build
                if manifest_path.exists():
                    try:
                        info = make_buildinfo(
                            compiler=manifest.compiler,
                            standard=manifest.standard,
                            flags=manifest.flags
                            + get_repro_flags(src_dir, normalize=True),
                            platform_target=manifest.platform,
                            source_dir=src_dir,
                            binary_path=comp_result.output_path,
                        )
                        buildinfo_path = work_dir / "buildinfo.json"
                        buildinfo_path.write_text(json.dumps(info, indent=2))
                        tar.add(buildinfo_path, arcname="buildinfo.json")
                    except Exception as e:
                        logger.error(f"Failed to generate buildinfo: {e}")

        # 6. Encrypt Response
        response_data = await asyncio.to_thread(response_archive_path.read_bytes)
        encrypted_resp = encrypt_payload(response_data, encryption_key)

        return Response(
            content=encrypted_resp,
            media_type="application/octet-stream",
            background=BackgroundTask(shutil.rmtree, work_dir, True),
        )

    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        logger.exception("Unexpected error")
        return JSONResponse({"detail": "Internal server error"}, status_code=500)


async def health(request: Request) -> Response:
    return JSONResponse({"status": "OK"})


routes = [
    Route("/api/compile", compile, methods=["POST"]),
    Route("/api/handshake", handshake, methods=["POST"]),
    Route("/health", health, methods=["GET"]),
]

app = Starlette(routes=routes)
