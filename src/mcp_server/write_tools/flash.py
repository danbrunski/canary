"""ECU reflash from the MCP surface (W10, operator-directed 2026-12-28).

**Read this before using it.** On the HTTP surface the gate's
``operator_confirmed_*`` fields are a person restating, from the file and the
module label in front of them, what is being written and where -- an
independent check by somebody who can see the hardware. Called from here, the
agent supplies the request *and* those fields, so what the gate compares is a
transcription, not an independent confirmation. The operator asked for this
tool anyway, which is their call on their own single-operator rig; it is
recorded here so nobody later reads the comparison as stronger than it is.

What is unaffected, and is what actually protects the hardware:

* **Explicit per-operation permission still comes from the operator**, in their
  own words, at that time (``AGENTS.md``). An agent never starts a flash on its
  own initiative, never infers permission from a broader instruction ("tune it",
  "deploy", "proceed"), and never carries it from one write to the next. This
  tool existing does not change that, and no amount of plumbing could enforce
  it -- it is a rule about when the tool may be called at all.
* **The interlocks.** Key on, engine off, vehicle stationary, battery
  voltage, re-checked by the guard when permission is minted and again between
  blocks. The agent cannot supply these: they are read from live telemetry.
* **The verify.** Every written block is compared with the image before the ECM
  is reset.
* **The erase budget**, and the refusal at it.

So the failure this opens is "flashed the wrong image", not "flashed a moving
truck" or "bricked it silently". Confirm the sha against the library entry and
the ECU against what the module reports before calling it, and tell the
operator which image you are about to write.

**This tool performs only a calibration flash.** The route also takes a
``whole_image`` operation -- the write that makes the module's flash equal an
image and so changes which program it runs (W10.E). This tool does not send
that parameter and cannot reach it, deliberately: a wrong image on a
calibration flash leaves a running ECM with wrong tables, and a wrong image on
a whole-image flash can leave one that does not start. That is a bigger step
than the operator took when they asked for this tool, so it stays on the
surface a person drives. Asked to convert an ECU or revert one, say that it
goes through ``POST /control/ecu/flash`` and what it needs.
"""

from __future__ import annotations

from typing import Any

from src.mcp_server.audit import MCPAuditLogger
from src.mcp_server.client import DaemonClient
from src.mcp_server.write_tools._shared import audited_post


async def start_ecu_flash(
    client: DaemonClient,
    audit: MCPAuditLogger,
    *,
    image_sha256: str,
    confirm_image_sha256: str,
    confirm_ecu: str,
    revision: str | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Write a ROM image from the library to the ECU's flash. **Non-volatile.**

    Call this only when the operator has asked for *this* write, in those words,
    at this time. Never on your own initiative, never from a broader instruction
    ("tune it", "fix the fuelling", "deploy"), and never carried over from a
    previous flash. If it is not clear that the operator asked for a flash, they
    did not.

    Before calling: read ``get_ecu_flash_status`` and tell the operator what it
    reports, ``warnings`` included (no backup of this ECU in the ROM library is
    one; it does not refuse the flash). ``image_sha256`` must be a library entry
    (``/control/rom/library``) -- check that the sha you were given is really the
    image you both mean.
    ``confirm_ecu`` is the ECU's own calibration id as the module reports it, not
    a label you chose. Both confirmations are compared against what the daemon
    resolved independently; a mismatch is refused.

    ``revision`` names the entry written to the tune history once the write has
    verified. Omitted, the flash still happens and is still in the sidecar;
    only the history goes unwritten.

    Refusals come back as 409 and name *every* failing precondition, including
    ``vehicle_state`` (a flash needs ``ignition_only`` -- key on, engine off,
    stationary) and the erase-cycle budget. A refusal means nothing was written.

    If the reply says ``kernel_left_running``, a write was attempted and the
    calibration's state is **unknown**. Do not reset the ECM, do not cut its
    power, and do not start another flash: say so to the operator immediately
    and quote the detail. The running kernel is the only thing that can
    re-flash the block.
    """
    body: dict[str, Any] = {
        "image_sha256": image_sha256,
        "confirm_image_sha256": confirm_image_sha256,
        "confirm_ecu": confirm_ecu,
        "notes": notes,
    }
    if revision is not None:
        body["revision"] = revision
    return await audited_post(
        client, audit, tool="start_ecu_flash", path="/control/ecu/flash", body=body
    )


__all__ = ["start_ecu_flash"]
