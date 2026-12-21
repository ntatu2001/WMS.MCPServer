"""Phase 3: change the status of ONE receipt or issue lot, in two steps.

prepare_lot_status_change validates against live backend data and stores a short-lived,
single-use confirmation bound to the user. confirm_lot_status_change is the only tool that calls
the backend PUT; it re-validates first because the lot may have changed since prepare.
No tool changes an order status: the backend derives it from lot statuses.
"""
import logging
import re
import secrets
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from app.backend import Backend, segment
from app.tools.registry import WmsServer, read_tool, write_tool

log = logging.getLogger("wms.audit")

CONFIRMATION_TTL_S = 300
Id = Annotated[str, Field(min_length=1, max_length=100)]
Kind = Literal["receipt", "issue"]
ReceiptStatus = Literal["Done", "HoldOn", "IsBlocked", "Cancelled"]

# Rules (docs/MCP_Server_Plan.md section 4). Current Done/Cancelled lots are final, and nothing
# can be moved back to Pending. Issue lots can only be completed.
FINAL_STATUSES = {"Done", "Cancelled"}
TARGETS = {"receipt": {"Done", "HoldOn", "IsBlocked", "Cancelled"}, "issue": {"Done"}}


def _clean(text: Any, limit: int = 80) -> str:
    """Display text from backend data: single line, no control characters, truncated."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()[:limit]


def register(server: WmsServer, backend: Backend) -> None:
    store = server.provider.store

    async def inspect(kind: str, lot_id: str) -> dict[str, Any]:
        """Reads the lot from the backend. Returns fields used for validation and display."""
        if kind == "receipt":
            lot = await backend.get(f"InventoryReceiptLot/GetReceiptLotById/{segment(lot_id)}")
            return {"status": lot["receiptLotStatus"], "quantity": lot.get("importedQuantity"),
                    "material": _clean(lot.get("materialName")),
                    "warehouse": _clean(lot.get("warehouseName"))}
        lot = await backend.get(f"InventoryIssueLot/GetIssueLotById/{segment(lot_id)}")
        material_lot = lot.get("materialLotId")
        available = None
        if material_lot:
            q = await backend.get(f"MaterialLot/GetQuantityByMaterialLotId/{segment(material_lot)}")
            available = q.get("availableQuantity") if isinstance(q, dict) else None
        return {"status": lot["issueLotStatus"], "quantity": lot.get("requestedQuantity"),
                "material_lot": _clean(material_lot), "available": available}

    def validate(kind: str, info: dict[str, Any], target: str) -> None:
        current = info["status"]
        if target not in TARGETS[kind]:
            raise ToolError(f"A {kind} lot cannot be set to {target}. "
                            f"Allowed: {', '.join(sorted(TARGETS[kind]))}.")
        if current == target:
            raise ToolError(f"The lot already has status {target}.")
        if current in FINAL_STATUSES:
            raise ToolError(f"The lot is {current} and can no longer be changed.")
        if kind == "issue" and target == "Done":
            available, needed = info.get("available"), info.get("quantity")
            if available is None or needed is None:
                raise ToolError("Cannot verify the available quantity for this issue lot.")
            if available < needed:
                raise ToolError(f"Not enough stock: {available} available, {needed} requested.")

    def record(user: str, tool: str, params: dict[str, Any], result: str) -> None:
        store.audit(user, tool, params, result)
        log.info("audit user=%s tool=%s params=%s result=%s", user, tool, params, result)

    @read_tool(server)  # writes nothing to the WMS; only stores a pending confirmation
    async def prepare_lot_status_change(kind: Kind, lot_id: Id,
                                        status: ReceiptStatus) -> dict:
        """STEP 1 of 2. Check whether a receipt lot or issue lot can change status and return a
        confirmation_id. Nothing is changed yet. Show the returned summary to the user and call
        confirm_lot_status_change ONLY after the user explicitly agrees. kind=receipt accepts
        Done, HoldOn, IsBlocked or Cancelled; kind=issue accepts only Done. lot_id is the
        receiptLotId / issueLotId of the lot row inside a receipt or issue (see get_receipt,
        get_issue), NOT the material lot number such as VT250422-01."""
        user = server.current_user()
        params = {"kind": kind, "lot_id": lot_id, "status": status}
        try:
            info = await inspect(kind, lot_id)
            validate(kind, info, status)
        except ToolError as e:
            record(user, "prepare_lot_status_change", params, f"rejected: {e}")
            raise
        cid = secrets.token_urlsafe(16)
        store.save_confirmation(cid, user, {**params, "from_status": info["status"]},
                                CONFIRMATION_TTL_S)
        record(user, "prepare_lot_status_change", params, "prepared")
        details = (f"quantity {info['quantity']}, material {info['material']}"
                   if kind == "receipt" else
                   f"requested {info['quantity']} of lot {info['material_lot']} "
                   f"(available {info['available']})")
        return {
            "confirmation_id": cid,
            "summary": f"Change {kind} lot {lot_id} from {info['status']} to {status} ({details}).",
            "expires_in_seconds": CONFIRMATION_TTL_S,
            "next_step": "Ask the user to confirm, then call confirm_lot_status_change.",
        }

    @write_tool(server)
    async def confirm_lot_status_change(confirmation_id: Id) -> dict:
        """STEP 2 of 2. Apply a lot status change prepared with prepare_lot_status_change.
        Only call this after the user has explicitly approved the summary. A confirmation works
        once, expires after 5 minutes and only for the user who prepared it."""
        user = server.current_user()
        data = store.take_confirmation(confirmation_id, user)
        if data is None:
            record(user, "confirm_lot_status_change", {"confirmation_id": "?"}, "rejected: invalid")
            raise ToolError("Unknown, expired or already used confirmation. "
                            "Call prepare_lot_status_change again.")
        kind, lot_id, target = data["kind"], data["lot_id"], data["status"]
        try:
            info = await inspect(kind, lot_id)
            if info["status"] != data["from_status"]:
                raise ToolError(f"The lot changed since it was prepared (now {info['status']}). "
                                "Prepare the change again.")
            validate(kind, info, target)
            if kind == "receipt":
                await backend.put("InventoryReceiptLot/UpdateReceiptLotStatus",
                                  {"receiptLotId": lot_id, "receiptLotStatus": target})
            else:
                await backend.put("InventoryIssueLot/UpdateIssueLotStatus",
                                  {"issueLotId": lot_id, "issueLotStatus": target})
        except ToolError as e:
            record(user, "confirm_lot_status_change", data, f"failed: {e}")
            raise
        after = (await inspect(kind, lot_id))["status"]  # report what the backend really holds
        record(user, "confirm_lot_status_change", data, f"applied: now {after}")
        return {"kind": kind, "lot_id": lot_id, "previous_status": data["from_status"],
                "requested_status": target, "current_status": after}
