"""Phase 1 read tools backed by existing backend endpoints (names checked against Swagger)."""
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from app.backend import Backend, page, segment
from app.tools.registry import WmsServer, read_tool

Id = Annotated[str, Field(min_length=1, max_length=100)]
MANAGER_UP = ("manager", "admin")


def register(server: WmsServer, backend: Backend) -> None:
    @read_tool(server)
    async def list_warehouses() -> dict:
        """List all warehouses (id and name)."""
        return page(await backend.get("Warehouse/GetAllWarehouseNameId"))

    @read_tool(server)
    async def get_warehouse(warehouse_id: Id) -> dict:
        """Get the details of one warehouse by its id."""
        return {"warehouse": await backend.get(f"Warehouse/GetWarehouseById/{segment(warehouse_id)}")}

    @read_tool(server, MANAGER_UP)
    async def get_location_info(location_id: Id) -> dict:
        """Get information about a storage location by its id. Managers and admins only."""
        return {"location": await backend.get(
            f"Location/GetInforByLocationId/{segment(location_id)}")}

    @read_tool(server)
    async def get_lot_info(lot_number: Id) -> dict:
        """Get a material lot by lot number, together with its current quantity."""
        lot = segment(lot_number)
        return {
            "lot": await backend.get(f"MaterialLot/GetMaterialLotById/{lot}"),
            "quantity": await backend.get(f"MaterialLot/GetQuantityByMaterialLotId/{lot}"),
        }

    @read_tool(server)
    async def get_lot_history(lot_number: Id) -> dict:
        """List the inventory log entries (movements) of a lot, by lot number."""
        # The backend's default (transactionType=Both) fails to parse, so a value must always be
        # sent. Numeric 2 is accepted and behaves as "all types" (0 = adjustments only).
        return page(await backend.get(
            f"InventoryLog/GetInventoryLogByLotNumber/{segment(lot_number)}",
            {"transactionType": 2}))

    @read_tool(server)
    async def list_sublots(lot_number: Id | None = None, location_id: Id | None = None) -> dict:
        """List material sub-lots, either of a lot (lot_number) or stored at a location
        (location_id). Provide exactly one."""
        if (lot_number is None) == (location_id is None):
            raise ToolError("Provide exactly one of lot_number or location_id.")
        if lot_number is not None:
            path = f"MaterialSubLot/GetMaterialSubLotsByLotNumber/{segment(lot_number)}"
        else:
            path = f"MaterialSubLot/GetMaterialSubLotsByLocationId/{segment(location_id)}"
        return page(await backend.get(path))

    @read_tool(server)
    async def get_receipt(receipt_id: Id) -> dict:
        """Get one inventory receipt (inbound order) by id, including its lots."""
        return {"receipt": await backend.get(
            f"InventoryReceipt/GetReceiptById/{segment(receipt_id)}")}

    @read_tool(server)
    async def get_issue(issue_id: Id) -> dict:
        """Get one inventory issue (outbound order) by id, including its lots."""
        return {"issue": await backend.get(
            f"InventoryIssue/GetIssueById/{segment(issue_id)}")}
