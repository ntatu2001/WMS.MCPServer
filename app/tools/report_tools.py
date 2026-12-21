"""Phase 2 tools backed by the backend's InventoryReport aggregation endpoints.

Parameter names and allowed values were checked against the running backend (its 400 responses
list the allowed values), so they are typed as Literals here.
"""
from typing import Annotated, Any, Literal

from pydantic import Field

from app.backend import MAX_ROWS, MAX_STATISTIC_ROWS, Backend, page, segment
from app.tools.registry import WmsServer, read_tool

Text = Annotated[str, Field(min_length=1, max_length=100)]
Day = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Date as YYYY-MM-DD")]
Kind = Literal["receipt", "issue"]
OrderStatus = Literal["Pending", "Suspended", "InProgress", "Done", "Cancelled"]
LotStatus = Literal["Pending", "InProgress", "Done", "Cancelled", "HoldOn", "IsBlocked"]
StockTakeStatus = Literal["Pending", "Suspended", "InProgress", "Done", "Cancelled", "Blocked"]
Limit = Annotated[int, Field(ge=1, le=MAX_ROWS)]
MANAGER_UP = ("manager", "admin")
R = "InventoryReport"


def _shape(data: Any, cap: int) -> dict[str, Any]:
    """Lists become {rows,total,truncated}; report objects keep their fields but have their
    row lists (rows/events/totals) capped."""
    if isinstance(data, list):
        return page(data, cap)
    if not isinstance(data, dict):
        return {"result": data}
    out = dict(data)
    truncated = bool(data.get("truncated"))
    for key in ("rows", "events", "totals"):
        if isinstance(data.get(key), list):
            truncated = truncated or len(data[key]) > cap
            out[key] = data[key][:cap]
    if truncated:
        out["truncated"] = True
    return out


def register(server: WmsServer, backend: Backend) -> None:
    async def fetch(endpoint: str, params: dict[str, Any], cap: int = MAX_ROWS) -> dict[str, Any]:
        return _shape(await backend.get(f"{R}/{endpoint}", params), cap)

    @read_tool(server)
    async def search_orders(
        kind: Kind, order_id: Text | None = None, purchase_order: Text | None = None,
        lot_number: Text | None = None, partner: Text | None = None, material: Text | None = None,
        warehouse: Text | None = None, status: list[OrderStatus] | None = None,
        from_date: Day | None = None, to_date: Day | None = None, limit: Limit = MAX_ROWS,
    ) -> dict:
        """Search orders of one kind: receipt (inbound, partner = supplier) or issue (outbound,
        partner = customer). kind is required; other filters are optional. Results include
        totalMatched and truncated."""
        return await fetch("SearchOrders", {
            "kind": kind, "orderId": order_id, "purchaseOrder": purchase_order,
            "lotNumber": lot_number, "partner": partner, "material": material,
            "warehouse": warehouse, "status": status, "from": from_date, "to": to_date,
            "limit": limit})

    @read_tool(server)
    async def order_statistics(
        kind: Kind, group_by: Literal["material", "partner", "warehouse", "month", "status"],
        order_id: Text | None = None, purchase_order: Text | None = None,
        lot_number: Text | None = None, partner: Text | None = None,
        material: Text | None = None, warehouse: Text | None = None,
        status: list[OrderStatus] | None = None,
        from_date: Day | None = None, to_date: Day | None = None,
    ) -> dict:
        """Order statistics for one kind (receipt or issue), grouped by material, partner,
        warehouse, month or status. Same filters as search_orders. Both kind and group_by
        are required."""
        return await fetch("OrderStatistics", {
            "kind": kind, "groupBy": group_by, "orderId": order_id,
            "purchaseOrder": purchase_order, "lotNumber": lot_number, "partner": partner,
            "material": material, "warehouse": warehouse, "status": status,
            "from": from_date, "to": to_date}, MAX_STATISTIC_ROWS)

    @read_tool(server)
    async def get_warehouse_summary(warehouse_id: Text | None = None) -> dict:
        """Summary of a warehouse (capacity, fill rate, stock). Omit warehouse_id for all."""
        return await fetch("WarehouseSummary", {"warehouseId": warehouse_id}, MAX_STATISTIC_ROWS)

    @read_tool(server)
    async def search_locations(
        warehouse_id: Text | None = None, location_prefix: Text | None = None,
        status: Literal["empty", "occupied", "full"] | None = None, min_rate: Annotated[float, Field(ge=0)] | None = None,
        max_rate: Annotated[float, Field(ge=0)] | None = None,
        min_lots: Annotated[int, Field(ge=0)] | None = None,
        problem: Literal["missing_dimensions", "over_capacity"] | None = None,
        limit: Limit = MAX_ROWS,
    ) -> dict:
        """Search storage locations by warehouse, id prefix, status, fill rate range
        (min_rate / max_rate, percent), minimum number of lots, or a problem type
        (missing_dimensions, over_capacity)."""
        return await fetch("SearchLocations", {
            "warehouseId": warehouse_id, "locationPrefix": location_prefix, "status": status,
            "minRate": min_rate, "maxRate": max_rate, "minLots": min_lots, "problem": problem,
            "limit": limit})

    @read_tool(server)
    async def get_stock_summary(
        group_by: Literal["material", "warehouse", "location", "lot"] | None = None,
        warehouse_id: Text | None = None, material_id: Text | None = None,
        material_class: Text | None = None, location_prefix: Text | None = None,
        stock_level: Literal["out_of_stock", "below_minimum"] | None = None,
    ) -> dict:
        """Current stock totals (default grouping is by material), filtered by warehouse,
        material, material class or location prefix. stock_level finds materials that are
        out_of_stock or below_minimum."""
        return await fetch("StockSummary", {
            "groupBy": group_by, "warehouseId": warehouse_id, "materialId": material_id,
            "materialClass": material_class, "locationPrefix": location_prefix,
            "stockLevel": stock_level}, MAX_STATISTIC_ROWS)

    @read_tool(server)
    async def find_lots(
        material_id: Text | None = None, warehouse_id: Text | None = None,
        status: list[LotStatus] | None = None,
        max_quantity: Annotated[float, Field(ge=0)] | None = None,
        received_before: Day | None = None, never_issued: bool | None = None,
        sort: Literal["oldest", "newest", "quantity_asc", "quantity_desc"] | None = None,
        limit: Limit = MAX_ROWS,
    ) -> dict:
        """Find material lots by material, warehouse, status, remaining quantity (max_quantity),
        receipt date (received_before), or lots never issued. Useful for slow-moving stock."""
        return await fetch("FindLots", {
            "materialId": material_id, "warehouseId": warehouse_id, "status": status,
            "maxQuantity": max_quantity, "receivedBefore": received_before,
            "neverIssued": never_issued, "sort": sort, "limit": limit})

    @read_tool(server)
    async def get_inventory_movement_report(
        from_date: Day, to_date: Day,
        warehouse_id: Text | None = None, material_id: Text | None = None,
        group_by: Literal["material", "warehouse", "lot"] | None = None,
    ) -> dict:
        """Movement report for a period (from_date and to_date are required): opening,
        received, issued, adjusted and closing quantity, per material by default or grouped
        by warehouse or lot."""
        return await fetch("MovementReport", {
            "from": from_date, "to": to_date, "warehouseId": warehouse_id,
            "materialId": material_id, "groupBy": group_by}, MAX_STATISTIC_ROWS)

    @read_tool(server)
    async def search_stock_takes(
        stock_take_id: Text | None = None, warehouse_id: Text | None = None,
        lot_number: Text | None = None, status: list[StockTakeStatus] | None = None,
        type: Literal["Periodic", "Continuous", "Cycle", "Random"] | None = None,
        reason: Literal["Damaged", "Expired", "Missing", "Overstock", "Understock", "Recount",
                        "QualityReassessment"] | None = None,
        from_date: Day | None = None, to_date: Day | None = None,
        limit: Limit = MAX_ROWS,
    ) -> dict:
        """Search stock takes (inventory counts and adjustments) by filters, or fetch one by
        stock_take_id (other filters are then ignored)."""
        if stock_take_id is not None:
            return {"stock_take": await backend.get(
                f"StockTake/GetStockTakeById/{segment(stock_take_id)}")}
        return await fetch("SearchStockTakes", {
            "warehouseId": warehouse_id, "lotNumber": lot_number, "status": status, "type": type,
            "reason": reason, "from": from_date, "to": to_date, "limit": limit})

    @read_tool(server, MANAGER_UP)
    async def get_location_history(
        location_id: Text, from_date: Day | None = None, to_date: Day | None = None,
        limit: Limit = MAX_ROWS,
    ) -> dict:
        """Stock history of one storage location over time. Managers and admins only."""
        return await fetch("LocationHistory", {
            "locationId": location_id, "from": from_date, "to": to_date, "limit": limit})
